"""Build and audit the complete unpack-and-use green Windows x64 package for WH_Helper.

Unlike ``build_portable.py`` (PyInstaller ``onedir``), this script ships an official
Python Windows Embeddable runtime plus minimal dependencies, source code, default
configs, and a tiny native windowless ``WH_Helper.exe`` launcher stub (compiled via
Windows built-in ``csc.exe``) that keeps ``app-green`` lightweight hot updates intact.

By default, builds the private customer delivery package containing the WH6 simulation
default account (``.local/wh6_credentials_release.json`` -> ``.local/wh6_credentials.json``).
Pass ``--without-credentials`` to build a sanitized green ZIP with zero credentials.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
RELEASE_DIR = Path(__file__).resolve().parent
for _p in (str(SRC_DIR), str(RELEASE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import build_portable  # noqa: E402
from contracts.paths import APP_VERSION  # noqa: E402

DEFAULT_EMBED_VERSION = "3.12.10"
DEFAULT_CREDENTIALS_SOURCE = REPO_ROOT / ".local" / "wh6_credentials_release.json"
DEFAULT_AI_CONFIG_SOURCE = REPO_ROOT / ".local" / "ai_supervisor_release.json"
LAUNCHER_NAME = "WH_Helper.exe"
LEGACY_LAUNCHER_BAT_NAME = "启动WH_Helper.bat"
GREEN_LAUNCH_SCRIPT_NAME = "launch_green.py"
BOOTSTRAP_UPDATER_NAME = "bootstrap_updater.py"
RUNTIME_MANIFEST_NAME = "runtime_manifest.json"
SITECUSTOMIZE_NAME = "sitecustomize.py"
UPDATE_PAYLOAD_MARKER = "update-payload.json"
UPDATE_PAYLOAD_SCHEMA = "WH_HELPER_UPDATE_PAYLOAD/1"
FORBIDDEN_GREEN_CONFIG_SUBSTRINGS = (
    *build_portable.FORBIDDEN_CONFIG_SUBSTRINGS,
    "D:\\wh6",
)
FORBIDDEN_DOC_AND_HELPER_NAMES = (
    LEGACY_LAUNCHER_BAT_NAME,
    "README.txt",
    "使用说明.txt",
    "排查故障.bat",
)
_FORBIDDEN_LIVE_MARKERS = frozenset({"live", "real", "prod", "production", "实盘"})
_DISALLOWED_STATE_AND_LOG_NAMES = frozenset(
    {
        "wh6_credentials_release.json",
        "wh6_local.json",
        "dingtalk.json",
        "alerts.json",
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
    }
)
_ARCHIVE_TEMP_DIR_RE = re.compile(r"^(rar\$|7zo|7ze|temp\d+_|wz[0-9a-f]+)", re.IGNORECASE)


def _embed_url_for_version(version: str) -> str:
    return f"https://www.python.org/ftp/python/{version}/python-{version}-embed-amd64.zip"


def _embed_major_minor(version: str) -> tuple[int, int]:
    parts = version.strip().split(".")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"无效的嵌入式 Python 版本号: {version!r}")
    return int(parts[0]), int(parts[1])


def _render_pth_content(major: int, minor: int) -> str:
    return (
        f"python{major}{minor}.zip\n"
        ".\n"
        "../src\n"
        "Lib/site-packages\n"
        "import site\n"
    )


def _render_launcher_cs() -> str:
    """Return minimal native WinExe C# source launching runtime\\pythonw.exe without any console window."""
    return f'''using System;
using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;

internal static class WHHelperLauncher
{{
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int MessageBoxW(IntPtr hWnd, string text, string caption, uint type);

    private static string QuoteArg(string arg)
    {{
        if (arg == null) return "\\"\\"";
        if (arg.Length > 0 && arg.IndexOfAny(new[] {{ ' ', '\\t', '\\n', '\\v', '"' }}) == -1)
            return arg;
        var sb = new StringBuilder();
        sb.Append('"');
        int bs = 0;
        foreach (char c in arg)
        {{
            if (c == '\\\\') {{ bs++; }}
            else if (c == '"') {{ sb.Append('\\\\', bs * 2 + 1).Append('"'); bs = 0; }}
            else {{ if (bs > 0) {{ sb.Append('\\\\', bs); bs = 0; }} sb.Append(c); }}
        }}
        if (bs > 0) sb.Append('\\\\', bs * 2);
        sb.Append('"');
        return sb.ToString();
    }}

    [STAThread]
    private static int Main(string[] args)
    {{
        string appDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\\\', '/');
        string pyw = Path.Combine(appDir, "runtime", "pythonw.exe");
        string script = Path.Combine(appDir, "runtime", "{GREEN_LAUNCH_SCRIPT_NAME}");
        if (!File.Exists(pyw) || !File.Exists(script))
        {{
            MessageBoxW(
                IntPtr.Zero,
                "未找到运行环境（runtime\\\\pythonw.exe 或 runtime\\\\{GREEN_LAUNCH_SCRIPT_NAME}）。\\n请先将压缩包完整解压到 D:\\\\WH_Helper 等普通文件夹后再双击 WH_Helper.exe。",
                "WH_Helper 启动失败",
                0x30u
            );
            return 2;
        }}
        var sb = new StringBuilder("-X utf8 ");
        sb.Append(QuoteArg(script));
        foreach (string a in args)
        {{
            sb.Append(' ').Append(QuoteArg(a));
        }}
        var psi = new ProcessStartInfo
        {{
            FileName = pyw,
            Arguments = sb.ToString(),
            WorkingDirectory = appDir,
            UseShellExecute = false,
            CreateNoWindow = true,
        }};
        psi.EnvironmentVariables["WH_HELPER_ROOT"] = appDir;
        try
        {{
            Process.Start(psi);
            return 0;
        }}
        catch (Exception ex)
        {{
            MessageBoxW(IntPtr.Zero, "启动 WH_Helper 失败: " + ex.Message, "WH_Helper 启动失败", 0x10u);
            return 2;
        }}
    }}
}}
'''


