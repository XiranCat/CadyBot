"""Yayıncı girişi testleri. Kick yerine sahte cevaplar (httpx.MockTransport) kullanılır, internet gerekmez."""

import asyncio
import base64
import hashlib
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from starlette.responses import Response

from src.database import Database
from src.streamer_auth import (
    LOGIN_STATE_COOKIE,
    MAX_PENDING_LOGINS,
    PENDING_LOGIN_TTL,
    SESSION_COOKIE,
    SESSION_IDLE_SECONDS,
    SESSION_MAX_AGE_SECONDS,
    StreamerAuth,
    StreamerAuthError,
    clear_session_cookie,
    hash_session_token,
    set_login_state_cookie,
    set_session_cookie,
)

REDIRECT = "https://bot.example.test/auth/callback"


class FakeClock:
    """Saati elle ileri alabildiğimiz sahte saat."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


class FakeKick:
    """Kick'in giriş ve kullanıcı uç noktalarını taklit eder, gelen istekleri kaydeder."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.token_status = 200
        self.token_body: object = {
            "access_token": "kick-access",
            "refresh_token": "kick-refresh",
            "expires_in": 3600,
            "token_type": "Bearer",
            "scope": "user:read",
        }
        self.user_status = 200
        self.user_body: object = {"data": [{"user_id": 42, "name": "Yayinci", "email": "x@y.z"}], "message": "OK"}
        self.revoke_status = 200
        self.fail_paths: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.fail_paths:
            raise httpx.ConnectError("internet yok", request=request)
        if request.url.host == "id.kick.com" and path == "/oauth/token":
            return httpx.Response(self.token_status, json=self.token_body)
        if request.url.host == "id.kick.com" and path == "/oauth/revoke":
            return httpx.Response(self.revoke_status, text="OK")
        if request.url.host == "api.kick.com" and path == "/public/v1/users":
            return httpx.Response(self.user_status, json=self.user_body)
        return httpx.Response(404, json={"error": "yok"})

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


@pytest.fixture
def env():
    clock = FakeClock()
    db = Database(":memory:", clock=clock)
    kick = FakeKick()
    http = httpx.AsyncClient(transport=httpx.MockTransport(kick.handler))
    auth = StreamerAuth(
        db, http, client_id="cid", client_secret="gizli", redirect_uri=REDIRECT, clock=clock
    )
    yield auth, kick, db, clock
    asyncio.run(http.aclose())
    db.close()


def login(auth: StreamerAuth, code: str = "kod123"):
    start = auth.start_login()
    return asyncio.run(auth.finish_login(code, start.state, start.state))


# ---------- Giriş adresi ----------


def test_start_login_url(env):
    auth, _kick, _db, _clock = env
    start = auth.start_login()
    url = urlparse(start.url)
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert (url.scheme, url.netloc, url.path) == ("https", "id.kick.com", "/oauth/authorize")
    assert q["response_type"] == "code"
    assert q["client_id"] == "cid"
    assert q["redirect_uri"] == REDIRECT
    assert q["scope"] == "user:read"
    assert q["code_challenge_method"] == "S256"
    assert q["state"] == start.state
    assert "gizli" not in start.url  # client secret adreste olmamalı


def test_pending_logins_are_limited(env):
    auth, *_ = env
    for _ in range(MAX_PENDING_LOGINS + 5):
        auth.start_login()
    assert len(auth._pending) <= MAX_PENDING_LOGINS


# ---------- Başarılı giriş ----------


