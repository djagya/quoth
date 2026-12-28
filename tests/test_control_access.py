"""Cloudflare Access at the origin: the token check at its connector, and the routes it gates."""
import base64
import io
import json
import socket
import threading
import time
from types import SimpleNamespace
from wsgiref.simple_server import make_server

import jwt
import pytest

from conftest import AccessTeam
from quoth.control import access as access_mod
from quoth.control.access import AccessDenied, AccessVerifier, fetch_certs
from quoth.control.api import PREFIX, BoundedThreadingWSGIServer, ControlApp, QuietHandler
from quoth.control.memory import MemoryViews

CSP = "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def denied(verifier, token):
    with pytest.raises(AccessDenied) as err:
        verifier.verify(token)
    return err.value.status, err.value.code


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Fetch:
    """A stubbed key endpoint: counts calls; answers with `kids`' key set, or runs `effect`."""

    def __init__(self, *kids, effect=None):
        self.kids, self.effect, self.calls = list(kids), effect, 0

    def __call__(self, url, timeout):
        self.calls += 1
        assert url == "https://synthetic.cloudflareaccess.com/cdn-cgi/access/certs" and timeout == 5.0
        if self.effect:
            return self.effect()
        return AccessTeam.certs(*self.kids)


# ------------------------------------------------------------------ the token check


def test_valid_token_passes():
    claims = AccessTeam.verifier().verify(AccessTeam.token())
    assert claims["email"] == "owner@example.com" and claims["aud"] == [AccessTeam.AUD]


@pytest.mark.parametrize("token", [None, ""])
def test_missing_token_is_401(token):
    assert denied(AccessTeam.verifier(), token) == (401, "access_required")


def _hs256():
    return jwt.encode({"aud": AccessTeam.AUD, "iss": "https://" + AccessTeam.DOMAIN, "iat": int(time.time()),
                       "exp": int(time.time()) + 600}, "s" * 32, algorithm="HS256", headers={"kid": "k1"})


def _alg_none():
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()
    now = int(time.time())
    return part({"alg": "none", "kid": "k1", "typ": "JWT"}) + "." + part(
        {"aud": [AccessTeam.AUD], "iss": "https://" + AccessTeam.DOMAIN, "iat": now, "exp": now + 600}) + "."


def _tampered():
    header, payload, signature = AccessTeam.token().split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["email"] = "someone@example.com"
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return ".".join((header, forged, signature))


BAD_TOKENS = {
    "wrong_aud": lambda: AccessTeam.token(aud=["another-app"]),
    "wrong_iss": lambda: AccessTeam.token(iss="https://other.cloudflareaccess.com"),
    "expired": lambda: AccessTeam.token(iat=int(time.time()) - 7200, nbf=int(time.time()) - 7200,
                                        exp=int(time.time()) - 3600),
    "not_yet_valid": lambda: AccessTeam.token(nbf=int(time.time()) + 3600),
    "issued_in_future": lambda: AccessTeam.token(iat=int(time.time()) + 3600, nbf=None),
    "no_exp": lambda: AccessTeam.token(exp=None),
    "hs256": _hs256,
    "alg_none": _alg_none,
    "signed_by_another_key_same_kid": lambda: AccessTeam.token(kid="k1", signer="other"),
    "tampered_signature": _tampered,
    "not_a_jwt": lambda: "not.a.jwt",
    "unknown_kid": lambda: AccessTeam.token(kid="k-unknown"),
}


@pytest.mark.parametrize("case", sorted(BAD_TOKENS))
def test_bad_token_is_403(case):
    status, _ = denied(AccessTeam.verifier(), BAD_TOKENS[case]())
    assert status == 403


def test_a_token_expired_one_second_ago_is_403():
    """The clock-skew leeway covers iat and nbf only: an expired sign-in gets no grace."""
    now = int(time.time())
    token = AccessTeam.token(iat=now - 600, nbf=now - 600, exp=now - 1)
    assert denied(AccessTeam.verifier(), token) == (403, "access_invalid")


