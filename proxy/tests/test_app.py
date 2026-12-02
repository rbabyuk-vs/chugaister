"""Tests for the proxy's authentication and rate limits."""

import hashlib
from types import SimpleNamespace

import pytest

import app as proxy


KEYS = {"alice": "alice-secret-key", "bob": "bob-secret-key"}


class FakeSecretClient:
  def __init__(self):
    self.calls = 0

  def access_secret_version(self, request):
    self.calls += 1
    student_id = request["name"].split("/secrets/student-key-")[1].split("/")[0]
    if student_id not in KEYS:
      raise LookupError("secret not found")
    key_hash = hashlib.sha256(KEYS[student_id].encode("utf-8")).hexdigest()
    return SimpleNamespace(payload=SimpleNamespace(data=key_hash.encode("ascii")))


class FakeUpstream:
  def __init__(self):
    self.urls = []

  def get(self, url, headers, timeout):
    self.urls.append(url)
    return SimpleNamespace(
      status_code=200,
      headers={},
      json=lambda: {"alerts": [], "status": "N"},
    )


class Clock:
  def __init__(self):
    self.now = 1000.0

  def __call__(self):
    return self.now


@pytest.fixture
def env(monkeypatch):
  for state in (
    proxy._student_key_hashes,
    proxy._student_requests,
    proxy._failed_auth_requests,
    proxy._upstream_requests,
    proxy._student_upstream_requests,
    proxy._alert_caches,
  ):
    state.clear()
  secrets = FakeSecretClient()
  upstream = FakeUpstream()
  clock = Clock()
  monkeypatch.setattr(proxy, "secret_client", secrets)
  monkeypatch.setattr(proxy.requests, "get", upstream.get)
  monkeypatch.setattr(proxy.time, "monotonic", clock)
  monkeypatch.setenv("ALERTS_API_TOKEN", "test-token")
  return SimpleNamespace(
    client=proxy.app.test_client(), secrets=secrets, upstream=upstream, clock=clock,
  )


def call(env, path, student="alice", key=None, ip="198.51.100.1"):
  key = KEYS.get(student, "wrong") if key is None else key
  return env.client.get(path, headers={
    "Authorization": f"Bearer {student}.{key}",
    "X-Forwarded-For": ip,
  })


IOT = "/v1/iot/active_air_raid_alerts/{}.json"
ACTIVE = "/v1/alerts/active?oblast_uid=27"


def test_valid_key_works_and_wrong_key_fails(env):
  assert call(env, IOT.format(27)).status_code == 200
  assert call(env, IOT.format(27), key="wrong").status_code == 401


def test_bad_keys_from_one_ip_do_not_block_other_ips(env):
  attacker = "203.0.113.9"
  for _ in range(proxy.FAILED_AUTH_PER_IP_PER_MINUTE):
    assert call(env, IOT.format(27), student="mallory", ip=attacker).status_code == 401
  assert call(env, IOT.format(27), student="mallory", ip=attacker).status_code == 429

  assert call(env, IOT.format(27), student="alice").status_code == 200
  assert call(env, IOT.format(27), student="bob", ip="192.0.2.7").status_code == 200


def test_cached_valid_key_passes_from_a_limited_ip(env):
  shared_ip = "203.0.113.20"
  assert call(env, IOT.format(27), ip=shared_ip).status_code == 200
  for _ in range(proxy.FAILED_AUTH_PER_IP_PER_MINUTE):
    call(env, IOT.format(27), student="mallory", ip=shared_ip)

  assert call(env, IOT.format(27), ip=shared_ip).status_code == 200


def test_limited_ip_makes_no_secret_lookups(env):
  attacker = "203.0.113.9"
  for index in range(proxy.FAILED_AUTH_PER_IP_PER_MINUTE):
    call(env, IOT.format(27), student=f"guess-{index}", ip=attacker)
  lookups = env.secrets.calls

  assert call(env, IOT.format(27), student="new-guess", ip=attacker).status_code == 429
  assert env.secrets.calls == lookups


def test_forged_forwarded_entries_do_not_reset_the_limit(env):
  for index in range(proxy.FAILED_AUTH_PER_IP_PER_MINUTE):
    call(env, IOT.format(27), student="mallory", ip=f"10.0.0.{index}, 203.0.113.9")

  response = call(env, IOT.format(27), student="mallory", ip="10.9.9.9, 203.0.113.9")
  assert response.status_code == 429


def test_ip_limit_ends_after_one_minute(env):
  attacker = "203.0.113.9"
  for _ in range(proxy.FAILED_AUTH_PER_IP_PER_MINUTE):
    call(env, IOT.format(27), student="mallory", ip=attacker)
  env.clock.now += 61

  assert call(env, IOT.format(27), student="mallory", ip=attacker).status_code == 401


def test_one_student_cannot_use_the_whole_upstream_budget(env):
  share = proxy.STUDENT_UPSTREAM_REQUESTS_PER_MINUTE
  for uid in range(100, 100 + share):
    assert call(env, IOT.format(uid)).status_code == 200
  response = call(env, IOT.format(999))
  assert response.status_code == 429
  assert "Retry-After" in response.headers
  assert len(env.upstream.urls) == share

  response = call(env, IOT.format(27), student="bob")
  assert response.status_code == 200
  assert response.headers["X-Proxy-Cache"] == "MISS"
  assert call(env, ACTIVE, student="bob").status_code == 200


def test_student_gets_stale_data_after_using_own_share(env):
  share = proxy.STUDENT_UPSTREAM_REQUESTS_PER_MINUTE
  for uid in range(100, 100 + share):
    call(env, IOT.format(uid))
  env.clock.now += proxy.CACHE_SECONDS + 1

  response = call(env, IOT.format(100))
  assert response.status_code == 200
  assert response.headers["X-Proxy-Cache"] == "STALE"


def test_student_share_returns_after_one_minute(env):
  share = proxy.STUDENT_UPSTREAM_REQUESTS_PER_MINUTE
  for uid in range(100, 100 + share):
    call(env, IOT.format(uid))
  env.clock.now += 61

  response = call(env, IOT.format(999))
  assert response.status_code == 200
  assert response.headers["X-Proxy-Cache"] == "MISS"
