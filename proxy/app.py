"""A small, authenticated proxy for the alerts.in.ua active-alerts API."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict, defaultdict, deque
from dataclasses import dataclass
from typing import Any

import requests
from flask import Flask, jsonify, make_response, request
from google.cloud import secretmanager


UPSTREAM_ACTIVE_URL = "https://api.alerts.in.ua/v1/alerts/active.json"
UPSTREAM_IOT_URL = "https://api.alerts.in.ua/v2/iot/active_air_raid_alerts/{uid}.json"
PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "")
STUDENT_SECRET_PREFIX = os.environ.get("STUDENT_SECRET_PREFIX", "student-key-")
STUDENT_KEY_CACHE_SECONDS = int(os.environ.get("STUDENT_KEY_CACHE_SECONDS", "60"))
STUDENT_REQUESTS_PER_MINUTE = int(os.environ.get("STUDENT_REQUESTS_PER_MINUTE", "30"))
UPSTREAM_REQUESTS_PER_MINUTE = int(os.environ.get("UPSTREAM_REQUESTS_PER_MINUTE", "8"))
CACHE_SECONDS = int(os.environ.get("CACHE_SECONDS", "10"))
MAX_STALE_SECONDS = int(os.environ.get("MAX_STALE_SECONDS", "300"))
STUDENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

app = Flask(__name__)
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
secret_client = secretmanager.SecretManagerServiceClient()


@dataclass
class AlertCache:
  body: Any
  fetched_at: float
  last_modified: str | None


_student_key_hashes: dict[str, tuple[str, float]] = {}
_student_requests: dict[str, deque[float]] = defaultdict(deque)
_failed_auth_requests: deque[float] = deque()
_upstream_requests: deque[float] = deque()
_alert_caches: OrderedDict[str, AlertCache] = OrderedDict()
_state_lock = threading.RLock()
MAX_CACHED_ENDPOINTS = 64


def _audit(student_id: str, route: str, status: int, cache: str = "none") -> None:
  """Write one JSON activity record to Cloud Logging through stdout."""
  print(json.dumps({
    "severity": "INFO" if status < 400 else "WARNING",
    "event": "student_api_request",
    "student_id": student_id,
    "route": route,
    "status": status,
    "cache": cache,
    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
  }), flush=True)


def _secret_name(student_id: str) -> str:
  if not PROJECT_ID:
    raise RuntimeError("GCP_PROJECT_ID is not set")
  return (
    f"projects/{PROJECT_ID}/secrets/"
    f"{STUDENT_SECRET_PREFIX}{student_id}/versions/latest"
  )


def _get_student_key_hash(student_id: str) -> str | None:
  """Read a student's SHA-256 key hash, with a short per-instance cache."""
  now = time.monotonic()
  with _state_lock:
    cached = _student_key_hashes.get(student_id)
    if cached and cached[1] > now:
      return cached[0] or None

  try:
    response = secret_client.access_secret_version(request={"name": _secret_name(student_id)})
    key_hash = response.payload.data.decode("ascii").strip().lower()
  except Exception:
    # Do not log secret resource errors: they can reveal student IDs or project data.
    with _state_lock:
      _student_key_hashes[student_id] = ("", now + 15)
    return None

  if not re.fullmatch(r"[0-9a-f]{64}", key_hash):
    with _state_lock:
      _student_key_hashes[student_id] = ("", now + 15)
    return None

  with _state_lock:
    _student_key_hashes[student_id] = (key_hash, now + STUDENT_KEY_CACHE_SECONDS)
  return key_hash


def _authenticate() -> str | None:
  authorization = request.headers.get("Authorization", "")
  if not authorization.startswith("Bearer "):
    return None

  credential = authorization[7:].strip()
  student_id, separator, student_key = credential.partition(".")
  if not separator or not STUDENT_ID_PATTERN.fullmatch(student_id) or not student_key:
    return None

  expected_hash = _get_student_key_hash(student_id)
  if expected_hash is None:
    return None

  actual_hash = hashlib.sha256(student_key.encode("utf-8")).hexdigest()
  if not hmac.compare_digest(actual_hash, expected_hash):
    return None
  return student_id