@pytest.mark.parametrize("claim", ["iat", "nbf"])
def test_a_small_clock_skew_on_iat_and_nbf_is_allowed(claim):
    token = AccessTeam.token(**{claim: int(time.time()) + 10})
    assert AccessTeam.verifier().verify(token)["email"] == "owner@example.com"


def test_key_fetch_error_is_503():
    def fail():
        raise OSError("connection refused")
    assert denied(AccessTeam.verifier(Fetch(effect=fail)), AccessTeam.token()) == (503, "access_keys_unavailable")


@pytest.mark.parametrize("answer", [b"<html>login</html>", b'{"keys": []}', b'{"keys": [{"kty": "oct", "k": "x"}]}'])
def test_an_answer_without_rsa_keys_is_503(answer):
    assert denied(AccessTeam.verifier(Fetch(effect=lambda: answer)), AccessTeam.token())[0] == 503


def test_slow_answer_past_the_timeout_is_503_and_not_cached():
    clock = Clock()

    def slow():
        clock.now += 6  # the answer arrives after the 5-second budget
        return AccessTeam.certs("k1")
    fetch = Fetch("k1", effect=slow)
    verifier = AccessTeam.verifier(fetch, clock=clock)
    assert denied(verifier, AccessTeam.token())[0] == 503
    # No retry storm: within the refetch interval nothing is fetched again.
    assert denied(verifier, AccessTeam.token())[0] == 503 and fetch.calls == 1
    clock.now += access_mod.REFETCH_INTERVAL
    fetch.effect = None
    assert verifier.verify(AccessTeam.token()) and fetch.calls == 2


def test_hung_key_endpoint_is_503_within_the_timeout():
    """About real time: a loopback socket that accepts and never answers; the fetch must give up."""
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    url = "http://127.0.0.1:%d/cdn-cgi/access/certs" % server.getsockname()[1]
    try:
        begin = time.monotonic()
        with pytest.raises(OSError):
            fetch_certs(url, 0.2)
        verifier = AccessTeam.verifier(lambda _url, timeout: fetch_certs(url, timeout), timeout=0.2)
        assert denied(verifier, AccessTeam.token())[0] == 503
        assert time.monotonic() - begin < 3
    finally:
        server.close()


def test_new_kid_is_fetched_once_per_interval():
    clock = Clock()
    fetch = Fetch("k1")
    verifier = AccessTeam.verifier(fetch, clock=clock)
    assert verifier.verify(AccessTeam.token("k1")) and fetch.calls == 1
    assert verifier.verify(AccessTeam.token("k1")) and fetch.calls == 1  # cached
    clock.now += access_mod.REFETCH_INTERVAL
    fetch.kids = ["k1", "k2"]  # the team rotated its key
    assert verifier.verify(AccessTeam.token("k2")) and fetch.calls == 2
    assert denied(verifier, AccessTeam.token("k3")) == (403, "access_unknown_key")
    assert denied(verifier, AccessTeam.token("k3"))[0] == 403 and fetch.calls == 2  # one refetch per interval
    assert verifier.verify(AccessTeam.token("k1")) and fetch.calls == 2


def test_keys_expire_and_are_fetched_again():
    clock = Clock()
    fetch = Fetch("k1")
    verifier = AccessTeam.verifier(fetch, clock=clock)
    verifier.verify(AccessTeam.token())
    clock.now += access_mod.KEYS_MAX_AGE
    fetch.kids = ["k2"]  # k1 withdrawn: the old cached key no longer admits
    assert denied(verifier, AccessTeam.token("k1"))[0] == 403 and fetch.calls == 2


@pytest.mark.parametrize("advance, kid, failed", [(access_mod.KEYS_MAX_AGE, "k1", 503),
                                                (access_mod.REFETCH_INTERVAL, "k2", 403)])
