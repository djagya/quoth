"""Cloudflare Access at the origin: verify the `Cf-Access-Jwt-Assertion` header on every request.

The memory page sits behind a Cloudflare Access application. The tunnel alone is not trusted:
each request must carry the token Access signed for this application (RS256, a current team key,
our audience tag and team issuer, inside its validity window). Every refusal fails closed.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request

import jwt

TEAM_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com")
KEYS_MAX_AGE = 3600  # seconds a fetched key set is trusted before it is fetched again
REFETCH_INTERVAL = 30  # at most one fetch per interval (an unknown kid, or after a failed fetch)
LEEWAY = 30  # seconds of clock skew allowed on iat and nbf; none on exp
MAX_CERTS_BYTES = 65536


class AccessDenied(Exception):
    def __init__(self, status: int, code: str):
        self.status, self.code = status, code


def fetch_certs(url: str, timeout: float) -> bytes:
    """The team's public keys. Each socket operation gives up after `timeout` seconds of silence; the
    verifier bounds the whole fetch (DNS, connect, a trickling body) to `timeout` in total."""
    request = urllib.request.Request(url, headers={"User-Agent": "quoth-memory-page"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(MAX_CERTS_BYTES)


class AccessVerifier:
    def __init__(self, team_domain: str, aud: str, *, fetch=fetch_certs, clock=time.monotonic,
                 timeout: float = 5.0):
        if not TEAM_DOMAIN.fullmatch(team_domain) or not aud:
            raise ValueError("team domain must be <team>.cloudflareaccess.com and aud non-empty")
        self.issuer, self.aud = "https://" + team_domain, aud
        self.certs_url = self.issuer + "/cdn-cgi/access/certs"
        self.fetch, self.clock, self.timeout = fetch, clock, timeout
        self._lock = threading.Lock()
        self._keys: dict = {}
        self._fetched_at = self._attempted_at = None
        self._fetched = None  # an Event per fetch: set once that fetch has answered or failed

    def verify(self, token: str | None) -> dict:
        """The token's claims, or AccessDenied: 401 without a token, 403 for a bad one, 503 without keys."""
        if not token:
            raise AccessDenied(401, "access_required")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise AccessDenied(403, "access_invalid") from None
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise AccessDenied(403, "access_invalid")
        key = self._key(header["kid"])
        try:
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=self.aud, issuer=self.issuer,
                                leeway=LEEWAY, options={"require": ["exp", "iat", "aud", "iss"]})
        except jwt.PyJWTError:
            raise AccessDenied(403, "access_invalid") from None
        if int(claims["exp"]) <= time.time():  # the leeway above is for iat and nbf skew; expiry gets none
            raise AccessDenied(403, "access_invalid")
        return claims

    def _usable(self, now: float) -> bool:
        return self._fetched_at is not None and now - self._fetched_at < KEYS_MAX_AGE

    def _key(self, kid: str):
        with self._lock:
            now = self.clock()
            if self._usable(now) and kid in self._keys:
                return self._keys[kid]
            # One fetch worker at a time: a worker still hung past its deadline is never joined by another,
            # so a misbehaving endpoint cannot pile up threads; requests then get the answer they get without keys.
            idle = self._fetched is None or self._fetched.is_set()
            start = idle and (self._attempted_at is None or now - self._attempted_at >= REFETCH_INTERVAL)
            if start:
                self._attempted_at, self._fetched = now, threading.Event()
            fetched, left = self._fetched, self._attempted_at + self.timeout - now
        if start:  # a worker thread, so the deadline holds even when the fetch itself hangs
            try:
                threading.Thread(target=self._refresh, args=(now, fetched), daemon=True).start()
            except RuntimeError:  # no thread to be had: no fetch in flight, so the next interval tries again
                fetched.set()
                raise AccessDenied(503, "access_keys_unavailable") from None
        # Every request that needs the keys, the one that started the fetch included, waits for the
        # fetch in flight until its deadline, then looks again.
        fetched.wait(max(left, 0.0))
        with self._lock:
            if self._usable(self.clock()):
                if kid in self._keys:
                    return self._keys[kid]
                raise AccessDenied(403, "access_unknown_key")
        raise AccessDenied(503, "access_keys_unavailable")

    def _refresh(self, started: float, fetched: threading.Event) -> None:
        # Never hold the lock across the network: fetch, then re-lock and store.
        try:
            try:
                keys = {k.key_id: k.key for k in jwt.PyJWKSet.from_dict(
                    json.loads(self.fetch(self.certs_url, self.timeout))).keys
                    if k.key_type == "RSA" and k.key_id}
            except Exception:  # error, timeout, or an answer that is not a key set: no keys
                keys = None
            with self._lock:
                # The deadline bounds the whole answer: a late one is dropped.
                if keys and self.clock() - started <= self.timeout:
                    self._keys, self._fetched_at = keys, self.clock()
        finally:  # set even if storing fails, so a finished worker never blocks the next fetch
            fetched.set()
