"""Téléchargement testé contre un vrai serveur TLS local, avec une fausse résolution DNS."""

import asyncio
import http.server
import ssl
import threading

import pytest
import trustme

import core.safe_fetch as safe_fetch
from core.safe_fetch import FetchError, fetch_firmware
from security import FirmwareTooLarge, SecurityError

HOSTS = ("firmware.test", "cdn.test")


class Handler(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        Handler.seen.append((self.headers["Host"], self.path))
        location, body = None, b"FIRMWARE"
        content_type = "application/octet-stream"
        if self.path == "/html.bin":
            content_type = "text/html"
        elif self.path == "/gzip.bin":
            pass
        elif self.path.startswith("/to/"):
            location = {"cdn": "https://cdn.test/ok.bin", "private": "https://internal.test/ok.bin",
                        "http": "http://cdn.test/ok.bin", "loop": "/to/loop"}[self.path[4:]]
        elif self.path == "/500.bin":
            self.send_error(500)
            return
        self.send_response(302 if location else 200)
        if location:
            self.send_header("Location", location)
        if self.path == "/gzip.bin":
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def fetch():
    """`fetch(url)` avec un serveur local que seul le test considère comme public."""
    ca = trustme.CA()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert(*HOSTS).configure_cert(context)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client_context = ssl.create_default_context()
    ca.configure_trust(client_context)
    Handler.seen.clear()

    def call(url, hosts=HOSTS, max_bytes=100, **options):
        options = {"resolver": lambda h: ["127.0.0.1"], "blocked": lambda ip: False,
                   "ssl_context": client_context, "connect_port": server.server_port, **options}
        return asyncio.run(fetch_firmware(url, hosts, max_bytes, **options))
    yield call
    server.shutdown()
    server.server_close()


def test_download_uses_the_checked_address_and_the_real_host_name(fetch):
    assert fetch("https://firmware.test/ok.bin?v=1") == b"FIRMWARE"
    assert Handler.seen == [("firmware.test", "/ok.bin?v=1")]


def test_each_name_is_resolved_only_once(fetch):
    """DNS rebinding : la seconde réponse, malveillante, n'est jamais demandée."""
    answers = [["127.0.0.1"], ["10.0.0.1"]]
    assert fetch("https://firmware.test/ok.bin", resolver=lambda h: answers.pop(0)) == b"FIRMWARE"
    assert len(answers) == 1


def test_certificate_is_checked_against_the_host_name(fetch):
    with pytest.raises(FetchError):
        fetch("https://other.test/ok.bin", hosts=("other.test",))


@pytest.mark.parametrize("url", [
    "http://firmware.test/ok.bin", "https://evil.test/ok.bin", "https://user:pw@firmware.test/ok.bin",
    "https://firmware.test:8443/ok.bin", "https://firmware.test@evil.test/ok.bin", "https://127.0.0.1/ok.bin",
    "ftp://firmware.test/ok.bin", "https://firmware.test:abc/", "https://[::1", "",
])
def test_refused_url_never_reaches_the_network(fetch, url):
    with pytest.raises(SecurityError):
        fetch(url)
    assert Handler.seen == []


@pytest.mark.parametrize("addresses", [["127.0.0.1"], ["10.0.0.1"], ["1.1.1.1", "169.254.169.254"], ["fd00::1"], []])
def test_allowed_name_with_a_private_address(fetch, addresses):
    from security import is_blocked_ip
    with pytest.raises(SecurityError):
        fetch("https://firmware.test/ok.bin", resolver=lambda h: addresses, blocked=is_blocked_ip)
    assert Handler.seen == []


def test_redirects_are_checked_again(fetch):
    assert fetch("https://firmware.test/to/cdn") == b"FIRMWARE"
    for path in ("private", "http", "loop"):
        with pytest.raises(SecurityError):
            fetch(f"https://firmware.test/to/{path}")

    def resolver(host):
        return ["10.0.0.1"] if host == "cdn.test" else ["127.0.0.1"]
    with pytest.raises(SecurityError):
        fetch("https://firmware.test/to/cdn", resolver=resolver, blocked=lambda ip: ip.startswith("10."))


def test_limits(fetch, monkeypatch):
    with pytest.raises(FirmwareTooLarge):
        fetch("https://firmware.test/ok.bin", max_bytes=7)
    for path in ("html", "gzip"):
        with pytest.raises(SecurityError):
            fetch(f"https://firmware.test/{path}.bin")
    with pytest.raises(FetchError):
        fetch("https://firmware.test/500.bin")
    monkeypatch.setattr(safe_fetch, "TIMEOUT_S", 0)
    with pytest.raises(FetchError):
        fetch("https://firmware.test/ok.bin")


def test_disabled_by_default(fetch):
    with pytest.raises(SecurityError):
        fetch("https://firmware.test/ok.bin", hosts=())