@pytest.mark.parametrize("answers", [True, False])
def test_requests_during_a_key_fetch_wait_for_it(advance, kid, failed, answers):
    """The page's Overview sends 5 calls at once. When the hourly refresh (or a rotated kid) starts a
    fetch, every one of them waits for that fetch: 5 x 200 if it answers, none admitted on old keys if not."""
    clock, arrived, release = Clock(), threading.Event(), threading.Event()
    reads = []

    def counting_clock():  # each request reads the clock once, under the lock, before it decides
        reads.append(None)
        if len(reads) == 5:
            arrived.set()
        return clock.now

    def held():
        assert release.wait(5)
        if not answers:
            raise OSError("down")
        return AccessTeam.certs("k1", "k2")
    fetch = Fetch("k1")
    verifier = AccessTeam.verifier(fetch, clock=counting_clock)
    assert verifier.verify(AccessTeam.token("k1"))  # a warm cache
    clock.now += advance
    fetch.effect, token, results = held, AccessTeam.token(kid), [None] * 5
    reads.clear()

    def request(i):
        try:
            results[i] = verifier.verify(token) and 200
        except AccessDenied as err:
            results[i] = err.status
    threads = [threading.Thread(target=request, args=(i,)) for i in range(5)]
    for thread in threads:
        thread.start()
    assert arrived.wait(5)  # all 5 arrived while the fetch is held open
    release.set()
    for thread in threads:
        thread.join(5)
    assert results == [200 if answers else failed] * 5 and fetch.calls == 2


def test_a_hung_key_fetch_frees_the_request_at_its_deadline():
    """A fetch that never answers (a hung resolver, say) costs the request its deadline, not its thread;
    the late answer is dropped. A zero deadline keeps the test off real time."""
    clock, release, finished = Clock(), threading.Event(), threading.Event()

    def hang(url, timeout):
        release.wait(5)
        clock.now += 1  # the answer comes after the deadline
        finished.set()
        return AccessTeam.certs("k1")
    verifier = AccessTeam.verifier(hang, clock=clock, timeout=0.0)
    assert denied(verifier, AccessTeam.token()) == (503, "access_keys_unavailable")
    assert not finished.is_set()  # the request came back while the fetch still hangs
    release.set()
    assert finished.wait(5) and verifier._fetched.wait(5)
    assert denied(verifier, AccessTeam.token()) == (503, "access_keys_unavailable")


@pytest.mark.parametrize("warm, failed", [(False, 503), (True, 403)])
def test_a_hung_fetch_worker_is_not_joined_by_another(monkeypatch, warm, failed):
    """A fetch hung past its deadline keeps its worker alive. Later eligible refreshes (one per interval) must
    not start more workers; they answer at once as they would without keys. When the hung fetch finally
    returns, its late answer is dropped and the next eligible request starts a fresh fetch."""
    started = []

    class Counting(threading.Thread):
        def start(self):
            started.append(self)
            super().start()
    monkeypatch.setattr(access_mod.threading, "Thread", Counting)
    clock, release = Clock(), threading.Event()
    answers = {"hang": True, "kids": ("k1",)}

    def fetch(url, timeout):
        if answers["hang"]:
            assert release.wait(5)
        return AccessTeam.certs(*answers["kids"])
    verifier = AccessTeam.verifier(fetch, clock=clock, timeout=0.0)  # zero deadline: off real time
    if warm:  # keys in hand, then an unknown kid starts the fetch that hangs
        answers["hang"] = False
        try:  # deadline zero: this request may not wait for the fetch it starts
            verifier.verify(AccessTeam.token("k1"))
        except AccessDenied:
            pass
        started[-1].join(5)
        assert verifier.verify(AccessTeam.token("k1"))
        answers["hang"] = True
        clock.now += access_mod.REFETCH_INTERVAL
    token, before = AccessTeam.token("k2"), len(started)
    for _ in range(4):  # the first starts the hung worker; the others come one refetch interval apart
        assert denied(verifier, token)[0] == failed
        clock.now += access_mod.REFETCH_INTERVAL + 1
    assert len(started) == before + 1
    clock.now += 1
    release.set()  # the hung fetch returns late: dropped
    started[-1].join(5)
    assert not started[-1].is_alive() and verifier._fetched.is_set()
    answers.update(hang=False, kids=("k1", "k2"))
    try:  # this request starts a fresh fetch (deadline zero: it does not wait for it)
        verifier.verify(token)
    except AccessDenied as err:
        assert err.status == failed
    assert len(started) == before + 2
    started[-1].join(5)
    assert verifier.verify(token)  # the fresh answer is kept