def _authenticated_student() -> tuple[str | None, Any | None]:
  now = time.monotonic()
  limited, retry_after = _auth_rate_limited(now)
  if limited:
    _audit("unknown", request.path, 429)
    response = jsonify({"error": "Too many invalid keys. Retry soon."})
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return None, response

  student_id = _authenticate()
  if student_id is None:
    _auth_rate_limited(now, record_failure=True)
    _audit("unknown", request.path, 401)
    return None, (jsonify({"error": "A valid student key is required."}), 401)
  return student_id, None


def _parse_region_uid(value: str) -> int | None:
  if not re.fullmatch(r"[0-9]{1,6}", value):
    return None
  uid = int(value)
  return uid if 1 <= uid <= 999999 else None


def _student_rate_limited(student_id: str, now: float) -> tuple[bool, int]:
  with _state_lock:
    calls = _student_requests[student_id]
    while calls and now - calls[0] >= 60:
      calls.popleft()
    if len(calls) >= STUDENT_REQUESTS_PER_MINUTE:
      return True, max(1, int(60 - (now - calls[0])))
    calls.append(now)
    return False, 0


def _auth_rate_limited(now: float, record_failure: bool = False) -> tuple[bool, int]:
  """Limit failed-key checks without limiting valid student requests."""
  with _state_lock:
    while _failed_auth_requests and now - _failed_auth_requests[0] >= 60:
      _failed_auth_requests.popleft()
    if len(_failed_auth_requests) >= 30:
      return True, max(1, int(60 - (now - _failed_auth_requests[0])))
    if record_failure:
      _failed_auth_requests.append(now)
    return False, 0


def _serve_cached(cache: AlertCache, cache_status: str):
  response = make_response(jsonify(cache.body), 200)
  response.headers["X-Proxy-Cache"] = cache_status
  response.headers["Cache-Control"] = "no-store"
  return response


def _filter_alerts(response, oblast_uid: int):
  if response.status_code != 200:
    return response

  payload = response.get_json(silent=True)
  alerts = payload.get("alerts") if isinstance(payload, dict) else None
  if not isinstance(alerts, list):
    error_response = jsonify({"error": "The alert service returned an unexpected response."})
    error_response.status_code = 502
    return error_response

  filtered_payload = dict(payload)
  filtered_payload["alerts"] = [
    alert for alert in alerts
    if isinstance(alert, dict)
    and str(alert.get("location_oblast_uid")) == str(oblast_uid)
  ]
  filtered = make_response(jsonify(filtered_payload), 200)
  for header in ("X-Proxy-Cache", "Cache-Control"):
    if header in response.headers:
      filtered.headers[header] = response.headers[header]
  return filtered


