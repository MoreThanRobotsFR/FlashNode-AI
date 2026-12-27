"""Garde-fous de déploiement : ces réglages ne doivent pas disparaître par inadvertance."""

import re

import pytest
import yaml

from conftest import BACKEND

PROJECT = BACKEND.parent
pytestmark = pytest.mark.skipif(not (PROJECT / "docker-compose.yml").exists(), reason="dépôt incomplet")


def service(name):
    return yaml.safe_load((PROJECT / name).read_text())["services"]["flashnode-ai"]


def test_compose_is_unprivileged_and_local():
    base = service("docker-compose.yml")
    assert all(port.startswith("127.0.0.1:") for port in base["ports"])
    assert base["cap_drop"] == ["ALL"] and base["read_only"] is True
    assert "no-new-privileges:true" in base["security_opt"]
    assert base["environment"]["GPIO_BACKEND"] == "mock"
    assert "devices" not in base
    for config in (base, service("docker-compose.hardware.yml")):
        assert not {"privileged", "network_mode", "cap_add", "ports"} & (config.keys() - ({"ports"} if config is base else set()))


def test_images_are_pinned_and_not_root():
    dockerfile = (PROJECT / "docker" / "Dockerfile.aarch64").read_text()
    sources = re.findall(r"^FROM (\S+)", dockerfile, re.M)
    assert sources and all(re.search(r"@sha256:[0-9a-f]{64}$", source) for source in sources)
    assert re.findall(r"^USER (\S+)", dockerfile, re.M) == ["flashnode"]
    assert "--require-hashes" in dockerfile


def test_service_is_not_root():
    unit = (PROJECT / "scripts" / "flashnode.service").read_text()
    assert "User=flashnode" in unit and "NoNewPrivileges=true" in unit and "0.0.0.0" not in unit


def test_requirements_are_locked():
    lock = (BACKEND / "requirements.txt").read_text()
    for line in re.findall(r"^[a-z0-9].*$", lock, re.M | re.I):
        assert re.match(r"[\w.\[\]-]+==\S+", line), line
    assert lock.count("--hash=sha256:") >= len(re.findall(r"^\S+==", lock, re.M))