def test_a_trickling_key_endpoint_is_503_at_the_total_deadline():
    """About real time: a loopback endpoint that sends a byte every 50 ms never trips the per-read socket
    timeout; the fetch's one total deadline must still end the request."""
    server, stop, reached = socket.socket(), threading.Event(), threading.Event()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    url = "http://127.0.0.1:%d/cdn-cgi/access/certs" % server.getsockname()[1]

    def trickle():
        connection, _ = server.accept()
        with connection:
            connection.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: 9999\r\n\r\n")
            reached.set()
            for _ in range(60):  # three seconds at most
                if stop.wait(0.05):
                    break
                connection.sendall(b" ")
    sender = threading.Thread(target=trickle, daemon=True)
    sender.start()
    try:
        verifier = AccessTeam.verifier(lambda _url, timeout: fetch_certs(url, timeout), clock=time.monotonic,
                                    timeout=0.3)
        begin = time.monotonic()
        assert denied(verifier, AccessTeam.token()) == (503, "access_keys_unavailable")
        assert time.monotonic() - begin < 1.5 and reached.is_set()  # it failed mid-answer, not before
    finally:
        stop.set()
        sender.join(5)
        server.close()


def test_the_lock_is_never_held_across_the_fetch():
    holder = {}

    def check():
        assert not holder["verifier"]._lock.locked()
        return AccessTeam.certs("k1")
    holder["verifier"] = AccessTeam.verifier(Fetch(effect=check))
    assert holder["verifier"].verify(AccessTeam.token())


@pytest.mark.parametrize("domain", ["evil.example.com", "https://synthetic.cloudflareaccess.com",
                                    "synthetic.cloudflareaccess.com/x", "a.cloudflareaccess.com.evil.com"])
def test_team_domain_must_be_a_cloudflare_access_domain(domain):
    with pytest.raises(ValueError):
        AccessVerifier(domain, AccessTeam.AUD)


# ------------------------------------------------------------------ the gated routes


def call(app, path, method="GET", token=None, host="127.0.0.1:17889"):
    headers = {}

    def respond(status, fields):
        headers["status"] = int(status[:3])
        headers.update(dict(fields))
    env = {"PATH_INFO": path, "REQUEST_METHOD": method, "QUERY_STRING": "", "wsgi.input": io.BytesIO(b"")}
    if host is not None:
        env["HTTP_HOST"] = host
    if token is not None:
        env["HTTP_CF_ACCESS_JWT_ASSERTION"] = token
    return headers, b"".join(app(env, respond))


GATED = ["/", "/boot.js", "/control.css", PREFIX + "/memory/sources", PREFIX + "/memory/queue", "/favicon.ico"]


def test_health_is_open_and_shows_no_memory():
    app = ControlApp(access=AccessTeam.verifier(), memory=MemoryViews())
    headers, body = call(app, "/health")
    assert headers["status"] == 200 and json.loads(body) == {"status": "ready"}
    assert call(app, "/health", "POST")[0]["status"] == 401  # only GET /health is open


@pytest.mark.parametrize("path", GATED)
def test_every_route_but_health_is_gated(path):
    fail = Fetch(effect=lambda: (_ for _ in ()).throw(OSError("down")))
    for verifier, token, status in [(AccessTeam.verifier(), None, 401),
                                    (AccessTeam.verifier(), BAD_TOKENS["wrong_aud"](), 403),
                                    (AccessTeam.verifier(fail), AccessTeam.token(), 503)]:
        app = ControlApp(access=verifier, memory=MemoryViews())
        headers, body = call(app, path, token=token)
        assert headers["status"] == status, path
        assert headers["Content-Type"].startswith("application/json")
        assert json.loads(body)["error"]["code"].startswith("access_")  # an error, never a page or memory byte


