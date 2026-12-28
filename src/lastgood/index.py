"""Read releases from a package index. Files are inspected as data, never executed."""

from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import io
import json
import math
import os
import re
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http.client import HTTPException, HTTPMessage, HTTPResponse, IncompleteRead
from pathlib import Path
from typing import IO, Any
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import (
    InvalidWheelFilename,
    canonicalize_name,
    parse_wheel_filename,
)
from packaging.version import InvalidVersion, Version

from lastgood import __version__

DEFAULT_INDEX = "https://pypi.org/simple"
FULL_READ_LIMIT = 25 * 1024 * 1024  # largest archive downloaded whole
MEMBER_LIMIT = 40 * 1024 * 1024  # largest single file unpacked
UNPACK_LIMIT = 200 * 1024 * 1024  # most data unpacked from one archive
KEEP_LIMIT = 60 * 1024 * 1024  # most source text kept from one archive
PAGE_LIMIT = 80 * 1024 * 1024
SMALL = 1024 * 1024
KEPT_ARCHIVES = 2  # a package, and the package its code moved to
RETRY_DELAY = 0.5
PATIENCE = (0.3, 0.6, 1.0)  # share of the time limit for each attempt
SLOWEST = 10 * 1024  # bytes a second
GAP = 256 * 1024  # unwanted bytes that are cheaper to download than another request
READ_AHEAD = 16 * 1024  # doubles with every request that continues the one before
MAX_READ_AHEAD = 1024 * 1024
PIECE = 2 * 1024 * 1024  # large parts are downloaded in pieces, at the same time
PAGE_TTL = 600
KEPT_PROJECTS = 32
_ACCEPT = "application/vnd.pypi.simple.v1+json, text/html;q=0.1"


class IndexProblem(Exception):
    """The package index could not be reached or gave an unusable answer."""


class NotFound(IndexProblem):
    pass


@dataclass(frozen=True)
class ReleaseFile:
    filename: str
    url: str
    size: int | None
    requires_python: str | None
    yanked: bool
    uploaded: str | None
    metadata: bool
    digest: str
    version: Version
    tags: frozenset[str]  # "py3-none-any" style, empty for source archives

    @property
    def is_wheel(self) -> bool:
        return self.filename.endswith(".whl")

    def allows(self, python: str | None) -> bool:
        if not python or not self.requires_python:
            return True
        try:
            spec = SpecifierSet(self.requires_python)
        except InvalidSpecifier:
            return True
        # "3.13" read from a path means some 3.13.x, so compare with a late patch.
        full = python if python.count(".") >= 2 else f"{python}.99"
        return spec.contains(full, prereleases=True)


@dataclass
class Project:
    name: str
    files: dict[Version, list[ReleaseFile]] = field(default_factory=dict)

    def versions(self, python: str | None, prereleases: bool = False) -> list[Version]:
        """Installable versions, oldest first. Like pip, betas count if there is nothing else."""
        every = sorted(
            version
            for version, files in self.files.items()
            if any(not f.yanked and f.allows(python) for f in files)
        )
        stable = [version for version in every if not version.is_prerelease]
        return every if prereleases else stable or every

    def released(self, version: Version) -> str | None:
        dates = [f.uploaded for f in self.files.get(version, ()) if f.uploaded]
        return min(dates)[:10] if dates else None

    def best_file(self, version: Version, python: str | None) -> ReleaseFile | None:
        """The file that is cheapest to read and closest to what the user installs."""
        minor = "".join(python.split(".")[:2]) if python else ""

        def cost(f: ReleaseFile) -> tuple[int, int, int]:
            pure = any(t.endswith("none-any") for t in f.tags)
            same = bool(minor) and any(t.startswith(f"cp{minor}-") for t in f.tags)
            kind = 0 if pure else 1 if same else 2 if f.is_wheel else 3
            return kind, int(f.yanked), f.size or 0

        return min(self.files.get(version, ()), key=cost, default=None)

    def has_wheel(self, version: Version, python: str | None) -> bool:
        """Is there a wheel this Python can use? The platform is not checked."""
        if not python:
            return True
        major, minor = (int(p) for p in python.split(".")[:2])
        for f in self.files.get(version, ()):
            for tag in f.tags:
                interpreter, abi, _ = tag.split("-", 2)
                if interpreter in (f"py{major}", f"py{major}{minor}", f"cp{major}{minor}"):
                    return True
                if abi == "abi3" and interpreter[2:].isdigit():
                    return int(interpreter[3:] or 0) <= minor
        return False


