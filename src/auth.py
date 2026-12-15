"""Kick girişi (OAuth 2.1 + PKCE) ve token yönetimi.

İki çeşit token var:
- Kullanıcı token'ı (user token): bot hesabı adına iş yapar (mesaj yazma, silme, ban).
  Bot hesabıyla tarayıcıdan bir kez izin verilerek alınır, süresi dolunca otomatik yenilenir.
- Uygulama token'ı (app token): sadece Client ID + Secret ile alınır. Yayıncının kanalındaki
  olaylara (chat mesajları) abone olmak için bunu kullanıyoruz.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import secrets
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import httpx

from .config import Config

log = logging.getLogger(__name__)

OAUTH_HOST = "https://id.kick.com"
SCOPES = (
    "user:read channel:read chat:write events:subscribe "
    "moderation:ban moderation:chat_message:manage"
)
# Token süresi dolmadan bu kadar saniye önce yeniliyoruz (son dakikaya bırakmamak için)
REFRESH_MARGIN_SECONDS = 120
# Bekleyen giriş isteklerinin geçerlilik süresi
PENDING_LOGIN_TTL = 600
# Aynı anda en fazla bu kadar bekleyen giriş isteği tutulur (belleği şişirmesinler)
MAX_PENDING_LOGINS = 20


class AuthError(Exception):
    """Giriş veya token işlemlerinde hata."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # Kick'in döndürdüğü HTTP kodu (varsa)


class NotLoggedInError(AuthError):
    """Henüz bot hesabıyla giriş yapılmamış."""


@dataclass
class TokenSet:
    access_token: str
    refresh_token: str
    expires_at: float
    scope: str = ""

    def is_expiring(self) -> bool:
        return time.time() >= self.expires_at - REFRESH_MARGIN_SECONDS


def make_pkce_pair() -> tuple[str, str]:
    """PKCE için gizli 'verifier' ve ondan türetilen 'challenge' üretir.

    Benzetme: verifier kasanın anahtarı, challenge ise anahtarın fotoğrafı.
    Kick'e önce fotoğrafı veriyoruz, sonra gerçek anahtarı gösterip kanıtlıyoruz.
    """
    verifier = secrets.token_urlsafe(64)[:96]
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _parse_token_response(data: object, old_refresh: str = "") -> TokenSet:
    if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
        raise AuthError("Kick'ten beklenmeyen bir token cevabı geldi.")
    expires_in = data.get("expires_in")
    if not isinstance(expires_in, (int, float)) or expires_in <= 0:
        expires_in = 3600
    refresh = data.get("refresh_token")
    return TokenSet(
        access_token=data["access_token"],
        refresh_token=refresh if isinstance(refresh, str) and refresh else old_refresh,
        expires_at=time.time() + float(expires_in),
        scope=str(data.get("scope", "")),
    )


