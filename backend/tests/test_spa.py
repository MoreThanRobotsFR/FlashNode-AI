"""Le serveur de l'interface web ne doit lire que son propre répertoire."""

import http.client
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest

from conftest import BACKEND


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    """Vrai serveur : un client de test normaliserait les chemins malveillants."""
    root = tmp_path_factory.mktemp("app")
    shutil.copytree(BACKEND, root / "backend", ignore=shutil.ignore_patterns("tests", "__pycache__"))
    shutil.copytree(BACKEND.parent / "config", root / "config")
    (root / "frontend_dist" / "assets").mkdir(parents=True)
    (root / "frontend_dist" / "index.html").write_text("INDEX")
    (root / "frontend_dist" / "icons.svg").write_text("ICONS")
    (root / "secret.txt").write_text("SECRET")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # Lancé depuis la racine du projet, comme Docker et systemd.
    process = subprocess.Popen([sys.executable, "backend/main.py"], cwd=root,
                               env=dict(os.environ, FLASHNODE_PORT=str(port)),
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def get(path):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", path)
        return connection.getresponse().read().decode()
    try:
        for _ in range(150):
            try:
                get("/healthz")
                break
            except OSError:
                time.sleep(0.2)
        yield get
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_public_files(server):
    assert server("/") == "INDEX"
    assert server("/icons.svg") == "ICONS"
    assert server("/some/vue/route") == "INDEX"


@pytest.mark.parametrize("path", ["/..%2fsecret.txt", "/%2e%2e/secret.txt", "//etc/hostname", "/%2fetc/hostname",
                                  "/assets/..%2f..%2fsecret.txt", "/" + "..%2f" * 12 + "etc/hostname"])
def test_traversal(server, path):
    body = server(path)
    assert body == "INDEX" or "Not Found" in body