def _origin(url: str) -> tuple[str, str | None, int | None]:
    parts = urlsplit(url)
    return parts.scheme, parts.hostname, parts.port or {"https": 443, "http": 80}.get(parts.scheme)


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    """Follow redirects over HTTP(S) only and never forward credentials to another host."""

    def redirect_request(
        self, req: urllib.request.Request, fp: IO[bytes], code: int, msg: str,
        headers: HTTPMessage, newurl: str,
    ) -> urllib.request.Request | None:  # fmt: skip
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        if new.scheme not in ("http", "https") or (old.scheme, new.scheme) == ("https", "http"):
            raise IndexProblem(f"refused an unsafe redirect from {old.hostname}")
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request and _origin(req.full_url) != _origin(newurl):
            request.remove_header("Authorization")
        return request


class Client:
    def __init__(
        self, index_url: str | None = None, cache_dir: Path | None = None, timeout: float = 20
    ) -> None:
        raw = index_url or DEFAULT_INDEX
        try:
            parts = urlsplit(raw)
            port = parts.port
        except ValueError:
            raise IndexProblem("the index URL is not valid") from None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise IndexProblem("the index URL must start with https:// or http://")
        self._auth: str | None = None
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        host += f":{port}" if port else ""
        if parts.username:
            pair = f"{unquote(parts.username)}:{unquote(parts.password or '')}"
            self._auth = "Basic " + base64.b64encode(pair.encode()).decode()
        self.index_url = urlunsplit((parts.scheme, host, parts.path.rstrip("/"), "", ""))
        self.host = host
        self.is_default = self.index_url == DEFAULT_INDEX
        self._timeout = timeout
        self._cache = cache_dir
        self._opener = urllib.request.build_opener(_SafeRedirect)
        self._thread = threading.local()
        self._lock = threading.Lock()
        self._projects: dict[str, tuple[float, Project]] = {}
        self.requests = 0

    # -- HTTP ---------------------------------------------------------------

    def fetch(
        self, url: str, headers: dict[str, str] | None = None, limit: int = PAGE_LIMIT
    ) -> tuple[int, HTTPMessage, bytes]:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise IndexProblem(f"refused to open a {parts.scheme or 'relative'} URL")
        request = urllib.request.Request(  # noqa: S310
            url, headers={"User-Agent": f"lastgood/{__version__}", **(headers or {})}
        )
        if self._auth and _origin(url) == _origin(self.index_url):
            request.add_header("Authorization", self._auth)
        last: Exception | None = None
        for attempt in range(len(PATIENCE)):
            if attempt:
                time.sleep(RETRY_DELAY * 2**attempt)
            try:
                with self._lock:
                    self.requests += 1
                # A connection that hangs is common on busy networks, and a new one usually
                # works. So give up early at first, and be patient at the end.
                patience = self._timeout * PATIENCE[attempt]
                with self._opener.open(request, timeout=patience) as response:
                    body = self._read_body(response, limit, parts.hostname)
                    return response.status, response.headers, body
            except urllib.error.HTTPError as error:
                if error.code == 404:
                    raise NotFound(f"not found on {parts.hostname}") from None
                if error.code in (401, 403):
                    raise IndexProblem(
                        f"{parts.hostname} refused access (HTTP {error.code})"
                    ) from None
                if error.code < 500 and error.code != 429:
                    raise IndexProblem(f"{parts.hostname} answered HTTP {error.code}") from None
                last = error
            except (OSError, HTTPException) as error:
                last = error
        reason = getattr(last, "reason", None) or last
        raise IndexProblem(f"could not reach {parts.hostname}: {reason}")

    def _read_body(self, response: HTTPResponse, limit: int, host: str | None) -> bytes:
        """Read up to *limit* bytes. The socket timeout alone never ends a slow trickle."""
        start, body = time.monotonic(), bytearray()
        while chunk := response.read1(65536):  # read() would wait for a full block
            body += chunk
            if len(body) > limit:
                raise IndexProblem(f"{host} sent more data than expected")
            elapsed = time.monotonic() - start
            if elapsed > self._timeout and len(body) / elapsed < SLOWEST:
                raise IndexProblem(f"{host} is sending data too slowly")
        expected = response.headers.get("Content-Length") or ""
        if expected.isdigit() and len(body) < int(expected):
            raise IncompleteRead(bytes(body))  # retried like any other network error
        return bytes(body)

    # -- Cache --------------------------------------------------------------

    def _cache_path(self, kind: str, key: str) -> Path | None:
        if self._cache is None:
            return None
        return self._cache / kind / (hashlib.sha256(key.encode()).hexdigest() + ".json")

    def cached(self, kind: str, key: str, ttl: float | None = None) -> Any:
        path = self._cache_path(kind, key)
        if path is None:
            return None
        try:
            if ttl is not None and time.time() - path.stat().st_mtime > ttl:
                return None
            return json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def store(self, kind: str, key: str, value: Any) -> None:
        path = self._cache_path(kind, key)
        if path is None:
            return
        # The cache only saves time, so a full or read-only disk must not matter.
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            handle, temporary = tempfile.mkstemp(dir=path.parent)
            with os.fdopen(handle, "w", encoding="utf-8") as file:
                json.dump(value, file)
            Path(temporary).replace(path)

    # -- Index pages --------------------------------------------------------

    def project(self, name: str) -> Project:
        name = canonicalize_name(name)
        if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
            raise NotFound(f"{name!r} is not a valid package name")
        now = time.monotonic()
        with self._lock:
            known = self._projects.get(name)
        if known and now - known[0] < PAGE_TTL:
            return known[1]
        project = self._read_project(name)
        with self._lock:
            while len(self._projects) >= KEPT_PROJECTS:
                del self._projects[next(iter(self._projects))]
            self._projects[name] = (now, project)
        return project

    def _read_project(self, name: str) -> Project:
        url = f"{self.index_url}/{name}/"
        rows = self.cached("pages", url, PAGE_TTL)
        if rows is None:
            _, headers, body = self.fetch(url, {"Accept": _ACCEPT, "Accept-Encoding": "gzip"})
            if headers.get("Content-Encoding", "").lower() == "gzip":
                body = _unzip_page(body)
            rows = _page_rows(headers.get_content_type(), body, url)
            if self.is_default:  # links from a private index can contain secrets
                self.store("pages", url, rows)
        project = Project(name)
        for row in rows:
            file = _release_file(row, name)
            if file:
                project.files.setdefault(file.version, []).append(file)
        return project

    def archive(self, file: ReleaseFile) -> RemoteArchive:
        """Open a release. Its memory is free again when the caller drops it."""
        kept: dict[str, RemoteArchive] | None = getattr(self._thread, "kept", None)
        if kept is None:
            return RemoteArchive(self, file)
        if file.url not in kept and len(kept) >= KEPT_ARCHIVES:
            return RemoteArchive(self, file)
        return kept.setdefault(file.url, RemoteArchive(self, file))

    @contextlib.contextmanager
    def keeping(self) -> Iterator[None]:
        """Keep the first archives open, for many questions about one package in this thread."""
        self._thread.kept = {}
        try:
            yield
        finally:
            self._thread.kept = None


