"""Unit tests for managed green-package auto-update, bootstrap rollback, and payload auditing."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from urllib.request import Request
import zipfile

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
_RELEASE_DIR = _REPO_ROOT / "release"
for _p in (str(_SRC_DIR), str(_RELEASE_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import bootstrap_updater as bu
from workbench.services.update_service import (
    GitLabRedirects,
    GitLabUpdateClient,
    UpdateCandidate,
    UpdateError,
    UpdateService,
    UpdateSourceConfig,
    archive_name,
    verify_payload_zip,
)


def _load_build_green():
    spec = importlib.util.spec_from_file_location("wh_build_green_upd", _RELEASE_DIR / "build_green.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_payload_zip(
    dest_zip: Path,
    *,
    version: str = "0.6.1",
    python_major_minor: str = "3.12",
    requirements_sha256: str = "a" * 64,
    extra_entries: dict[str, bytes] | None = None,
) -> tuple[int, str]:
    files: dict[str, bytes] = {
        "scripts/run_wh6_workbench.py": b"def main(argv=None):\n    return 0\n",
        "src/bridges/wh6/ui_tree/wh6_ui_map.json": b'{"nodes": {"MAIN": {}}}\n',
        "build_info.json": json.dumps({"version": version}).encode("utf-8"),
        "update-payload.json": json.dumps(
            {
                "schema_version": bu.PAYLOAD_SCHEMA,
                "payload_kind": "app-green",
                "version": version,
                "python_major_minor": python_major_minor,
                "requirements_sha256": requirements_sha256,
                "standalone": False,
                "requires_managed_root": True,
            }
        ).encode("utf-8"),
    }
    if extra_entries:
        files.update(extra_entries)
    with zipfile.ZipFile(dest_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arc, data in files.items():
            zf.writestr(arc, data)
    raw = dest_zip.read_bytes()
    return len(raw), hashlib.sha256(raw).hexdigest()


def _init_managed_root(root: Path, *, current_version: str = "0.6.0", req_sha: str = "a" * 64) -> None:
    (root / "runtime").mkdir(parents=True, exist_ok=True)
    (root / "runtime" / "runtime_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "WH_HELPER_RUNTIME_MANIFEST/1",
                "python_version": "3.12.10",
                "python_major_minor": "3.12",
                "requirements_sha256": req_sha,
            }
        ),
        encoding="utf-8",
    )
    ver_dir = root / "versions" / current_version
    (ver_dir / "scripts").mkdir(parents=True, exist_ok=True)
    (ver_dir / "src" / "bridges" / "wh6" / "ui_tree").mkdir(parents=True, exist_ok=True)
    (ver_dir / "scripts" / "run_wh6_workbench.py").write_text("# v0\n", encoding="utf-8")
    (ver_dir / "src" / "bridges" / "wh6" / "ui_tree" / "wh6_ui_map.json").write_text("{}", encoding="utf-8")
    (ver_dir / "build_info.json").write_text(json.dumps({"version": current_version}), encoding="utf-8")
    (root / "active.json").write_text(json.dumps({"version": current_version, "previous": None}), encoding="utf-8")
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "runtime.json").write_text('{"bridge": "wh6"}\n', encoding="utf-8")
    (root / ".local").mkdir(parents=True, exist_ok=True)
    (root / ".local" / "wh6_credentials.json").write_text('{"wh6_account":"sim"}', encoding="utf-8")


class _FakeProcess:
    def __init__(self, rc: int, *, touch_ready: Path | None = None) -> None:
        self._rc = rc
        self._touch_ready = touch_ready
        self._polled = False

    def poll(self) -> int | None:
        if self._touch_ready is not None:
            self._touch_ready.touch()
            return None
        return self._rc

    def terminate(self) -> None:
        self._polled = True

    def wait(self) -> int:
        return self._rc


class _FakeHTTPResponse:
    def __init__(self, body: bytes, *, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._bio = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._bio.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class BootstrapUpdaterTests(unittest.TestCase):
    def test_extract_audit_rejects_zip_slip_forbidden_files_and_abi_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            manifest = {"python_major_minor": "3.12", "requirements_sha256": "a" * 64}

            # Zip slip
            bad_zip = tdir / "slip.zip"
            _make_payload_zip(bad_zip, extra_entries={"../escape.py": b"bad"})
            with self.assertRaises(bu.BootstrapUpdateError):
                bu.extract_and_audit_payload(
                    bad_zip, tdir / "out1", expected_version="0.6.1", runtime_manifest=manifest
                )

            # Forbidden .local or config
            bad_cfg = tdir / "cfg.zip"
            _make_payload_zip(bad_cfg, extra_entries={"config/runtime.json": b"{}"})
            with self.assertRaises(bu.BootstrapUpdateError):
                bu.extract_and_audit_payload(
                    bad_cfg, tdir / "out2", expected_version="0.6.1", runtime_manifest=manifest
                )

            bad_cred = tdir / "cred.zip"
            _make_payload_zip(bad_cred, extra_entries={".local/wh6_credentials.json": b"{}"})
            with self.assertRaises(bu.BootstrapUpdateError):
                bu.extract_and_audit_payload(
                    bad_cred, tdir / "out3", expected_version="0.6.1", runtime_manifest=manifest
                )

            # Mismatched requirements lock hash
            bad_abi = tdir / "abi.zip"
            _make_payload_zip(bad_abi, requirements_sha256="b" * 64)
            with self.assertRaises(bu.BootstrapUpdateError):
                bu.extract_and_audit_payload(
                    bad_abi, tdir / "out4", expected_version="0.6.1", runtime_manifest=manifest
                )

            # Valid payload passes
            good_zip = tdir / "good.zip"
            _make_payload_zip(good_zip)
            meta = bu.extract_and_audit_payload(
                good_zip, tdir / "out5", expected_version="0.6.1", runtime_manifest=manifest
            )
            self.assertEqual(meta["version"], "0.6.1")

    def test_corrupt_pending_metadata_is_quarantined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_managed_root(root)
            (root / "updates").mkdir(parents=True, exist_ok=True)
            (root / "updates" / "pending.json").write_text("{not valid json", encoding="utf-8")

            cand = bu.pending_candidate(root, "0.6.0", quarantine_corrupt=True)
            self.assertIsNone(cand)
            self.assertFalse((root / "updates" / "pending.json").exists())
            corrupt_files = list((root / "updates").glob("pending.json.corrupt-*"))
            self.assertEqual(len(corrupt_files), 1)

    def test_apply_pending_and_launch_managed_happy_path_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_managed_root(root, current_version="0.6.0")
            updates_dir = root / "updates"
            updates_dir.mkdir(parents=True, exist_ok=True)

            # Stage v0.6.1
            tmp_zip = updates_dir / "tmp.zip"
            size, sha = _make_payload_zip(tmp_zip, version="0.6.1")
            archive = updates_dir / f"0.6.1-{sha}.zip"
            tmp_zip.rename(archive)
            bu.atomic_json(updates_dir / "pending.json", {"version": "0.6.1", "size": size, "sha256": sha})

            launched: list[tuple[str, dict[str, str]]] = []

            def _popen_success(cmd, cwd, env):
                launched.append((Path(env["WH_HELPER_VERSION_DIR"]).name, dict(env)))
                return _FakeProcess(0, touch_ready=Path(env["WH_HELPER_UPDATE_READY"]))

            rc = bu.launch_managed(
                root,
                popen_fn=_popen_success,
                offline_check_fn=lambda _r, _s, _v: None,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(launched[0][0], "0.6.1")
            active_doc = json.loads((root / "active.json").read_text(encoding="utf-8"))
            self.assertEqual(active_doc["version"], "0.6.1")
            self.assertNotIn("previous", active_doc)
            # User config & credentials untouched
            self.assertEqual(
                (root / ".local" / "wh6_credentials.json").read_text(encoding="utf-8"), '{"wh6_account":"sim"}'
            )

            # Now stage broken v0.6.2 that exits before touching ready -> must auto-rollback to 0.6.1!
            tmp_zip2 = updates_dir / "tmp2.zip"
            size2, sha2 = _make_payload_zip(tmp_zip2, version="0.6.2")
            archive2 = updates_dir / f"0.6.2-{sha2}.zip"
            tmp_zip2.rename(archive2)
            bu.atomic_json(updates_dir / "pending.json", {"version": "0.6.2", "size": size2, "sha256": sha2})

            launched2: list[str] = []

            def _popen_crash_new(cmd, cwd, env):
                ver = Path(env["WH_HELPER_VERSION_DIR"]).name
                launched2.append(ver)
                if ver == "0.6.2":
                    return _FakeProcess(2, touch_ready=None)  # crash before ready!
                return _FakeProcess(0, touch_ready=Path(env["WH_HELPER_UPDATE_READY"]))

            rc2 = bu.launch_managed(
                root,
                popen_fn=_popen_crash_new,
                offline_check_fn=lambda _r, _s, _v: None,
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(launched2, ["0.6.2", "0.6.1"])
            self.assertEqual(bu.active_version(root), "0.6.1")
            self.assertTrue((updates_dir / "0.6.2.failed").exists())

    def test_launch_managed_recovery_restart_breaker_and_shutdown_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_managed_root(root, current_version="0.6.0")
            calls = [0]
            saw_recovery_env: list[str] = []

            def _popen_loop(cmd, cwd, env):
                calls[0] += 1
                saw_recovery_env.append(env.get("WH_HELPER_RECOVERY_RESTARTED", ""))
                return _FakeProcess(bu.RESTART_FOR_RECOVERY)

            rc = bu.launch_managed(
                root,
                max_recovery_restarts=2,
                popen_fn=_popen_loop,
                offline_check_fn=lambda _r, _s, _v: None,
            )
            self.assertEqual(rc, bu.RESTART_FOR_RECOVERY)
            # 1 initial launch + 2 recovery restarts = 3 total attempts, then breaker stops loop
            self.assertEqual(calls[0], 3)
            self.assertEqual(saw_recovery_env, ["", "1", "1"])

            # SHUTDOWN_FOR_RECOVERY (38) exits immediately without relaunch
            calls2 = [0]

            def _popen_shutdown(cmd, cwd, env):
                calls2[0] += 1
                return _FakeProcess(bu.SHUTDOWN_FOR_RECOVERY)

            rc_sd = bu.launch_managed(root, popen_fn=_popen_shutdown)
            self.assertEqual(rc_sd, bu.SHUTDOWN_FOR_RECOVERY)
            self.assertEqual(calls2[0], 1)


class UpdateServiceTests(unittest.TestCase):
    def test_redirect_allowlist_and_token_stripping(self) -> None:
        handler = GitLabRedirects(api_host="gitlab.com")
        req = Request(
            "https://gitlab.com/api/v4/projects/1/packages/generic/wh-helper-app-green/0.6.1/WH_Helper_v0.6.1-app-green.zip",
            headers={"PRIVATE-TOKEN": "secret_read_token"},
        )
        # Disallowed external host rejected
        with self.assertRaises(UpdateError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example/file.zip")
        # Plain HTTP rejected
        with self.assertRaises(UpdateError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://gitlab.com/file.zip")
        # Approved GCS host strips PRIVATE-TOKEN
        redirected = handler.redirect_request(
            req,
            None,
            302,
            "Found",
            {},
            "https://storage.googleapis.com/bucket/WH_Helper_v0.6.1-app-green.zip",
        )
        assert redirected is not None
        self.assertIsNone(redirected.get_header("Private-token"))

    def test_update_service_check_download_resume_and_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_managed_root(root, current_version="0.6.0")
            (root / "update-source.json").write_text(
                json.dumps({"host": "jihulab.com", "project_id": 42, "channel": "stable", "read_token": "ro-tok"}),
                encoding="utf-8",
            )
            payload_file = root / "remote.zip"
            size, sha = _make_payload_zip(payload_file, version="0.6.1")
            payload_bytes = payload_file.read_bytes()

            # Pre-seed partial cache file to exercise HTTP 206 Range resume!
            cache_dir = root / "updates"
            cache_dir.mkdir(parents=True, exist_ok=True)
            partial = cache_dir / f"0.6.1-{sha}.zip"
            split = len(payload_bytes) // 2
            partial.write_bytes(payload_bytes[:split])

            def _fake_open(req: Request, timeout: float = 10):
                url = req.full_url
                if "/releases?" in url:
                    rows = [
                        {"tag_name": "wh-helper-0.6.2.rc1"},  # filtered out on stable
                        {"tag_name": "v9.9.9"},  # foreign tag (e.g. OnlineTrader) must be ignored
                        {"tag_name": "wh-helper-0.6.1"},
                    ]
                    return _FakeHTTPResponse(json.dumps(rows).encode("utf-8"))
                if "/packages?" in url:
                    rows = [
                        {
                            "id": 99,
                            "name": "wh-helper-app-green",
                            "version": "0.6.1",
                            "package_type": "generic",
                        }
                    ]
                    return _FakeHTTPResponse(json.dumps(rows).encode("utf-8"))
                if "/packages/99/package_files?" in url:
                    rows = [{"file_name": archive_name("0.6.1"), "size": size, "file_sha256": sha}]
                    return _FakeHTTPResponse(json.dumps(rows).encode("utf-8"))
                if "/packages/generic/" in url:
                    rng = req.get_header("Range")
                    self.assertEqual(rng, f"bytes={split}-")
                    return _FakeHTTPResponse(
                        payload_bytes[split:],
                        status=206,
                        headers={"Content-Range": f"bytes {split}-{size - 1}/{size}"},
                    )
                raise AssertionError(f"unexpected URL: {url}")

            svc = UpdateService(
                root,
                current_version="0.6.0",
                client_factory=lambda src: GitLabUpdateClient(
                    src.project_id,
                    host=src.host,
                    token=src.read_token,
                    package_name=src.package_name,
                    opener=_fake_open,
                ),
            )
            res = svc.check_and_download()
            self.assertEqual(res["stage"], "DOWNLOADED")
            self.assertEqual(res["candidate"], "0.6.1")
            self.assertTrue((cache_dir / "pending.json").is_file())

            # Readiness gates
            blocked = svc.evaluate_restart_readiness(engine_running=True, active_threads=False)
            self.assertFalse(blocked.allowed)
            ready = svc.evaluate_restart_readiness(
                engine_running=False,
                active_threads=False,
                has_pending_orders=True,
            )
            self.assertTrue(ready.allowed)
            self.assertIn("state.json", ready.warning)

    def test_build_update_payload_creates_clean_lightweight_zip(self) -> None:
        bg = _load_build_green()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            summary = bg.build_update_payload(
                version_tag=f"v{bg.APP_VERSION}",
                output_dir=out_dir,
            )
            zip_path = Path(str(summary["zip_path"]))
            self.assertTrue(zip_path.is_file())
            self.assertTrue((out_dir / f"{zip_path.name}.sha256").is_file())
            # Lightweight code-only payload should be well under 5 MB
            self.assertLess(zip_path.stat().st_size, 5 * 1024 * 1024)
            meta = verify_payload_zip(zip_path, expected_version=bg.APP_VERSION)
            self.assertEqual(meta["payload_kind"], "app-green")

    def test_startup_update_check_runs_once_before_apply_and_skips_when_pending(self) -> None:
        from workbench.startup_update import should_prompt_startup_update

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ver_dir = root / "versions" / "0.6.0"
            (ver_dir / "scripts").mkdir(parents=True)
            (ver_dir / "scripts" / "run_wh6_workbench.py").write_text("# stub\n", encoding="utf-8")
            (root / "active.json").write_text(json.dumps({"version": "0.6.0"}), encoding="utf-8")
            (root / "update-source.json").write_text(
                json.dumps({"host": "jihulab.com", "project_id": 123, "channel": "stable"}),
                encoding="utf-8",
            )
            self.assertTrue(should_prompt_startup_update(root, "0.6.0"))
            self.assertFalse(should_prompt_startup_update(root, "0.6.1"))

            calls: list[tuple[str, str]] = []

            def _fake_check(r: Path, cur: str) -> None:
                calls.append((str(r), cur))

            class _FakeProc:
                def __init__(self, codes: list[int]) -> None:
                    self._code = codes.pop(0)

                def poll(self):
                    return self._code

                def wait(self) -> int:
                    return self._code

            exit_codes = [bu.RESTART_FOR_UPDATE, 0]
            rc = bu.launch_managed(
                root,
                [],
                python_exe=Path(sys.executable),
                popen_fn=lambda *a, **kw: _FakeProc(exit_codes),
                startup_check_fn=_fake_check,
            )
            self.assertEqual(rc, 0)
            # Runs only on initial launch, not on RESTART_FOR_UPDATE re-entry
            self.assertEqual(calls, [(str(root.resolve()), "0.6.0")])

            # When pending.json already exists for a newer version with its archive, should_prompt returns False
            payload = b"x" * 100
            payload_sha = hashlib.sha256(payload).hexdigest()
            (root / "updates").mkdir(parents=True, exist_ok=True)
            (root / "updates" / f"0.6.1-{payload_sha}.zip").write_bytes(payload)
            (root / "updates" / "pending.json").write_text(
                json.dumps({"version": "0.6.1", "size": len(payload), "sha256": payload_sha}),
                encoding="utf-8",
            )
            self.assertFalse(should_prompt_startup_update(root, "0.6.0"))


if __name__ == "__main__":
    unittest.main()
