"""Native launcher policy and loopback transport tests. No GUI or release preferences are opened."""

import fcntl
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from kbiosuite.version import MINIMUM_MACOS

ROOT = Path(__file__).resolve().parents[2]
SWIFT = ROOT / "apps/kbiosuite-macos"
pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="needs the macOS Swift toolchain"
)


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    work = tmp_path_factory.mktemp("update-native")
    binary = work / "update-harness"
    subprocess.run(
        ["swiftc", "-parse-as-library", "-D", "UPDATE_NOTICE_TESTS", "-target",
         f"arm64-apple-macos{MINIMUM_MACOS}", "-module-cache-path", str(work / "modules"),
         str(SWIFT / "UpdateFeed.swift"), str(SWIFT / "UpdateNotice.swift"),
         str(Path(__file__).with_name("UpdateNoticeHarness.swift")), "-o", str(binary)],
        check=True,
    )
    return binary


@pytest.fixture
def isolated(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return {"HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(tmp_path),
            "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}


@pytest.fixture
def feed(tmp_path):
    path = tmp_path / "appcast.xml"
    path.write_text("""<?xml version='1.0' encoding='utf-8'?>
<rss version="2.0" xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle">
<channel><title>KBioSuite</title><link>https://github.com/chasekayrouz/KBioSuite/releases</link>
<description>KBioSuite releases</description><item><title>KBioSuite 1.1.0</title>
<link>https://github.com/chasekayrouz/KBioSuite/releases/tag/v1.1.0</link>
<sparkle:shortVersionString>1.1.0</sparkle:shortVersionString><sparkle:version>10</sparkle:version>
<sparkle:minimumSystemVersion>26.1</sparkle:minimumSystemVersion></item></channel></rss>
""")
    return path


def run(harness, isolated, *args):
    result = subprocess.run([harness, *args], env=isolated, capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.parametrize("mode", ["eligibility", "transport"])
def test_release_gate_and_transport_policy(harness, isolated, mode):
    run(harness, isolated, mode)


def test_reads_publisher_xml(harness, isolated, tmp_path):
    publisher = pytest.importorskip("release_feed", reason="private release writer omitted from public source")
    feed = tmp_path / "publisher.xml"
    feed.write_bytes(publisher.Notice("1.1.0", 10, "26.1").xml())
    assert run(harness, isolated, "parse", feed) == (
        "10 1.1.0 26.1 https://github.com/chasekayrouz/KBioSuite/releases/tag/v1.1.0"
    )


def test_rejects_unsafe_or_ambiguous_appcast(harness, isolated, feed, tmp_path):
    xml = feed.read_text()
    item = xml[xml.index("<item>"):xml.index("</item>") + len("</item>")]
    variants = [
        xml.replace("<rss ", "<!DOCTYPE rss [<!ENTITY external SYSTEM 'file:///absent'>]><rss "),
        xml.replace("<rss ", "<!DOCTYPE rss SYSTEM 'https://invalid.test/a'><rss "),
        xml.replace("<rss ", "<?xml-stylesheet href='https://invalid.test/a'?><rss "),
        xml.replace('version="2.0"', 'version="2.0" xml:base="https://invalid.test"'),
        xml.replace("http://www.andymatuschak.org", "https://invalid.test"),
        xml.replace("<item>", "<item><sparkle:version>10</sparkle:version>"),
        xml.replace("<item>", "<item><enclosure url='https://invalid.test/a'/>"),
        xml.replace("<item>", "<item><enclosure/>"),
        xml.replace("<item>", "<item><sparkle:releaseNotesLink>https://invalid.test</sparkle:releaseNotesLink>"),
        xml.replace("</channel>", item + "</channel>"),
        xml.replace(item, ""), xml.replace(item, "<wrapper>" + item + "</wrapper>"),
        xml.replace("<sparkle:version>10", "<sparkle:version><n>10</n>"),
        xml.replace("<item>", "<item>stray text"),
        xml.replace("releases/tag/v1.1.0</link>", "releases/latest</link>"),
        xml.replace("releases</link>", "issues</link>"),
        xml.replace("tag/v1.1.0</link>", "tag/v1.1.1</link>"),
        xml.replace("tag/v1.1.0</link>", "tag/v1.1.0?other</link>"),
        xml.replace("encoding='utf-8'", "encoding='ISO-8859-1'"),
        xml.replace("</channel>", "</channel><channel/>"),
        xml + "<rss/>", xml + "\0", xml + " " * 32768,
        "<rss", "",
        *(xml.replace(">10<", f">{v}<") for v in ["", "0", "01", "-1", "10.0", "１", "9223372036854775808"]),
        *(xml.replace("1.1.0", v) for v in ["01.1.0", "1.1", "1.1.0-rc", "1.1.0/other", "9" * 40 + ".0.0"]),
        *(xml.replace(">26.1<", f">{v}<") for v in ["", "26.", "26.1.1.1", "26.-1"]),
    ]
    files = []
    for index, contents in enumerate(variants):
        assert contents != xml
        path = tmp_path / f"invalid-{index}.xml"
        path.write_bytes(contents.encode())
        files.append(path)
    other = tmp_path / "not-utf8.xml"
    other.write_bytes(b"\xff\xfe" + xml.encode("utf-16-le"))
    run(harness, isolated, "reject", *files, other)


@pytest.mark.parametrize("mode", ["model", "timer", "cancellation", "joining"])
def test_notice_behavior(harness, isolated, tmp_path, feed, mode):
    run(harness, isolated, mode, tmp_path / "settings", feed)


def test_unreadable_preferences_fail_closed(harness, isolated, tmp_path, feed):
    store = tmp_path / "settings"
    store.mkdir()
    (store / "updates.plist").write_bytes(b"invalid plist")
    run(harness, isolated, "damaged", store, feed)


def test_concurrent_launchers_claim_one_request(harness, isolated, tmp_path, feed):
    store = tmp_path / "settings"
    run(harness, isolated, "init-race", store, feed)
    start = tmp_path / "start"
    processes = []
    try:
        for i in range(6):
            ready = tmp_path / f"ready-{i}"
            process = subprocess.Popen([harness, "worker", store, feed, ready, start], env=isolated,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            processes.append((process, ready))
        deadline = time.monotonic() + 15
        while not all(ready.exists() for _, ready in processes):
            assert time.monotonic() < deadline and all(p.poll() is None for p, _ in processes)
            time.sleep(0.01)
        start.touch()
        calls = []
        for process, _ in processes:
            stdout, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stderr
            calls.append(int(stdout))
        assert sum(calls) == 1
        assert run(harness, isolated, "worker", store, feed, tmp_path / "again", start) == "0"
    finally:
        for process, _ in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


def test_busy_lock_blocks_automatic_but_keeps_manual_available(harness, isolated, tmp_path, feed):
    store = tmp_path / "settings"
    run(harness, isolated, "init-race", store, feed)
    with (store / "updates.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        run(harness, isolated, "busy", store, feed)


def test_urlsession_on_loopback(harness, isolated):
    requests = []

    class Responder(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, {key.lower(): value for key, value in self.headers.items()}))
            if self.path in ("/redirect", "/follow"):
                self.send_response(302)
                location = "/ok" if self.path == "/follow" else f"http://localhost:{self.server.server_port}/forbidden"
                self.send_header("Location", location)
            elif self.path == "/auth":
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="fixture"')
            elif self.path == "/error":
                self.send_response(503)
            else:
                self.send_response(200)
            self.send_header("Set-Cookie", "fixture=secret")
            if self.path == "/large-known":
                self.send_header("Content-Length", "40000")
            self.end_headers()
            if self.path == "/ok":
                self.wfile.write(b"hello")
            if self.path == "/large-known":
                self.wfile.write(b"x" * 40000)
            if self.path == "/large-stream":
                self.wfile.write(b"x" * 33000)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Responder) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for path, expected in [("/ok", "bytes 5"), ("/large-known", "invalid"), ("/large-stream", "invalid"),
                                   ("/follow", "bytes 5"), ("/redirect", "failed"), ("/auth", "failed"), ("/error", "failed")]:
                assert run(harness, isolated, "fetch", f"http://127.0.0.1:{server.server_port}{path}") == expected, path
        finally:
            server.shutdown()
            thread.join()
    assert [path for path, _ in requests] == [
        "/ok", "/large-known", "/large-stream", "/follow", "/ok", "/redirect", "/auth", "/error"
    ]
    for _, headers in requests:
        assert headers["user-agent"] == "KBioSuite/1.2.3"
        assert headers["accept"] == "application/xml"
        assert headers["accept-language"] == "*"
        assert headers["accept-encoding"] == "identity"
        assert not {"authorization", "proxy-authorization", "cookie", "referer"} & headers.keys()
