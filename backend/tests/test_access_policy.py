"""Règles d'accès, sans serveur."""

import pytest

from access_policy import AccessPolicy, FailureLimiter, bearer_key, is_local_host_header, websocket_key

KEY = "k" * 40
LOCAL = "127.0.0.1:8000"


def status(policy, host=LOCAL, origins=(), key=None, client="10.0.0.1"):
    refusal = policy.check(client=client, hosts=[host] if isinstance(host, str) else host, origins=list(origins), key=key)
    return refusal.status if refusal else 200


def test_with_a_key():
    policy = AccessPolicy(KEY)
    assert status(policy, key=KEY) == status(policy, host="192.168.1.42:8000", key=KEY) == 200
    for key in (None, "", "x", KEY + "k", KEY[:-1], KEY.upper()):
        assert status(policy, key=key) == 401


@pytest.mark.parametrize("host, local", [
    ("127.0.0.1:8000", True), ("localhost", True), ("LOCALHOST:9000", True), ("[::1]:8000", True),
    ("evil.example", False), ("127.0.0.1.evil.example", False), ("192.168.1.42:8000", False),
    ("evil.example@127.0.0.1", False), ("", False), ("[", False),
])
def test_without_a_key_only_a_local_name_is_accepted(host, local):
    """DNS rebinding : le nom reste celui du site malveillant, même s'il mène à 127.0.0.1."""
    assert is_local_host_header(host) is local
    assert (status(AccessPolicy(None), host=host) == 200) is local


def test_ambiguous_headers():
    assert status(AccessPolicy(None), host=[]) == 421
    assert status(AccessPolicy(KEY), host=[LOCAL, LOCAL], key=KEY) == 421
    assert status(AccessPolicy(KEY), origins=[f"http://{LOCAL}"] * 2, key=KEY) == 403
    assert bearer_key([f"Bearer {KEY}", f"Bearer {KEY}"]) is None


@pytest.mark.parametrize("key", [None, KEY])
@pytest.mark.parametrize("origin, allowed", [
    ("http://127.0.0.1:8000", True), ("https://127.0.0.1:8000", True), ("https://ui.example", True),
    ("http://127.0.0.1:3000", False), ("http://localhost:8000", False), ("https://evil.example", False),
    ("https://ui.example.evil.example", False), ("http://ui.example", False), ("null", False), ("", False),
    ("http://evil.example/127.0.0.1:8000", False), ("file://127.0.0.1:8000", False),
])
def test_origins(key, origin, allowed):
    policy = AccessPolicy(key, ("https://ui.example",))
    assert status(policy, origins=[origin], key=key) == (200 if allowed else 403)


def test_key_extraction():
    assert bearer_key([f"bearer {KEY}"]) == KEY
    for header in ([], ["Bearer "], ["Bearer"], [KEY], [f"Basic {KEY}"]):
        assert bearer_key(header) is None
    assert websocket_key(["flashnode", f"flashnode.key.{KEY}"]) == KEY
    for protocols in ([], ["flashnode"], ["flashnode.key."], ["flashnode.key.a", "flashnode.key.b"]):
        assert websocket_key(protocols) is None


def test_limiter():
    now = [0.0]
    policy = AccessPolicy(KEY, limiter=FailureLimiter(max_failures=3, window_s=60, clock=lambda: now[0]))
    # Une clé absente n'est pas une tentative.
    assert [status(policy) for _ in range(5)] == [401] * 5
    assert [status(policy, key="bad") for _ in range(4)] == [401, 401, 401, 429]
    assert status(policy, key=KEY) == 429
    assert policy.check(client="10.0.0.1", hosts=[LOCAL], origins=[], key="bad").retry_after == 61
    assert status(policy, key=KEY, client="10.0.0.2") == 200
    now[0] = 60.0
    assert status(policy, key=KEY) == 200
    # La fenêtre repart de zéro.
    assert [status(policy, key="bad") for _ in range(4)] == [401, 401, 401, 429]


def test_limiter_groups_ipv6_and_stays_bounded():
    limiter = FailureLimiter(max_failures=2, max_clients=10)
    limiter.record("2001:db8::1")
    limiter.record("2001:db8::ffff:2")
    assert limiter.retry_after("2001:db8::3") and not limiter.retry_after("2001:db8:0:1::3")
    for i in range(100):
        limiter.record(f"10.0.0.{i}")
    assert len(limiter._failures) == 10
