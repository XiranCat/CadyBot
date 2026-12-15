"""Botun küçük web sunucusu.

Üç görevi var:
1. /login ve /callback: bot hesabıyla Kick girişi.
2. /webhook: Kick'in gönderdiği olayları (chat mesajları) almak.
3. /: botun durumunu gösteren basit bir sayfa.
"""

from __future__ import annotations

import asyncio
import base64
import html
import json
import logging
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import BackgroundTasks, FastAPI, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .api import PanelApi
from .auth import AuthError, TokenManager
from .bot import CHAT_EVENT, ActivityLog, Bot
from .channel_registry import ChannelRegistry
from .config import APP_NAME, Config
from .kick_api import KickApi, KickApiError
from .settings_store import SettingsStore
from .streamer_auth import StreamerAuth
from .usage_counter import UsageCounter

log = logging.getLogger(__name__)

# Yayıncı web paneli (html/css/js). Sadece çok kanal modunda /panel/ adresinden sunulur.
PANEL_DIR = Path(__file__).resolve().parent.parent / "panel"
# Panel sayfalarına eklenen güvenlik başlıkları:
# CSP: sayfa sadece kendi sitesinden kod/stil yükler, başka bir sitenin içine gömülemez.
PANEL_SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cache-Control": "no-cache",  # Güncellemeden sonra tarayıcı eski app.js'yi kullanmasın
}

MAX_EVENT_AGE_SECONDS = 600  # 10 dakikadan eski olayları reddet (tekrar gönderme saldırısına karşı)
MAX_BODY_BYTES = 64 * 1024


class SignatureVerifier:
    """Webhook'un gerçekten Kick'ten geldiğini doğrular.

    Benzetme: Kick her mektubu kendi mührüyle mühürler; biz de Kick'in herkese açık
    mühür örneğiyle (public key) karşılaştırırız. Sahte mektubun mührü tutmaz.
    """

    def __init__(self, api: KickApi) -> None:
        self.api = api
        self._key: rsa.RSAPublicKey | None = None
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def _load_key(self, force: bool = False) -> rsa.RSAPublicKey | None:
        async with self._lock:
            # Anahtarı en fazla dakikada bir yeniden indir
            if self._key is not None and (not force or time.time() - self._fetched_at < 60):
                return self._key
            try:
                pem = await self.api.get_public_key()
                key = serialization.load_pem_public_key(pem.encode("ascii"))
            except (KickApiError, ValueError) as exc:
                log.error("Kick açık anahtarı alınamadı: %s", exc)
                return self._key
            if not isinstance(key, rsa.RSAPublicKey):
                log.error("Kick açık anahtarı beklenen türde değil.")
                return self._key
            self._key = key
            self._fetched_at = time.time()
            return key

    @staticmethod
    def check(key: rsa.RSAPublicKey, message_id: str, timestamp: str, body: bytes, signature_b64: str) -> bool:
        try:
            signature = base64.b64decode(signature_b64, validate=True)
        except (ValueError, TypeError):
            return False
        signed = f"{message_id}.{timestamp}.".encode() + body
        try:
            key.verify(signature, signed, padding.PKCS1v15(), hashes.SHA256())
            return True
        except InvalidSignature:
            return False

    async def verify(self, message_id: str, timestamp: str, body: bytes, signature_b64: str) -> bool:
        key = await self._load_key()
        if key is None:
            return False
        if self.check(key, message_id, timestamp, body, signature_b64):
            return True
        # Kick anahtarı değiştirmiş olabilir: bir kez yenileyip tekrar dene
        new_key = await self._load_key(force=True)
        if new_key is None or new_key is key:
            return False
        return self.check(new_key, message_id, timestamp, body, signature_b64)


def _timestamp_is_fresh(value: str) -> bool:
    try:
        sent = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=UTC)
    age = abs((datetime.now(UTC) - sent).total_seconds())
    return age <= MAX_EVENT_AGE_SECONDS


def _page(title: str, message: str) -> HTMLResponse:
    body = (
        "<!doctype html><html lang='tr'><meta charset='utf-8'>"
        f"<title>{html.escape(title)}</title>"
        "<body style='font-family:sans-serif;max-width:600px;margin:40px auto'>"
        f"<h2>{html.escape(title)}</h2><p>{html.escape(message)}</p></body></html>"
    )
    return HTMLResponse(body)


