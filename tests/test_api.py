"""Panel API testleri. Gerçek Kick yok: sahte bot ve httpx.MockTransport kullanılır."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import MAX_BODY_BYTES, MAX_EDITORS, PanelApi, RateLimiter
from src.database import Database
from src.streamer_auth import LOGIN_STATE_COOKIE, SESSION_COOKIE, StreamerAuth, hash_session_token

ORIGIN = "https://testserver"
OWNER_ID = 100
EDITOR_ID = 200
STRANGER_ID = 300


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class FakeChannels:
    is_legacy = False

    def get(self, _broadcaster_user_id: int) -> None:
        return None  # Testlerde ayar deposu her seferinde veritabanından açılır


class FakeKickApi:
    """Sadece panelin kullandığı get_channel_by_slug."""

    def __init__(self) -> None:
        self.channels: dict[str, dict[str, Any]] = {}
        self.calls: list[str] = []

    async def get_channel_by_slug(self, slug: str) -> dict[str, Any] | None:
        self.calls.append(slug)
        return self.channels.get(slug)


class FakeBot:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.api = FakeKickApi()
        self.channels = FakeChannels()
        self.subscribe_ok = True
        self.added: list[tuple[int, str]] = []

    async def add_channel(self, broadcaster_user_id: int, slug: str) -> bool:
        self.db.add_channel(broadcaster_user_id, slug)
        self.added.append((broadcaster_user_id, slug))
        return self.subscribe_ok

    async def remove_channel(self, broadcaster_user_id: int) -> bool:
        row = self.db.get_channel(broadcaster_user_id)
        if row is None or not row["active"]:
            return False
        self.db.set_channel_active(broadcaster_user_id, False)
        return True


class FakeKick:
    """Yayıncı girişi için Kick'in OAuth ve kullanıcı uç noktaları."""

    def __init__(self) -> None:
        self.user = {"user_id": OWNER_ID, "name": "Yayinci"}

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "a", "refresh_token": "r", "expires_in": 3600})
        if request.url.path == "/oauth/revoke":
            return httpx.Response(200, text="OK")
        if request.url.path == "/public/v1/users":
            return httpx.Response(200, json={"data": [self.user]})
        return httpx.Response(404)


class Env:
    def __init__(self, *, write_limit: int = 30, login_limit: int = 10, with_bot: bool = True) -> None:
        self.db = Database(":memory:")
        self.bot = FakeBot(self.db)
        self.kick = FakeKick()
        self.http = httpx.AsyncClient(transport=httpx.MockTransport(self.kick.handler))
        self.auth = StreamerAuth(
            self.db,
            self.http,
            client_id="cid",
            client_secret="secret",
            redirect_uri="https://testserver/auth/callback",
        )
        self.clock = FakeClock()
        self.panel = PanelApi(
            self.db,
            get_bot=(lambda: self.bot) if with_bot else (lambda: None),
            allowed_origins=[ORIGIN],
            auth=self.auth,
            clock=self.clock,
            write_limit=write_limit,
            login_limit=login_limit,
        )
        self.app = FastAPI()
        self.app.include_router(self.panel.router)
        self._count = 0

    def client(self, user_id: int | None = None, name: str = "kisi") -> TestClient:
        """Verilen kullanıcı adına giriş yapmış bir tarayıcı gibi davranan istemci."""
        client = TestClient(self.app, base_url=ORIGIN, follow_redirects=False)
        if user_id is not None:
            self._count += 1
            token = f"test-token-{user_id}-{self._count}"
            self.db.create_session(hash_session_token(token), user_id, name)
            client.cookies.set(SESSION_COOKIE, token)
            csrf = client.get("/api/me").json()["csrf_token"]
            client.headers.update({"X-CSRF-Token": csrf, "Origin": ORIGIN})
        return client


@pytest.fixture
def env() -> Env:
    e = Env()
    # Sahibin kanalı kayıtlı, EDITOR_ID editör
    e.db.add_channel(OWNER_ID, "yayinci")
    e.db.add_editor(OWNER_ID, EDITOR_ID, "editor")
    return e


def actions(db: Database, channel_id: int) -> list[str]:
    return [row["action"] for row in db.list_audit(channel_id)]


# ---------- Oturum ----------


def test_no_session_is_rejected(env: Env) -> None:
    client = env.client()
    assert client.get("/api/me").status_code == 401
    assert client.get("/api/channels").status_code == 401
    assert client.get(f"/api/channels/{OWNER_ID}/settings").status_code == 401