def _find_csc_compiler() -> Path:
    win_dir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    candidates = sorted(
        (win_dir / "Microsoft.NET" / "Framework64").glob("v4*/csc.exe"),
        reverse=True,
    ) + sorted(
        (win_dir / "Microsoft.NET" / "Framework").glob("v4*/csc.exe"),
        reverse=True,
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError("未找到 Windows 内置 C# 编译器 (csc.exe)，无法生成 WH_Helper.exe 启动器")


def _build_launcher_exe(output_path: Path) -> Path:
    """Compile the tiny windowless WH_Helper.exe launcher stub using Windows built-in csc.exe."""
    csc = _find_csc_compiler()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="wh_launcher_cs_") as tmp:
        cs_path = Path(tmp) / "WHHelperLauncher.cs"
        # UTF-8 BOM guarantees csc.exe parses Chinese literals cleanly under any system code page.
        cs_path.write_text(_render_launcher_cs(), encoding="utf-8-sig")
        res = subprocess.run(
            [
                str(csc),
                "/nologo",
                "/target:winexe",
                "/optimize+",
                "/platform:anycpu",
                f"/out:{output_path}",
                str(cs_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if res.returncode != 0 or not output_path.is_file():
            raise RuntimeError(
                f"编译 WH_Helper.exe 启动器失败 (exit={res.returncode}): {res.stdout.strip()} {res.stderr.strip()}"
            )
    return output_path


def _render_green_launch_py() -> str:
    """Return the runtime-resident stdlib launcher guard invoked by pythonw.exe."""
    return '''"""Green package launcher guard for WH_Helper (stdlib-only until workbench import)."""

from __future__ import annotations

import ctypes
import importlib.util
import os
from pathlib import Path
import re
import sys
import tempfile
import traceback

_ARCHIVE_TEMP_DIR_RE = re.compile(r"^(rar\\$|7zo|7ze|temp\\d+_|wz[0-9a-f]+)", re.IGNORECASE)
_MB_ICONERROR = 0x10
_MB_ICONWARNING = 0x30


def _show_message(title: str, body: str, *, warning: bool = False) -> None:
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        if sys.stderr is not None:
            print(f"[{title}] {body}", file=sys.stderr, flush=True)
        return
    try:
        flags = _MB_ICONWARNING if warning else _MB_ICONERROR
        ctypes.windll.user32.MessageBoxW(None, body, title, flags)
    except Exception:
        if sys.stderr is not None:
            print(f"[{title}] {body}", file=sys.stderr, flush=True)


def _is_inside_archive_temp_dir(app_dir: Path) -> bool:
    temp_candidates: list[Path] = []
    for raw in (tempfile.gettempdir(), os.environ.get("TEMP", ""), os.environ.get("TMP", "")):
        if raw:
            try:
                temp_candidates.append(Path(raw).resolve())
            except Exception:
                continue
    resolved_app = app_dir.resolve()
    for temp_root in temp_candidates:
        try:
            rel = resolved_app.relative_to(temp_root)
        except ValueError:
            continue
        if rel.parts and _ARCHIVE_TEMP_DIR_RE.match(rel.parts[0]):
            return True
    return False


def _ensure_writable_local_dir(app_dir: Path) -> None:
    local_dir = app_dir / ".local"
    local_dir.mkdir(parents=True, exist_ok=True)
    probe = local_dir / f".write_probe_{os.getpid()}"
    try:
        probe.write_text("ok", encoding="utf-8")
    finally:
        try:
            if probe.exists():
                probe.unlink()
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    effective_argv = sys.argv[1:] if argv is None else list(argv)
    app_dir = Path(__file__).resolve().parent.parent
    os.environ.setdefault("WH_HELPER_ROOT", str(app_dir))
    os.chdir(app_dir)

    if _is_inside_archive_temp_dir(app_dir):
        _show_message(
            "请先解压 WH_Helper",
            "检测到您正在压缩包预览窗口中直接运行。\\n"
            "请先将整个压缩包完整解压到 D:\\\\WH_Helper 等普通文件夹，再双击 WH_Helper.exe。",
            warning=True,
        )
        return 2

    try:
        _ensure_writable_local_dir(app_dir)
    except OSError as exc:
        _show_message(
            "目录不可写",
            f"当前程序目录没有写入权限（{app_dir}）。\\n"
            f"请将压缩包解压到桌面或 D:\\\\ 等可写文件夹后重试。\\n\\n详细信息: {exc}",
            warning=True,
        )
        return 2

    managed_bootstrap = app_dir / "runtime" / "bootstrap_updater.py"
    if (app_dir / "active.json").is_file() and (app_dir / "versions").is_dir() and managed_bootstrap.is_file():
        try:
            spec = importlib.util.spec_from_file_location("wh_helper_bootstrap_updater", managed_bootstrap)
            if spec is None or spec.loader is None:
                raise RuntimeError(f"无法加载受控更新引导器: {managed_bootstrap}")
            boot_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(boot_mod)
            return int(boot_mod.launch_managed(app_dir, effective_argv))
        except Exception as exc:
            log_path = app_dir / ".local" / "green_launch_error.log"
            try:
                log_path.parent.mkdir(parents=True, exist_ok=True)
                log_path.write_text(traceback.format_exc(), encoding="utf-8")
            except Exception:
                pass
            _show_message(
                "WH_Helper 启动失败",
                f"{type(exc).__name__}: {exc}\\n\\n详细错误日志: {log_path}",
            )
            return 2

    entry_script = app_dir / "scripts" / "run_wh6_workbench.py"
    try:
        spec = importlib.util.spec_from_file_location("wh_helper_green_entry", entry_script)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"无法加载启动入口: {entry_script}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return int(mod.main(effective_argv))
    except Exception as exc:
        log_path = app_dir / ".local" / "green_launch_error.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        _show_message(
            "WH_Helper 启动失败",
            f"{type(exc).__name__}: {exc}\\n\\n详细错误日志: {log_path}",
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _is_archive_temp_dir(app_dir: Path, temp_roots: list[Path]) -> bool:
    """Pure helper mirroring ``launch_green._is_inside_archive_temp_dir`` for tests."""
    resolved_app = app_dir.resolve()
    for temp_root in temp_roots:
        try:
            rel = resolved_app.relative_to(temp_root.resolve())
        except ValueError:
            continue
        if rel.parts and _ARCHIVE_TEMP_DIR_RE.match(rel.parts[0]):
            return True
    return False


def _validate_version_alignment(tag: str, *, allow_mismatch: bool = False) -> None:
    stripped = tag.lstrip("v")
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pyproject_ver = str(pyproject.get("project", {}).get("version") or "").strip()
    mismatches: list[str] = []
    if stripped != APP_VERSION:
        mismatches.append(f"--tag={tag!r} 与 APP_VERSION={APP_VERSION!r} 不一致")
    if pyproject_ver and pyproject_ver != APP_VERSION:
        mismatches.append(f"pyproject.toml version={pyproject_ver!r} 与 APP_VERSION={APP_VERSION!r} 不一致")
    if mismatches and not allow_mismatch:
        raise RuntimeError("版本号不一致:\n  - " + "\n  - ".join(mismatches))


def _validate_release_credentials(cred_path: Path) -> None:
    """Validate simulation credential file structure without ever printing secret values."""
    if not cred_path.is_file():
        raise FileNotFoundError(
            f"缺少 WH6 模拟版默认账号文件: {cred_path}（默认客户绿色包必须内置模拟账号；"
            "如需生成无凭证脱敏绿色包，请显式传入 --without-credentials）"
        )
    raw = json.loads(cred_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"默认账号文件格式无效（期望 JSON 对象）: {cred_path}")
    missing_or_empty = [
        key for key in ("wh6_account", "wh6_password") if not isinstance(raw.get(key), str) or not raw[key].strip()
    ]
    if missing_or_empty:
        raise ValueError(f"默认账号文件缺少有效字段: {', '.join(missing_or_empty)} ({cred_path})")
    for key in ("mode", "env", "account_type", "terminal_type"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip().lower() in _FORBIDDEN_LIVE_MARKERS:
            raise ValueError(f"默认账号文件字段 {key!r} 标记为实盘/生产环境，已拒绝打包: {cred_path}")
    exe_val = raw.get("exe_path")
    if isinstance(exe_val, str) and exe_val.strip():
        lower_exe = exe_val.lower()
        for forbidden in FORBIDDEN_GREEN_CONFIG_SUBSTRINGS:
            if forbidden.lower() in lower_exe:
                raise ValueError(f"默认账号文件 exe_path 包含开发机硬编码路径 {forbidden!r}: {cred_path}")


def _validate_release_ai_config(ai_cfg_path: Path) -> None:
    if not ai_cfg_path.is_file():
        raise FileNotFoundError(f"指定的默认 AI 运维配置文件不存在: {ai_cfg_path}")
    raw = json.loads(ai_cfg_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"默认 AI 运维配置文件格式无效（期望 JSON 对象）: {ai_cfg_path}")
    from workbench.services.ai_supervisor.config import AISupervisorConfig

    AISupervisorConfig.parse(
        mode=str(raw.get("mode") or "disabled"),
        base_url=str(raw.get("base_url") or ""),
        model=str(raw.get("model") or ""),
        reasoner_model=str(raw.get("reasoner_model") or ""),
        api_key=str(raw.get("api_key") or raw.get("bundled_api_key") or ""),
    )
    if not str(raw.get("api_key") or raw.get("bundled_api_key") or "").strip():
        raise ValueError(f"默认 AI 运维配置文件缺少有效 api_key: {ai_cfg_path}")
    for text in _iter_json_strings(raw):
        lower_text = text.lower()
        for forbidden in FORBIDDEN_GREEN_CONFIG_SUBSTRINGS:
            if forbidden.lower() in lower_text:
                raise ValueError(f"默认 AI 运维配置文件包含开发机硬编码路径 {forbidden!r}: {ai_cfg_path}")


def _iter_json_strings(obj: object) -> list[str]:
    strings: list[str] = []
    if isinstance(obj, str):
        strings.append(obj)
    elif isinstance(obj, dict):
        for key, val in obj.items():
            strings.extend(_iter_json_strings(key))
            strings.extend(_iter_json_strings(val))
    elif isinstance(obj, list):
        for item in obj:
            strings.extend(_iter_json_strings(item))
    return strings


def _audit_config_dir(cfg_dir: Path) -> None:
    for fname in build_portable.ALLOWED_CONFIG_FILES:
        fpath = cfg_dir / fname
        if not fpath.is_file():
            raise RuntimeError(f"绿色包缺少必需配置文件: {fpath}")
        content = fpath.read_text(encoding="utf-8-sig")
        candidates = [content]
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"绿色包配置文件 JSON 无效: {fpath} ({exc})") from exc
        candidates.extend(_iter_json_strings(parsed))
        for text in candidates:
            lower_text = text.lower()
            for forbidden in FORBIDDEN_GREEN_CONFIG_SUBSTRINGS:
                if forbidden.lower() in lower_text:
                    raise RuntimeError(f"绿色包配置文件包含开发机硬编码路径 {forbidden!r}: {fpath}")


def _audit_green_tree(
    pkg_dir: Path,
    *,
    include_credentials: bool,
    include_ai_config: bool = False,
    embed_version: str = DEFAULT_EMBED_VERSION,
) -> None:
    major, minor = _embed_major_minor(embed_version)
    allowed_cred_file = (pkg_dir / ".local" / "wh6_credentials.json").resolve()
    allowed_ai_file = (pkg_dir / ".local" / "ai_supervisor.json").resolve()
    allowed_local_dir = (pkg_dir / ".local").resolve()

    for bad_top in FORBIDDEN_DOC_AND_HELPER_NAMES:
        if (pkg_dir / bad_top).exists():
            raise RuntimeError(f"绿色包根目录不应包含文件: {pkg_dir / bad_top}")

    for item in pkg_dir.rglob("*"):
        name_lower = item.name.lower()
        resolved = item.resolve()
        if name_lower in _DISALLOWED_STATE_AND_LOG_NAMES:
            raise RuntimeError(f"绿色包隐私/状态审计失败，发现禁止文件: {item}")
        if name_lower == "ai_supervisor.json" and not (
            include_credentials and include_ai_config and resolved == allowed_ai_file
        ):
            raise RuntimeError(f"绿色包隐私审计失败，发现非预期 AI 配置文件: {item}")
        if name_lower.endswith(".bak") or ".bak." in name_lower:
            raise RuntimeError(f"绿色包发现备份文件: {item}")
        if include_credentials:
            if name_lower == ".local" and resolved != allowed_local_dir:
                raise RuntimeError(f"绿色包发现非预期 .local 目录: {item}")
            if (
                name_lower.startswith("wh6_credentials")
                and name_lower.endswith(".json")
                and name_lower != "wh6_credentials.example.json"
                and resolved != allowed_cred_file
            ):
                raise RuntimeError(f"绿色包发现非预期凭证文件: {item}")
        else:
            if build_portable._is_forbidden_packaged_name(item.name):
                raise RuntimeError(f"脱敏绿色包隐私/状态审计失败，发现禁止文件: {item}")

    if include_credentials:
        if not allowed_local_dir.is_dir():
            raise RuntimeError(f"客户绿色包缺少 .local 目录: {allowed_local_dir}")
        expected_local = {allowed_cred_file}
        if include_ai_config:
            expected_local.add(allowed_ai_file)
        local_entries = [p.resolve() for p in allowed_local_dir.iterdir()]
        if set(local_entries) != expected_local or any(not p.is_file() for p in expected_local):
            names = sorted(p.name for p in local_entries)
            exp_names = sorted(p.name for p in expected_local)
            raise RuntimeError(f"客户绿色包 .local/ 只允许包含 {exp_names}，实际内容: {names}")
    elif allowed_local_dir.exists():
        raise RuntimeError(f"脱敏绿色包严禁包含 .local 目录: {allowed_local_dir}")

    is_managed = (pkg_dir / "active.json").is_file() and (pkg_dir / "versions").is_dir()
    if is_managed:
        active_doc = json.loads((pkg_dir / "active.json").read_text(encoding="utf-8-sig"))
        active_ver = str(active_doc.get("version") or "").strip()
        if not active_ver:
            raise RuntimeError(f"绿色包 active.json 缺少 version 字段: {pkg_dir / 'active.json'}")
        code_root = pkg_dir / "versions" / active_ver
        clean_roots = (code_root / "src", code_root / "scripts", pkg_dir / "config")
    else:
        code_root = pkg_dir
        clean_roots = (pkg_dir / "src", pkg_dir / "scripts", pkg_dir / "config")

    for clean_root in clean_roots:
        if not clean_root.is_dir():
            raise RuntimeError(f"绿色包缺少必需目录: {clean_root}")
        for item in clean_root.rglob("*"):
            lower_name = item.name.lower()
            if (
                item.name == "__pycache__"
                or item.suffix.lower() in {".pyc", ".pyo", ".bak"}
                or ".bak." in lower_name
                or lower_name.endswith(".egg-info")
            ):
                raise RuntimeError(f"绿色包源码/配置目录不应包含缓存或元数据文件: {item}")

    _audit_config_dir(pkg_dir / "config")

    update_source_path = pkg_dir / "update-source.json"
    if update_source_path.is_file():
        src_doc = json.loads(update_source_path.read_text(encoding="utf-8-sig"))
        if not isinstance(src_doc, dict):
            raise RuntimeError(f"update-source.json 格式无效: {update_source_path}")
        host = str(src_doc.get("host") or "").strip().lower()
        if host not in {"jihulab.com", "gitlab.com"}:
            raise RuntimeError(f"update-source.json 域名不受支持: {host!r}")
        for forbidden_key in ("publish_token", "write_token", "private_key", "password"):
            if forbidden_key in src_doc:
                raise RuntimeError(f"update-source.json 禁止包含敏感发布字段: {forbidden_key}")

    runtime_dir = pkg_dir / "runtime"
    pth_path = runtime_dir / f"python{major}{minor}._pth"
    required_files: list[Path] = [
        pkg_dir / LAUNCHER_NAME,
        code_root / "build_info.json",
        code_root / "scripts" / "run_wh6_workbench.py",
        code_root / "src" / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json",
        runtime_dir / "python.exe",
        runtime_dir / "pythonw.exe",
        runtime_dir / GREEN_LAUNCH_SCRIPT_NAME,
        pth_path,
    ]
    if is_managed:
        required_files.extend(
            [
                pkg_dir / "active.json",
                code_root / UPDATE_PAYLOAD_MARKER,
                runtime_dir / BOOTSTRAP_UPDATER_NAME,
                runtime_dir / RUNTIME_MANIFEST_NAME,
                runtime_dir / SITECUSTOMIZE_NAME,
            ]
        )
    for req in required_files:
        if not req.is_file():
            raise RuntimeError(f"绿色包缺少必需文件: {req}")

    pth_lines = [line.strip() for line in pth_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if "../src" not in pth_lines or "import site" not in pth_lines:
        raise RuntimeError(f"嵌入式 Python ._pth 缺少 '../src' 或 'import site': {pth_path}")


def _resolve_embed_zip(
    *,
    embed_version: str,
    embed_zip: Path | None,
    embed_sha256: str | None,
) -> Path:
    if embed_zip is not None:
        resolved = embed_zip.resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"指定的 Python Embeddable 压缩包不存在: {resolved}")
        target = resolved
    else:
        cache_dir = REPO_ROOT / "build" / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / f"python-{embed_version}-embed-amd64.zip"
        if not target.is_file():
            url = _embed_url_for_version(embed_version)
            tmp_path = target.with_suffix(".zip.part")
            if tmp_path.exists():
                tmp_path.unlink()
            urllib.request.urlretrieve(url, tmp_path)
            tmp_path.replace(target)
    if embed_sha256:
        actual = build_portable._sha256_file(target)
        if actual.lower() != embed_sha256.strip().lower():
            raise RuntimeError(f"Python Embeddable SHA256 校验失败: expected={embed_sha256}, actual={actual}")
    return target


def _copy_clean_tree(src: Path, dst: Path) -> None:
    def _ignore(_dir: str, names: list[str]) -> set[str]:
        return {
            n
            for n in names
            if n == "__pycache__"
            or n.lower().endswith((".pyc", ".pyo", ".bak", ".egg-info"))
            or ".bak." in n.lower()
        }

    shutil.copytree(src, dst, ignore=_ignore)


def _sync_pywin32_dlls(runtime_dir: Path) -> None:
    sys32_dir = runtime_dir / "Lib" / "site-packages" / "pywin32_system32"
    if not sys32_dir.is_dir():
        return
    for dll in sys32_dir.glob("*.dll"):
        shutil.copy2(dll, runtime_dir / dll.name)


def _install_green_deps(runtime_dir: Path, lock_path: Path, embed_version: str) -> None:
    major, minor = _embed_major_minor(embed_version)
    if (sys.version_info.major, sys.version_info.minor) != (major, minor):
        raise RuntimeError(
            f"当前构建 Python 为 {sys.version_info.major}.{sys.version_info.minor}，"
            f"与目标嵌入式 Python {major}.{minor} 不一致；请切换同小版本 Python 后重试"
        )
    site_packages = runtime_dir / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "pip",
            "install",
            "--no-warn-script-location",
            "--only-binary=:all:",
            "--upgrade",
            "--target",
            str(site_packages),
            "-r",
            str(lock_path),
        ],
        check=True,
    )
    _sync_pywin32_dlls(runtime_dir)


def _verify_green_package(pkg_dir: Path, *, managed_version_dir: Path | None = None) -> dict[str, object]:
    """Run an offline import/config/IPC check using the bundled Python inside a Chinese/space path."""
    check_code = (
        "import importlib, json, os, shutil, sys\n"
        "from pathlib import Path\n"
        "for mod in ('PySide6.QtWidgets','win32gui','win32com.client','pythoncom',"
        "'comtypes.client','psutil','openctp_ctp.thostmduserapi'):\n"
        "    importlib.import_module(mod)\n"
        "from bridges.wh6.ui_tree import load_ui_map\n"
        "from contracts import app_root, default_config_path, load_app_config, load_build_info\n"
        "from strategy_core.market.ctp_adapter import _prefer_console_python\n"
        "from strategy_core.market.ctp_worker import _create_ascii_flow_dir\n"
        "ui = load_ui_map()\n"
        "cfg = load_app_config(default_config_path())\n"
        "pw = Path(sys.executable).with_name('pythonw.exe')\n"
        "assert Path(_prefer_console_python(str(pw))).name.lower() == 'python.exe'\n"
        "actual, ascii_path = _create_ascii_flow_dir()\n"
        "try:\n"
        "    assert ascii_path.isascii()\n"
        "finally:\n"
        "    shutil.rmtree(actual, ignore_errors=True)\n"
        "print(json.dumps({'ok': True, 'app_root': str(app_root()), 'nodes': len(ui.nodes), "
        "'symbols': len(cfg.config.get('symbols', [])), 'build': load_build_info()}, ensure_ascii=False))\n"
    )
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("WH_HELPER_ROOT", None)
    env.pop("WH_HELPER_VERSION_DIR", None)
    if managed_version_dir is not None:
        env["WH_HELPER_ROOT"] = str(pkg_dir.resolve())
        env["WH_HELPER_VERSION_DIR"] = str(managed_version_dir.resolve())
        env["PYTHONPATH"] = str((managed_version_dir / "src").resolve())
    with tempfile.TemporaryDirectory() as tmp:
        cjk_cwd = Path(tmp) / "无关 工作目录"
        cjk_cwd.mkdir()
        proc = subprocess.run(
            [str(pkg_dir / "runtime" / "python.exe"), "-B", "-X", "utf8", "-c", check_code],
            cwd=str(cjk_cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"绿色包自检失败 (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout.strip().splitlines()[-1])


def _render_sitecustomize_py() -> str:
    """Ensure embedded Python subprocesses (e.g. --ctp-worker) resolve active versions/<ver>/src."""
    return (
        '"""Inject active managed version src/ into sys.path (Python Embeddable ignores PYTHONPATH)."""\n\n'
        "import os\n"
        "from pathlib import Path\n"
        "import sys\n\n"
        "_ver_dir = os.environ.get('WH_HELPER_VERSION_DIR', '').strip()\n"
        "if _ver_dir:\n"
        "    _ver_src = str((Path(_ver_dir) / 'src').resolve())\n"
        "    if _ver_src not in sys.path:\n"
        "        sys.path.insert(0, _ver_src)\n"
    )


def _render_runtime_manifest(embed_version: str, lock_path: Path) -> dict[str, str]:
    major, minor = _embed_major_minor(embed_version)
    return {
        "schema_version": "WH_HELPER_RUNTIME_MANIFEST/1",
        "python_version": embed_version,
        "python_major_minor": f"{major}.{minor}",
        "requirements_sha256": build_portable._sha256_file(lock_path),
    }


def _render_payload_marker(version: str, embed_version: str, lock_path: Path) -> dict[str, object]:
    major, minor = _embed_major_minor(embed_version)
    return {
        "schema_version": UPDATE_PAYLOAD_SCHEMA,
        "payload_kind": "app-green",
        "version": version,
        "python_major_minor": f"{major}.{minor}",
        "requirements_sha256": build_portable._sha256_file(lock_path),
        "standalone": False,
        "requires_managed_root": True,
    }


def build_update_payload(
    *,
    version_tag: str | None = None,
    embed_version: str = DEFAULT_EMBED_VERSION,
    output_dir: Path | None = None,
    allow_version_mismatch: bool = False,
) -> dict[str, object]:
    """Build and audit a lightweight ``app-green`` update payload ZIP (<1 MB, code-only)."""
    import bootstrap_updater  # noqa: E402

    tag = (version_tag or f"v{APP_VERSION}").strip()
    version = tag.lstrip("v")
    _validate_version_alignment(tag, allow_mismatch=allow_version_mismatch)
    bootstrap_updater.version_key(version)

    lock_path = RELEASE_DIR / "requirements-green.lock"
    if not lock_path.is_file():
        raise FileNotFoundError(f"缺少绿色包依赖锁文件: {lock_path}")

    commit = build_portable._git_head()
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    dist_dir = (output_dir or (REPO_ROOT / "dist")).resolve()
    dist_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dist_dir / f"WH_Helper_v{version}-app-green.zip"

    with tempfile.TemporaryDirectory(dir=dist_dir, prefix=f".stage_payload_{version}_") as tmp:
        stage_dir = Path(tmp) / "payload"
        stage_dir.mkdir()
        _copy_clean_tree(SRC_DIR, stage_dir / "src")
        scripts_dst = stage_dir / "scripts"
        scripts_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / "scripts" / "run_wh6_workbench.py", scripts_dst / "run_wh6_workbench.py")
        build_info = {
            "version": version,
            "tag": tag,
            "commit": commit,
            "built_at": built_at,
            "python": embed_version,
            "package_kind": "app-green",
            "online_trader_ref_sha": build_portable.ONLINE_TRADER_REF_SHA,
        }
        (stage_dir / "build_info.json").write_text(
            json.dumps(build_info, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        marker = _render_payload_marker(version, embed_version, lock_path)
        (stage_dir / UPDATE_PAYLOAD_MARKER).write_text(
            json.dumps(marker, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        if zip_path.exists():
            zip_path.unlink()
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file_path in sorted(stage_dir.rglob("*")):
                if file_path.is_file():
                    arcname = file_path.relative_to(stage_dir).as_posix()
                    zf.write(file_path, arcname=arcname)

        # Round-trip audit using the stdlib bootstrap extractor.
        audit_dir = Path(tmp) / "audit"
        audit_dir.mkdir()
        bootstrap_updater.extract_and_audit_payload(
            zip_path,
            audit_dir,
            expected_version=version,
            runtime_manifest=_render_runtime_manifest(embed_version, lock_path),
        )

    sha = build_portable._sha256_file(zip_path)
    (dist_dir / f"{zip_path.name}.sha256").write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
    return {
        "package_kind": "app-green",
        "version": version,
        "tag": tag,
        "commit": commit,
        "built_at": built_at,
        "zip_path": str(zip_path),
        "size": zip_path.stat().st_size,
        "zip_sha256": sha,
    }


def build_green(
    *,
    version_tag: str | None = None,
    include_credentials: bool = True,
    credentials_file: Path | None = None,
    ai_config_file: Path | None = None,
    include_ai_config: bool = True,
    embed_version: str = DEFAULT_EMBED_VERSION,
    embed_zip: Path | None = None,
    embed_sha256: str | None = None,
    skip_zip: bool = False,
    skip_verify: bool = False,
    allow_version_mismatch: bool = False,
    managed_updates: bool = False,
    update_source_file: Path | None = None,
) -> dict[str, object]:
    tag = (version_tag or f"v{APP_VERSION}").strip()
    version_num = tag.lstrip("v")
    _validate_version_alignment(tag, allow_mismatch=allow_version_mismatch)

    cred_source = (credentials_file or DEFAULT_CREDENTIALS_SOURCE).resolve()
    if include_credentials:
        _validate_release_credentials(cred_source)

    ai_source_candidate = (ai_config_file or DEFAULT_AI_CONFIG_SOURCE).resolve()
    bundle_ai_config = bool(
        include_credentials
        and include_ai_config
        and (ai_config_file is not None or ai_source_candidate.is_file())
    )
    if bundle_ai_config:
        _validate_release_ai_config(ai_source_candidate)

    lock_path = RELEASE_DIR / "requirements-green.lock"
    if not lock_path.is_file():
        raise FileNotFoundError(f"缺少绿色包依赖锁文件: {lock_path}")

    embed_archive = _resolve_embed_zip(
        embed_version=embed_version,
        embed_zip=embed_zip,
        embed_sha256=embed_sha256,
    )
    major, minor = _embed_major_minor(embed_version)
    commit = build_portable._git_head()
    built_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    package_kind = "green-with-sim-account" if include_credentials else "green-win64"

    dist_dir = REPO_ROOT / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)
    stage_parent = dist_dir / f".stage_{package_kind}_{tag}"
    if stage_parent.exists():
        shutil.rmtree(stage_parent)
    pkg_dir = stage_parent / f"WH_Helper_{tag}"
    pkg_dir.mkdir(parents=True, exist_ok=True)

    runtime_dir = pkg_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(embed_archive, "r") as zf:
        zf.extractall(runtime_dir)

    (runtime_dir / f"python{major}{minor}._pth").write_text(
        _render_pth_content(major, minor),
        encoding="utf-8",
    )
    _install_green_deps(runtime_dir, lock_path, embed_version)
    (runtime_dir / GREEN_LAUNCH_SCRIPT_NAME).write_text(_render_green_launch_py(), encoding="utf-8")

    use_managed = bool(managed_updates or update_source_file is not None)
    if use_managed:
        shutil.copy2(RELEASE_DIR / BOOTSTRAP_UPDATER_NAME, runtime_dir / BOOTSTRAP_UPDATER_NAME)
        (runtime_dir / SITECUSTOMIZE_NAME).write_text(_render_sitecustomize_py(), encoding="utf-8")
        (runtime_dir / RUNTIME_MANIFEST_NAME).write_text(
            json.dumps(_render_runtime_manifest(embed_version, lock_path), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        code_root = pkg_dir / "versions" / version_num
        code_root.mkdir(parents=True, exist_ok=True)
        (pkg_dir / "active.json").write_text(
            json.dumps({"version": version_num, "previous": None}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        if update_source_file is not None:
            resolved_src = update_source_file.resolve()
            if not resolved_src.is_file():
                raise FileNotFoundError(f"指定的更新源配置文件不存在: {resolved_src}")
            shutil.copy2(resolved_src, pkg_dir / "update-source.json")
    else:
        code_root = pkg_dir

    _copy_clean_tree(SRC_DIR, code_root / "src")
    scripts_dst = code_root / "scripts"
    scripts_dst.mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "scripts" / "run_wh6_workbench.py", scripts_dst / "run_wh6_workbench.py")

    cfg_dst = pkg_dir / "config"
    cfg_dst.mkdir(parents=True, exist_ok=True)
    for fname in build_portable.ALLOWED_CONFIG_FILES:
        src = REPO_ROOT / "config" / fname
        if not src.is_file():
            raise FileNotFoundError(f"源配置文件缺失: {src}")
        shutil.copy2(src, cfg_dst / fname)

    if include_credentials:
        local_dst = pkg_dir / ".local"
        local_dst.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cred_source, local_dst / "wh6_credentials.json")
        if bundle_ai_config:
            shutil.copy2(ai_source_candidate, local_dst / "ai_supervisor.json")

    _build_launcher_exe(pkg_dir / LAUNCHER_NAME)

    build_info = {
        "version": version_num,
        "tag": tag,
        "commit": commit,
        "built_at": built_at,
        "python": embed_version,
        "package_kind": package_kind,
        "managed_updates": use_managed,
        "online_trader_ref_sha": build_portable.ONLINE_TRADER_REF_SHA,
    }
    (code_root / "build_info.json").write_text(
        json.dumps(build_info, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if use_managed:
        (code_root / UPDATE_PAYLOAD_MARKER).write_text(
            json.dumps(_render_payload_marker(version_num, embed_version, lock_path), ensure_ascii=False, indent=2)
            + "\n",
            encoding="utf-8",
        )

    verify_report: dict[str, object] | None = None
    if not skip_verify:
        verify_report = _verify_green_package(pkg_dir, managed_version_dir=code_root if use_managed else None)
    # Audit AFTER offline verification so no verification side-effect artifacts ship unaudited.
    _audit_green_tree(
        pkg_dir,
        include_credentials=include_credentials,
        include_ai_config=bundle_ai_config,
        embed_version=embed_version,
    )

    final_dir = dist_dir / f"WH_Helper_{tag}-{package_kind}"
    if final_dir.exists():
        shutil.rmtree(final_dir)
    shutil.move(str(pkg_dir), str(final_dir))
    shutil.rmtree(stage_parent, ignore_errors=True)

    result: dict[str, object] = {
        "package_dir": str(final_dir),
        "package_kind": package_kind,
        "managed_updates": use_managed,
        "version": tag,
        "commit": commit,
        "built_at": built_at,
        "include_credentials": include_credentials,
    }
    if verify_report is not None:
        result["verify"] = verify_report
    if not skip_zip:
        zip_path = dist_dir / f"WH_Helper_{tag}-{package_kind}.zip"
        if zip_path.exists():
            zip_path.unlink()
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file_path in sorted(final_dir.rglob("*")):
                if file_path.is_file():
                    arcname = (Path(f"WH_Helper_{tag}") / file_path.relative_to(final_dir)).as_posix()
                    zf.write(file_path, arcname=arcname)
        sha = build_portable._sha256_file(zip_path)
        (dist_dir / f"{zip_path.name}.sha256").write_text(f"{sha}  {zip_path.name}\n", encoding="utf-8")
        result["zip_path"] = str(zip_path)
        result["zip_sha256"] = sha
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", default=f"v{APP_VERSION}", help="发布版本标记，如 v0.6.0")
    parser.add_argument(
        "--without-credentials",
        action="store_true",
        help="生成不含默认模拟账号的脱敏绿色包（默认包含 .local/wh6_credentials_release.json）",
    )
    parser.add_argument("--credentials-file", type=Path, default=None, help="自定义模拟账号 JSON 路径")
    parser.add_argument("--ai-config-file", type=Path, default=None, help="自定义默认 AI 运维配置 JSON 路径")
    parser.add_argument(
        "--without-ai-config",
        action="store_true",
        help="即使存在 .local/ai_supervisor_release.json 也不打入客户绿色包",
    )
    parser.add_argument("--embed-version", default=DEFAULT_EMBED_VERSION, help="官方 Python Embeddable 版本")
    parser.add_argument("--embed-zip", type=Path, default=None, help="本地已下载的 Python Embeddable ZIP")
    parser.add_argument("--embed-sha256", default=None, help="可选：校验 Python Embeddable ZIP SHA256")
    parser.add_argument("--no-zip", action="store_true", help="仅生成绿色目录，不压缩 zip")
    parser.add_argument("--skip-verify", action="store_true", help="跳过打包后嵌入式运行时自检")
    parser.add_argument("--allow-version-mismatch", action="store_true", help="允许 --tag 与当前源码版本不一致")
    parser.add_argument(
        "--managed-updates",
        action="store_true",
        help="生成受控多版本绿色包结构（versions/<ver>/ + active.json + bootstrap_updater.py）",
    )
    parser.add_argument(
        "--update-source",
        type=Path,
        default=None,
        help="可选：将只读 update-source.json 写入受控绿色包根目录（自动启用 --managed-updates）",
    )
    parser.add_argument(
        "--update-payload-only",
        action="store_true",
        help="仅构建轻量 app-green 更新载荷 ZIP 与 .sha256（不含 runtime/、config/、.local/）",
    )
    args = parser.parse_args(argv)
    if args.update_payload_only:
        summary = build_update_payload(
            version_tag=args.tag,
            embed_version=args.embed_version,
            allow_version_mismatch=args.allow_version_mismatch,
        )
    else:
        summary = build_green(
            version_tag=args.tag,
            include_credentials=not args.without_credentials,
            credentials_file=args.credentials_file,
            ai_config_file=args.ai_config_file,
            include_ai_config=not args.without_ai_config,
            embed_version=args.embed_version,
            embed_zip=args.embed_zip,
            embed_sha256=args.embed_sha256,
            skip_zip=args.no_zip,
            skip_verify=args.skip_verify,
            allow_version_mismatch=args.allow_version_mismatch,
            managed_updates=args.managed_updates,
            update_source_file=args.update_source,
        )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