def test_the_page_is_served_with_a_valid_token():
    app = ControlApp(access=AccessTeam.verifier(), memory=MemoryViews())
    token = AccessTeam.token()
    for path, kind, marker in [("/", "text/html", b'src="/boot.js"'), ("/boot.js", "text/javascript", b"'/api/memory/v1'"),
                               ("/control.css", "text/css", b".quoth-page")]:
        headers, body = call(app, path, token=token)
        assert headers["status"] == 200 and headers["Content-Type"].startswith(kind) and marker in body, path
    headers, body = call(app, PREFIX + "/memory/sources", token=token)
    assert headers["status"] == 200 and json.loads(body)["ledger"] is False


def test_loopback_development_serves_without_access():
    app = ControlApp(memory=MemoryViews())
    assert call(app, "/")[0]["status"] == 200


@pytest.mark.parametrize("host", ["rebind.attacker.example:17889", "rebind.attacker.example", "127.0.0.1.evil.example:17889",
                                  "[::1]:17889", "", None])
@pytest.mark.parametrize("path", ["/", "/boot.js", PREFIX + "/memory/sources", PREFIX + "/memory/queue"])
def test_loopback_refuses_a_foreign_host(host, path):
    """DNS rebinding: a hostile page's own name resolves to 127.0.0.1; its Host header gives it away."""
    app = ControlApp(memory=MemoryViews())
    headers, body = call(app, path, host=host)
    assert headers["status"] == 403 and json.loads(body)["error"]["code"] == "host_not_allowed"
    assert headers["Content-Security-Policy"] == CSP and headers["Cache-Control"] == "no-store"
    assert b"ledger" not in body and b"<html" not in body


@pytest.mark.parametrize("host", ["127.0.0.1:17889", "localhost:17889", "127.0.0.1", "LOCALHOST:1234"])
def test_loopback_admits_its_own_host_names(host):
    app = ControlApp(memory=MemoryViews())
    assert call(app, "/", host=host)[0]["status"] == 200
    assert call(app, PREFIX + "/memory/sources", host=host)[0]["status"] == 200


def test_loopback_health_stays_open_to_any_host():
    app = ControlApp(memory=MemoryViews())
    assert call(app, "/health", host="rebind.attacker.example")[0]["status"] == 200


def test_access_mode_does_not_check_the_host():
    """Behind the tunnel the Host is the public name; the token decides."""
    app = ControlApp(access=AccessTeam.verifier(), memory=MemoryViews())
    assert call(app, "/", token=AccessTeam.token(), host="memory.example.com")[0]["status"] == 200


@pytest.mark.parametrize("path, token", [("/", True), ("/boot.js", True), ("/control.css", True),
                                         (PREFIX + "/memory/sources", True), ("/health", False), ("/", False),
                                         (PREFIX + "/nope", True)])
def test_every_response_carries_the_strict_headers(path, token):
    app = ControlApp(access=AccessTeam.verifier(), memory=MemoryViews())
    headers, _ = call(app, path, token=AccessTeam.token() if token else None)
    assert headers["Content-Security-Policy"] == CSP
    assert headers["Cache-Control"] == "no-store" and headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Referrer-Policy"] == "no-referrer"


@pytest.fixture
def live_port():
    """A real loopback server, as `serve` builds it."""
    server = make_server("127.0.0.1", 0, ControlApp(memory=MemoryViews()),
                         server_class=BoundedThreadingWSGIServer, handler_class=QuietHandler)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def raw(port, data):
    """The server's whole answer to `data`: (status, headers by lower-case name, body)."""
    with socket.create_connection(("127.0.0.1", port), timeout=3) as client:
        client.sendall(data)
        answer = b""
        while chunk := client.recv(65536):
            answer += chunk
    head, _, body = answer.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    fields = dict(line.split(": ", 1) for line in lines[1:])
    return int(lines[0].split()[1]), {k.lower(): v for k, v in fields.items()}, body


