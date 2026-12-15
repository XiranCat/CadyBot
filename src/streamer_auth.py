"""Yayıncı girişi: web panelinde "Kick ile giriş" ve panel oturumları.

Bot hesabının girişi (auth.py) ile karıştırma:
- auth.py: bot hesabı bir kez giriş yapar, token'ı saklanır, bot onunla mesaj yazar/ban atar.
- Bu dosya: yayıncı veya editör panele girer. Sadece "user:read" izni istenir, yani sadece
  "bu kişi kim?" sorusunun cevabı alınır. Kick token'ı saklanmaz; kimlik öğrenilince iptal edilir.

Akış:
1. start_login(): Kick giriş adresi + state üretilir. state ayrıca kısa ömürlü bir çereze yazılır.
2. Kick, kullanıcıyı ?code=...&state=... ile geri yollar.
3. finish_login(): state hem sunucudaki listeyle hem çerezle karşılaştırılır, kod token'a çevrilir,
   kullanıcı bilgisi alınır, panel oturumu açılır.
4. Oturum anahtarı sadece çerezde durur; veritabanında yalnızca SHA-256 özeti tutulur.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from starlette.responses import Response

from .auth import OAUTH_HOST, make_pkce_pair
from .database import Database, DatabaseError

log = logging.getLogger(__name__)

API_BASE = "https://api.kick.com/public/v1"
# Yayıncıdan sadece kimlik bilgisi istiyoruz, başka hiçbir izin yok
STREAMER_SCOPES = "user:read"

SESSION_COOKIE = "cadybot_session"
LOGIN_STATE_COOKIE = "cadybot_login_state"

# Panelde bu kadar süre hiçbir şey yapılmazsa oturum kapanır
SESSION_IDLE_SECONDS = 24 * 3600
# Ne kadar kullanılırsa kullanılsın, oturum en fazla bu kadar yaşar
SESSION_MAX_AGE_SECONDS = 30 * 24 * 3600
# Giriş sayfasına gidip geri dönmek için verilen süre
PENDING_LOGIN_TTL = 600
# Aynı anda en fazla bu kadar yarım kalmış giriş tutulur (belleği şişirmesinler)
MAX_PENDING_LOGINS = 200

MAX_CODE_LENGTH = 2048
MAX_STATE_LENGTH = 128
MAX_SESSION_TOKEN_LENGTH = 128
REQUEST_TIMEOUT = 15


class StreamerAuthError(Exception):
    """Yayıncı girişinde hata. Mesaj kullanıcıya gösterilebilir (gizli bilgi içermez)."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # Kick'in döndürdüğü HTTP kodu (varsa)


@dataclass(frozen=True)
class LoginStart:
    """start_login() sonucu: kullanıcı url'ye yönlendirilir, state çereze yazılır."""

    url: str
    state: str


@dataclass(frozen=True)
class SessionUser:
    """Panele giriş yapmış kişi."""

    user_id: int
    username: str


@dataclass(frozen=True)
class NewSession:
    """finish_login() sonucu. token sadece çereze yazılır, başka yere değil."""

    token: str
    user: SessionUser


