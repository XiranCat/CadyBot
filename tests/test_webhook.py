"""Webhook imza doğrulama testleri. Kendi ürettiğimiz bir anahtarla Kick'i taklit ediyoruz."""

import base64
import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi.testclient import TestClient

from src import webhook
from src.bot import ActivityLog, Bot
from src.config import Config
from src.settings_store import SettingsStore

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def sign(message_id: str, timestamp: str, body: bytes) -> str:
    data = f"{message_id}.{timestamp}.".encode() + body
    return base64.b64encode(KEY.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode()


@pytest.fixture
def client(tmp_path, monkeypatch):
    received = []

    async def fake_setup_loop(self):
        return None

    async def fake_load_key(self, force=False):
        return KEY.public_key()

    async def fake_handle(self, payload):
        received.append(payload)

    monkeypatch.setattr(Bot, "setup_loop", fake_setup_loop)
    monkeypatch.setattr(Bot, "handle_chat_event", fake_handle)
    monkeypatch.setattr(webhook.SignatureVerifier, "_load_key", fake_load_key)

    config = Config("id", "secret", "botum", "kanal", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path)
    app = webhook.create_app(config, SettingsStore(tmp_path / "s.json"), ActivityLog(), webhook.Runtime())
    with TestClient(app) as c:
        c.received = received
        yield c


def send(client, body: dict, *, message_id="01ABC", timestamp=None, signature=None, event="chat.message.sent"):
    raw = json.dumps(body).encode()
    timestamp = timestamp or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    headers = {
        "Kick-Event-Message-Id": message_id,
        "Kick-Event-Message-Timestamp": timestamp,
        "Kick-Event-Signature": signature or sign(message_id, timestamp, raw),
        "Kick-Event-Type": event,
        "Content-Type": "application/json",
    }
    return client.post("/webhook", content=raw, headers=headers)


def test_valid_signature_accepted(client):
    assert send(client, {"content": "hi"}).status_code == 200
    assert client.received == [{"content": "hi"}]


def test_requests_are_counted_and_saved_on_shutdown(tmp_path, monkeypatch):
    """Gelen her istek (geçersiz olanlar dahil) tünel sayacına girer; kapanırken diske yazılır."""

    async def fake_setup_loop(self):
        return None

    monkeypatch.setattr(Bot, "setup_loop", fake_setup_loop)
    config = Config("id", "secret", "botum", "kanal", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path)
    app = webhook.create_app(config, SettingsStore(tmp_path / "s.json"), ActivityLog(), webhook.Runtime())
    with TestClient(app) as c:
        c.get("/")
        c.post("/webhook", content=b"{}")  # imzasız: reddedilir ama ngrok yine sayar
        c.get("/yok")
        assert app.state.usage.count == 3
    saved = json.loads((tmp_path / "usage.json").read_text(encoding="utf-8"))
    assert saved["count"] == 3


def test_duplicate_event_processed_once(client):
    send(client, {"content": "hi"}, message_id="same")
    send(client, {"content": "hi"}, message_id="same")
    assert len(client.received) == 1


def test_bad_signature_rejected(client):
    other = base64.b64encode(b"x" * 256).decode()
    assert send(client, {"content": "hi"}, signature=other).status_code == 401
    assert send(client, {"content": "hi"}, signature="%%%").status_code == 401
    assert client.received == []


def test_missing_headers_rejected(client):
    assert client.post("/webhook", content=b"{}").status_code == 400


def test_old_event_rejected(client):
    old = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert send(client, {"content": "hi"}, timestamp=old).status_code == 400


def test_other_event_types_ignored(client):
    assert send(client, {"x": 1}, event="channel.followed").status_code == 200
    assert client.received == []


def test_login_redirects_to_kick(client):
    resp = client.get("/login", follow_redirects=False)
    assert resp.status_code in (302, 307)
    location = resp.headers["location"]
    assert location.startswith("https://id.kick.com/oauth/authorize?")
    assert "code_challenge_method=S256" in location


def test_callback_with_unknown_state(client):
    resp = client.get("/callback?code=abc&state=bilinmeyen")
    assert "Giriş başarısız" in resp.text


def test_unexpected_error_is_logged(tmp_path, monkeypatch, caplog):
    async def fake_setup_loop(self):
        return None

    async def fake_load_key(self, force=False):
        return KEY.public_key()

    async def broken_handle(self, payload):
        raise KeyError("beklenmedik")

    monkeypatch.setattr(Bot, "setup_loop", fake_setup_loop)
    monkeypatch.setattr(Bot, "handle_chat_event", broken_handle)
    monkeypatch.setattr(webhook.SignatureVerifier, "_load_key", fake_load_key)

    config = Config("id", "secret", "botum", "kanal", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path)
    app = webhook.create_app(config, SettingsStore(tmp_path / "s.json"), ActivityLog(), webhook.Runtime())
    with TestClient(app) as c:
        assert send(c, {"content": "hi"}).status_code == 200
    assert "Chat mesajı işlenirken beklenmeyen hata" in caplog.text


def test_status_page_hides_channel_info(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "kanal" not in resp.text.lower()


def test_oversized_webhook_rejected_before_reading(client):
    resp = client.post("/webhook", content=b"x" * (70 * 1024))
    assert resp.status_code == 413


# ---------- Yayıncı paneli bağlantısı (müdür) ----------


def make_app(tmp_path, monkeypatch, channels, **config_extra):
    async def fake_setup_loop(self):
        return None

    monkeypatch.setattr(Bot, "setup_loop", fake_setup_loop)
    config = Config(
        "id", "secret", "botum", "", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path, **config_extra
    )
    return webhook.create_app(config, channels, ActivityLog(), webhook.Runtime())


def test_panel_routes_exist_in_multichannel_mode(tmp_path, monkeypatch):
    """Çok kanal modunda panel API'si bağlı: girişsiz istek 401, giriş Kick'e doğru dönüş adresiyle gider."""
    from urllib.parse import parse_qs, urlparse

    from src.channel_registry import ChannelRegistry
    from src.database import Database

    db = Database(":memory:")
    app = make_app(tmp_path, monkeypatch, ChannelRegistry(db))
    with TestClient(app) as c:
        assert c.get("/api/me").status_code == 401
        resp = c.get("/auth/login", follow_redirects=False)
        assert resp.status_code in (302, 303, 307)
        target = urlparse(resp.headers["location"])
        assert target.netloc == "id.kick.com"
        assert parse_qs(target.query)["redirect_uri"] == ["http://localhost:8000/auth/callback"]
    db.close()


def test_panel_routes_absent_in_single_channel_mode(tmp_path, monkeypatch):
    """Tek kanal modunda yayıncı paneli yok."""
    app = make_app(tmp_path, monkeypatch, SettingsStore(tmp_path / "s.json"))
    with TestClient(app) as c:
        assert c.get("/api/me").status_code == 404
        assert c.get("/auth/login", follow_redirects=False).status_code == 404


# ---------- Panel dosyalarının sunulması (müdür) ----------


@contextmanager
def multichannel_client(tmp_path, monkeypatch):
    from src.channel_registry import ChannelRegistry
    from src.database import Database

    db = Database(":memory:")
    try:
        with TestClient(make_app(tmp_path, monkeypatch, ChannelRegistry(db))) as c:
            yield c
    finally:
        db.close()


def test_panel_page_served_with_security_headers(tmp_path, monkeypatch):
    with multichannel_client(tmp_path, monkeypatch) as c:
        resp = c.get("/panel/")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/html")
        assert "default-src 'self'" in resp.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["cache-control"] == "no-cache"
        js = c.get("/panel/app.js")
        assert js.status_code == 200 and "javascript" in js.headers["content-type"]
        assert js.headers["x-content-type-options"] == "nosniff"


def test_panel_logo_served_with_security_headers(tmp_path, monkeypatch):
    """Panel logosu panel/ içinden, panelin güvenlik başlıklarıyla gelmeli."""
    with multichannel_client(tmp_path, monkeypatch) as c:
        resp = c.get("/panel/logo.webp")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/webp"
        assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.content[:4] == b"RIFF" and resp.content[8:12] == b"WEBP"


def test_panel_without_slash_redirects(tmp_path, monkeypatch):
    with multichannel_client(tmp_path, monkeypatch) as c:
        resp = c.get("/panel", follow_redirects=False)
        assert resp.status_code in (301, 302, 307, 308)
        assert resp.headers["location"].endswith("/panel/")


def test_panel_cannot_read_project_files(tmp_path, monkeypatch):
    """/panel/ dışındaki dosyalar (.env, src/) okunamamalı."""
    with multichannel_client(tmp_path, monkeypatch) as c:
        for path in ("/panel/%2e%2e/.env", "/panel/..%2f.env", "/panel/%2e%2e/src/config.py", "/panel/..%5c.env"):
            resp = c.get(path)
            assert resp.status_code in (400, 404), path
            assert "KICK_CLIENT" not in resp.text and "load_dotenv" not in resp.text


def test_security_headers_only_on_panel(tmp_path, monkeypatch):
    with multichannel_client(tmp_path, monkeypatch) as c:
        assert "content-security-policy" not in c.get("/").headers


def test_panel_absent_in_single_channel_mode(tmp_path, monkeypatch):
    app = make_app(tmp_path, monkeypatch, SettingsStore(tmp_path / "s.json"))
    with TestClient(app) as c:
        assert c.get("/panel/").status_code == 404