# Each request ends exactly where the server stops reading, so its close is clean.
MALFORMED = {400: b"GARBAGE\r\n",
             414: b"GET /" + b"a" * 65532,
             431: b"GET / HTTP/1.1\r\n" + b"".join(b"X-%d: y\r\n" % i for i in range(101)),
             505: b"GET / HTTP/9.9\r\n"}
# A request line with no version, a bad one, or none at all: still the server's own page, still the strict headers.
BAD_LINES = {"no version": b"GET /x\r\n\r\n", "bad version": b"GET / HTTP/9.x\r\n\r\n", "not a version": b"GET / FOO\r\n\r\n",
             "extra word": b"GET / HTTP/1.1 x\r\n\r\n", "binary": b"\x16\x03\x01\r\n", "blank line": b"\r\n",
             "blank then request": b"\r\nGET /health HTTP/1.1\r\n\r\n"}
# Pre-HTTP/1.0 shapes: the server answers with a status line (as HTTP/1.0), so the headers can follow.
OLD_SHAPES = {"three words": b"GET / HTTP/0.9\r\n\r\n", "two words": b"GET /\r\n"}


@pytest.mark.parametrize("status", sorted(MALFORMED))
def test_the_servers_own_error_pages_carry_the_strict_headers(live_port, status):
    got, fields, body = raw(live_port, MALFORMED[status])
    assert got == status
    assert fields["content-security-policy"] == CSP and fields["cache-control"] == "no-store"
    assert fields["x-content-type-options"] == "nosniff" and fields["referrer-policy"] == "no-referrer"
    assert b"ledger" not in body


@pytest.mark.parametrize("shape", sorted(BAD_LINES))
def test_a_bad_request_line_gets_the_strict_headers(live_port, shape):
    """J-4366: http.server answers some bad lines bare (or not at all); every one is a 4xx with the headers."""
    got, fields, body = raw(live_port, BAD_LINES[shape])
    assert 400 <= got < 500 or got == 505
    assert fields["content-security-policy"] == CSP and fields["cache-control"] == "no-store"
    assert fields["x-content-type-options"] == "nosniff" and fields["referrer-policy"] == "no-referrer"
    assert b"ledger" not in body


@pytest.mark.parametrize("shape", sorted(OLD_SHAPES))
def test_an_http_0_9_request_is_refused_with_the_strict_headers(live_port, shape, capfd):
    """`GET / HTTP/0.9` was answered with no status line and no headers; a bare `GET /` crashed the handler."""
    got, fields, body = raw(live_port, OLD_SHAPES[shape])
    assert got == 505
    assert fields["content-security-policy"] == CSP and fields["cache-control"] == "no-store"
    assert fields["x-content-type-options"] == "nosniff" and fields["referrer-policy"] == "no-referrer"
    assert b"ledger" not in body
    assert capfd.readouterr().err == ""  # no traceback on stderr


def test_a_connection_closed_without_a_request_gets_no_reply(live_port):
    with socket.create_connection(("127.0.0.1", live_port), timeout=3) as client:
        client.shutdown(socket.SHUT_WR)
        assert client.recv(1) == b""  # a 400 here would go to a peer that is gone, and log a traceback


def test_a_vanished_client_is_closed_quietly(capsys):
    """While its request is read, and while the busy reply is sent with every slot taken. Any other failure is printed."""
    def vanished(error):
        def fails(*_):
            raise error
        return SimpleNamespace(settimeout=lambda seconds: None, sendall=fails, shutdown=lambda how: None, close=lambda: None,
                               makefile=lambda *a: SimpleNamespace(readline=fails, close=lambda: None))

    with BoundedThreadingWSGIServer(("127.0.0.1", 0), QuietHandler) as server:
        def printed(error):
            assert server._request_slots.acquire(blocking=False)
            server.process_request_thread(vanished(error), ("127.0.0.1", 1))  # what a request's thread runs
            return capsys.readouterr().err

        assert printed(ConnectionResetError()) == printed(TimeoutError()) == ""
        assert "RuntimeError" in printed(RuntimeError())
        while server._request_slots.acquire(blocking=False):
            pass
        server.get_request = lambda: (vanished(BrokenPipeError()), ("127.0.0.1", 1))
        server._handle_request_noblock()  # what the accept loop runs
        assert capsys.readouterr().err == ""