def hash_session_token(token: str) -> str:
    """Oturum anahtarının veritabanında saklanan SHA-256 özeti (64 küçük harf onaltılık)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _same_text(a: str, b: str) -> bool:
    """İki metni, harcanan süreden ipucu vermeden karşılaştırır."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class StreamerAuth:
    """Yayıncı girişi ve panel oturumları."""

    def __init__(
        self,
        db: Database,
        http: httpx.AsyncClient,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        clock: Callable[[], float] = time.time,
        session_idle_seconds: int = SESSION_IDLE_SECONDS,
        session_max_age_seconds: int = SESSION_MAX_AGE_SECONDS,
    ) -> None:
        for name, value in (
            ("client_id", client_id),
            ("client_secret", client_secret),
            ("redirect_uri", redirect_uri),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} boş olamaz.")
        if not redirect_uri.startswith(("https://", "http://")):
            raise ValueError("redirect_uri http:// veya https:// ile başlamalı.")
        for name, value in (
            ("session_idle_seconds", session_idle_seconds),
            ("session_max_age_seconds", session_max_age_seconds),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} pozitif bir tam sayı olmalı.")
        self.db = db
        self.http = http
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.session_idle_seconds = session_idle_seconds
        self.session_max_age_seconds = session_max_age_seconds
        self._clock = clock
        # state -> (PKCE verifier, oluşturulma zamanı)
        self._pending: dict[str, tuple[str, float]] = {}

    # ---------- Giriş ----------

    def _drop_old_pending(self, now: float) -> None:
        self._pending = {s: v for s, v in self._pending.items() if now - v[1] < PENDING_LOGIN_TTL}
        while len(self._pending) >= MAX_PENDING_LOGINS:
            # En eski isteği sil
            del self._pending[min(self._pending, key=lambda s: self._pending[s][1])]

    def start_login(self) -> LoginStart:
        """Kick giriş sayfasının adresini ve state değerini üretir."""
        now = self._clock()
        self._drop_old_pending(now)
        verifier, challenge = make_pkce_pair()
        state = secrets.token_urlsafe(24)
        self._pending[state] = (verifier, now)
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": STREAMER_SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        return LoginStart(url=f"{OAUTH_HOST}/oauth/authorize?{urlencode(params)}", state=state)

    async def finish_login(self, code: Any, state: Any, cookie_state: Any) -> NewSession:
        """Kick'ten dönen kodu doğrular ve panel oturumu açar.

        cookie_state: start_login sırasında tarayıcıya yazılan LOGIN_STATE_COOKIE değeri.
        Bu kontrol, saldırganın kendi giriş linkini başkasına tıklatmasını engeller.
        """
        if not isinstance(state, str) or not state or len(state) > MAX_STATE_LENGTH:
            raise StreamerAuthError("Giriş isteği geçersiz. Lütfen tekrar giriş yap.")
        if not isinstance(cookie_state, str) or not cookie_state or not _same_text(state, cookie_state):
            raise StreamerAuthError("Giriş bu tarayıcıdan başlatılmamış. Lütfen tekrar giriş yap.")
        # pop: aynı state ikinci kez kullanılamaz (araya await girmediği için iki istek aynı anda alamaz)
        pending = self._pending.pop(state, None)
        if pending is None or self._clock() - pending[1] >= PENDING_LOGIN_TTL:
            raise StreamerAuthError("Giriş isteği bulunamadı veya süresi doldu. Lütfen tekrar giriş yap.")
        if not isinstance(code, str) or not code or len(code) > MAX_CODE_LENGTH:
            raise StreamerAuthError("Kick'ten geçersiz bir giriş kodu geldi. Lütfen tekrar giriş yap.")

        tokens = await self._exchange_code(code, pending[0])
        try:
            user = await self._fetch_user(tokens["access_token"])
        finally:
            # Kick token'ına artık ihtiyacımız yok; başarılı da olsa hatalı da olsa iptal etmeyi dene
            await self._revoke(tokens["access_token"], "access_token")
            if tokens.get("refresh_token"):
                await self._revoke(tokens["refresh_token"], "refresh_token")

        session_token = secrets.token_urlsafe(32)
        try:
            self.db.create_session(hash_session_token(session_token), user.user_id, user.username)
        except DatabaseError as exc:
            log.error("Yayıncı oturumu kaydedilemedi: %s", exc)
            raise StreamerAuthError("Oturum kaydedilemedi, birazdan tekrar dene.") from exc
        log.info("Panele giriş: %s (%s)", user.username, user.user_id)
        return NewSession(token=session_token, user=user)

    async def _exchange_code(self, code: str, verifier: str) -> dict[str, str]:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": self.redirect_uri,
            "code_verifier": verifier,
        }
        try:
            resp = await self.http.post(f"{OAUTH_HOST}/oauth/token", data=form, timeout=REQUEST_TIMEOUT)
        except httpx.HTTPError as exc:
            log.warning("Kick giriş sunucusuna ulaşılamadı: %s", type(exc).__name__)
            raise StreamerAuthError("Kick'e ulaşılamadı, birazdan tekrar dene.") from exc
        if resp.status_code != 200:
            log.warning("Kick kod değişimini reddetti (HTTP %s)", resp.status_code)
            raise StreamerAuthError("Kick girişi reddetti. Lütfen tekrar giriş yap.", status=resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise StreamerAuthError("Kick'ten okunamayan bir cevap geldi.") from exc
        access = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(access, str) or not access:
            raise StreamerAuthError("Kick'ten beklenmeyen bir token cevabı geldi.")
        refresh = data.get("refresh_token")
        return {"access_token": access, "refresh_token": refresh if isinstance(refresh, str) else ""}

    async def _fetch_user(self, access_token: str) -> SessionUser:
        try:
            resp = await self.http.get(
                f"{API_BASE}/users",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                timeout=REQUEST_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            log.warning("Kick kullanıcı bilgisi alınamadı: %s", type(exc).__name__)
            raise StreamerAuthError("Kick'e ulaşılamadı, birazdan tekrar dene.") from exc
        if resp.status_code != 200:
            log.warning("Kick kullanıcı bilgisini vermedi (HTTP %s)", resp.status_code)
            raise StreamerAuthError("Kick hesap bilgisini vermedi. Lütfen tekrar giriş yap.", status=resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise StreamerAuthError("Kick'ten okunamayan bir cevap geldi.") from exc
        items = data.get("data") if isinstance(data, dict) else None
        item = items[0] if isinstance(items, list) and items else None
        if not isinstance(item, dict):
            raise StreamerAuthError("Kick hesap bilgisi boş geldi.")
        user_id = item.get("user_id")
        name = item.get("name")
        # bool da int sayılır; True'nun 1 numaralı kullanıcı sanılmasını engelliyoruz
        if isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1:
            raise StreamerAuthError("Kick hesap numarası geçersiz geldi.")
        if not isinstance(name, str) or not name.strip():
            raise StreamerAuthError("Kick kullanıcı adı boş geldi.")
        return SessionUser(user_id=user_id, username=name.strip())

    async def _revoke(self, token: str, hint: str) -> None:
        """Kick token'ını iptal eder. Başarısız olursa sadece kayda yazar (giriş bozulmaz)."""
        try:
            resp = await self.http.post(
                f"{OAUTH_HOST}/oauth/revoke",
                params={"token": token, "token_hint_type": hint},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=REQUEST_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            log.warning("Kick token'ı iptal edilemedi: %s", type(exc).__name__)
            return
        if resp.status_code != 200:
            log.warning("Kick token iptalini kabul etmedi (HTTP %s)", resp.status_code)

    # ---------- Oturumlar ----------

    @staticmethod
    def _valid_token(token: Any) -> bool:
        return isinstance(token, str) and 0 < len(token) <= MAX_SESSION_TOKEN_LENGTH

    def get_session_user(self, token: Any) -> SessionUser | None:
        """Çerezdeki oturum anahtarına göre kullanıcıyı bulur. Geçersiz/süresi dolmuşsa None.

        Veritabanı hatasında da None döner (şüphede kapıyı kapalı tut).
        """
        if not self._valid_token(token):
            return None
        try:
            row = self.db.get_session(
                hash_session_token(token),
                max_idle_seconds=self.session_idle_seconds,
                max_age_seconds=self.session_max_age_seconds,
            )
        except DatabaseError as exc:
            log.error("Oturum okunamadı: %s", exc)
            return None
        if row is None:
            return None
        return SessionUser(user_id=int(row["user_id"]), username=str(row["username"]))

    def logout(self, token: Any) -> bool:
        """Bu oturumu kapatır. Oturum bulunduysa True."""
        if not self._valid_token(token):
            return False
        return self.db.delete_session(hash_session_token(token))

    def logout_everywhere(self, user_id: int) -> int:
        """Kullanıcının tüm oturumlarını kapatır, kapatılan sayısını döndürür."""
        return self.db.delete_user_sessions(user_id)

    def purge_expired(self) -> int:
        """Süresi dolmuş oturumları siler (periyodik temizlik için)."""
        return self.db.purge_sessions(
            max_idle_seconds=self.session_idle_seconds, max_age_seconds=self.session_max_age_seconds
        )


# ---------- Çerez yardımcıları ----------
# HttpOnly: sayfadaki JavaScript çerezi okuyamaz. Secure: sadece HTTPS ile gider
# (tarayıcılar http://localhost için istisna yapar). SameSite=Lax: başka siteden gelen
# POST isteklerine çerez eklenmez, ama Kick'ten geri dönüş (GET) çalışır.


def set_session_cookie(response: Response, token: str, max_age: int = SESSION_MAX_AGE_SECONDS) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, max_age=max_age, path="/", httponly=True, secure=True, samesite="lax"
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, secure=True, samesite="lax")


def set_login_state_cookie(response: Response, state: str) -> None:
    response.set_cookie(
        LOGIN_STATE_COOKIE, state, max_age=PENDING_LOGIN_TTL, path="/", httponly=True, secure=True, samesite="lax"
    )


def clear_login_state_cookie(response: Response) -> None:
    response.delete_cookie(LOGIN_STATE_COOKIE, path="/", httponly=True, secure=True, samesite="lax")