def test_full_login_flow(env):
    auth, kick, db, _clock = env
    start = auth.start_login()
    challenge = parse_qs(urlparse(start.url).query)["code_challenge"][0]
    session = asyncio.run(auth.finish_login("kod123", start.state, start.state))

    assert session.user.user_id == 42
    assert session.user.username == "Yayinci"
    assert len(session.token) >= 40

    # Kod değişimi: PKCE verifier, challenge ile eşleşmeli; secret ve redirect gönderilmeli
    token_req = next(r for r in kick.requests if r.url.path == "/oauth/token")
    form = {k: v[0] for k, v in parse_qs(token_req.content.decode()).items()}
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "kod123"
    assert form["client_secret"] == "gizli"
    assert form["redirect_uri"] == REDIRECT
    digest = hashlib.sha256(form["code_verifier"].encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge

    user_req = next(r for r in kick.requests if r.url.path == "/public/v1/users")
    assert user_req.headers["Authorization"] == "Bearer kick-access"

    # Kick token'ları iptal edildi
    revokes = [r for r in kick.requests if r.url.path == "/oauth/revoke"]
    assert {r.url.params["token_hint_type"] for r in revokes} == {"access_token", "refresh_token"}

    # Veritabanında anahtarın kendisi değil özeti var
    rows = db._query("SELECT token_hash, user_id, username FROM sessions")
    assert len(rows) == 1
    assert rows[0]["token_hash"] == hash_session_token(session.token)
    assert rows[0]["token_hash"] != session.token
    assert (rows[0]["user_id"], rows[0]["username"]) == (42, "Yayinci")

    assert auth.get_session_user(session.token).user_id == 42


def test_revoke_failure_does_not_break_login(env):
    auth, kick, _db, _clock = env
    kick.revoke_status = 500
    assert login(auth).user.user_id == 42
    kick.revoke_status = 200
    kick.fail_paths = {"/oauth/revoke"}
    assert login(auth).user.user_id == 42


def test_two_logins_get_different_sessions(env):
    auth, *_ = env
    a = login(auth)
    b = login(auth)
    assert a.token != b.token
    assert auth.get_session_user(a.token) and auth.get_session_user(b.token)


# ---------- state kontrolü ----------


def test_wrong_cookie_state_rejected(env):
    auth, kick, _db, _clock = env
    start = auth.start_login()
    with pytest.raises(StreamerAuthError):
        asyncio.run(auth.finish_login("kod", start.state, "baska-state"))
    with pytest.raises(StreamerAuthError):
        asyncio.run(auth.finish_login("kod", start.state, None))
    assert kick.requests == []  # Kick'e hiç gidilmedi


def test_unknown_or_bad_state_rejected(env):
    auth, kick, *_ = env
    for bad in ("bilinmeyen", "", None, 123, "x" * 500):
        with pytest.raises(StreamerAuthError):
            asyncio.run(auth.finish_login("kod", bad, bad))
    assert kick.requests == []


def test_state_cannot_be_reused(env):
    auth, *_ = env
    start = auth.start_login()
    asyncio.run(auth.finish_login("kod", start.state, start.state))
    with pytest.raises(StreamerAuthError):
        asyncio.run(auth.finish_login("kod", start.state, start.state))


def test_expired_state_rejected(env):
    auth, kick, _db, clock = env
    start = auth.start_login()
    clock.now += PENDING_LOGIN_TTL + 1
    with pytest.raises(StreamerAuthError):
        asyncio.run(auth.finish_login("kod", start.state, start.state))
    assert kick.requests == []


def test_bad_code_rejected_without_network(env):
    auth, kick, *_ = env
    for bad in ("", None, "k" * 5000):
        start = auth.start_login()
        with pytest.raises(StreamerAuthError):
            asyncio.run(auth.finish_login(bad, start.state, start.state))
    assert kick.requests == []


# ---------- Kick hataları ----------


def test_token_exchange_rejected(env):
    auth, kick, db, _clock = env
    kick.token_status = 400
    kick.token_body = {"error": "Invalid request"}
    with pytest.raises(StreamerAuthError) as info:
        login(auth)
    assert info.value.status == 400
    assert "/public/v1/users" not in kick.paths()
    assert db._query("SELECT COUNT(*) AS n FROM sessions")[0]["n"] == 0


@pytest.mark.parametrize("body", [{}, {"access_token": ""}, {"access_token": 5}, ["liste"], "metin"])
def test_token_exchange_bad_body(env, body):
    auth, kick, *_ = env
    kick.token_body = body
    with pytest.raises(StreamerAuthError):
        login(auth)


def test_network_error(env):
    auth, kick, *_ = env
    kick.fail_paths = {"/oauth/token"}
    with pytest.raises(StreamerAuthError):
        login(auth)
    kick.fail_paths = {"/public/v1/users"}
    with pytest.raises(StreamerAuthError):
        login(auth)
    # Kullanıcı bilgisi alınamasa da token iptal edilmeye çalışıldı
    assert "/oauth/revoke" in kick.paths()


@pytest.mark.parametrize(
    "body",
    [
        {"data": []},
        {"data": None},
        {},
        {"data": ["metin"]},
        {"data": [{"user_id": "42", "name": "a"}]},
        {"data": [{"user_id": True, "name": "a"}]},
        {"data": [{"user_id": 0, "name": "a"}]},
        {"data": [{"user_id": 42, "name": "  "}]},
        {"data": [{"user_id": 42}]},
    ],
)
def test_bad_user_body(env, body):
    auth, kick, db, _clock = env
    kick.user_body = body
    with pytest.raises(StreamerAuthError):
        login(auth)
    assert "/oauth/revoke" in kick.paths()
    assert db._query("SELECT COUNT(*) AS n FROM sessions")[0]["n"] == 0


def test_user_endpoint_unauthorized(env):
    auth, kick, *_ = env
    kick.user_status = 401
    with pytest.raises(StreamerAuthError) as info:
        login(auth)
    assert info.value.status == 401


# ---------- Oturum süresi ve çıkış ----------


def test_idle_timeout(env):
    auth, _kick, _db, clock = env
    session = login(auth)
    clock.now += SESSION_IDLE_SECONDS - 10
    assert auth.get_session_user(session.token) is not None  # kullanıldı, süre yenilendi
    clock.now += SESSION_IDLE_SECONDS - 10
    assert auth.get_session_user(session.token) is not None
    clock.now += SESSION_IDLE_SECONDS + 1
    assert auth.get_session_user(session.token) is None


def test_max_age(env):
    auth, _kick, _db, clock = env
    session = login(auth)
    # Her gün kullanılsa bile 30 günden sonra kapanır
    while clock.now < 1_000_000 + SESSION_MAX_AGE_SECONDS - 3600:
        clock.now += 3600 * 20
        if clock.now - 1_000_000 <= SESSION_MAX_AGE_SECONDS:
            assert auth.get_session_user(session.token) is not None
    clock.now = 1_000_000 + SESSION_MAX_AGE_SECONDS + 1
    assert auth.get_session_user(session.token) is None


def test_logout(env):
    auth, *_ = env
    session = login(auth)
    assert auth.logout(session.token) is True
    assert auth.get_session_user(session.token) is None
    assert auth.logout(session.token) is False
    assert auth.logout(None) is False


def test_logout_everywhere(env):
    auth, *_ = env
    a = login(auth)
    b = login(auth)
    assert auth.logout_everywhere(42) == 2
    assert auth.get_session_user(a.token) is None
    assert auth.get_session_user(b.token) is None


def test_purge_expired(env):
    auth, _kick, _db, clock = env
    login(auth)
    clock.now += SESSION_IDLE_SECONDS + 1
    assert auth.purge_expired() == 1


@pytest.mark.parametrize("bad", [None, "", 5, "x" * 1000, "uydurma-anahtar"])
def test_bad_session_token(env, bad):
    auth, *_ = env
    login(auth)
    assert auth.get_session_user(bad) is None


def test_hash_of_token_is_not_a_session_key(env):
    auth, _kick, db, _clock = env
    session = login(auth)
    stored_hash = db._query("SELECT token_hash FROM sessions")[0]["token_hash"]
    # Veritabanı çalınsa bile özetin kendisi çerez olarak işe yaramaz
    assert auth.get_session_user(stored_hash) is None
    assert auth.get_session_user(session.token) is not None


# ---------- Kurulum ve çerezler ----------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"client_id": ""},
        {"client_secret": "  "},
        {"redirect_uri": "ftp://x"},
        {"session_idle_seconds": 0},
        {"session_max_age_seconds": True},
    ],
)
def test_constructor_validation(kwargs):
    base = {"client_id": "cid", "client_secret": "s", "redirect_uri": REDIRECT}
    with pytest.raises(ValueError):
        StreamerAuth(None, None, **{**base, **kwargs})  # type: ignore[arg-type]


def _cookie_header(response: Response) -> str:
    return ";".join(v.decode() for k, v in response.raw_headers if k == b"set-cookie")


def test_session_cookie_flags():
    resp = Response()
    set_session_cookie(resp, "anahtar")
    header = _cookie_header(resp)
    assert f"{SESSION_COOKIE}=anahtar" in header
    assert "HttpOnly" in header
    assert "Secure" in header
    assert "samesite=lax" in header.lower()
    assert "Path=/" in header

    resp = Response()
    clear_session_cookie(resp)
    header = _cookie_header(resp)
    assert f"{SESSION_COOKIE}=" in header and "Max-Age=0" in header


def test_login_state_cookie_flags():
    resp = Response()
    set_login_state_cookie(resp, "durum")
    header = _cookie_header(resp)
    assert f"{LOGIN_STATE_COOKIE}=durum" in header
    assert "HttpOnly" in header and "Secure" in header
    assert f"Max-Age={PENDING_LOGIN_TTL}" in header