def test_fake_session_token_is_rejected(env: Env) -> None:
    client = env.client()
    client.cookies.set(SESSION_COOKIE, "uydurma")
    assert client.get("/api/me").status_code == 401


def test_me_returns_user_and_csrf(env: Env) -> None:
    client = env.client(OWNER_ID, "Yayinci")
    data = client.get("/api/me").json()
    assert data["user_id"] == OWNER_ID and data["username"] == "Yayinci"
    assert len(data["csrf_token"]) == 64


def test_responses_are_not_cached(env: Env) -> None:
    client = env.client(OWNER_ID)
    assert client.get("/api/me").headers["cache-control"] == "no-store"


# ---------- Kanallarım ----------


def test_channels_shows_roles(env: Env) -> None:
    owner = env.client(OWNER_ID).get("/api/channels").json()
    assert [(c["broadcaster_user_id"], c["role"]) for c in owner["channels"]] == [(OWNER_ID, "owner")]
    assert owner["own_channel"] == {"broadcaster_user_id": OWNER_ID, "registered": True, "active": True}

    editor = env.client(EDITOR_ID).get("/api/channels").json()
    assert [(c["broadcaster_user_id"], c["role"]) for c in editor["channels"]] == [(OWNER_ID, "editor")]
    assert editor["own_channel"]["registered"] is False

    assert env.client(STRANGER_ID).get("/api/channels").json()["channels"] == []


def test_channels_shows_forbidden_warning(env: Env) -> None:
    env.db.record_forbidden(OWNER_ID)
    channel = env.client(OWNER_ID).get("/api/channels").json()["channels"][0]
    assert channel["needs_mod"] is True and channel["last_forbidden_at"] is not None


# ---------- Ayarlar: yetki ----------


def test_owner_and_editor_can_read_settings(env: Env) -> None:
    for uid in (OWNER_ID, EDITOR_ID):
        resp = env.client(uid).get(f"/api/channels/{OWNER_ID}/settings")
        assert resp.status_code == 200
        assert resp.json()["version"] == 0
        assert "word_filter" in resp.json()["settings"]


def test_other_channel_id_is_rejected(env: Env) -> None:
    env.db.add_channel(STRANGER_ID, "baskasi")
    client = env.client(OWNER_ID)
    assert client.get(f"/api/channels/{STRANGER_ID}/settings").status_code == 403
    resp = client.put(f"/api/channels/{STRANGER_ID}/settings", json={"settings": {}, "version": 0})
    assert resp.status_code == 403
    assert env.db.load_settings(STRANGER_ID) == (None, 0)


def test_stranger_cannot_touch_owner_channel(env: Env) -> None:
    client = env.client(STRANGER_ID)
    assert client.get(f"/api/channels/{OWNER_ID}/settings").status_code == 403
    assert client.put(f"/api/channels/{OWNER_ID}/settings", json={"settings": {}, "version": 0}).status_code == 403
    assert client.post(f"/api/channels/{OWNER_ID}/bot").status_code == 403
    assert client.delete(f"/api/channels/{OWNER_ID}/bot").status_code == 403
    assert client.post(f"/api/channels/{OWNER_ID}/editors", json={"slug": "x"}).status_code == 403
    assert client.get(f"/api/channels/{OWNER_ID}/audit").status_code == 403


def test_unknown_channel_does_not_leak_existence(env: Env) -> None:
    # Var olmayan kanal ile yetkisiz kanal aynı cevabı alır
    client = env.client(STRANGER_ID)
    assert client.get("/api/channels/999999/settings").status_code == 403


@pytest.mark.parametrize("bad_id", ["0", "-5", str(2**70), "abc"])
def test_invalid_channel_ids_rejected(env: Env, bad_id: str) -> None:
    resp = env.client(OWNER_ID).get(f"/api/channels/{bad_id}/settings")
    assert resp.status_code in (403, 422)


# ---------- Ayarlar: kaydetme ----------


def test_save_settings_with_version(env: Env) -> None:
    client = env.client(EDITOR_ID, "editor")
    current = client.get(f"/api/channels/{OWNER_ID}/settings").json()
    settings = current["settings"]
    settings["command_prefix"] = "?"
    resp = client.put(f"/api/channels/{OWNER_ID}/settings", json={"settings": settings, "version": 0})
    assert resp.status_code == 200, resp.text
    assert resp.json()["version"] == 1
    assert resp.json()["settings"]["command_prefix"] == "?"
    audit = env.db.list_audit(OWNER_ID)
    assert audit[0]["action"] == "settings.update"
    assert audit[0]["actor_user_id"] == EDITOR_ID