class TokenManager:
    """Token'ları saklar, gerektiğinde yeniler."""

    def __init__(self, config: Config, http: httpx.AsyncClient) -> None:
        self.config = config
        self.http = http
        self.token_file: Path = config.data_dir / "tokens.json"
        self._user_tokens: TokenSet | None = self._load_user_tokens()
        self._app_token: TokenSet | None = None
        self._refresh_lock = asyncio.Lock()
        self._app_lock = asyncio.Lock()
        # state -> (verifier, oluşturulma zamanı)
        self._pending: dict[str, tuple[str, float]] = {}

    # ---------- Dosya işlemleri ----------
    def _load_user_tokens(self) -> TokenSet | None:
        if not self.token_file.exists():
            return None
        try:
            data = json.loads(self.token_file.read_text(encoding="utf-8"))
            return TokenSet(
                access_token=str(data["access_token"]),
                refresh_token=str(data["refresh_token"]),
                expires_at=float(data["expires_at"]),
                scope=str(data.get("scope", "")),
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("Kayıtlı giriş bilgisi okunamadı (%s); yeniden giriş gerekecek.", exc)
            return None

    def _save_user_tokens(self, tokens: TokenSet) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "access_token": tokens.access_token,
            "refresh_token": tokens.refresh_token,
            "expires_at": tokens.expires_at,
            "scope": tokens.scope,
        }
        fd, tmp = tempfile.mkstemp(dir=self.token_file.parent, prefix=".tokens-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            try:
                os.chmod(tmp, 0o600)  # Sadece dosya sahibi okuyabilsin (Linux/Mac'te çalışır)
            except OSError:
                pass
            os.replace(tmp, self.token_file)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def clear_user_tokens(self) -> None:
        self._user_tokens = None
        try:
            self.token_file.unlink()
        except FileNotFoundError:
            pass

    @property
    def is_logged_in(self) -> bool:
        return self._user_tokens is not None

    # ---------- Giriş akışı ----------
    def start_login(self) -> str:
        """Kick giriş sayfasının adresini üretir."""
        now = time.time()
        # Eski, kullanılmamış istekleri temizle
        self._pending = {s: v for s, v in self._pending.items() if now - v[1] < PENDING_LOGIN_TTL}
        while len(self._pending) >= MAX_PENDING_LOGINS:
            # En eski isteği sil
            del self._pending[min(self._pending, key=lambda s: self._pending[s][1])]
        verifier, challenge = make_pkce_pair()
        state = secrets.token_urlsafe(24)
        self._pending[state] = (verifier, now)
        params = {
            "response_type": "code",
            "client_id": self.config.client_id,
            "redirect_uri": self.config.redirect_uri,
            "scope": SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        return f"{OAUTH_HOST}/oauth/authorize?{urlencode(params)}"

    async def finish_login(self, code: str, state: str) -> TokenSet:
        """Kick'ten dönen kodu token'a çevirir. Kayıt işini çağıran taraf yapar."""
        pending = self._pending.pop(state, None)
        if pending is None or time.time() - pending[1] > PENDING_LOGIN_TTL:
            raise AuthError("Giriş isteği bulunamadı veya süresi doldu. Lütfen tekrar dene.")
        verifier = pending[0]
        data = await self._post_token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.config.client_id,
                "client_secret": self.config.client_secret,
                "redirect_uri": self.config.redirect_uri,
                "code_verifier": verifier,
            }
        )
        return _parse_token_response(data)

    def accept_user_tokens(self, tokens: TokenSet) -> None:
        """Hesap kontrolü geçtikten sonra token'ı kalıcı olarak kaydeder."""
        self._user_tokens = tokens
        self._save_user_tokens(tokens)

    async def _post_token(self, form: dict[str, str]) -> object:
        try:
            resp = await self.http.post(f"{OAUTH_HOST}/oauth/token", data=form, timeout=20)
        except httpx.HTTPError as exc:
            raise AuthError(f"Kick giriş sunucusuna ulaşılamadı: {exc}") from exc
        if resp.status_code != 200:
            # Cevabın içinde gizli bilgi olmaz ama yine de kısaltıyoruz
            raise AuthError(
                f"Kick token isteğini reddetti (HTTP {resp.status_code}): {resp.text[:200]}",
                status=resp.status_code,
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise AuthError("Kick'ten okunamayan bir cevap geldi.") from exc

    # ---------- Token kullanımı ----------
    async def get_user_token(self, force_refresh: bool = False) -> str:
        """Geçerli kullanıcı token'ını döndürür; süresi dolmak üzereyse yeniler."""
        if self._user_tokens is None:
            raise NotLoggedInError("Bot hesabıyla giriş yapılmamış.")
        if not force_refresh and not self._user_tokens.is_expiring():
            return self._user_tokens.access_token
        # Kilit: aynı anda iki istek yenileme yapmaya kalkarsa sadece biri yapsın
        async with self._refresh_lock:
            tokens = self._user_tokens
            if tokens is None:
                raise NotLoggedInError("Bot hesabıyla giriş yapılmamış.")
            if not force_refresh and not tokens.is_expiring():
                return tokens.access_token
            log.info("Giriş token'ı yenileniyor...")
            try:
                data = await self._post_token(
                    {
                        "grant_type": "refresh_token",
                        "refresh_token": tokens.refresh_token,
                        "client_id": self.config.client_id,
                        "client_secret": self.config.client_secret,
                        "redirect_uri": self.config.redirect_uri,
                    }
                )
            except AuthError as exc:
                if exc.status in (400, 401):
                    # Yenileme reddedildiyse giriş geçersiz demektir
                    log.error("Giriş süresi dolmuş veya iptal edilmiş, yeniden giriş gerekiyor.")
                    self.clear_user_tokens()
                    raise NotLoggedInError(str(exc)) from exc
                raise
            new_tokens = _parse_token_response(data, old_refresh=tokens.refresh_token)
            self.accept_user_tokens(new_tokens)
            return new_tokens.access_token

    async def get_app_token(self, force_refresh: bool = False) -> str:
        """Uygulama token'ını (client credentials) döndürür."""
        async with self._app_lock:
            if self._app_token and not force_refresh and not self._app_token.is_expiring():
                return self._app_token.access_token
            data = await self._post_token(
                {
                    "grant_type": "client_credentials",
                    "client_id": self.config.client_id,
                    "client_secret": self.config.client_secret,
                }
            )
            self._app_token = _parse_token_response(data)
            return self._app_token.access_token