def _unzip_page(body: bytes) -> bytes:
    """Listings shrink to a fraction of their size. The limit stops a compression bomb."""
    unzip = zlib.decompressobj(wbits=31)
    try:
        page = unzip.decompress(body, PAGE_LIMIT)
    except zlib.error as error:
        raise IndexProblem("the package index sent a damaged page") from error
    if not unzip.eof:
        raise IndexProblem("the package index sent more data than expected")
    return page


class _Links(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        found = {key: value or "" for key, value in attrs}
        if tag == "a" and "href" in found:
            self.links.append(found)


def _page_rows(content_type: str, body: bytes, url: str) -> list[dict[str, Any]]:
    if content_type.endswith("json"):
        try:
            files = json.loads(body)["files"]
            return [
                {
                    "filename": f["filename"],
                    "url": urljoin(url, f["url"]),
                    "size": f.get("size"),
                    "python": f.get("requires-python"),
                    "yanked": bool(f.get("yanked")),
                    "uploaded": f.get("upload-time"),
                    "metadata": bool(f.get("core-metadata") or f.get("data-dist-info-metadata")),
                    "digest": (f.get("hashes") or {}).get("sha256") or f["url"],
                }
                for f in files
            ]
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
            raise IndexProblem("the package index sent an unreadable page") from error
    rows = []
    parser = _Links()
    parser.feed(body.decode("utf-8", "replace"))
    for attributes in parser.links:
        link, _, fragment = urljoin(url, attributes["href"]).partition("#")
        rows.append(
            {
                "filename": unquote(urlsplit(link).path.rpartition("/")[2]),
                "url": link,
                "size": None,
                "python": attributes.get("data-requires-python"),
                "yanked": "data-yanked" in attributes,
                "uploaded": None,
                "metadata": bool(
                    attributes.get("data-core-metadata")
                    or attributes.get("data-dist-info-metadata")
                ),
                "digest": fragment.removeprefix("sha256=") or link,
            }
        )
    return rows


def _sdist_version(filename: str, project: str) -> Version | None:
    """The version in a file name, found by removing the project name like pip does.

    Splitting at the last hyphen would read thrift-0.14.0-2.tar.gz as version 2.
    """
    stem = filename.removesuffix(".tar.gz").removesuffix(".zip")
    for hyphen in re.finditer("-", stem):
        if canonicalize_name(stem[: hyphen.start()]) == project:
            with contextlib.suppress(InvalidVersion):
                return Version(stem[hyphen.end() :])
    return None


def _release_file(row: dict[str, Any], project: str) -> ReleaseFile | None:
    filename = row["filename"]
    tags_in_name = [part.count(".") + 1 for part in filename.split("-")[-3:]]
    if len(filename) > 255 or math.prod(tags_in_name) > 1000:
        return None  # "a.b.c-d.e.f-g.h.i" stands for every combination
    try:
        if filename.endswith(".whl"):
            name, version, _, tags = parse_wheel_filename(filename)
            if name != project:
                return None
            labels = frozenset(str(tag) for tag in tags)
        elif filename.endswith((".tar.gz", ".zip")):
            found = _sdist_version(filename, project)
            if found is None:
                return None
            version, labels = found, frozenset()
        else:
            return None
    except InvalidWheelFilename:
        return None  # old uploads with names that installers ignore too
    return ReleaseFile(
        filename=filename,
        url=row["url"],
        size=row["size"],
        requires_python=row["python"],
        yanked=row["yanked"],
        uploaded=row["uploaded"],
        metadata=row["metadata"],
        digest=row["digest"],
        version=version,
        tags=labels,
    )


class _CappedGzip(gzip.GzipFile):
    """Refuses to unpack more than the limit, whatever the headers inside claim."""

    def read(self, size: int | None = -1) -> bytes:
        if size is None or size < 0 or self.tell() + size > UNPACK_LIMIT:
            raise IndexProblem("a source archive unpacks to too much data")
        return super().read(size)


class _RangeFile(io.RawIOBase):
    """A seekable view of a remote file that downloads only the parts that are read."""

    def __init__(self, client: Client, url: str) -> None:
        self._client, self._url = client, url
        self._parts: list[tuple[int, bytes]] = []
        self._position = 0
        self._loaded_bytes = 0
        self._ahead, self._last_end = READ_AHEAD, 0
        self.size = 0
        status, headers, body = client.fetch(url, {"Range": "bytes=-65536"}, limit=FULL_READ_LIMIT)
        total = re.search(r"/(\d+)$", headers.get("Content-Range") or "")
        if status == 206 and total:
            self.size = int(total[1])
            self._parts.append((self.size - len(body), body))
        else:  # the server ignored the range and sent everything
            self.size = len(body)
            self._parts.append((0, body))

    def load(self, start: int, end: int) -> None:
        start, end = max(start, 0), min(end, self.size)
        if start >= end or self.loaded(start, end):
            return
        self._loaded_bytes += end - start
        if self._loaded_bytes > FULL_READ_LIMIT:
            raise IndexProblem("this release is too large to read")
        _, _, body = self._client.fetch(
            self._url, {"Range": f"bytes={start}-{end - 1}"}, limit=end - start
        )
        self._parts.append((start, body))

    def load_ahead(self, start: int, end: int) -> None:
        """The files of one folder lie next to each other, and are often read one by one."""
        if self.loaded(start, min(end, self.size)):
            return
        near = abs(start - self._last_end) <= GAP
        self._ahead = min(self._ahead * 2, MAX_READ_AHEAD) if near else READ_AHEAD
        self._last_end = max(end, start + self._ahead)
        self.load(start, self._last_end)

    def loaded(self, start: int, end: int) -> bool:
        return any(s <= start and end <= s + len(b) for s, b in self._parts)

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        base = {io.SEEK_SET: 0, io.SEEK_CUR: self._position, io.SEEK_END: self.size}[whence]
        self._position = max(0, base + offset)
        return self._position

    def read(self, size: int = -1) -> bytes:
        start = self._position
        end = self.size if size is None or size < 0 else min(start + size, self.size)
        if start >= end:
            return b""
        self.load_ahead(start, end)
        for offset, body in self._parts:
            if offset <= start and end <= offset + len(body):
                self._position = end
                return body[start - offset : end - offset]
        raise IndexProblem("the server sent an incomplete file")


class RemoteArchive:
    """The files of one release, addressed by path relative to site-packages."""

    def __init__(self, client: Client, file: ReleaseFile) -> None:
        self.file = file
        self._client = client
        self._lock = threading.RLock()
        self._zip: zipfile.ZipFile | None = None
        self._range: _RangeFile | None = None
        self._members: dict[str, Any] | None = None  # path -> ZipInfo, or bytes for tar files

    def _open(self) -> dict[str, Any]:
        if self._members is not None:
            return self._members
        file = self.file
        try:
            if file.filename.endswith(".tar.gz"):
                self._members = self._read_tar()
            else:
                if file.size is not None and file.size <= SMALL:
                    source: Any = io.BytesIO(self._client.fetch(file.url, limit=SMALL)[2])
                else:
                    source = self._range = _RangeFile(self._client, file.url)
                self._zip = zipfile.ZipFile(source)
                infos = {i.filename: i for i in self._zip.infolist() if not i.is_dir()}
                self._members = infos if file.is_wheel else _strip_sdist(infos)
                if file.is_wheel:
                    self._members = {
                        re.sub(r"^[^/]+\.data/(?:purelib|platlib)/", "", name): info
                        for name, info in infos.items()
                    }
        except IndexProblem:
            raise
        except Exception as error:  # damaged files fail in more ways than can be listed
            raise IndexProblem(f"{file.filename} is damaged or unreadable") from error
        return self._members

    def _read_tar(self) -> dict[str, Any]:
        body = self._client.fetch(self.file.url, limit=FULL_READ_LIMIT)[2]
        members: dict[str, Any] = {}
        total = kept = 0
        with tarfile.open(fileobj=_CappedGzip(fileobj=io.BytesIO(body)), mode="r:") as tar:
            for member in tar:
                total += member.size
                if total > UNPACK_LIMIT or member.size < 0 or kept > KEEP_LIMIT:
                    raise IndexProblem(f"{self.file.filename} unpacks to too much data")
                if member.issparse():
                    continue  # a few bytes can stand for gigabytes
                if member.isfile() and member.name.endswith((".py", ".pyi")):
                    handle = tar.extractfile(member)  # in memory, nothing touches the disk
                    if handle:
                        members[member.name] = handle.read(MEMBER_LIMIT)
                        kept += member.size
        return _strip_sdist(members)

    def names(self) -> frozenset[str]:
        with self._lock:
            return frozenset(self._open())

    def read(self, name: str) -> bytes | None:
        with self._lock:
            member = self._open().get(name)
            if member is None or isinstance(member, bytes):
                return member
            if member.file_size > MEMBER_LIMIT or self._zip is None:
                return None
            if member.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                return None  # other methods cannot be unpacked with a size limit
            if self._range:
                end = member.header_offset + 512 + len(member.filename) + member.compress_size
                self._range.load_ahead(member.header_offset, end)
            try:
                with self._zip.open(member) as handle:
                    # The explicit size stops data that unpacks to more than it claims.
                    data = handle.read(member.file_size)
                    return data if len(data) == member.file_size else None
            except IndexProblem:
                raise
            except Exception as error:
                raise IndexProblem(f"{self.file.filename} is damaged") from error

    def sources(self, top: str) -> Iterator[tuple[str, bytes]] | None:
        with self._lock:
            wanted = sorted(n for n in self._open() if n.startswith(top) and n.endswith(".py"))
            if self._range and not self._load_all([self._open()[n] for n in wanted]):
                return None
        return self._iterate(wanted)

    def _load_all(self, members: list[zipfile.ZipInfo]) -> bool:
        """Download many files in few requests, skipping the large binaries in between."""
        assert self._range is not None  # noqa: S101
        spans: list[list[int]] = []
        for member in sorted(members, key=lambda m: m.header_offset):
            start = member.header_offset
            end = start + 512 + len(member.filename) + member.compress_size
            if self._range.loaded(start, min(end, self._range.size)):
                continue
            if spans and start - spans[-1][1] < GAP and end - spans[-1][0] <= PIECE:
                spans[-1][1] = max(spans[-1][1], end)
            else:
                spans.append([start, end])
        if sum(end - start for start, end in spans) > FULL_READ_LIMIT:
            return False
        if spans:
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(lambda span: self._range.load(*span), spans))  # type: ignore[union-attr]
        return True

    def _iterate(self, wanted: list[str]) -> Iterator[tuple[str, bytes]]:
        total = 0
        for name in wanted:
            data = self.read(name)
            if data is None:
                continue
            total += len(data)
            if total > UNPACK_LIMIT:
                raise IndexProblem(f"{self.file.filename} unpacks to too much data")
            yield name, data


def _strip_sdist(members: dict[str, Any]) -> dict[str, Any]:
    """Map "pkg-1.0/src/pkg/x.py" to "pkg/x.py"."""
    out: dict[str, Any] = {}
    for name, value in members.items():
        rest = name.partition("/")[2]
        for folder in ("src/", "lib/", "python/"):
            rest = rest.removeprefix(folder)
        out.setdefault(rest, value)
    return out


def index_url_from_environment() -> str | None:
    names = ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL")
    return next((os.environ[n] for n in names if os.environ.get(n)), None)


def default_cache_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
    else:
        base = os.environ.get("XDG_CACHE_HOME")
    return (Path(base) if base else Path.home() / ".cache") / "lastgood"