def test_stale_version_gets_conflict(env: Env) -> None:
    owner = env.client(OWNER_ID)
    editor = env.client(EDITOR_ID)
    url = f"/api/channels/{OWNER_ID}/settings"
    assert owner.put(url, json={"settings": {"command_prefix": "?"}, "version": 0}).status_code == 200
    # Editör eski sürümü (0) görmüştü
    resp = editor.put(url, json={"settings": {"command_prefix": "#"}, "version": 0})
    assert resp.status_code == 409
    assert resp.json()["current_version"] == 1
    assert resp.json()["code"] == "version_conflict"
    assert env.db.load_settings(OWNER_ID)[0]["command_prefix"] == "?"


@pytest.mark.parametrize(
    "body",
    [
        {"version": 0},
        {"settings": [], "version": 0},
        {"settings": {}},
        {"settings": {}, "version": -1},
        {"settings": {}, "version": True},
        {"settings": {}, "version": "1"},
        [],
        "metin",
    ],
)
def test_bad_settings_body(env: Env, body: Any) -> None:
    resp = env.client(OWNER_ID).put(f"/api/channels/{OWNER_ID}/settings", json=body)
    assert resp.status_code == 400


def test_invalid_values_are_cleaned(env: Env) -> None:
    resp = env.client(OWNER_ID).put(
        f"/api/channels/{OWNER_ID}/settings",
        json={"settings": {"command_prefix": "çok uzun", "word_filter": {"words": ["kötü", 5, None]}}, "version": 0},
    )
    assert resp.status_code == 200
    saved = resp.json()["settings"]
    assert saved["command_prefix"] == "!"
    assert [w["word"] for w in saved["word_filter"]["words"]] == ["kötü"]


# ---------- CSRF, Origin, boyut ----------


def test_write_without_csrf_rejected(env: Env) -> None:
    client = env.client(OWNER_ID)
    del client.headers["X-CSRF-Token"]
    resp = client.put(f"/api/channels/{OWNER_ID}/settings", json={"settings": {}, "version": 0})
    assert resp.status_code == 403 and resp.json()["code"] == "csrf"


def test_csrf_of_other_session_rejected(env: Env) -> None:
    owner = env.client(OWNER_ID)
    editor = env.client(EDITOR_ID)
    owner.headers["X-CSRF-Token"] = editor.headers["X-CSRF-Token"]
    resp = owner.put(f"/api/channels/{OWNER_ID}/settings", json={"settings": {}, "version": 0})
    assert resp.status_code == 403


def test_foreign_origin_rejected(env: Env) -> None:
    client = env.client(OWNER_ID)
    client.headers["Origin"] = "https://kotu-site.example"
    resp = client.put(f"/api/channels/{OWNER_ID}/settings", json={"settings": {}, "version": 0})
    assert resp.status_code == 403
    assert env.db.load_settings(OWNER_ID) == (None, 0)


def test_missing_origin_still_works_with_csrf(env: Env) -> None:
    client = env.client(OWNER_ID)
    del client.headers["Origin"]
    resp = client.put(f"/api/channels/{OWNER_ID}/settings", json={"settings": {}, "version": 0})
    assert resp.status_code == 200


def test_body_too_large(env: Env) -> None:
    client = env.client(OWNER_ID)
    big = b'{"settings": {"x": "' + b"a" * (MAX_BODY_BYTES + 10) + b'"}, "version": 0}'
    resp = client.put(
        f"/api/channels/{OWNER_ID}/settings", content=big, headers={"Content-Type": "application/json"}
    )
    assert resp.status_code == 413