def test_an_idle_connection_is_closed(live_port, monkeypatch):
    """About real time: the handler's socket timeout, shortened here, closes a client that sends nothing."""
    assert QuietHandler.timeout and QuietHandler.timeout <= 60  # http.server's default is None: wait forever
    monkeypatch.setattr(QuietHandler, "timeout", 0.2)
    with socket.create_connection(("127.0.0.1", live_port), timeout=3) as idle:
        assert idle.recv(1) == b""  # closed by the server, nothing sent
    assert raw(live_port, b"GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")[0] == 200


def test_the_page_keeps_to_its_own_origin():
    """CSP self only: no inline script or style element, no outside URL in the page files."""
    from quoth.assets import memory_page_dir
    page = memory_page_dir()
    html = (page / "index.html").read_text()
    assert "<style" not in html and html.count("<script") == 1 and 'src="/boot.js"' in html
    for name in ("index.html", "boot.js", "control.css"):
        text = (page / name).read_text()
        assert "http://" not in text.replace("http://www.w3.org/2000/svg", "") and "https://" not in text, name


# ------------------------------------------------------------------ the command line


@pytest.fixture
def served(monkeypatch):
    from quoth.control import __main__ as cli
    seen = {}
    monkeypatch.setattr(cli, "serve", lambda app, host, port: seen.update(app=app, host=host, port=port))
    return cli.main, seen


@pytest.mark.parametrize("argv", [["--host", "0.0.0.0"], ["--host", "::1"], ["--host", "quoth-control"], ["--token-file", "t"],
                                  ["--host", "127.0.0.2"], ["--host", "127.1"],
                                  ["--access-team-domain", AccessTeam.DOMAIN],
                                  ["--access-aud", AccessTeam.AUD],
                                  ["--access-team-domain", "evil.example.com", "--access-aud", AccessTeam.AUD]])
def test_cli_refuses_an_open_or_half_configured_page(served, argv):
    main, seen = served
    with pytest.raises(SystemExit):
        main(argv)
    assert not seen


def test_cli_serves_behind_access_on_any_host(served):
    main, seen = served
    main(["--host", "0.0.0.0", "--access-team-domain", AccessTeam.DOMAIN, "--access-aud", AccessTeam.AUD])
    assert seen["host"] == "0.0.0.0" and isinstance(seen["app"].access, AccessVerifier)
    assert seen["app"].access.aud == AccessTeam.AUD


def test_cli_defaults_to_loopback_without_access(served):
    main, seen = served
    main([])
    assert seen["host"] == "127.0.0.1" and seen["app"].access is None


def test_cli_serves_localhost_without_access(served):
    main, seen = served
    main(["--host", "localhost"])
    assert seen["host"] == "localhost" and seen["app"].access is None



def test_a_failed_worker_start_does_not_block_later_fetches(monkeypatch):
    """No thread to be had (RuntimeError on start): that request gets 503, and once the refetch interval passes
    the next request fetches again instead of waiting forever on a fetch that never started."""
    real_start, calls = threading.Thread.start, []

    def start(self):
        calls.append(self)
        if len(calls) == 1:
            raise RuntimeError("can't start new thread")
        real_start(self)
    monkeypatch.setattr(access_mod.threading.Thread, "start", start)
    clock = Clock()
    verifier = AccessTeam.verifier(lambda url, timeout: AccessTeam.certs("k1"), clock=clock)
    assert denied(verifier, AccessTeam.token("k1")) == (503, "access_keys_unavailable")
    clock.now += access_mod.REFETCH_INTERVAL
    assert verifier.verify(AccessTeam.token("k1"))
    assert len(calls) == 2
