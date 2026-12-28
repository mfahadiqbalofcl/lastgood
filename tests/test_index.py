from __future__ import annotations

import base64
import gzip
import http.server
import io
import random
import tarfile
import threading
import time
import zipfile
from pathlib import Path

import pytest
from conftest import FakeIndex, sdist, wheel
from packaging.version import Version

from lastgood import index as index_module
from lastgood.index import Client, IndexProblem, NotFound, RemoteArchive, _release_file


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(index_module, "RETRY_DELAY", 0)


def only_archive(client: Client, project: str) -> RemoteArchive:
    ((_, (file, *_)),) = client.project(project).files.items()
    return client.archive(file)


def test_versions_respect_python_yanks_and_prereleases(index: FakeIndex, client: Client) -> None:
    index.add("p", "1.0", {})
    index.add("p", "2.0", {}, yanked=True)
    index.add("p", "3.0", {}, **{"requires-python": ">=3.13"})
    index.add("p", "4.0rc1", {})
    index.add_file("p", "p-5.0.exe", b"")
    index.add_file("p", "nonsense.whl", b"")
    project = client.project("P")
    assert project.versions("3.12") == [Version("1.0")]
    assert project.versions("3.13") == [Version("1.0"), Version("3.0")]
    assert project.versions("3.12", prereleases=True) == [Version("1.0"), Version("4.0rc1")]
    assert project.released(Version("1.0")) == "2025-01-02"


def test_html_index(index: FakeIndex, client: Client) -> None:
    index.html = True
    index.add("p", "1.0", {"p.py": "x = 1"})
    assert only_archive(client, "p").read("p.py") == b"x = 1"


@pytest.mark.parametrize("ranges", [True, False])
def test_large_wheel_reads(index: FakeIndex, client: Client, ranges: bool) -> None:
    index.ranges = ranges
    noise = "".join(chr(33 + (i * i * 7919) % 90) for i in range(3_000_000))
    body = wheel({"p/a.py": "a = 1", "p/big.so": noise, "p/b.py": "b = 1"}, zipfile.ZIP_STORED)
    index.add_file("p", "p-1.0-py3-none-any.whl", body)
    archive = only_archive(client, "p")
    assert archive.read("p/a.py") == b"a = 1"
    sources = archive.sources("p/")
    assert sources is not None
    assert dict(sources) == {"p/a.py": b"a = 1", "p/b.py": b"b = 1"}
    if ranges:
        assert all("Range" in headers for path, headers in index.requests if "files" in path)


def test_sdist_and_data_folder_layouts(index: FakeIndex, client: Client) -> None:
    index.add_file("s", "s-1.0.tar.gz", sdist("s-1.0", {"src/s/a.py": "x = 1", "readme": ""}))
    index.add_file("d", "d-1.0-py3-none-any.whl", wheel({"d-1.0.data/purelib/d.py": "x = 1"}))
    assert only_archive(client, "s").read("s/a.py") == b"x = 1"
    assert only_archive(client, "d").read("d.py") == b"x = 1"


def test_retries_then_gives_up(index: FakeIndex, client: Client) -> None:
    index.add("p", "1.0", {})
    index.fail_first = 2
    assert client.project("p").files
    index.fail_first = 3
    with pytest.raises(IndexProblem, match="could not reach"):
        client.project("other")
    with pytest.raises(NotFound):
        client.project("missing")
    with pytest.raises(NotFound):
        client.project("../../etc/passwd")


def test_cache_saves_requests_and_survives_damage(
    index: FakeIndex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index_module, "DEFAULT_INDEX", index.url)
    client = Client(cache_dir=tmp_path / "cache")
    index.add("p", "1.0", {})
    client.project("p")
    client.project("p")
    assert len(index.requests) == 1
    for file in (tmp_path / "cache").rglob("*.json"):
        file.write_text("{ broken")
    assert client.project("p").files


def test_unusable_cache_folder_is_ignored(index: FakeIndex, tmp_path: Path) -> None:
    index.add("p", "1.0", {})
    blocked = tmp_path / "file"
    blocked.write_text("")
    assert Client(index.url, cache_dir=blocked / "cache").project("p").files