def test_wrong_content_type(env: Env) -> None:
    client = env.client(OWNER_ID)
    resp = client.put(
        f"/api/channels/{OWNER_ID}/settings",
        content=b"settings=1",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 415


def test_broken_json(env: Env) -> None:
    client = env.client(OWNER_ID)
    resp = client.put(
        f"/api/channels/{OWNER_ID}/settings", content=b"{bozuk", headers={"Content-Type": "application/json"}
    )
    assert resp.status_code == 400


# ---------- Hız sınırı ----------


def test_write_rate_limit() -> None:
    e = Env(write_limit=3)
    e.db.add_channel(OWNER_ID, "yayinci")
    client = e.client(OWNER_ID)
    url = f"/api/channels/{OWNER_ID}/settings"
    codes = [client.put(url, json={"settings": {}, "version": 99}).status_code for _ in range(4)]
    assert codes == [409, 409, 409, 429]
    e.clock.now += 61
    assert client.put(url, json={"settings": {}, "version": 0}).status_code == 200


def test_login_rate_limit() -> None:
    e = Env(login_limit=2)
    client = e.client()
    codes = [client.get("/auth/login").status_code for _ in range(3)]
    assert codes == [302, 302, 429]


def test_rate_limiter_key_cap() -> None:
    clock = FakeClock()
    limiter = RateLimiter(1, 60, clock=clock, max_keys=3)
    for i in range(10):
        assert limiter.hit(f"k{i}")
    assert len(limiter._hits) <= 3
    assert not limiter.hit("k9")


# ---------- Botu ekle / çıkar ----------


def test_owner_adds_bot_to_own_channel() -> None:
    e = Env()
    e.bot.api.channels["yeni_kanal"] = {"broadcaster_user_id": OWNER_ID, "slug": "yeni_kanal"}
    client = e.client(OWNER_ID, "Yeni_Kanal")
    assert client.get("/api/channels").json()["own_channel"]["registered"] is False
    resp = client.post(f"/api/channels/{OWNER_ID}/bot")
    assert resp.status_code == 200, resp.text
    assert resp.json()["subscribed"] is True
    assert e.bot.added == [(OWNER_ID, "yeni_kanal")]
    assert actions(e.db, OWNER_ID) == ["bot.add"]


def test_add_bot_dash_slug_fallback() -> None:
    e = Env()
    e.bot.api.channels["yeni-kanal"] = {"broadcaster_user_id": OWNER_ID, "slug": "yeni-kanal"}
    resp = e.client(OWNER_ID, "yeni_kanal").post(f"/api/channels/{OWNER_ID}/bot")
    assert resp.status_code == 200
    assert e.bot.added == [(OWNER_ID, "yeni-kanal")]


def test_add_bot_rejects_channel_of_someone_else() -> None:
    e = Env()
    # Kick'te bu ad başka birinin kanalı
    e.bot.api.channels["yayinci"] = {"broadcaster_user_id": STRANGER_ID, "slug": "yayinci"}
    resp = e.client(OWNER_ID, "yayinci").post(f"/api/channels/{OWNER_ID}/bot")
    assert resp.status_code == 404
    assert e.bot.added == []


def test_add_bot_to_other_id_rejected(env: Env) -> None:
    resp = env.client(OWNER_ID).post(f"/api/channels/{STRANGER_ID}/bot")
    assert resp.status_code == 403
    assert env.bot.added == []


def test_editor_cannot_add_or_remove_bot(env: Env) -> None:
    client = env.client(EDITOR_ID)
    assert client.post(f"/api/channels/{OWNER_ID}/bot").status_code == 403
    assert client.delete(f"/api/channels/{OWNER_ID}/bot").status_code == 403
    assert env.db.get_channel(OWNER_ID)["active"] is True


def test_add_bot_not_subscribed_yet(env: Env) -> None:
    env.bot.subscribe_ok = False
    resp = env.client(OWNER_ID).post(f"/api/channels/{OWNER_ID}/bot")
    assert resp.status_code == 200 and resp.json()["subscribed"] is False


def test_add_bot_without_running_bot() -> None:
    e = Env(with_bot=False)
    resp = e.client(OWNER_ID).post(f"/api/channels/{OWNER_ID}/bot")
    assert resp.status_code == 503


def test_remove_bot(env: Env) -> None:
    client = env.client(OWNER_ID)
    assert client.delete(f"/api/channels/{OWNER_ID}/bot").status_code == 200
    assert env.db.get_channel(OWNER_ID)["active"] is False
    assert "bot.remove" in actions(env.db, OWNER_ID)
    assert client.delete(f"/api/channels/{OWNER_ID}/bot").status_code == 404


# ---------- Editörler ----------


def test_owner_manages_editors(env: Env) -> None:
    env.bot.api.channels["yardimci"] = {"broadcaster_user_id": STRANGER_ID, "slug": "yardimci"}
    owner = env.client(OWNER_ID)
    stranger = env.client(STRANGER_ID)
    assert stranger.get(f"/api/channels/{OWNER_ID}/settings").status_code == 403

    resp = owner.post(f"/api/channels/{OWNER_ID}/editors", json={"slug": " Yardimci "})
    assert resp.status_code == 200, resp.text
    assert stranger.get(f"/api/channels/{OWNER_ID}/settings").status_code == 200
    ids = [e["user_id"] for e in owner.get(f"/api/channels/{OWNER_ID}/editors").json()["editors"]]
    assert ids == [EDITOR_ID, STRANGER_ID]

    assert owner.delete(f"/api/channels/{OWNER_ID}/editors/{STRANGER_ID}").status_code == 200
    assert stranger.get(f"/api/channels/{OWNER_ID}/settings").status_code == 403
    assert owner.delete(f"/api/channels/{OWNER_ID}/editors/{STRANGER_ID}").status_code == 404
    assert actions(env.db, OWNER_ID)[:2] == ["editor.remove", "editor.add"]


def test_editor_cannot_manage_editors(env: Env) -> None:
    env.bot.api.channels["yardimci"] = {"broadcaster_user_id": STRANGER_ID, "slug": "yardimci"}
    editor = env.client(EDITOR_ID)
    assert editor.get(f"/api/channels/{OWNER_ID}/editors").status_code == 403
    assert editor.post(f"/api/channels/{OWNER_ID}/editors", json={"slug": "yardimci"}).status_code == 403
    assert editor.delete(f"/api/channels/{OWNER_ID}/editors/{EDITOR_ID}").status_code == 403
    assert editor.get(f"/api/channels/{OWNER_ID}/audit").status_code == 403
    assert not env.db.is_editor(OWNER_ID, STRANGER_ID)


def test_add_editor_errors(env: Env) -> None:
    env.bot.api.channels["yayinci"] = {"broadcaster_user_id": OWNER_ID, "slug": "yayinci"}
    owner = env.client(OWNER_ID)
    url = f"/api/channels/{OWNER_ID}/editors"
    assert owner.post(url, json={"slug": "yok"}).status_code == 404
    assert owner.post(url, json={"slug": "yayinci"}).status_code == 400  # kendisi
    assert owner.post(url, json={"slug": "geçersiz ad!"}).status_code == 400
    assert owner.post(url, json={}).status_code == 400


def test_editor_limit(env: Env) -> None:
    for i in range(MAX_EDITORS - 1):  # fixture'da zaten 1 editör var
        env.db.add_editor(OWNER_ID, 1000 + i, f"e{i}")
    env.bot.api.channels["fazla"] = {"broadcaster_user_id": 5000, "slug": "fazla"}
    resp = env.client(OWNER_ID).post(f"/api/channels/{OWNER_ID}/editors", json={"slug": "fazla"})
    assert resp.status_code == 400
    assert not env.db.is_editor(OWNER_ID, 5000)


def test_owner_reads_audit(env: Env) -> None:
    owner = env.client(OWNER_ID)
    owner.put(f"/api/channels/{OWNER_ID}/settings", json={"settings": {}, "version": 0})
    entries = owner.get(f"/api/channels/{OWNER_ID}/audit").json()["entries"]
    assert entries[0]["action"] == "settings.update"


# ---------- Giriş / çıkış ----------


def test_login_flow_creates_session(env: Env) -> None:
    client = env.client()
    resp = client.get("/auth/login")
    assert resp.status_code == 302
    state = parse_qs(urlparse(resp.headers["location"]).query)["state"][0]
    assert client.cookies.get(LOGIN_STATE_COOKIE) == state

    resp = client.get("/auth/callback", params={"code": "kod", "state": state})
    assert resp.status_code == 303 and resp.headers["location"] == "/panel/"
    assert client.cookies.get(SESSION_COOKIE)
    assert client.get("/api/me").json()["user_id"] == OWNER_ID
    cookie_header = ";".join(resp.headers.get_list("set-cookie")).lower()
    assert "httponly" in cookie_header and "secure" in cookie_header and "samesite=lax" in cookie_header


def test_callback_with_wrong_state(env: Env) -> None:
    client = env.client()
    client.get("/auth/login")
    resp = client.get("/auth/callback", params={"code": "kod", "state": "baska"})
    assert resp.status_code == 400
    assert client.cookies.get(SESSION_COOKIE) is None


def test_callback_error_message_is_escaped(env: Env) -> None:
    resp = env.client().get("/auth/callback", params={"error": "<script>"})
    assert resp.status_code == 400 and "<script>" not in resp.text


def test_logout_requires_csrf_then_ends_session(env: Env) -> None:
    client = env.client(OWNER_ID)
    csrf = client.headers.pop("X-CSRF-Token")
    assert client.post("/auth/logout").status_code == 403
    assert client.get("/api/me").status_code == 200
    client.headers["X-CSRF-Token"] = csrf
    assert client.post("/auth/logout").status_code == 200
    assert client.get("/api/me").status_code == 401


def test_maintenance_purges_expired_sessions(env: Env) -> None:
    env.client(OWNER_ID)
    env.db._clock = lambda: 10**10  # Çok ileri bir zaman: oturum süresi dolmuş olur
    assert env.panel.run_maintenance() >= 1