def _fetch_upstream(cache_key: str, upstream_url: str):
  """Return cached data or make one rate-limited upstream request."""
  now = time.monotonic()
  with _state_lock:
    cache = _alert_caches.get(cache_key)
    if cache and now - cache.fetched_at < CACHE_SECONDS:
      _alert_caches.move_to_end(cache_key)
      return _serve_cached(cache, "HIT"), "HIT"

    while _upstream_requests and now - _upstream_requests[0] >= 60:
      _upstream_requests.popleft()

    if len(_upstream_requests) >= UPSTREAM_REQUESTS_PER_MINUTE:
      if cache and now - cache.fetched_at <= MAX_STALE_SECONDS:
        return _serve_cached(cache, "STALE"), "STALE"
      response = jsonify({"error": "Upstream request limit reached. Retry soon."})
      response.status_code = 503
      response.headers["Retry-After"] = "10"
      return response, "none"

    _upstream_requests.append(now)
    token = os.environ.get("ALERTS_API_TOKEN", "")
    if not token:
      logging.error("The alerts API token is not configured")
      response = jsonify({"error": "Proxy is not configured."})
      response.status_code = 503
      return response, "none"

    headers = {"Authorization": f"Bearer {token}"}
    if cache and cache.last_modified:
      headers["If-Modified-Since"] = cache.last_modified

    try:
      upstream = requests.get(upstream_url, headers=headers, timeout=(3.05, 8))
    except requests.RequestException:
      if cache and now - cache.fetched_at <= MAX_STALE_SECONDS:
        return _serve_cached(cache, "STALE"), "STALE"
      response = jsonify({"error": "The alert service is not available."})
      response.status_code = 502
      return response, "none"

    if upstream.status_code == 304 and cache:
      cache.fetched_at = now
      _alert_caches.move_to_end(cache_key)
      return _serve_cached(cache, "REVALIDATED"), "REVALIDATED"

    if upstream.status_code != 200:
      if cache and now - cache.fetched_at <= MAX_STALE_SECONDS:
        return _serve_cached(cache, "STALE"), "STALE"
      status = 503 if upstream.status_code == 429 else 502
      response = jsonify({"error": "The alert service returned an error."})
      response.status_code = status
      if upstream.status_code == 429:
        response.headers["Retry-After"] = upstream.headers.get("Retry-After", "10")
      return response, "none"

    try:
      body = upstream.json()
    except ValueError:
      response = jsonify({"error": "The alert service returned invalid data."})
      response.status_code = 502
      return response, "none"

    new_cache = AlertCache(
      body=body,
      fetched_at=now,
      last_modified=upstream.headers.get("Last-Modified"),
    )
    _alert_caches[cache_key] = new_cache
    _alert_caches.move_to_end(cache_key)
    while len(_alert_caches) > MAX_CACHED_ENDPOINTS:
      _alert_caches.popitem(last=False)
    return _serve_cached(new_cache, "MISS"), "MISS"


@app.get("/healthz")
def healthz():
  return jsonify({"status": "ok"})


@app.get("/v1/alerts/active")
def active_alerts():
  student_id, error_response = _authenticated_student()
  if error_response:
    return error_response

  raw_uid = request.args.get("oblast_uid")
  oblast_uid = _parse_region_uid(raw_uid) if raw_uid is not None else None
  if oblast_uid is None:
    _audit(student_id, request.path, 400)
    return jsonify({
      "error": "A valid oblast_uid query parameter is required.",
      "example": "/v1/alerts/active?oblast_uid=27",
    }), 400

  limited, retry_after = _student_rate_limited(student_id, time.monotonic())
  if limited:
    _audit(student_id, request.path, 429)
    response = jsonify({"error": "Student request limit reached."})
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response

  response, cache_status = _fetch_upstream("active", UPSTREAM_ACTIVE_URL)
  response = _filter_alerts(response, oblast_uid)
  _audit(student_id, request.path, response.status_code, cache_status)
  return response


@app.get("/v1/iot/active_air_raid_alerts/<int:uid>.json")
def iot_alert_status(uid: int):
  student_id, error_response = _authenticated_student()
  if error_response:
    return error_response

  if _parse_region_uid(str(uid)) is None:
    _audit(student_id, request.path, 400)
    return jsonify({"error": "A valid region UID is required."}), 400

  limited, retry_after = _student_rate_limited(student_id, time.monotonic())
  if limited:
    _audit(student_id, request.path, 429)
    response = jsonify({"error": "Student request limit reached."})
    response.status_code = 429
    response.headers["Retry-After"] = str(retry_after)
    return response

  upstream_url = UPSTREAM_IOT_URL.format(uid=uid)
  response, cache_status = _fetch_upstream(f"iot:{uid}", upstream_url)
  _audit(student_id, request.path, response.status_code, cache_status)
  return response
