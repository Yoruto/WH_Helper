"""App-root path anchoring, build metadata, and split/legacy configuration loading."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
from typing import Any, Mapping

APP_VERSION = "0.7.11"
DEFAULT_RUNTIME_CONFIG_REL = Path("config") / "runtime.json"
LEGACY_SINGLE_CONFIG_REL = Path("config") / "symbols_sim.json"
DEFAULT_WH6_STATE_FILE = ".local/wh6-bridge/state.json"
DEFAULT_MOCK_STATE_FILE = ".local/mock-bridge/state.json"
DEFAULT_WH6_LOCAL_CONFIG_FILE = ".local/wh6_local.json"


def is_frozen() -> bool:
    """Return True when running inside a PyInstaller (or similar) frozen executable."""
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """Return the canonical application root directory (never dependent on process CWD).

    Resolution order:
    1. Explicit ``WH_HELPER_ROOT`` environment variable (useful for tests/custom installs).
    2. Frozen mode (``sys.frozen``): directory containing ``sys.executable`` (portable package root).
    3. Source mode: repository root directory (two levels above ``src/contracts/paths.py``).
    """
    env_root = os.environ.get("WH_HELPER_ROOT", "").strip()
    if env_root:
        return Path(env_root).resolve()
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def version_root() -> Path | None:
    """Return the active managed version directory (``versions/<ver>``) when launched via bootstrap."""
    env_ver = os.environ.get("WH_HELPER_VERSION_DIR", "").strip()
    if env_ver:
        return Path(env_ver).resolve()
    return None


def bundle_root() -> Path:
    """Return the directory containing bundled internal package resources (``_internal`` when frozen)."""
    if is_frozen():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    ver_dir = version_root()
    if ver_dir is not None:
        ver_src = (ver_dir / "src").resolve()
        if ver_src.is_dir():
            return ver_src
    return app_root() / "src"


def resolve_app_path(path: str | Path, *, base: Path | None = None) -> Path:
    """Resolve ``path`` relative to ``base`` (or ``app_root()``), never against arbitrary process CWD."""
    p = Path(path)
    if p.is_absolute():
        return p
    return ((base if base is not None else app_root()) / p).resolve()


def resolve_bridge_state_path(
    config: Mapping[str, Any],
    bridge_name: str | None = None,
    *,
    base: Path | None = None,
) -> Path:
    """Resolve the active StateStore path isolated by Bridge ownership (FIX-R07 / R22).

    - When ``config['bridge']`` explicitly declares ``wh6``, switching to ``mock`` always
      isolates to ``.local/mock-bridge/state.json`` even for custom WH6 state paths.
    - When ``config['bridge']`` explicitly declares ``mock``, switching to ``wh6`` always
      isolates to ``.local/wh6-bridge/state.json`` instead of reusing a Mock path.
    - Legacy configs without ``bridge`` keep explicit non-WH6 test paths under ``mock``
      while isolating default WH6 paths.
    """
    configured_bridge = str(config.get("bridge") or "").strip().lower()
    active_bridge = str(bridge_name or configured_bridge or "wh6").strip().lower()
    raw_state = str(config.get("state_file") or "").strip()
    norm = raw_state.replace("\\", "/").lstrip("./")
    is_default_wh6 = (
        not raw_state
        or norm == DEFAULT_WH6_STATE_FILE
        or norm == DEFAULT_WH6_STATE_FILE.lstrip(".")
        or norm.endswith("/" + DEFAULT_WH6_STATE_FILE)
    )
    is_default_mock = bool(raw_state) and (
        norm == DEFAULT_MOCK_STATE_FILE
        or norm == DEFAULT_MOCK_STATE_FILE.lstrip(".")
        or norm.endswith("/" + DEFAULT_MOCK_STATE_FILE)
    )
    if active_bridge == "mock":
        if configured_bridge == "wh6" or is_default_wh6:
            return resolve_app_path(DEFAULT_MOCK_STATE_FILE, base=base)
        return resolve_app_path(raw_state, base=base)
    if configured_bridge == "mock" or is_default_mock:
        return resolve_app_path(DEFAULT_WH6_STATE_FILE, base=base)
    return resolve_app_path(raw_state or DEFAULT_WH6_STATE_FILE, base=base)


def load_wh6_local_exe_path(*, base: Path | None = None) -> str:
    """Read the machine-local cached WH6 ``exe_path`` from ``.local/wh6_local.json``."""
    path = resolve_app_path(DEFAULT_WH6_LOCAL_CONFIG_FILE, base=base)
    if not path.is_file():
        return ""
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return ""
    if not isinstance(raw, dict):
        return ""
    return str(raw.get("exe_path") or "").strip()


def save_wh6_local_exe_path(exe_path: str | Path, *, base: Path | None = None) -> Path:
    """Atomically persist the machine-local discovered WH6 ``exe_path`` in ``.local/wh6_local.json``."""
    path = resolve_app_path(DEFAULT_WH6_LOCAL_CONFIG_FILE, base=base)
    doc: dict[str, Any] = {}
    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                doc = dict(raw)
        except Exception:
            doc = {}
    doc["exe_path"] = str(exe_path).strip()
    _atomic_write_json(path, doc)
    return path


def default_config_path(*, base: Path | None = None) -> Path:
    """Resolve the default runtime config path (preferring split ``config/runtime.json``)."""
    root = base if base is not None else app_root()
    split_cfg = (root / DEFAULT_RUNTIME_CONFIG_REL).resolve()
    if split_cfg.exists():
        return split_cfg
    legacy_cfg = (root / LEGACY_SINGLE_CONFIG_REL).resolve()
    if legacy_cfg.exists():
        return legacy_cfg
    return split_cfg


def load_build_info() -> dict[str, str]:
    """Load version and build commit metadata (from version dir or bundled ``build_info.json``)."""
    info = {"version": APP_VERSION, "commit": "dev", "built_at": ""}
    candidates: list[Path] = []
    ver_dir = version_root()
    if ver_dir is not None:
        candidates.append(ver_dir / "build_info.json")
    candidates.extend(
        [
            bundle_root() / "build_info.json",
            app_root() / "build_info.json",
        ]
    )
    for path in candidates:
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8-sig"))
                if isinstance(raw, dict):
                    for key in ("version", "commit", "built_at"):
                        if raw.get(key):
                            info[key] = str(raw[key])
                    break
            except Exception:
                continue
    return info


@dataclass(frozen=True)
class LoadedConfig:
    """Resolved runtime configuration plus concrete file paths for atomic split/legacy writes."""

    config: dict[str, Any]
    config_path: Path
    base_dir: Path
    trade_path: Path | None = None
    symbols_path: Path | None = None
    symbols_wrapped: bool = True
    trade_file_ref: str | None = None
    symbols_file_ref: str | None = None
    inline_trade_keys: frozenset[str] = frozenset()

    @property
    def is_split(self) -> bool:
        return self.trade_path is not None or self.symbols_path is not None

    def resolve_path(self, raw_path: str | Path) -> Path:
        return resolve_app_path(raw_path, base=self.base_dir)


def _infer_config_base_dir(config_path: Path) -> Path:
    """Infer root directory for resolving relative paths inside ``config_path``.

    - Files inside a ``config/`` directory anchor to its parent (e.g. portable root or repo root).
    - Standalone config files (e.g. temp unit-test files) anchor to their own directory.
    """
    resolved = config_path.resolve()
    if resolved.parent.name.lower() == "config":
        return resolved.parent.parent
    return resolved.parent


def _read_json_file(path: Path, *, label: str) -> Any:
    if not path.exists():
        raise FileNotFoundError(f"未找到{label}: {path}")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp.replace(path)


def load_app_config(
    config_path: str | Path | None = None,
    *,
    symbols_override: str | Path | None = None,
    base_dir: Path | None = None,
) -> LoadedConfig:
    """Load split (``runtime.json`` + ``trade.json`` + ``symbols.json``) or legacy single-file config."""
    resolved_cfg_path = (
        resolve_app_path(config_path, base=base_dir) if config_path is not None else default_config_path(base=base_dir)
    )
    anchor_dir = base_dir.resolve() if base_dir is not None else _infer_config_base_dir(resolved_cfg_path)
    raw = _read_json_file(resolved_cfg_path, label="主配置文件")
    if not isinstance(raw, dict):
        raise ValueError(f"主配置文件格式无效（期望 JSON 对象）: {resolved_cfg_path}")

    effective: dict[str, Any] = dict(raw)
    trade_path: Path | None = None
    symbols_path: Path | None = None
    symbols_wrapped = True

    raw_trade_file = raw.get("trade_file")
    trade_file_ref = str(raw_trade_file) if raw_trade_file else None
    inline_trade_keys: frozenset[str] = frozenset()
    effective.pop("trade_file", None)
    if raw_trade_file:
        trade_path = resolve_app_path(str(raw_trade_file), base=anchor_dir)
        trade_data = _read_json_file(trade_path, label="策略参数配置文件")
        if (
            isinstance(trade_data, dict)
            and isinstance(trade_data.get("trade"), dict)
            and set(trade_data.keys()) <= {"trade", "schema_version"}
        ):
            trade_dict = dict(trade_data["trade"])
        elif isinstance(trade_data, dict):
            trade_dict = dict(trade_data)
        else:
            raise ValueError(f"策略参数配置格式无效（期望 JSON 对象）: {trade_path}")
        # Inline overrides in runtime.json (if any) layer cleanly over trade_file
        inline_trade = raw.get("trade")
        if isinstance(inline_trade, dict):
            inline_trade_keys = frozenset(inline_trade.keys())
            trade_dict.update(inline_trade)
        effective["trade"] = trade_dict
    else:
        effective["trade"] = dict(raw.get("trade") or {})

    raw_symbols_file = symbols_override if symbols_override is not None else raw.get("symbols_file")
    symbols_file_ref = str(raw.get("symbols_file")) if raw.get("symbols_file") else None
    effective.pop("symbols_file", None)
    if raw_symbols_file:
        symbols_path = resolve_app_path(str(raw_symbols_file), base=anchor_dir)
        sym_data = _read_json_file(symbols_path, label="合约清单配置文件")
        if isinstance(sym_data, list):
            symbols_list = [dict(s) for s in sym_data]
            symbols_wrapped = False
        elif isinstance(sym_data, dict) and isinstance(sym_data.get("symbols"), list):
            symbols_list = [dict(s) for s in sym_data["symbols"]]
            symbols_wrapped = True
        else:
            raise ValueError(f"合约清单配置格式无效（期望数组或含 symbols 数组的对象）: {symbols_path}")
        effective["symbols"] = symbols_list
    else:
        effective["symbols"] = [dict(s) for s in (raw.get("symbols") or [])]

    return LoadedConfig(
        config=effective,
        config_path=resolved_cfg_path,
        base_dir=anchor_dir,
        trade_path=trade_path,
        symbols_path=symbols_path,
        symbols_wrapped=symbols_wrapped,
        trade_file_ref=trade_file_ref,
        symbols_file_ref=symbols_file_ref,
        inline_trade_keys=inline_trade_keys,
    )


def save_trade_config(loaded: LoadedConfig, trade: Mapping[str, Any]) -> None:
    """Persist ``trade`` settings respecting ownership in split, single-file, and mixed modes.

    Never mutates ``loaded.config['trade']`` until disk writes succeed.
    """
    snapshot = dict(trade)
    if loaded.trade_path is not None:
        if not loaded.inline_trade_keys:
            _atomic_write_json(loaded.trade_path, snapshot)
            loaded.config["trade"] = snapshot
            return
        # Mixed mode: write inline-owned keys back to runtime.json and remaining keys to trade_file
        # with atomic rollback if the second write fails.
        orig_trade_doc = (
            _read_json_file(loaded.trade_path, label="策略参数配置文件") if loaded.trade_path.exists() else None
        )
        rt_doc = _read_json_file(loaded.config_path, label="主配置文件")
        if not isinstance(rt_doc, dict):
            raise ValueError(f"主配置文件格式无效（期望 JSON 对象）: {loaded.config_path}")
        orig_rt_doc = dict(rt_doc)
        file_trade = {k: v for k, v in snapshot.items() if k not in loaded.inline_trade_keys}
        inline_trade = {k: v for k, v in snapshot.items() if k in loaded.inline_trade_keys}
        rt_doc["trade"] = inline_trade
        if loaded.trade_file_ref:
            rt_doc["trade_file"] = loaded.trade_file_ref
        _atomic_write_json(loaded.trade_path, file_trade)
        try:
            _atomic_write_json(loaded.config_path, rt_doc)
        except Exception:
            if orig_trade_doc is not None:
                _atomic_write_json(loaded.trade_path, orig_trade_doc)
            _atomic_write_json(loaded.config_path, orig_rt_doc)
            raise
        loaded.config["trade"] = snapshot
        return
    candidate_cfg = dict(loaded.config)
    candidate_cfg["trade"] = snapshot
    _atomic_write_json(loaded.config_path, candidate_cfg)
    loaded.config["trade"] = snapshot


def save_symbols_config(loaded: LoadedConfig, symbols: list[dict[str, Any]]) -> None:
    """Persist ``symbols`` list to ``symbols.json`` (split mode) or the monolithic config file."""
    copied = [dict(s) for s in symbols]
    if loaded.symbols_path is not None:
        payload: Any = {"symbols": copied} if loaded.symbols_wrapped else copied
        _atomic_write_json(loaded.symbols_path, payload)
        loaded.config["symbols"] = copied
        return
    candidate_cfg = dict(loaded.config)
    candidate_cfg["symbols"] = copied
    _atomic_write_json(loaded.config_path, candidate_cfg)
    loaded.config["symbols"] = copied


def save_runtime_config(loaded: LoadedConfig) -> None:
    """Persist runtime config (preserving mixed-mode inline trade overrides when present)."""
    if loaded.is_split:
        runtime_doc = dict(loaded.config)
        if loaded.trade_path is not None:
            if loaded.inline_trade_keys:
                cur_trade = loaded.config.get("trade") or {}
                runtime_doc["trade"] = {k: cur_trade[k] for k in loaded.inline_trade_keys if k in cur_trade}
            else:
                runtime_doc.pop("trade", None)
            if loaded.trade_file_ref:
                runtime_doc["trade_file"] = loaded.trade_file_ref
        if loaded.symbols_path is not None:
            runtime_doc.pop("symbols", None)
            if loaded.symbols_file_ref:
                runtime_doc["symbols_file"] = loaded.symbols_file_ref
        _atomic_write_json(loaded.config_path, runtime_doc)
        return
    _atomic_write_json(loaded.config_path, loaded.config)
