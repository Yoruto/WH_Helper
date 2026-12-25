"""Verify a WH_Helper ``app-green`` update payload ZIP, or publish it to JiHuLab/GitLab."""

from __future__ import annotations

import argparse
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import BadZipFile

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC_DIR = _REPO_ROOT / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from workbench.services.update_service import (  # noqa: E402
    DEFAULT_PACKAGE_NAME,
    MAX_BUNDLE,
    GitLabUpdateClient,
    UpdateCandidate,
    UpdateError,
    archive_name,
    verify_payload_zip,
)


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def publish(
    client: GitLabUpdateClient,
    archive: Path,
    expected: UpdateCandidate,
    ref: str,
    token: str,
    *,
    reader: GitLabUpdateClient | None = None,
) -> None:
    tag = f"wh-helper-{expected.version}"
    url = f"{client.api}/packages/generic/{client.package_name}/{expected.version}/{archive.name}"
    headers = {"PRIVATE-TOKEN": token}
    authenticated = build_opener(_NoRedirects()).open
    releases = [row for row in client.pages("releases") if row.get("tag_name") == tag]
    packages = [
        row
        for row in client.pages("packages", package_type="generic", package_name=client.package_name)
        if row.get("name") == client.package_name and row.get("version") == expected.version
    ]
    if not packages and not releases:
        with archive.open("rb") as stream:
            request = Request(
                url,
                data=stream,
                headers=headers
                | {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(expected.size),
                },
                method="PUT",
            )
            with authenticated(request, timeout=300) as reply:
                if reply.status != 201:
                    raise UpdateError("更新包上传未返回 HTTP 201")
    verifier = reader or client
    if verifier.metadata(expected.version) != expected:
        raise UpdateError("远端同版本制品与本地文件不符")
    with tempfile.TemporaryDirectory() as directory:
        verifier.download(expected, Path(directory) / archive.name)
    if releases:
        if len(releases) != 1:
            raise UpdateError("远端版本 Release 标签重复")
        return
    body = json.dumps(
        {
            "tag_name": tag,
            "ref": ref,
            "name": f"WH_Helper {expected.version}",
            "assets": {"links": [{"name": archive.name, "url": url, "link_type": "package"}]},
        }
    ).encode("utf-8")
    request = Request(
        f"{client.api}/releases",
        data=body,
        headers=headers | {"Content-Type": "application/json"},
        method="POST",
    )
    with authenticated(request, timeout=30) as reply:
        if reply.status != 201:
            raise UpdateError("Release 创建未返回 HTTP 201")


def _read_secret_file(path: Path | None) -> str | None:
    if path is None:
        return None
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text or "\n" in text:
        raise UpdateError("令牌文件必须为单行有效令牌")
    return text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="jihulab.com", help="更新托管域名（jihulab.com 或 gitlab.com）")
    parser.add_argument("--version", required=True, help="目标版本号（不含 v，如 0.6.0）")
    parser.add_argument("--archive", required=True, type=Path, help="WH_Helper_v<ver>-app-green.zip 路径")
    parser.add_argument("--package-name", default=DEFAULT_PACKAGE_NAME, help="Generic Package 名称")
    parser.add_argument("--project-id", type=int, help="GitLab/极狐 项目 ID")
    parser.add_argument("--ref", help="创建 Release 标签所指向的分支/提交")
    parser.add_argument("--token-file", type=Path, help="包含发布令牌的单行本地文件")
    parser.add_argument("--read-token", help="私有仓库回读校验所用的只读令牌")
    parser.add_argument("--read-token-file", type=Path, help="包含只读令牌的单行本地文件")
    parser.add_argument("--publish", action="store_true", help="校验后执行实际上传与创建 Release")
    args = parser.parse_args(argv)
    try:
        version = args.version.strip().lstrip("v")
        size = args.archive.stat().st_size
        expected_name = archive_name(version)
        if not 0 < size <= MAX_BUNDLE or args.archive.name != expected_name:
            raise UpdateError(f"本地制品名称或大小无效（期望 {expected_name}）")
        with args.archive.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        expected = UpdateCandidate(version=version, size=size, sha256=digest, file_name=expected_name)
        verify_payload_zip(args.archive, expected_version=version)
        if args.publish:
            token = _read_secret_file(args.token_file) or os.environ.get("GITLAB_TOKEN")
            if not all((args.project_id, args.ref, token)):
                raise UpdateError("发布需要 --project-id、--ref 与发布令牌")
            read_token = _read_secret_file(args.read_token_file) or args.read_token
            publisher = GitLabUpdateClient(
                args.project_id,
                host=args.host,
                token=token,
                package_name=args.package_name,
            )
            reader = (
                GitLabUpdateClient(
                    args.project_id,
                    host=args.host,
                    token=read_token,
                    package_name=args.package_name,
                )
                if read_token
                else None
            )
            publish(publisher, args.archive, expected, args.ref, str(token), reader=reader)
        print(
            json.dumps(
                {
                    "host": args.host,
                    "version": expected.version,
                    "size": expected.size,
                    "sha256": expected.sha256,
                    "published": bool(args.publish),
                },
                ensure_ascii=False,
            )
        )
        return 0
    except HTTPError as exc:
        print(f"GitLab/极狐 API HTTP {exc.code}", file=sys.stderr)
    except (OSError, ValueError, UpdateError, HTTPException, BadZipFile) as exc:
        print(str(exc), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
