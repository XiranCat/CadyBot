"""Kick resmi API'sine (api.kick.com/public/v1) giden tüm istekler burada.

Kullanılan uç noktalar Kick'in resmi API şemasından kontrol edildi:
https://api.kick.com/swagger/doc.yaml
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal
from urllib.parse import quote

import httpx

from .auth import AuthError, TokenManager

log = logging.getLogger(__name__)

API_BASE = "https://api.kick.com/public/v1"
MAX_RETRIES = 3
MAX_CHAT_LENGTH = 500
MAX_CHAT_BYTES = 2048
MAX_REASON_LENGTH = 100
UNSUBSCRIBE_BATCH = 50

TokenKind = Literal["user", "app", "none"]


class KickApiError(Exception):
    """Kick API bir hata döndürdüğünde fırlatılır."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class KickApi:
    def __init__(self, http: httpx.AsyncClient, tokens: TokenManager) -> None:
        self.http = http
        self.tokens = tokens

    async def _request(
        self,
        method: str,
        path: str,
        token: TokenKind = "user",
        *,
        params: Any = None,
        json: Any = None,
    ) -> Any:
        """Tek bir API isteği yapar.

        - Kick "çok hızlısın" derse (429) bekleyip tekrar dener.
        - İnternet koparsa veya Kick geçici hata verirse (5xx) birkaç kez tekrar dener.
        - Token geçersiz derse (401) bir kez yenileyip tekrar dener.
        """
        refreshed = False
        for attempt in range(1, MAX_RETRIES + 1):
            headers = {"Accept": "application/json"}
            try:
                if token == "user":
                    headers["Authorization"] = f"Bearer {await self.tokens.get_user_token(force_refresh=refreshed)}"
                elif token == "app":
                    headers["Authorization"] = f"Bearer {await self.tokens.get_app_token(force_refresh=refreshed)}"
            except AuthError as exc:
                # Giriş hatalarını da API hatası olarak bildiriyoruz; böylece çağıran
                # her yer tek bir hata türünü yakalaması yeterli olur
                raise KickApiError(str(exc), exc.status) from exc
            try:
                resp = await self.http.request(
                    method, f"{API_BASE}{path}", params=params, json=json, headers=headers, timeout=15
                )
            except httpx.HTTPError as exc:
                if attempt == MAX_RETRIES:
                    raise KickApiError(f"Kick'e ulaşılamadı: {exc}") from exc
                await asyncio.sleep(2**attempt)
                continue

            if resp.status_code == 401 and token != "none" and not refreshed:
                refreshed = True
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                if attempt == MAX_RETRIES:
                    raise KickApiError(f"Kick şu an cevap vermiyor (HTTP {resp.status_code}).", resp.status_code)
                wait = _retry_after(resp) or 2**attempt
                log.warning("Kick HTTP %s döndü, %s sn bekleyip tekrar deneniyor.", resp.status_code, wait)
                await asyncio.sleep(wait)
                continue
            if resp.status_code >= 400:
                raise KickApiError(_error_text(resp), resp.status_code)
            if resp.status_code == 204 or not resp.content:
                return None
            try:
                return resp.json()
            except ValueError:
                return None
        raise KickApiError("Kick isteği tekrar denemelerden sonra da başarısız oldu.")

    # ---------- Kullanıcı ve kanal ----------
    async def get_current_user(self) -> dict[str, Any]:
        """Giriş yapan hesabın bilgisini döndürür (user_id, name)."""
        data = await self._request("GET", "/users", "user")
        items = (data or {}).get("data") or []
        if not items:
            raise KickApiError("Giriş yapan hesabın bilgisi alınamadı.")
        return items[0]

    async def get_user_with_token(self, access_token: str) -> dict[str, Any]:
        """Yeni alınmış bir token'ın hangi hesaba ait olduğunu öğrenir (giriş kontrolü için)."""
        try:
            resp = await self.http.get(
                f"{API_BASE}/users",
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                timeout=15,
            )
        except httpx.HTTPError as exc:
            raise KickApiError(f"Kick'e ulaşılamadı: {exc}") from exc
        if resp.status_code != 200:
            raise KickApiError(_error_text(resp), resp.status_code)
        try:
            items = resp.json().get("data") or []
        except (ValueError, AttributeError):
            items = []
        if not items or not isinstance(items[0], dict):
            raise KickApiError("Giriş yapan hesabın bilgisi alınamadı.")
        return items[0]

    async def get_channel_by_slug(self, slug: str) -> dict[str, Any] | None:
        """Kanal adından (slug) kanal bilgisini bulur. Bulamazsa None."""
        slug = slug.strip().lower()
        if not slug or len(slug) > 25:
            return None
        data = await self._request("GET", "/channels", "app", params={"slug": slug})
        items = (data or {}).get("data") or []
        return items[0] if items else None

    # ---------- Chat ----------
    async def send_chat(self, broadcaster_user_id: int, content: str, reply_to: str | None = None) -> None:
        """Yayıncının chat'ine bot hesabı adına mesaj yazar.

        Not: Kick'te "bot" türü mesaj her zaman token sahibinin KENDİ kanalına gider.
        Bot hesabı başka bir kanala yazdığı için "user" türünü kullanıyoruz.
        """
        content = content.strip()
        if not content:
            return
        if len(content) > MAX_CHAT_LENGTH:
            content = content[: MAX_CHAT_LENGTH - 1] + "…"
        # Kick ayrıca en fazla 2048 bayt (UTF-8) kabul ediyor; emoji gibi çok baytlı karakterler için kısalt
        while len(content.encode("utf-8")) > MAX_CHAT_BYTES:
            content = content[:-2] + "…"
        body: dict[str, Any] = {"type": "user", "content": content, "broadcaster_user_id": broadcaster_user_id}
        if reply_to:
            body["reply_to_message_id"] = reply_to
        await self._request("POST", "/chat", "user", json=body)

    async def delete_message(self, message_id: str) -> None:
        if not message_id:
            return
        await self._request("DELETE", f"/chat/{quote(message_id, safe='')}", "user")

    # ---------- Moderasyon ----------
    async def ban(
        self,
        broadcaster_user_id: int,
        user_id: int,
        minutes: int | None = None,
        reason: str | None = None,
    ) -> None:
        """minutes boşsa kalıcı ban, doluysa o kadar dakika timeout (1-10080)."""
        body: dict[str, Any] = {"broadcaster_user_id": broadcaster_user_id, "user_id": user_id}
        if minutes is not None:
            body["duration"] = max(1, min(10080, int(minutes)))
        if reason:
            body["reason"] = reason[:MAX_REASON_LENGTH]
        await self._request("POST", "/moderation/bans", "user", json=body)

    async def unban(self, broadcaster_user_id: int, user_id: int) -> None:
        """Ban'ı veya timeout'u kaldırır."""
        body = {"broadcaster_user_id": broadcaster_user_id, "user_id": user_id}
        await self._request("DELETE", "/moderation/bans", "user", json=body)

    # ---------- Olay abonelikleri (webhook) ----------
    async def list_subscriptions(self, broadcaster_user_id: int | None = None) -> list[dict[str, Any]]:
        """Uygulamanın abonelikleri. Kanal numarası verilmezse hepsi (Kick'te sayfalama yok).

        Her kayıtta: id, broadcaster_user_id, event, version, method, created_at, updated_at.
        """
        params = None if broadcaster_user_id is None else {"broadcaster_user_id": broadcaster_user_id}
        data = await self._request("GET", "/events/subscriptions", "app", params=params)
        return _data_list(data)

    async def subscribe(self, broadcaster_user_id: int, events: list[str]) -> list[dict[str, Any]]:
        """Yayıncının kanalındaki olaylara abone olur.

        Uygulama token'ı kullanıyoruz; kullanıcı token'ı kullansaydık Kick aboneliği
        bot hesabının kendi kanalına yapardı. Cevaptaki her kayıtta name, version,
        subscription_id ve (başarısızsa) error bulunur.
        """
        body = {
            "broadcaster_user_id": broadcaster_user_id,
            "method": "webhook",
            "events": [{"name": e, "version": 1} for e in events],
        }
        data = await self._request("POST", "/events/subscriptions", "app", json=body)
        return _data_list(data)

    async def unsubscribe(self, subscription_ids: list[str]) -> None:
        """Abonelikleri siler. Kick numaraları ?id=a&id=b biçiminde ister (cevap 204)."""
        ids = list(dict.fromkeys(i for i in subscription_ids if isinstance(i, str) and i))
        # Adres çok uzamasın diye parça parça gönder
        for start in range(0, len(ids), UNSUBSCRIBE_BATCH):
            chunk = ids[start : start + UNSUBSCRIBE_BATCH]
            await self._request("DELETE", "/events/subscriptions", "app", params=[("id", i) for i in chunk])

    async def get_public_key(self) -> str:
        """Webhook imzalarını doğrulamak için Kick'in açık anahtarını alır."""
        data = await self._request("GET", "/public-key", "none")
        key = ((data or {}).get("data") or {}).get("public_key")
        if not isinstance(key, str) or "PUBLIC KEY" not in key:
            raise KickApiError("Kick'in açık anahtarı alınamadı.")
        return key


def _data_list(data: Any) -> list[dict[str, Any]]:
    """Kick cevabındaki "data" listesini güvenle alır; bozuk kayıtları atlar."""
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _retry_after(resp: httpx.Response) -> float | None:
    value = resp.headers.get("Retry-After")
    if value and value.isdigit():
        return min(60.0, float(value))
    return None


def _error_text(resp: httpx.Response) -> str:
    try:
        message = resp.json().get("message")
    except (ValueError, AttributeError):
        message = None
    return f"Kick isteği reddetti (HTTP {resp.status_code}): {message or resp.text[:200]}"