def test_credentials_go_to_the_index_host_only(
    index: FakeIndex, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    index.add("p", "1.0", {"p.py": "x = 1"})
    index.password = "Basic " + base64.b64encode(b"user:s3cr3t").decode()
    url = index.url.replace("http://", "http://user:s3cr3t@")
    client = Client(url, cache_dir=tmp_path / "cache")
    assert "s3cr3t" not in client.index_url
    assert only_archive(client, "p").read("p.py") == b"x = 1"
    # "localhost" is another host name for the same server, so the header must be dropped.
    index.password = None
    index.requests.clear()
    index.redirect = index.url.replace("127.0.0.1", "localhost") + "/p/"
    client = Client(url)
    ((_, (file, *_)),) = client.project("p").files.items()
    client.fetch(file.url)
    assert "Authorization" in index.requests[-2][1]
    assert "Authorization" not in index.requests[-1][1]
    assert not any(b"s3cr3t" in f.read_bytes() for f in tmp_path.rglob("*.json"))


def test_wrong_password_message_has_no_secret(index: FakeIndex) -> None:
    index.password = "Basic other"
    client = Client(index.url.replace("http://", "http://user:s3cr3t@"))
    with pytest.raises(IndexProblem, match="refused access") as caught:
        client.project("p")
    assert "s3cr3t" not in str(caught.value)


@pytest.mark.parametrize("target", ["file:///etc/passwd", "ftp://127.0.0.1/x"])
def test_unsafe_redirects_and_urls(index: FakeIndex, client: Client, target: str) -> None:
    index.redirect = target
    with pytest.raises(IndexProblem):
        client.fetch(index.url.replace("/simple", "/files/x"))
    with pytest.raises(IndexProblem):
        client.fetch(target)
    with pytest.raises(IndexProblem):
        Client(target)


# -- Hostile archives ----------------------------------------------------------


def test_damaged_archives(index: FakeIndex, client: Client) -> None:
    good = wheel({"p.py": "x = 1" * 1000})
    broken = good.replace(good[40:60], b"\0" * 20)
    for name, body in {"a": b"", "b": b"not a zip", "c": good[:-30], "d": broken}.items():
        index.add_file(name, f"{name}-1.0-py3-none-any.whl", body)
        with pytest.raises(IndexProblem):
            archive = only_archive(client, name)
            archive.names()
            assert archive.read("p.py") is None
            raise IndexProblem
    index.add_file("t", "t-1.0.tar.gz", gzip.compress(b"nope" * 500))
    with pytest.raises(IndexProblem):
        only_archive(client, "t").names()


def test_zip_that_lies_about_its_size(index: FakeIndex, client: Client) -> None:
    body = bytearray(wheel({"p.py": "\0" * 30_000_000}))
    real = (30_000_000).to_bytes(4, "little")
    lie = (10).to_bytes(4, "little")
    index.add_file("p", "p-1.0-py3-none-any.whl", bytes(body.replace(real, lie)))
    archive = only_archive(client, "p")
    try:
        data = archive.read("p.py")
    except IndexProblem:
        return
    assert data is None or len(data) <= 10


def test_unlimited_compression_methods_are_not_opened(index: FakeIndex, client: Client) -> None:
    index.add_file("p", "p-1.0-py3-none-any.whl", wheel({"p.py": "x = 1"}, zipfile.ZIP_LZMA))
    assert only_archive(client, "p").read("p.py") is None


def test_tar_bombs(index: FakeIndex, client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(index_module, "UNPACK_LIMIT", 1_000_000)
    index.add_file("a", "a-1.0.tar.gz", sdist("a-1.0", {"a.py": " " * 2_000_000}))
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.PAX_FORMAT) as archive:
        info = tarfile.TarInfo("b-1.0/b.py")
        info.pax_headers = {"comment": "x" * 3_000_000}
        archive.addfile(info)
    index.add_file("b", "b-1.0.tar.gz", buffer.getvalue())
    for name in ("a", "b"):
        with pytest.raises(IndexProblem):
            only_archive(client, name).names()


def test_file_larger_than_announced(index: FakeIndex, client: Client) -> None:
    index.add_file("p", "p-1.0-py3-none-any.whl", b"x" * 2_000_000, size=10)
    with pytest.raises(IndexProblem, match="more data"):
        only_archive(client, "p").names()


def test_download_that_only_trickles(index: FakeIndex) -> None:
    index.add("p", "1.0", {"p.py": "x = 1"})
    client = Client(index.url, timeout=0.5)
    archive = only_archive(client, "p")
    index.drip = 0.05
    start = time.monotonic()
    with pytest.raises(IndexProblem, match="too slowly"):
        archive.names()
    assert time.monotonic() - start < 3


def test_connection_that_ends_early(index: FakeIndex, client: Client) -> None:
    index.add("p", "1.0", {"p.py": "x = 1"})
    archive = only_archive(client, "p")
    index.cut = 20
    with pytest.raises(IndexProblem):
        archive.names()


def test_unreadable_page(index: FakeIndex, client: Client) -> None:
    index.pages["p"] = [{"no": "filename"}]
    with pytest.raises(IndexProblem, match="unreadable"):
        client.project("p")


def test_compressed_listing(index: FakeIndex, client: Client) -> None:
    index.history("lib", "lib", {"1.0": ""})
    index.gzip = True
    assert [str(v) for v in client.project("lib").versions(None)] == ["1.0"]


def test_compression_bomb(
    index: FakeIndex, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    index.pages["lib"] = [{"filename": "x" * 100_000, "url": "/x"}]
    index.gzip = True
    monkeypatch.setattr("lastgood.index.PAGE_LIMIT", 10_000)
    with pytest.raises(IndexProblem, match="more data than expected"):
        client.project("lib")


@pytest.mark.parametrize(
    ("filename", "project", "version"),
    [
        ("thrift-0.14.0-2.tar.gz", "thrift", "0.14.0.post2"),
        ("selenium-2.0-dev-9429.tar.gz", "selenium", "2.0.dev9429"),
        ("Zope.Event-4.0.zip", "zope-event", "4.0"),
        ("my-lib-2-1.0.tar.gz", "my-lib-2", "1.0"),
        ("other-1.0.tar.gz", "lib", None),
        ("lib-latest.tar.gz", "lib", None),
        ("other-1.0-py3-none-any.whl", "lib", None),
    ],
)
def test_versions_come_from_file_names_like_in_pip(filename, project, version):
    row = dict.fromkeys(("url", "digest"), "") | {"filename": filename}
    row |= dict.fromkeys(("size", "python", "uploaded")) | {"yanked": False, "metadata": False}
    file = _release_file(row, project)
    assert (file and file.version) == (Version(version) if version else None)


def test_betas_count_when_there_is_nothing_else(index: FakeIndex) -> None:
    index.history("lib", "lib", {"1.0b1": "x = 1", "1.0b2": "x = 1"})
    project = Client(index.url, cache_dir=None).project("lib")
    assert [str(v) for v in project.versions(None)] == ["1.0b1", "1.0b2"]


def test_a_hanging_connection_is_replaced_early() -> None:
    calls = 0

    class Hangs(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                time.sleep(3)
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: object) -> None: ...

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Hangs) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/"
        start = time.monotonic()
        assert Client(url, timeout=2).fetch(url)[2] == b"ok"
        assert time.monotonic() - start < 1.8
        server.shutdown()


def test_small_neighbours_are_read_in_few_requests(index: FakeIndex, client: Client) -> None:
    noise = "".join(random.Random(1).choices("abcdefghij", k=6000))
    files = {f"pkg/m{n:03}.py": f"x{n} = '{noise}'" for n in range(200)}
    index.add("pkg", "1.0", {**files, "pkg/zz_data.bin": noise * 400})
    project = client.project("pkg")
    archive = client.archive(project.files[Version("1.0")][0])
    before = client.requests
    for name in files:
        assert archive.read(name) == files[name].encode()
    assert client.requests - before < 15


def test_the_list_of_releases_is_remembered(index: FakeIndex, tmp_path: Path) -> None:
    index.add("pkg", "1.0", {"pkg.py": ""})
    client = Client(index.url, cache_dir=None)
    assert client.project("pkg") is client.project("Pkg")
    assert client.requests == 1


def test_a_large_package_is_read_in_pieces(
    index: FakeIndex, client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(index_module, "PIECE", 300_000)
    noise = "".join(random.Random(2).choices("abcdefghij", k=60_000))
    files = {f"pkg/m{n:02}.py": f"x{n} = '{noise}'" for n in range(60)}
    index.add("pkg", "1.0", files)
    archive = only_archive(client, "pkg")
    archive.read("pkg/m00.py")
    index.requests.clear()
    found = archive.sources("pkg/")
    assert found is not None
    assert {name: data.decode() for name, data in found} == files
    ranges = [headers["Range"][6:].split("-") for _, headers in index.requests]
    sizes = [int(end) - int(start) + 1 for start, end in ranges]
    assert max(sizes) <= 300_000
    ((_, blob),) = index.blobs.items()
    assert sum(sizes) < len(blob) * 1.05  # nothing is downloaded twice
