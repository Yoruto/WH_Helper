"""Managed green-package update discovery, download, and pre-verification (zero Qt).

Architecture mirrors OnlineTrader's ``updates.py``:
- Hosted on JiHuLab (``jihulab.com``) or GitLab (``gitlab.com``) Generic Package Registry
  plus Releases API.
- Strict HTTPS redirect allowlist that strips authentication headers when redirected off
  the API host.
- Resumable ``Range`` downloads with size + SHA256 verification and temporary-directory
  payload audit before writing ``updates/pending.json``.
- Never mutates the active running version or touches ``config/`` or ``.local/``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import ntpath
from pathlib import Path
import re
import stat
import tempfile
import threading
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

from contracts.paths import APP_VERSION

DEFAULT_PACKAGE_NAME = "wh-helper-app-green"
MAX_BUNDLE = 512 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 12_000
PAYLOAD_MARKER = "update-payload.json"
PAYLOAD_SCHEMA = "WH_HELPER_UPDATE_PAYLOAD/1"
STATUS_SCHEMA = "WH_HELPER_UPDATE_STATUS/1"
RUNTIME_MANIFEST_NAME = "runtime_manifest.json"

VERSION_RE = re.compile(
    r"(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})(?:\.(dev|rc)(0|[1-9]\d{0,8}))?",
    re.ASCII,
)
SHA256_RE = re.compile(r"[0-9a-f]{64}")

ALLOWED_HOSTS = frozenset({"jihulab.com", "gitlab.com"})
ALLOWED_REDIRECT_HOSTS: dict[str, frozenset[str]] = {
    "jihulab.com": frozenset({"jihulab.com"}),
    "gitlab.com": frozenset({"gitlab.com", "storage.googleapis.com", "gitlab-com-packages.storage.googleapis.com"}),
}
_FORBIDDEN_TOP_DIRS = frozenset({".local", "config", "runtime", "updates", "versions", ".git", ".venv"})
_FORBIDDEN_MEMBER_NAMES = frozenset(
    {
        "wh6_credentials.json",
        "wh6_credentials_release.json",
        "wh6_local.json",
        "dingtalk.json",
        "alerts.json",
        "ai_supervisor.json",
        "ai_supervisor_release.json",
        "ai_remediation_state.json",
        "ai_remediation.log",
        "ai_popup_suggestions.jsonl",
        "ai_backups",
        "ai_reports",
        "recovery_resume_token.json",
        "state.json",
        "workbench_runtime.log",
        "ctp_worker.log",
        "ctp_worker_crash.log",
        "crash.log",
        "green_launch_error.log",
        "update-source.json",
        "active.json",
        "runtime.lock",
        "runtime.json",
        "trade.json",
        "symbols.json",
        "symbols_night.json",
        "wh_helper.exe",
    }
)


class UpdateError(RuntimeError):
    """Raised on invalid update metadata, download failure, or payload audit violation."""


@dataclass(frozen=True, repr=False)
class UpdateSourceConfig:
    """Validated ``update-source.json`` descriptor (hides read_token from repr)."""

    host: str
    project_id: int
    channel: str
    read_token: str | None = None
    package_name: str = DEFAULT_PACKAGE_NAME

    def __repr__(self) -> str:
        return (
            f"UpdateSourceConfig(host={self.host!r}, project_id={self.project_id!r}, "
            f"channel={self.channel!r}, package_name={self.package_name!r}, "
            f"read_token={'***' if self.read_token else None})"
        )


@dataclass(frozen=True)
class UpdateCandidate:
    version: str
    size: int
    sha256: str
    file_name: str = ""


@dataclass(frozen=True)
class RestartReadiness:
    allowed: bool
    reason: str
    warning: str = ""


def normalize_host(value: Any) -> str:
    if value is None:
        return "jihulab.com"
    if not isinstance(value, str):
        raise UpdateError("更新托管域名无效")
    normalized = value.strip().lower()
    if normalized not in ALLOWED_HOSTS:
        raise UpdateError("更新托管域名不受支持（仅允许 jihulab.com / gitlab.com）")
    return normalized


def _validate_token(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or any(ch.isspace() or not ch.isascii() or ord(ch) < 32 for ch in value):
        raise UpdateError("更新只读令牌无效")
    return value


def version_key(value: Any) -> tuple[int, int, int, int, int]:
    match = VERSION_RE.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise UpdateError("更新版本号无效")
    major, minor, patch, stage, number = match.groups()
    return int(major), int(minor), int(patch), {"dev": 0, "rc": 1, None: 2}[stage], int(number or 0)


def archive_name(version: str) -> str:
    version_key(version)
    return f"WH_Helper_v{version}-app-green.zip"


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=path.parent,
        delete=False,
        mode="w",
        encoding="utf-8",
        prefix=f".{path.name}.",
        suffix=".tmp",
    ) as output:
        temporary = Path(output.name)
        json.dump(value, output, ensure_ascii=False, indent=2)
        output.write("\n")
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def write_update_status(
    root: Path,
    stage: str,
    message: str,
    *,
    current: str | None = None,
    channel: str | None = None,
    candidate: str | None = None,
    observed_at_utc: str | None = None,
) -> dict[str, Any]:
    observed = observed_at_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    payload = {
        "schema_version": STATUS_SCHEMA,
        "stage": stage,
        "message": message,
        "current": current,
        "channel": channel,
        "candidate": candidate,
        "observed_at_utc": observed,
    }
    try:
        cache = Path(root) / "updates"
        cache.mkdir(parents=True, exist_ok=True)
        atomic_json(cache / "status.json", payload)
    except OSError:
        pass
    return payload


def is_managed_installation(root: Path) -> bool:
    root_path = Path(root)
    return (root_path / "active.json").is_file() and (root_path / "versions").is_dir()


def load_active_version(root: Path) -> str | None:
    active_path = Path(root) / "active.json"
    if not active_path.is_file():
        return None
    try:
        doc = json.loads(active_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise UpdateError("无法读取 active.json") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("version"), str):
        raise UpdateError("active.json 格式无效")
    version_key(doc["version"])
    return doc["version"]


def load_runtime_manifest(root: Path) -> dict[str, Any] | None:
    path = Path(root) / "runtime" / RUNTIME_MANIFEST_NAME
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise UpdateError("无法读取运行时依赖清单 runtime_manifest.json") from exc
    if not isinstance(doc, dict):
        raise UpdateError("runtime_manifest.json 格式无效")
    return doc


def load_update_source(root: Path) -> UpdateSourceConfig:
    path = Path(root) / "update-source.json"
    try:
        with path.open("rb") as stream:
            raw = stream.read(65_537)
    except OSError as exc:
        raise UpdateError("未配置更新来源（缺少 update-source.json）") from exc
    if len(raw) > 65_536:
        raise UpdateError("更新来源配置文件过大")
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeError, ValueError) as exc:
        raise UpdateError("更新来源配置 JSON 无效") from exc
    if not isinstance(value, dict):
        raise UpdateError("更新来源配置无效")

    host = normalize_host(value.get("host"))
    project_id = value.get("project_id")
    if type(project_id) is not int or not 0 < project_id < 2**63:
        raise UpdateError("GitLab/极狐 项目 ID 无效")
    channel = value.get("channel", "stable")
    if channel not in {"preview", "stable"}:
        raise UpdateError("更新渠道无效（仅支持 stable / preview）")
    read_token = _validate_token(value.get("read_token"))
    pkg = str(value.get("package_name") or DEFAULT_PACKAGE_NAME).strip()
    if not pkg or not re.fullmatch(r"[A-Za-z0-9._-]+", pkg):
        raise UpdateError("更新包名称无效")
    return UpdateSourceConfig(
        host=host,
        project_id=project_id,
        channel=channel,
        read_token=read_token,
        package_name=pkg,
    )


def load_pending_candidate(root: Path, current: str) -> UpdateCandidate | None:
    cache = Path(root) / "updates"
    pending = cache / "pending.json"
    if not pending.is_file():
        return None
    try:
        with pending.open("rb") as stream:
            raw = stream.read(65_537)
        if len(raw) > 65_536:
            return None
        doc = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(doc, dict):
            return None
        ver = doc.get("version")
        size = doc.get("size")
        digest = doc.get("sha256")
        file_name = str(doc.get("file_name") or archive_name(str(ver)))
        version_key(ver)
        if type(size) is not int or not 0 < size <= MAX_BUNDLE:
            return None
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            return None
    except Exception:
        return None
    if version_key(ver) <= version_key(current) or (cache / f"{ver}.failed").exists():
        return None
    if not (cache / f"{ver}-{digest}.zip").is_file():
        return None
    return UpdateCandidate(version=str(ver), size=size, sha256=digest, file_name=file_name)


_WINDOWS_RESERVED_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?$", re.IGNORECASE)


def _is_windows_reserved_name(part: str) -> bool:
    checker = getattr(ntpath, "isreserved", None)
    if callable(checker):
        return bool(checker(part))
    return bool(_WINDOWS_RESERVED_RE.fullmatch(part.strip()))


def verify_payload_zip(
    archive: Path,
    *,
    expected_version: str | None = None,
    runtime_manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Audit and pre-extract an update ZIP into a temporary directory before staging."""
    paths: set[str] = set()
    total = 0
    forbidden_chars = '<>:"\\|?*'
    max_uncompressed = 2 * MAX_BUNDLE

    with tempfile.TemporaryDirectory(prefix="wh-helper-verify-") as scratch:
        dest = Path(scratch)
        with zipfile.ZipFile(archive) as bundle:
            entries = bundle.infolist()
            for entry in entries:
                parts = entry.filename.removesuffix("/").split("/")
                if (
                    any(
                        not part
                        or part in {".", ".."}
                        or part.endswith((".", " "))
                        or any(ch in forbidden_chars or ord(ch) < 32 for ch in part)
                        or _is_windows_reserved_name(part)
                        for part in parts
                    )
                    or stat.S_IFMT(entry.external_attr >> 16) not in {0, stat.S_IFDIR, stat.S_IFREG}
                    or entry.orig_filename != entry.filename
                ):
                    raise UpdateError("更新 ZIP 包含不安全路径")
                key = entry.filename.rstrip("/").casefold()
                segments = key.split("/")
                if segments[0] in _FORBIDDEN_TOP_DIRS:
                    raise UpdateError("更新载荷不能包含运行配置、凭证、缓存或版本目录")
                for seg in segments:
                    if (
                        seg in _FORBIDDEN_MEMBER_NAMES
                        or seg == "__pycache__"
                        or seg.endswith((".pyc", ".pyo", ".bak", ".egg-info"))
                        or ".bak." in seg
                        or (seg.startswith("wh6_credentials") and seg.endswith(".json"))
                    ):
                        raise UpdateError(f"更新载荷包含禁止文件: {entry.filename}")
                total += entry.file_size
                if key in paths or len(paths) >= MAX_ARCHIVE_ENTRIES or total > max_uncompressed:
                    raise UpdateError("更新 ZIP 文件重复或超出大小限制")
                paths.add(key)

            actual_total = 0
            for entry in entries:
                parts = entry.filename.removesuffix("/").split("/")
                target = dest.joinpath(*parts)
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with bundle.open(entry) as source, target.open("xb") as output:
                        while chunk := source.read(65536):
                            actual_total += len(chunk)
                            if actual_total > max_uncompressed:
                                raise UpdateError("更新 ZIP 实际解压体积超出限制")
                            output.write(chunk)

        for req in (
            dest / "scripts" / "run_wh6_workbench.py",
            dest / "src" / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json",
            dest / "build_info.json",
            dest / PAYLOAD_MARKER,
        ):
            if not req.is_file():
                raise UpdateError(f"更新载荷缺少必需文件: {req.relative_to(dest)}")

        marker = dest / PAYLOAD_MARKER
        try:
            doc = json.loads(marker.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise UpdateError("更新载荷 update-payload.json 无效") from exc
        if not isinstance(doc, dict):
            raise UpdateError("更新载荷标记格式无效")
        ver = doc.get("version")
        version_key(ver)
        if (
            doc.get("schema_version") != PAYLOAD_SCHEMA
            or doc.get("standalone") is not False
            or doc.get("requires_managed_root") is not True
        ):
            raise UpdateError("更新载荷未声明为受控非独立载荷")
        if expected_version is not None and ver != expected_version:
            raise UpdateError("更新载荷版本与候选版本不符")
        if runtime_manifest is not None:
            req_py = str(doc.get("python_major_minor") or "").strip()
            cur_py = str(runtime_manifest.get("python_major_minor") or "").strip()
            if req_py and cur_py and req_py != cur_py:
                raise UpdateError(f"新版本需要 Python {req_py}（当前为 {cur_py}），请下载新版完整绿色包更新")
            req_lock = str(doc.get("requirements_sha256") or "").strip().lower()
            cur_lock = str(runtime_manifest.get("requirements_sha256") or "").strip().lower()
            if req_lock and cur_lock and req_lock != cur_lock:
                raise UpdateError("新版本运行依赖已升级，请下载新版完整绿色包更新")
        return doc


class GitLabRedirects(HTTPRedirectHandler):
    """Allow only HTTPS redirects within approved hosts; strip auth headers off API host."""

    def __init__(self, *, api_host: str = "jihulab.com", allowed_hosts: frozenset[str] | None = None) -> None:
        self.api_host = normalize_host(api_host)
        self.allowed_hosts = frozenset(allowed_hosts or ALLOWED_REDIRECT_HOSTS[self.api_host])

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        external = self.allowed_hosts - {self.api_host}
        if (
            target.scheme != "https"
            or target.netloc not in self.allowed_hosts
            or ("/packages/generic/" not in req.full_url and urlsplit(req.full_url).netloc not in external)
        ):
            raise UpdateError("更新下载跳转目标被安全策略拒绝")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and target.netloc != self.api_host:
            for key in list(redirected.headers):
                if key.lower() in {"private-token", "authorization"}:
                    redirected.remove_header(key)
            for key in list(redirected.unredirected_hdrs):
                if key.lower() in {"private-token", "authorization"}:
                    redirected.unredirected_hdrs.pop(key, None)
        return redirected


class GitLabUpdateClient:
    """Read-only GitLab / JiHuLab Generic Package & Release client."""

    def __init__(
        self,
        project_id: int,
        *,
        host: str = "jihulab.com",
        token: str | None = None,
        package_name: str = DEFAULT_PACKAGE_NAME,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        if type(project_id) is not int or not 0 < project_id < 2**63:
            raise UpdateError("GitLab/极狐 项目 ID 无效")
        self.host = normalize_host(host)
        self._token = _validate_token(token)
        self.package_name = package_name
        self.api = f"https://{self.host}/api/v4/projects/{project_id}"
        self.open = (
            opener
            or build_opener(GitLabRedirects(api_host=self.host, allowed_hosts=ALLOWED_REDIRECT_HOSTS[self.host])).open
        )

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {} if extra is None else dict(extra)
        if self._token is not None:
            headers["PRIVATE-TOKEN"] = self._token
        return headers

    def pages(self, path: str, **filters: Any):
        for page in range(1, 21):
            query = urlencode(dict(filters, page=page, per_page=50))
            request = Request(f"{self.api}/{path}?{query}", headers=self._auth_headers())
            with self.open(request, timeout=10) as response:
                data = response.read(2_000_001)
                next_page = response.headers.get("X-Next-Page")
            if len(data) > 2_000_000:
                raise UpdateError("更新列表响应过大")
            rows = json.loads(data)
            if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                raise UpdateError("更新列表格式无效")
            yield from rows
            if next_page == "" or (next_page is None and len(rows) < 50):
                return
        raise UpdateError("更新列表分页过多")

    @staticmethod
    def _extract_release_version(tag: str) -> str | None:
        prefix = "wh-helper-"
        if tag.startswith(prefix):
            ver = tag.removeprefix(prefix)
            if VERSION_RE.fullmatch(ver):
                return ver
        return None

    def metadata(self, version: str) -> UpdateCandidate:
        packages = [
            row
            for row in self.pages("packages", package_type="generic", package_name=self.package_name)
            if row.get("name") == self.package_name
            and row.get("version") == version
            and row.get("package_type") == "generic"
        ]
        if len(packages) != 1 or type(packages[0].get("id")) is not int or packages[0]["id"] <= 0:
            raise UpdateError(f"更新包 {version} 缺失或重复")
        expected_file = archive_name(version)
        files = [
            row
            for row in self.pages(f"packages/{packages[0]['id']}/package_files")
            if row.get("file_name") == expected_file
        ]
        if len(files) != 1:
            raise UpdateError(f"更新文件 {expected_file} 缺失或重复")
        size = files[0].get("size")
        digest = files[0].get("file_sha256")
        if type(size) is not int or not 0 < size <= MAX_BUNDLE:
            raise UpdateError("更新文件大小无效")
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise UpdateError("更新文件 SHA256 摘要无效")
        return UpdateCandidate(version=version, size=size, sha256=digest, file_name=expected_file)

    def latest(self, current: str, channel: str) -> UpdateCandidate | None:
        if channel not in {"preview", "stable"}:
            raise UpdateError("更新渠道无效")
        candidates: set[str] = set()
        for row in self.pages("releases"):
            tag = row.get("tag_name")
            if not isinstance(tag, str):
                continue
            ver = self._extract_release_version(tag)
            if not ver:
                continue
            if channel == "stable" and version_key(ver)[3] != 2:
                continue
            if version_key(ver) > version_key(current):
                candidates.add(ver)
        return self.metadata(max(candidates, key=version_key)) if candidates else None

    def download(
        self,
        candidate: UpdateCandidate,
        path: Path,
        *,
        on_progress: Callable[[str, str, int, int], None] | None = None,
    ) -> None:
        fname = candidate.file_name or archive_name(candidate.version)
        url = f"{self.api}/packages/generic/{self.package_name}/{candidate.version}/{fname}"
        digest = hashlib.sha256()
        count = path.stat().st_size if path.exists() else 0
        if count == candidate.size:
            with path.open("rb") as cached:
                if hashlib.file_digest(cached, "sha256").hexdigest() == candidate.sha256:
                    if on_progress is not None:
                        on_progress("DOWNLOADING", candidate.version, candidate.size, candidate.size)
                    return
        if count >= candidate.size:
            count = 0
        if on_progress is not None:
            on_progress("DOWNLOADING", candidate.version, count, candidate.size)

        extra = {"Range": f"bytes={count}-"} if count else None
        try:
            response = self.open(Request(url, headers=self._auth_headers(extra)), timeout=20)
        except HTTPError as exc:
            if exc.code != 416 or not count:
                raise
            exc.close()
            count = 0
            response = self.open(Request(url, headers=self._auth_headers()), timeout=20)

        with response:
            if response.status == 206:
                expected_range = f"bytes {count}-{candidate.size - 1}/{candidate.size}"
                if not count or response.headers.get("Content-Range") != expected_range:
                    path.unlink(missing_ok=True)
                    raise UpdateError("更新断点续传范围无效")
                with path.open("rb") as previous:
                    for block in iter(lambda: previous.read(1024 * 1024), b""):
                        digest.update(block)
            elif response.status == 200:
                count = 0
            else:
                raise UpdateError("更新下载响应状态无效")

            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("ab" if count else "wb") as target:
                while block := response.read(1024 * 1024):
                    count += len(block)
                    if count > candidate.size:
                        break
                    target.write(block)
                    digest.update(block)
                    if on_progress is not None:
                        on_progress("DOWNLOADING", candidate.version, min(count, candidate.size), candidate.size)

        if count < candidate.size:
            raise UpdateError("更新下载中断，可稍后重试")
        if count != candidate.size or digest.hexdigest() != candidate.sha256:
            path.unlink(missing_ok=True)
            raise UpdateError("更新文件大小或 SHA256 校验不符")


class UpdateService:
    """High-level zero-Qt update coordinator for the Workbench."""

    def __init__(
        self,
        root: Path,
        *,
        current_version: str = APP_VERSION,
        client_factory: Callable[[UpdateSourceConfig], GitLabUpdateClient] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.current_version = current_version
        self._client_factory = client_factory or (
            lambda src: GitLabUpdateClient(
                src.project_id,
                host=src.host,
                token=src.read_token,
                package_name=src.package_name,
            )
        )
        self._lock = threading.Lock()
        self._restart_preparing = False

    @property
    def is_restart_preparing(self) -> bool:
        return self._restart_preparing

    def mark_restart_preparing(self, active: bool) -> None:
        self._restart_preparing = bool(active)

    def get_local_status(self) -> dict[str, Any]:
        managed = is_managed_installation(self.root)
        active: str | None = None
        active_err: str | None = None
        if managed:
            try:
                active = load_active_version(self.root)
            except UpdateError as exc:
                active_err = str(exc)
        effective_version = active or self.current_version
        configured = (self.root / "update-source.json").is_file()
        channel = None
        if configured:
            try:
                channel = load_update_source(self.root).channel
            except UpdateError:
                channel = None

        pending = load_pending_candidate(self.root, effective_version) if (managed and active_err is None) else None
        saved_stage = "FAILED" if active_err else "READY"
        saved_message = (
            f"自动更新元数据异常（已降级，不影响策略运行）: {active_err}"
            if active_err
            else (
                "当前为开发/非受控运行模式（未启用多版本自动更新）"
                if not managed
                else ("未配置更新源（update-source.json）" if not configured else "启动后将自动检查更新")
            )
        )
        status_path = self.root / "updates" / "status.json"
        if status_path.is_file():
            try:
                doc = json.loads(status_path.read_text(encoding="utf-8-sig"))
                if isinstance(doc, dict):
                    saved_stage = str(doc.get("stage") or saved_stage)
                    saved_message = str(doc.get("message") or saved_message)
            except (OSError, ValueError):
                pass
        if pending is not None:
            saved_stage = "DOWNLOADED"
            saved_message = f"新版本 {pending.version} 已下载并校验通过，等待安全重启安装"
        return {
            "managed": managed,
            "configured": configured,
            "current_version": effective_version,
            "channel": channel or "--",
            "pending_version": pending.version if pending is not None else None,
            "stage": saved_stage,
            "message": saved_message,
            "can_restart_to_update": bool(managed and pending is not None),
        }

    def check_and_download(
        self,
        *,
        on_progress: Callable[[str, str | None, int, int], None] | None = None,
    ) -> dict[str, Any]:
        if not self._lock.acquire(blocking=False):
            return {"stage": "BUSY", "message": "正在检查更新，请稍候", "candidate": None}
        try:
            if not is_managed_installation(self.root):
                return {
                    "stage": "UNMANAGED",
                    "message": "当前为开发/非受控绿色包运行模式，跳过自动更新",
                    "candidate": None,
                }
            active = load_active_version(self.root)
            if active != self.current_version:
                raise UpdateError(f"当前运行版本 {self.current_version} 与 active.json ({active}) 不一致")
            source = load_update_source(self.root)
            existing = load_pending_candidate(self.root, active)
            if existing is not None:
                msg = f"新版本 {existing.version} 已下载并校验通过，等待安全重启安装"
                write_update_status(
                    self.root,
                    "DOWNLOADED",
                    msg,
                    current=active,
                    channel=source.channel,
                    candidate=existing.version,
                )
                return {"stage": "DOWNLOADED", "message": msg, "candidate": existing.version}

            if on_progress is not None:
                on_progress("CHECKING", None, 0, 0)
            client = self._client_factory(source)
            candidate = client.latest(active, source.channel)
            if candidate is None:
                msg = "当前已是所选渠道的最新版本"
                write_update_status(self.root, "CURRENT", msg, current=active, channel=source.channel)
                return {"stage": "CURRENT", "message": msg, "candidate": None}

            cache = self.root / "updates"
            cache.mkdir(parents=True, exist_ok=True)
            if (cache / f"{candidate.version}.failed").exists():
                raise UpdateError(f"版本 {candidate.version} 上次安装失败，已跳过并等待下一版本")

            archive_path = cache / f"{candidate.version}-{candidate.sha256}.zip"
            client.download(candidate, archive_path, on_progress=on_progress)

            if on_progress is not None:
                on_progress("VERIFYING", candidate.version, candidate.size, candidate.size)
            manifest = load_runtime_manifest(self.root)
            try:
                verify_payload_zip(archive_path, expected_version=candidate.version, runtime_manifest=manifest)
            except UpdateError:
                raise
            except (zipfile.BadZipFile, RuntimeError) as exc:
                raise UpdateError("下载的文件不是有效的更新 ZIP") from exc

            atomic_json(cache / "pending.json", asdict(candidate))
            msg = f"新版本 {candidate.version} 已下载并校验通过，等待安全重启安装"
            write_update_status(
                self.root,
                "DOWNLOADED",
                msg,
                current=active,
                channel=source.channel,
                candidate=candidate.version,
            )
            if on_progress is not None:
                on_progress("READY", candidate.version, candidate.size, candidate.size)
            return {"stage": "DOWNLOADED", "message": msg, "candidate": candidate.version}
        except UpdateError as exc:
            write_update_status(self.root, "FAILED", str(exc), current=self.current_version)
            return {"stage": "FAILED", "message": str(exc), "candidate": None}
        except Exception as exc:
            msg = f"检查或下载更新失败（已继续使用当前版本）: {type(exc).__name__}"
            write_update_status(self.root, "FAILED", msg, current=self.current_version)
            return {"stage": "FAILED", "message": msg, "candidate": None}
        finally:
            self._lock.release()

    def evaluate_restart_readiness(
        self,
        *,
        engine_running: bool,
        active_threads: bool,
        has_pending_orders: bool = False,
        has_positions: bool = False,
    ) -> RestartReadiness:
        if not is_managed_installation(self.root):
            return RestartReadiness(False, "当前非受控绿色包安装，不支持原地重启更新。")
        try:
            active = load_active_version(self.root)
        except UpdateError as exc:
            return RestartReadiness(False, f"无法读取当前受控版本状态: {exc}")
        if active is None or load_pending_candidate(self.root, active) is None:
            return RestartReadiness(False, "当前没有待安装的已校验更新包。")
        if engine_running:
            return RestartReadiness(False, "策略引擎正在运行；请先停止策略后再执行安全更新并重启。")
        if active_threads:
            return RestartReadiness(False, "后台刷新或引擎线程尚未完全退出，请稍候几秒再试。")
        warnings: list[str] = []
        if has_pending_orders:
            warnings.append("检测到本地仍有未结清的待核对委托记录（更新过程不会改动 state.json）")
        if has_positions:
            warnings.append("检测到账户仍有持仓（重启期间策略处于停止状态，请确认时机）")
        return RestartReadiness(True, "满足安全重启更新条件", warning="；".join(warnings))
