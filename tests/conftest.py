"""A small package index on localhost, so tests need no network."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import io
import json
import re
import tarfile
import threading
import time
import zipfile
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from lastgood.index import Client

Files = dict[str, str]


def wheel(files: Files, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def sdist(root: str, files: Files) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in files.items():
            info = tarfile.TarInfo(f"{root}/{name}")
            info.size = len(text.encode())
            archive.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


class FakeIndex:
    def __init__(self) -> None:
        self.pages: dict[str, list[dict[str, object]]] = {}
        self.blobs: dict[str, bytes] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.ranges = True
        self.html = False
        self.gzip = False
        self.fail_first = 0
        self.delay = 0.0  # seconds before a file is sent
        self.drip = 0.0  # seconds between single bytes
        self.cut: int | None = None  # close the connection after this many bytes
        self.redirect: str | None = None
        self.password: str | None = None
        self.url = ""

    def add_file(self, project: str, filename: str, body: bytes, **extra: object) -> None:
        self.blobs[filename] = body
        self.pages.setdefault(project, []).append(
            {
                "filename": filename,
                "url": f"/files/{filename}",
                "size": len(body),
                "hashes": {"sha256": hashlib.sha256(body).hexdigest()},
                "upload-time": "2025-01-02T00:00:00Z",
                **extra,
            }
        )

    def add(self, project: str, version: str, files: Files, **extra: object) -> None:
        stem = project.replace("-", "_")
        self.add_file(project, f"{stem}-{version}-py3-none-any.whl", wheel(files), **extra)

    def history(self, project: str, module: str, sources: dict[str, str]) -> None:
        """One release per entry, each with a single changing module."""
        for version, source in sources.items():
            self.add(project, version, {f"{module.replace('.', '/')}.py": source})


@pytest.fixture
def index() -> Iterator[FakeIndex]:
    fake = FakeIndex()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def _send(self, status: int, body: bytes = b"", **headers: str) -> None:
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key.replace("_", "-"), value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with contextlib.suppress(OSError):  # the client may be gone
                body = body[: fake.cut]
                for start in range(0, len(body), 1 if fake.drip else max(1, len(body))):
                    self.wfile.write(body[start : start + 1] if fake.drip else body)
                    time.sleep(fake.drip)

        def do_GET(self) -> None:
            fake.requests.append((self.path, dict(self.headers)))
            if fake.fail_first > 0:
                fake.fail_first -= 1
                return self._send(503)
            if fake.password and self.headers.get("Authorization") != fake.password:
                return self._send(401)
            if self.path.startswith("/simple/"):
                rows = fake.pages.get(self.path.split("/")[2])
                if rows is None:
                    return self._send(404)
                if fake.html:
                    links = "".join(f'<a href="{r["url"]}">{r["filename"]}</a>' for r in rows)
                    return self._send(200, links.encode(), Content_Type="text/html")
                body = json.dumps({"files": rows}).encode()
                kind = "application/vnd.pypi.simple.v1+json"
                if fake.gzip and "gzip" in self.headers.get("Accept-Encoding", ""):
                    packed = gzip.compress(body)
                    return self._send(200, packed, Content_Type=kind, Content_Encoding="gzip")
                return self._send(200, body, Content_Type=kind)
            if fake.redirect:
                return self._send(302, Location=fake.redirect)
            time.sleep(fake.delay)
            blob = fake.blobs.get(self.path.rpartition("/")[2])
            if blob is None:
                return self._send(404)
            wanted = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
            if wanted and fake.ranges:
                size = len(blob)
                start = int(wanted[1]) if wanted[1] else max(0, size - int(wanted[2]))
                end = int(wanted[2]) + 1 if wanted[1] and wanted[2] else size
                part = blob[start:end]
                span = f"bytes {start}-{start + len(part) - 1}/{size}"
                return self._send(206, part, Content_Range=span)
            return self._send(200, blob)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.url = f"http://127.0.0.1:{server.server_port}/simple"
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield fake
    server.shutdown()
    server.server_close()


@pytest.fixture
def client(index: FakeIndex, tmp_path: Path) -> Client:
    return Client(index.url, cache_dir=tmp_path / "cache")


class Site:
    """An installed environment written to disk."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "lib" / "python3.12" / "site-packages"
        self.path.mkdir(parents=True)
        (root / "pyvenv.cfg").write_text("version = 3.12.4\n")
        self.install("pip", "25.0", {"pip/__init__.py": ""})

    def install(
        self, name: str, version: str, files: Files, requires: tuple[str, ...] = (),
        direct_url: bool = False,
    ) -> None:  # fmt: skip
        info = self.path / f"{name.replace('-', '_')}-{version}.dist-info"
        info.mkdir()
        lines = [f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}"]
        lines += [f"Requires-Dist: {r}" for r in requires]
        (info / "METADATA").write_text("\n".join(lines) + "\n")
        (info / "RECORD").write_text("".join(f"{f},,\n" for f in files))
        if direct_url:
            (info / "direct_url.json").write_text("{}")
        for relative, text in files.items():
            target = self.path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path / "venv")
