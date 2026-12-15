"""Web paneli için ayar API'si (yayıncı ve editörlerin kullandığı uç noktalar).

Uç noktalar:
- GET  /auth/login, GET /auth/callback, POST /auth/logout  : yayıncı girişi (bot girişi /login, /callback ayrı)
- GET  /api/me                                            : giriş yapan kişi + CSRF anahtarı
- GET  /api/channels                                      : sahibi/editörü olduğum kanallar
- GET/PUT /api/channels/{id}/settings                     : ayarları oku/kaydet (sürüm kontrolüyle)
- POST/DELETE /api/channels/{id}/bot                      : botu kanala ekle/çıkar (sadece sahip)
- GET/POST /api/channels/{id}/editors, DELETE .../{user}  : editörler (sadece sahip)
- GET  /api/channels/{id}/audit                           : işlem kaydı (sadece sahip)

Korumalar:
- Oturum çerezi (HttpOnly, Secure, SameSite=Lax) + her yazma isteğinde X-CSRF-Token başlığı ve Origin kontrolü.
  CSRF: başka bir sitenin, senin tarayıcını kullanıp senin adına istek atması. Benzetme: imzasız çek;
  cüzdanın (çerez) sende olsa bile imza (CSRF anahtarı) yoksa banka ödemez.
- Hız sınırı: giriş isteklerine IP başına, yazma isteklerine kullanıcı başına.
- İstek gövdesi en fazla MAX_BODY_BYTES; sadece application/json.
- Her değişiklik audit_log'a yazılır.

Tek süreç (worker) çalışmalı: bekleyen girişler, hız sınırı sayaçları ve CSRF sırrı bellektedir.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .database import Actor, ChannelNotFoundError, Database, DatabaseError, VersionConflictError
from .kick_api import KickApiError
from .permissions import PermissionDenied, Role, require_member, require_owner, valid_channel_id
from .settings_store import SettingsStore
from .streamer_auth import (
    LOGIN_STATE_COOKIE,
    SESSION_COOKIE,
    SessionUser,
    StreamerAuth,
    StreamerAuthError,
    clear_login_state_cookie,
    clear_session_cookie,
    hash_session_token,
    set_login_state_cookie,
    set_session_cookie,
)

if TYPE_CHECKING:
    from .bot import Bot

log = logging.getLogger(__name__)

MAX_BODY_BYTES = 256 * 1024
CSRF_HEADER = "X-CSRF-Token"
MAX_EDITORS = 20
# Doğrulanmamış Kick uygulaması en fazla bu kadar kanala abone olabilir
MAX_CHANNELS = 1000
SLUG_PATTERN = re.compile(r"[a-z0-9_-]{1,25}")
MAINTENANCE_SECONDS = 3600

LOGIN_LIMIT = 10  # IP başına, pencere süresinde
WRITE_LIMIT = 30  # Kullanıcı başına, pencere süresinde
RATE_WINDOW_SECONDS = 60

NO_STORE = {"Cache-Control": "no-store"}


class ApiError(Exception):
    """Kullanıcıya gösterilebilir hata; mesajda gizli bilgi yok."""

    def __init__(self, status: int, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra


class RateLimiter:
    """Kayan pencere hız sınırı. Benzetme: turnike; dakikada belli sayıdan fazla geçirmez.

    Bellek şişmesin diye en fazla max_keys anahtar tutulur; dolarsa en eski anahtar atılır.
    """

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        if limit < 1 or window_seconds <= 0 or max_keys < 1:
            raise ValueError("limit, window_seconds ve max_keys pozitif olmalı.")
        self.limit = limit
        self.window = window_seconds
        self.max_keys = max_keys
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}

    def hit(self, key: str) -> bool:
        """İsteği sayar. Sınır aşıldıysa False (istek reddedilmeli)."""
        now = self._clock()
        hits = self._hits.get(key)
        if hits is None:
            if len(self._hits) >= self.max_keys:
                self.cleanup()
                while len(self._hits) >= self.max_keys:
                    del self._hits[next(iter(self._hits))]
            hits = self._hits[key] = deque()
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True

    def cleanup(self) -> None:
        """Süresi geçmiş sayaçları siler."""
        now = self._clock()
        for key in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window]:
            del self._hits[key]


def _error(status: int, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": message, **extra}, status_code=status, headers=NO_STORE)


def _ok(data: dict[str, Any], status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers=NO_STORE)


def _page(status: int, title: str, message: str) -> HTMLResponse:
    body = (
        "<!doctype html><html lang='tr'><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title>"
        "<body style='font-family:sans-serif;max-width:600px;margin:40px auto'>"
        f"<h2>{html.escape(title)}</h2><p>{html.escape(message)}</p>"
        "<p><a href='/auth/login'>Tekrar giriş yap</a></p></body></html>"
    )
    return HTMLResponse(body, status_code=status, headers=NO_STORE)


def _client_ip(request: Request) -> str:
    # Ters vekil (Caddy) arkasında doğru IP için uvicorn --proxy-headers ile çalıştırılmalı
    return request.client.host if request.client else "?"


def _channel_view(row: dict[str, Any], role: str | None) -> dict[str, Any]:
    """Panele gönderilen kanal bilgisi. last_forbidden_at doluysa bot moderatör değil uyarısı gösterilir."""
    return {
        "broadcaster_user_id": row["broadcaster_user_id"],
        "slug": row["slug"],
        "active": bool(row["active"]),
        "role": role,
        "last_forbidden_at": row["last_forbidden_at"],
        "needs_mod": row["last_forbidden_at"] is not None,
    }


def _kick_channel_id(item: Any) -> int | None:
    """Kick'in kanal cevabından broadcaster_user_id'yi güvenle çıkarır."""
    if not isinstance(item, dict):
        return None
    value = item.get("broadcaster_user_id")
    return value if valid_channel_id(value) else None


class PanelApi:
    """Panel uç noktaları. webhook.create_app içinde `app.include_router(panel.router)` ile bağlanır.

    auth (StreamerAuth) bir HTTP istemcisi ister; o yüzden sunucu açılırken attach() ile verilir.
    get_bot: çalışan botu döndürür (bot henüz yoksa None; o zaman ilgili istekler 503 alır).
    allowed_origins: yazma isteklerinde kabul edilen Origin başlıkları (ör. "https://bot.alan-adi").
    """

    def __init__(
        self,
        db: Database,
        *,
        get_bot: Callable[[], Bot | None],
        allowed_origins: Iterable[str],
        panel_url: str = "/panel/",
        auth: StreamerAuth | None = None,
        clock: Callable[[], float] = time.monotonic,
        login_limit: int = LOGIN_LIMIT,
        write_limit: int = WRITE_LIMIT,
        rate_window_seconds: float = RATE_WINDOW_SECONDS,
    ) -> None:
        if not panel_url.startswith("/") or panel_url.startswith("//"):
            raise ValueError("panel_url aynı sitede bir yol olmalı (/ ile başlamalı).")
        self.db = db
        self.get_bot = get_bot
        self.allowed_origins = {o.rstrip("/").lower() for o in allowed_origins if o}
        self.panel_url = panel_url
        self.auth = auth
        # CSRF sırrı her açılışta yeni: sunucu yeniden başlarsa panel /api/me ile yeni anahtar alır
        self._csrf_secret = secrets.token_bytes(32)
        self.login_limiter = RateLimiter(login_limit, rate_window_seconds, clock=clock)
        self.write_limiter = RateLimiter(write_limit, rate_window_seconds, clock=clock)
        self.router = APIRouter()
        self._register_routes()

    def attach(self, auth: StreamerAuth) -> None:
        """Sunucu açılırken yayıncı girişini bağlar."""
        self.auth = auth

    # ---------- Bakım ----------

    def run_maintenance(self) -> int:
        """Süresi dolmuş oturumları ve eski hız sayaçlarını siler. Silinen oturum sayısını döndürür."""
        self.login_limiter.cleanup()
        self.write_limiter.cleanup()
        if self.auth is None:
            return 0
        try:
            return self.auth.purge_expired()
        except DatabaseError as exc:
            log.error("Süresi dolmuş oturumlar silinemedi: %s", exc)
            return 0

    async def maintenance_loop(self, interval: float = MAINTENANCE_SECONDS) -> None:
        """Arka planda periyodik bakım (webhook lifespan'inde başlatılmalı)."""
        while True:
            self.run_maintenance()
            await asyncio.sleep(interval)

    # ---------- Yardımcılar ----------

    def _require_auth(self) -> StreamerAuth:
        if self.auth is None:
            raise ApiError(503, "Giriş sistemi henüz hazır değil, birazdan tekrar dene.")
        return self.auth

    def _require_bot(self) -> Bot:
        bot = self.get_bot()
        if bot is None or bot.channels.is_legacy:
            raise ApiError(503, "Bot henüz hazır değil, birazdan tekrar dene.")
        return bot

    def csrf_token(self, session_token: str) -> str:
        """Oturuma bağlı CSRF anahtarı (sunucuda saklanmaz, her seferinde yeniden hesaplanır)."""
        digest = hash_session_token(session_token).encode("ascii")
        return hmac.new(self._csrf_secret, b"csrf:" + digest, hashlib.sha256).hexdigest()

    def _session(self, request: Request) -> tuple[SessionUser, str]:
        token = request.cookies.get(SESSION_COOKIE, "")
        user = self._require_auth().get_session_user(token) if token else None
        if user is None:
            raise ApiError(401, "Oturum yok veya süresi doldu. Lütfen tekrar giriş yap.")
        return user, token

    def _check_origin(self, request: Request) -> None:
        origin = request.headers.get("origin")
        # Tarayıcılar POST/PUT/DELETE isteklerinde Origin gönderir; gelmezse CSRF anahtarı yine şart
        if origin is not None and origin.rstrip("/").lower() not in self.allowed_origins:
            raise ApiError(403, "İstek izin verilmeyen bir siteden geldi.")

    def _write_session(self, request: Request) -> SessionUser:
        """Yazma isteği: Origin + oturum + CSRF + hız sınırı."""
        self._check_origin(request)
        user, token = self._session(request)
        sent = request.headers.get(CSRF_HEADER, "")
        if not sent or not hmac.compare_digest(sent.encode("utf-8", "replace"), self.csrf_token(token).encode()):
            raise ApiError(403, "Güvenlik anahtarı (CSRF) geçersiz. Sayfayı yenileyip tekrar dene.", code="csrf")
        if not self.write_limiter.hit(f"user:{user.user_id}"):
            raise ApiError(429, "Çok fazla istek gönderdin, bir dakika bekle.")
        return user

    @staticmethod
    async def _read_json(request: Request) -> Any:
        """Gövdeyi boyut sınırıyla okur ve JSON'a çevirir."""
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ApiError(415, "İstek JSON olmalı (Content-Type: application/json).")
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
            raise ApiError(413, "İstek çok büyük.")
        body = bytearray()
        # Content-Length yalan söyleyebilir veya hiç olmayabilir: okurken de say
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                raise ApiError(413, "İstek çok büyük.")
        try:
            return json.loads(bytes(body))
        except (ValueError, RecursionError) as exc:
            raise ApiError(400, "İstek geçerli bir JSON değil.") from exc

    @staticmethod
    def _actor(user: SessionUser) -> Actor:
        return Actor(user.user_id, user.username)

    def _audit(self, channel_id: int | None, user: SessionUser, action: str, details: Any = None) -> None:
        """İşlem kaydı. Yazılamazsa işlemi bozmayız ama log'a yazarız."""
        try:
            self.db.add_audit(channel_id, self._actor(user), action, details)
        except (DatabaseError, ValueError) as exc:
            log.error("audit_log yazılamadı (%s, %s): %s", action, channel_id, exc)

    def _require_registered_owner(self, channel_id: int, user: SessionUser) -> None:
        if require_member(self.db, channel_id, user.user_id) is not Role.OWNER:
            raise PermissionDenied("Bu işlemi sadece kanalın sahibi yapabilir.")

    async def _guard(self, handler: Callable[..., Awaitable[Response]], *args: Any) -> Response:
        """Bilinen hataları anlaşılır JSON cevabına çevirir."""
        try:
            return await handler(*args)
        except ApiError as exc:
            return _error(exc.status, str(exc), **exc.extra)
        except PermissionDenied as exc:
            return _error(exc.status, str(exc))
        except VersionConflictError as exc:
            return _error(409, str(exc), current_version=exc.current_version, code="version_conflict")
        except ChannelNotFoundError:
            return _error(404, "Kanal kayıtlı değil.")
        except DatabaseError as exc:
            log.error("Panel isteğinde veritabanı hatası: %s", exc)
            return _error(503, "Veritabanına şu an ulaşılamıyor, birazdan tekrar dene.")
        except KickApiError as exc:
            log.warning("Panel isteğinde Kick hatası: %s", exc)
            return _error(502, "Kick'e şu an ulaşılamıyor, birazdan tekrar dene.")

    # ---------- Giriş / çıkış ----------

    async def _login(self, request: Request) -> Response:
        if not self.login_limiter.hit(f"ip:{_client_ip(request)}"):
            return _page(429, "Çok fazla deneme", "Çok sık giriş denedin. Bir dakika bekleyip tekrar dene.")
        start = self._require_auth().start_login()
        response = RedirectResponse(start.url, status_code=302, headers=NO_STORE)
        set_login_state_cookie(response, start.state)
        return response

    async def _callback(self, request: Request) -> Response:
        if not self.login_limiter.hit(f"ip:{_client_ip(request)}"):
            return _page(429, "Çok fazla deneme", "Çok sık giriş denedin. Bir dakika bekleyip tekrar dene.")
        auth = self._require_auth()
        query = request.query_params
        if query.get("error"):
            response: Response = _page(400, "Giriş iptal edildi", "Kick girişi tamamlanmadı.")
            clear_login_state_cookie(response)
            return response
        try:
            new_session = await auth.finish_login(
                query.get("code", ""), query.get("state", ""), request.cookies.get(LOGIN_STATE_COOKIE, "")
            )
        except StreamerAuthError as exc:
            response = _page(400, "Giriş başarısız", str(exc))
            clear_login_state_cookie(response)
            return response
        self._audit(None, new_session.user, "auth.login")
        # 303: tarayıcı panele GET ile gider
        response = RedirectResponse(self.panel_url, status_code=303, headers=NO_STORE)
        clear_login_state_cookie(response)
        set_session_cookie(response, new_session.token, max_age=auth.session_max_age_seconds)
        return response

    async def _logout(self, request: Request) -> Response:
        self._check_origin(request)
        token = request.cookies.get(SESSION_COOKIE, "")
        auth = self._require_auth()
        user = auth.get_session_user(token) if token else None
        if user is not None:
            # Oturum geçerliyse çıkış da CSRF ister (başkası seni zorla çıkaramasın)
            sent = request.headers.get(CSRF_HEADER, "")
            if not sent or not hmac.compare_digest(sent.encode("utf-8", "replace"), self.csrf_token(token).encode()):
                raise ApiError(403, "Güvenlik anahtarı (CSRF) geçersiz. Sayfayı yenileyip tekrar dene.", code="csrf")
            auth.logout(token)
            self._audit(None, user, "auth.logout")
        response = _ok({"ok": True})
        clear_session_cookie(response)
        return response

    # ---------- Kanallar ve ayarlar ----------

    async def _me(self, request: Request) -> Response:
        user, token = self._session(request)
        return _ok({"user_id": user.user_id, "username": user.username, "csrf_token": self.csrf_token(token)})

    async def _channels(self, request: Request) -> Response:
        user, _ = self._session(request)
        rows = self.db.channels_for_user(user.user_id)
        own = self.db.get_channel(user.user_id)
        return _ok(
            {
                "channels": [_channel_view(r, r["role"]) for r in rows],
                "own_channel": {
                    "broadcaster_user_id": user.user_id,
                    "registered": own is not None,
                    "active": bool(own and own["active"]),
                },
            }
        )

    def _store(self, channel_id: int) -> SettingsStore:
        """Bot bu kanalı yüklediyse onun ayar deposu (aynı kilit), yoksa yeni bir depo."""
        bot = self.get_bot()
        if bot is not None and not bot.channels.is_legacy:
            state = bot.channels.get(channel_id)
            if state is not None:
                return state.settings
        return SettingsStore(self.db, channel_id)

    async def _get_settings(self, request: Request, channel_id: int) -> Response:
        user, _ = self._session(request)
        role = require_member(self.db, channel_id, user.user_id)
        store = self._store(channel_id)
        settings = store.get()
        channel = self.db.get_channel(channel_id)
        if channel is None:
            raise ChannelNotFoundError(str(channel_id))
        return _ok({"settings": settings, "version": store.version, "channel": _channel_view(channel, role.value)})

    async def _put_settings(self, request: Request, channel_id: int) -> Response:
        user = self._write_session(request)
        require_member(self.db, channel_id, user.user_id)
        body = await self._read_json(request)
        if not isinstance(body, dict) or not isinstance(body.get("settings"), dict):
            raise ApiError(400, "İstekte 'settings' nesnesi olmalı.")
        version = body.get("version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ApiError(400, "İstekte 'version' (0 veya pozitif tam sayı) olmalı.")
        store = self._store(channel_id)
        # Okuma ile kaydetme arasında yetki alınmış olabilir: await'ten sonra tekrar kontrol
        require_member(self.db, channel_id, user.user_id)
        try:
            new_version = store.save(body["settings"], expected_version=version, actor=self._actor(user))
        except ValueError as exc:
            raise ApiError(400, f"Ayarlar geçersiz: {exc}") from exc
        # Doğrulamada kırpılan/düzeltilen alanlar olabilir: kaydedilen hali geri gönderiyoruz
        return _ok({"settings": store.get(), "version": new_version})

    # ---------- Botu ekle / çıkar ----------

    async def _find_own_slug(self, bot: Bot, user: SessionUser) -> str:
        """Sahibin kanal adını bulur ve Kick'ten bu kanalın gerçekten ona ait olduğunu doğrular."""
        existing = self.db.get_channel(user.user_id)
        if existing is not None:
            return str(existing["slug"])
        name = user.username.strip().lower()
        candidates = list(dict.fromkeys([name, name.replace("_", "-")]))
        for slug in candidates:
            if not SLUG_PATTERN.fullmatch(slug):
                continue
            item = await bot.api.get_channel_by_slug(slug)
            if _kick_channel_id(item) == user.user_id:
                found = item.get("slug") if isinstance(item, dict) else None
                return found.lower() if isinstance(found, str) and SLUG_PATTERN.fullmatch(found.lower()) else slug
        raise ApiError(404, "Kick'te kanalın bulunamadı. Biraz sonra tekrar dene.")

    async def _add_bot(self, request: Request, channel_id: int) -> Response:
        user = self._write_session(request)
        require_owner(channel_id, user.user_id)
        bot = self._require_bot()
        existing = self.db.get_channel(channel_id)
        if (existing is None or not existing["active"]) and len(self.db.list_channels()) >= MAX_CHANNELS:
            raise ApiError(503, "Bot şu an en fazla kanal sayısına ulaştı. Daha sonra tekrar dene.")
        slug = await self._find_own_slug(bot, user)
        try:
            subscribed = await bot.add_channel(channel_id, slug)
        except ValueError as exc:
            raise ApiError(400, "Kanal adı geçersiz.") from exc
        self._audit(channel_id, user, "bot.add", {"slug": slug, "subscribed": subscribed})
        message = (
            "Bot kanala eklendi. Chat'e /mod CadyBot yazarak botu moderatör yapmayı unutma."
            if subscribed
            else "Kanal kaydedildi; chat aboneliği birazdan otomatik denenecek."
        )
        return _ok({"ok": True, "subscribed": subscribed, "slug": slug, "message": message})

    async def _remove_bot(self, request: Request, channel_id: int) -> Response:
        user = self._write_session(request)
        require_owner(channel_id, user.user_id)
        bot = self._require_bot()
        if not await bot.remove_channel(channel_id):
            raise ApiError(404, "Bot bu kanalda değil.")
        self._audit(channel_id, user, "bot.remove")
        return _ok({"ok": True})

    # ---------- Editörler ----------

    async def _list_editors(self, request: Request, channel_id: int) -> Response:
        user, _ = self._session(request)
        self._require_registered_owner(channel_id, user)
        return _ok({"editors": self.db.list_editors(channel_id)})

    async def _add_editor(self, request: Request, channel_id: int) -> Response:
        user = self._write_session(request)
        require_owner(channel_id, user.user_id)
        self._require_registered_owner(channel_id, user)
        body = await self._read_json(request)
        raw = body.get("slug") if isinstance(body, dict) else None
        slug = raw.strip().lower() if isinstance(raw, str) else ""
        if not SLUG_PATTERN.fullmatch(slug):
            raise ApiError(400, "Kanal adı geçersiz (kick.com/ sonrasındaki kısmı yaz).")
        bot = self._require_bot()
        item = await bot.api.get_channel_by_slug(slug)
        editor_id = _kick_channel_id(item)
        if editor_id is None:
            raise ApiError(404, "Bu adla bir Kick kanalı bulunamadı.")
        if editor_id == user.user_id:
            raise ApiError(400, "Kendini editör olarak ekleyemezsin; zaten kanalın sahibisin.")
        # await'ten sonra tekrar kontrol (bu arada başka bir istek kanalı değiştirmiş olabilir)
        self._require_registered_owner(channel_id, user)
        already = self.db.is_editor(channel_id, editor_id)
        if not already and len(self.db.list_editors(channel_id)) >= MAX_EDITORS:
            raise ApiError(400, f"Bir kanala en fazla {MAX_EDITORS} editör eklenebilir.")
        self.db.add_editor(channel_id, editor_id, slug)
        self._audit(channel_id, user, "editor.add", {"user_id": editor_id, "username": slug})
        return _ok({"ok": True, "editor": {"user_id": editor_id, "username": slug}})

    async def _remove_editor(self, request: Request, channel_id: int, editor_user_id: int) -> Response:
        user = self._write_session(request)
        require_owner(channel_id, user.user_id)
        self._require_registered_owner(channel_id, user)
        if not valid_channel_id(editor_user_id) or not self.db.remove_editor(channel_id, editor_user_id):
            raise ApiError(404, "Bu kişi kanalda editör değil.")
        self._audit(channel_id, user, "editor.remove", {"user_id": editor_user_id})
        return _ok({"ok": True})

    async def _audit_log(self, request: Request, channel_id: int) -> Response:
        user, _ = self._session(request)
        self._require_registered_owner(channel_id, user)
        return _ok({"entries": self.db.list_audit(channel_id, limit=100)})

    # ---------- Yönlendirmeler ----------

    def _register_routes(self) -> None:
        r = self.router
        g = self._guard

        @r.get("/auth/login")
        async def auth_login(request: Request) -> Response:
            return await g(self._login, request)

        @r.get("/auth/callback")
        async def auth_callback(request: Request) -> Response:
            return await g(self._callback, request)

        @r.post("/auth/logout")
        async def auth_logout(request: Request) -> Response:
            return await g(self._logout, request)

        @r.get("/api/me")
        async def me(request: Request) -> Response:
            return await g(self._me, request)

        @r.get("/api/channels")
        async def channels(request: Request) -> Response:
            return await g(self._channels, request)

        @r.get("/api/channels/{channel_id}/settings")
        async def get_settings(request: Request, channel_id: int) -> Response:
            return await g(self._get_settings, request, channel_id)

        @r.put("/api/channels/{channel_id}/settings")
        async def put_settings(request: Request, channel_id: int) -> Response:
            return await g(self._put_settings, request, channel_id)

        @r.post("/api/channels/{channel_id}/bot")
        async def add_bot(request: Request, channel_id: int) -> Response:
            return await g(self._add_bot, request, channel_id)

        @r.delete("/api/channels/{channel_id}/bot")
        async def remove_bot(request: Request, channel_id: int) -> Response:
            return await g(self._remove_bot, request, channel_id)

        @r.get("/api/channels/{channel_id}/editors")
        async def list_editors(request: Request, channel_id: int) -> Response:
            return await g(self._list_editors, request, channel_id)

        @r.post("/api/channels/{channel_id}/editors")
        async def add_editor(request: Request, channel_id: int) -> Response:
            return await g(self._add_editor, request, channel_id)

        @r.delete("/api/channels/{channel_id}/editors/{editor_user_id}")
        async def remove_editor(request: Request, channel_id: int, editor_user_id: int) -> Response:
            return await g(self._remove_editor, request, channel_id, editor_user_id)

        @r.get("/api/channels/{channel_id}/audit")
        async def audit(request: Request, channel_id: int) -> Response:
            return await g(self._audit_log, request, channel_id)
