"""Build and audit the Windows x64 portable PyInstaller onedir distribution for WH_Helper."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import importlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from contracts.paths import APP_VERSION  # noqa: E402

ONLINE_TRADER_REF_SHA = "dde3f10148a11b7e8507a871ce0e46f686e1149d"
ALLOWED_CONFIG_FILES = (
    "runtime.json",
    "trade.json",
    "symbols.json",
    "symbols_night.json",
    "wh6_credentials.example.json",
)
FORBIDDEN_PACKAGED_NAMES = (
    ".local",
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
)


def _is_forbidden_packaged_name(name: str) -> bool:
    name_lower = name.lower()
    if name_lower == "wh6_credentials.example.json":
        return False
    if name_lower in {bad.lower() for bad in FORBIDDEN_PACKAGED_NAMES}:
        return True
    if name_lower.startswith("wh6_credentials") and name_lower.endswith(".json"):
        return True
    if name_lower.endswith(".bak") or ".bak." in name_lower:
        return True
    return False


FORBIDDEN_CONFIG_SUBSTRINGS = (
    "D:\\wh6模拟版",
    "D:\\wh6",
    "E:\\online-trader",
    "E:\\WH_Helper",
    "C:\\Users\\",
)


def _iter_json_strings(obj: object):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                yield k
            yield from _iter_json_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _iter_json_strings(item)


def _git_head() -> str:
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return "unknown"
    return proc.stdout.strip()


def _verify_build_deps() -> None:
    required = (
        ("PySide6", "PySide6.QtWidgets"),
        ("pywin32", "win32gui"),
        ("comtypes", "comtypes.client"),
        ("psutil", "psutil"),
        ("openctp-ctp", "openctp_ctp.thostmduserapi"),
        ("PyInstaller", "PyInstaller"),
    )
    missing: list[str] = []
    for pkg, mod in required:
        try:
            importlib.import_module(mod)
        except Exception as exc:
            missing.append(f"{pkg} ({mod}: {exc})")
    if missing:
        raise RuntimeError("构建环境缺少必需依赖:\n  - " + "\n  - ".join(missing))


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _audit_portable_tree(pkg_dir: Path) -> None:
    for item in pkg_dir.rglob("*"):
        if _is_forbidden_packaged_name(item.name):
            raise RuntimeError(f"便携包隐私/状态泄露审计失败，发现禁止文件: {item}")

    cfg_dir = pkg_dir / "config"
    for fname in ALLOWED_CONFIG_FILES:
        fpath = cfg_dir / fname
        if not fpath.is_file():
            raise RuntimeError(f"便携包缺少必需配置文件: {fpath}")
        raw_content = fpath.read_text(encoding="utf-8-sig")
        try:
            parsed = json.loads(raw_content)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"便携包配置文件 JSON 无效: {fpath} ({exc})") from exc
        candidates = [raw_content, *list(_iter_json_strings(parsed))]
        for text_val in candidates:
            normalized = text_val.replace("/", "\\").lower()
            for forbidden in FORBIDDEN_CONFIG_SUBSTRINGS:
                if forbidden.replace("/", "\\").lower() in normalized:
                    raise RuntimeError(f"便携包配置文件包含开发机硬编码路径 {forbidden!r}: {fpath}")

    ui_map = pkg_dir / "_internal" / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json"
    if not ui_map.is_file():
        raise RuntimeError(f"便携包缺少 WH6 UI 映射资源: {ui_map}")
    build_info = pkg_dir / "_internal" / "build_info.json"
    if not build_info.is_file():
        raise RuntimeError(f"便携包缺少构建元数据: {build_info}")


def _write_zip(pkg_dir: Path, zip_path: Path) -> None:
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file_path in sorted(pkg_dir.rglob("*")):
            if file_path.is_file():
                arcname = (Path(pkg_dir.name) / file_path.relative_to(pkg_dir)).as_posix()
                zf.write(file_path, arcname=arcname)


def build_portable(*, version_tag: str | None = None, skip_zip: bool = False) -> dict[str, str]:
    _verify_build_deps()
    tag = (version_tag or f"v{APP_VERSION}").strip()
    commit = _git_head()
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    build_dir = REPO_ROOT / "build"
    dist_dir = REPO_ROOT / "dist"
    build_dir.mkdir(parents=True, exist_ok=True)
    dist_dir.mkdir(parents=True, exist_ok=True)

    build_info = {
        "version": tag.lstrip("v"),
        "tag": tag,
        "commit": commit,
        "built_at": built_at,
        "python": sys.version.split()[0],
        "online_trader_ref_sha": ONLINE_TRADER_REF_SHA,
    }
    (build_dir / "build_info.json").write_text(
        json.dumps(build_info, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    freeze_proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "pip", "freeze"],
        capture_output=True,
        text=True,
        check=True,
    )
    (build_dir / "requirements-build-freeze.txt").write_text(freeze_proc.stdout, encoding="utf-8")

    spec_path = REPO_ROOT / "release" / "WH_Helper.spec"
    raw_out = dist_dir / "WH_Helper"
    if raw_out.exists():
        shutil.rmtree(raw_out)

    subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(build_dir / "pyinstaller"),
            str(spec_path),
        ],
        cwd=str(REPO_ROOT),
        check=True,
    )

    pkg_dir = dist_dir / f"WH_Helper_{tag}"
    if pkg_dir.exists():
        shutil.rmtree(pkg_dir)
    raw_out.rename(pkg_dir)

    cfg_dst = pkg_dir / "config"
    cfg_dst.mkdir(parents=True, exist_ok=True)
    for fname in ALLOWED_CONFIG_FILES:
        src = REPO_ROOT / "config" / fname
        if not src.is_file():
            raise FileNotFoundError(f"源配置文件缺失: {src}")
        shutil.copy2(src, cfg_dst / fname)

    readme_src = REPO_ROOT / "release" / "README_PORTABLE.txt"
    readme_text = readme_src.read_text(encoding="utf-8").format(
        tag=tag,
        commit=commit,
        built_at=built_at,
        ot_ref=ONLINE_TRADER_REF_SHA,
    )
    (pkg_dir / "README.txt").write_text(readme_text, encoding="utf-8")

    _audit_portable_tree(pkg_dir)

    result: dict[str, str] = {
        "package_dir": str(pkg_dir),
        "version": tag,
        "commit": commit,
        "built_at": built_at,
    }
    if not skip_zip:
        zip_path = dist_dir / f"WH_Helper_{tag}-win64.zip"
        _write_zip(pkg_dir, zip_path)
        sha = _sha256_file(zip_path)
        (dist_dir / f"{zip_path.name}.sha256").write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
        result["zip_path"] = str(zip_path)
        result["zip_sha256"] = sha
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default=f"v{APP_VERSION}", help="发布版本标记，如 v0.1.0 或 v0.1.0-rc.1")
    parser.add_argument("--no-zip", action="store_true", help="仅生成解压目录，不压缩 zip")
    args = parser.parse_args(argv)
    summary = build_portable(version_tag=args.tag, skip_zip=args.no_zip)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