class Runtime:
    """Pencerenin bota erişebilmesi için ortak tutucu."""

    def __init__(self) -> None:
        self.bot: Bot | None = None


def create_app(
    config: Config,
    channels: ChannelRegistry | SettingsStore,
    activity_log: ActivityLog,
    runtime: Runtime,
) -> FastAPI:
    """Web sunucusunu kurar.

    channels: çok kanal için ChannelRegistry(db); eski tek kanal için SettingsStore.
    Webhook'a gelen mesaj, içindeki broadcaster.user_id ile Bot içinde doğru kanala yönlenir.
    """
    state: dict[str, Any] = {}
    background: set[asyncio.Task[Any]] = set()
    seen_ids: OrderedDict[str, None] = OrderedDict()
    # Tünelin aylık istek sınırına karşı sayaç (ngrok her isteği sayar: webhook, panel, geçersiz istek)
    usage = UsageCounter(config.data_dir / "usage.json", config.tunnel_monthly_limit)
    # Yayıncı paneli API'si sadece çok kanal modunda (tek kanalda giriş yapacak yayıncı yok)
    panel: PanelApi | None = None
    if isinstance(channels, ChannelRegistry):
        panel = PanelApi(channels.db, get_bot=lambda: runtime.bot, allowed_origins=[config.panel_origin])

    async def guarded(coro: Any, name: str) -> None:
        """Arka plan görevinde beklenmedik hata olursa kaydeder."""
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s görevinde beklenmeyen hata", name)
            activity_log.add(f"{name} görevinde beklenmeyen hata oluştu (ayrıntı konsolda).")

    async def safe_handle(bot: Bot, payload: Any) -> None:
        try:
            await bot.handle_chat_event(payload)
        except Exception:  # Tek bir mesajdaki beklenmedik hata botu çökertmesin
            log.exception("Chat mesajı işlenirken beklenmeyen hata")
            bot.activity("Bir mesaj işlenirken beklenmeyen hata oluştu (ayrıntı konsolda).")

    def spawn(coro: Any) -> None:
        # Görevin referansını tutuyoruz; yoksa Python onu yarıda çöpe atabilir
        task = asyncio.create_task(coro)
        background.add(task)
        task.add_done_callback(background.discard)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient() as http:
            tokens = TokenManager(config, http)
            api = KickApi(http, tokens)
            bot = Bot(config, api, channels, activity_log)
            state.update(tokens=tokens, api=api, bot=bot, verifier=SignatureVerifier(api))
            runtime.bot = bot
            spawn(guarded(bot.setup_loop(), "Kurulum"))
            # Kick'in sildiği abonelikleri fark edip yeniden abone olan periyodik kontrol
            spawn(guarded(bot.subscription_watch_loop(), "Abonelik kontrolü"))
            # !temizle'nin kullanmadığı eski mesaj kayıtlarını bellekten atar
            spawn(guarded(bot.memory_prune_loop(), "Bellek temizliği"))
            if panel is not None and isinstance(channels, ChannelRegistry):
                panel.attach(
                    StreamerAuth(
                        channels.db,
                        http,
                        client_id=config.client_id,
                        client_secret=config.client_secret,
                        redirect_uri=config.streamer_callback_url,
                    )
                )
                # Süresi dolan oturumları ve hız sayaçlarını temizler
                spawn(guarded(panel.maintenance_loop(), "Panel bakımı"))
            try:
                yield
            finally:
                tasks = list(background)
                for task in tasks:
                    task.cancel()
                # Görevler bitsin ki kapanırken açık HTTP isteği kalmasın
                await asyncio.gather(*tasks, return_exceptions=True)
                runtime.bot = None
                usage.flush()  # kaydedilmemiş istek sayısı kaybolmasın

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.usage = usage

    @app.middleware("http")
    async def count_requests(request: Request, call_next: Any) -> Response:
        usage.hit()
        return await call_next(request)
    if panel is not None:
        app.include_router(panel.router)
        if (PANEL_DIR / "index.html").is_file():
            # html=True: /panel/ isteğinde index.html döner; /panel -> /panel/ yönlendirmesini Starlette yapar
            app.mount("/panel", StaticFiles(directory=PANEL_DIR, html=True), name="panel")
        else:
            log.warning("Panel dosyaları bulunamadı (%s); /panel/ çalışmayacak.", PANEL_DIR)

        @app.middleware("http")
        async def panel_security_headers(request: Request, call_next: Any) -> Response:
            response = await call_next(request)
            if request.url.path == "/panel" or request.url.path.startswith("/panel/"):
                response.headers.update(PANEL_SECURITY_HEADERS)
            return response

    @app.get("/", response_class=PlainTextResponse)
    async def index() -> str:
        # Bu sayfa internetten görülebilir; kanal adı ve durum gibi bilgileri burada göstermiyoruz
        return f"{APP_NAME} çalışıyor."

    @app.get("/login")
    async def login() -> Response:
        tokens: TokenManager = state["tokens"]
        return RedirectResponse(tokens.start_login())

    @app.get("/callback")
    async def callback(request: Request) -> Response:
        query = request.query_params
        code = query.get("code", "")
        oauth_state = query.get("state", "")
        error = query.get("error", "")
        if error:
            return _page("Giriş iptal edildi", "Kick girişi tamamlanmadı. Tekrar denemek için /login adresine git.")
        if not code or not oauth_state:
            return _page("Hatalı istek", "Giriş bilgisi eksik. /login adresinden tekrar dene.")
        tokens: TokenManager = state["tokens"]
        api: KickApi = state["api"]
        bot: Bot = state["bot"]
        try:
            new_tokens = await tokens.finish_login(code, oauth_state)
            user = await api.get_user_with_token(new_tokens.access_token)
        except (AuthError, KickApiError) as exc:
            activity_log.add(f"Giriş başarısız: {exc}")
            return _page("Giriş başarısız", str(exc))
        name = str(user.get("name", ""))
        if name.casefold() != config.bot_username.casefold():
            activity_log.add(f"Yanlış hesapla giriş denendi: {name}")
            return _page(
                "Yanlış hesap",
                f"'{name}' hesabıyla giriş yaptın ama .env dosyasındaki bot hesabı "
                f"'{config.bot_username}'. Bot hesabıyla tekrar giriş yap.",
            )
        tokens.accept_user_tokens(new_tokens)
        activity_log.add(f"Bot hesabıyla giriş yapıldı: {name}")
        spawn(guarded(bot.setup(), "Kurulum"))
        return _page("Giriş başarılı", "Bu sekmeyi kapatabilirsin. Bot çalışmaya başlıyor.")

    @app.post("/webhook")
    async def webhook(request: Request, tasks: BackgroundTasks) -> Response:
        declared = request.headers.get("content-length", "0")
        if not declared.isdigit() or int(declared) > MAX_BODY_BYTES:
            return Response(status_code=413)
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return Response(status_code=413)
        h = request.headers
        message_id = h.get("Kick-Event-Message-Id", "")
        timestamp = h.get("Kick-Event-Message-Timestamp", "")
        signature = h.get("Kick-Event-Signature", "")
        event_type = h.get("Kick-Event-Type", "")
        if not (message_id and timestamp and signature):
            return Response(status_code=400)

        verifier: SignatureVerifier = state["verifier"]
        if not await verifier.verify(message_id, timestamp, body, signature):
            log.warning("İmzası tutmayan bir webhook isteği reddedildi.")
            return Response(status_code=401)
        if not _timestamp_is_fresh(timestamp):
            return Response(status_code=400)

        # Kick aynı olayı tekrar gönderebilir; aynısını iki kez işlemeyelim
        if message_id in seen_ids:
            return Response(status_code=200)
        seen_ids[message_id] = None
        while len(seen_ids) > 5000:
            seen_ids.popitem(last=False)

        if event_type == CHAT_EVENT:
            try:
                payload = json.loads(body)
            except ValueError:
                return Response(status_code=400)
            bot: Bot = state["bot"]
            # Kick'e hemen "aldım" diyoruz, işi arka planda yapıyoruz
            tasks.add_task(safe_handle, bot, payload)
        return Response(status_code=200)

    return app

