"""Botun beyni: gelen chat mesajlarını doğru kanala yönlendirir, filtrelerden ve komutlardan geçirir.

Çok kanal: tek bot hesabı, birçok kanal. Her mesajdaki `broadcaster.user_id` hangi kanal
olduğunu söyler; o kanalın ayarı ve hafızası kullanılır (ChannelRegistry).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import Awaitable
from typing import Any, TypeVar

from .auth import AuthError, NotLoggedInError
from .channel_registry import ROLE_MAX_AGE_SECONDS, ChannelRegistry, ChannelState
from .commands import ChatContext, CommandHandler
from .config import Config
from .database import DatabaseError
from .kick_api import KickApi, KickApiError
from .moderation import check_filters
from .settings_store import SettingsStore

log = logging.getLogger(__name__)

CHAT_EVENT = "chat.message.sent"
MESSAGE_MEMORY_SECONDS = 3600  # !temizle için mesajları 1 saat hatırla
# Kick bir günden uzun hata veren aboneliği siler; bunu fark etmek için arada kontrol ediyoruz
SUBSCRIPTION_CHECK_SECONDS = 600
MEMORY_PRUNE_SECONDS = 600  # 10 dakikada bir eski mesaj kayıtlarını bellekten at
FORBIDDEN = 403

T = TypeVar("T")


class ActivityLog:
    """Pencerede gösterilecek son olaylar. İki iş parçacığından güvenle kullanılır."""

    def __init__(self, size: int = 300) -> None:
        self._items: deque[str] = deque(maxlen=size)
        self._lock = threading.Lock()
        self._counter = 0

    def add(self, text: str) -> None:
        with self._lock:
            self._items.append(f"{time.strftime('%H:%M:%S')}  {text}")
            self._counter += 1

    def snapshot(self) -> tuple[int, list[str]]:
        with self._lock:
            return self._counter, list(self._items)


class Bot:
    def __init__(
        self,
        config: Config,
        api: KickApi,
        channels: ChannelRegistry | SettingsStore,
        activity_log: ActivityLog,
    ) -> None:
        self.config = config
        self.api = api
        # Eski kullanım: tek bir SettingsStore verilirse tek kanal modu
        if isinstance(channels, SettingsStore):
            channels = ChannelRegistry.single(channels, config.channel_slug)
        self.channels = channels
        self.log = activity_log
        self.commands = CommandHandler(self)
        self.bot_user_id: int | None = None
        self.status = "Başlatılıyor..."
        self.failed_subscriptions: list[int] = []
        self._setup_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()

    def activity(self, text: str) -> None:
        log.info(text)
        self.log.add(text)

    # ---------- Tek kanal modu uyumluluğu (pencere ve eski testler için) ----------
    @property
    def broadcaster_id(self) -> int | None:
        legacy = self.channels.legacy_channel
        return legacy.broadcaster_user_id if legacy is not None else None

    @broadcaster_id.setter
    def broadcaster_id(self, value: int | None) -> None:
        self.channels.bind_legacy(value)

    @property
    def settings(self) -> SettingsStore:
        """Tek kanal modunda o kanalın ayarı. Çok kanalda kanal başına ayar kullanılır."""
        legacy = self.channels.legacy_channel
        if legacy is None:
            raise AttributeError("Çok kanal modunda ayarlar kanal başınadır: bot.channels.get(id).settings")
        return legacy.settings

    @property
    def ready(self) -> bool:
        if self.bot_user_id is None:
            return False
        return not self.channels.is_legacy or self.broadcaster_id is not None

    # ---------- Başlangıç ----------
    async def setup(self) -> bool:
        """Bot hesabını doğrular, kanalları yükler, chat olaylarına abone olur."""
        async with self._setup_lock:
            try:
                if self.channels.is_legacy and self.broadcaster_id is None:
                    channel = await self.api.get_channel_by_slug(self.config.channel_slug)
                    if channel is None:
                        self.status = f"Kanal bulunamadı: {self.config.channel_slug}"
                        self.activity(self.status + " (.env içindeki KICK_CHANNEL_SLUG değerini kontrol et)")
                        return False
                    self.broadcaster_id = int(channel["broadcaster_user_id"])

                if not self.api.tokens.is_logged_in:
                    self.status = "Giriş bekleniyor"
                    self.activity(f"Bot hesabıyla giriş yapman gerekiyor: {self.config.login_url}")
                    return False

                me = await self.api.get_current_user()
                self.bot_user_id = int(me["user_id"])

                self.channels.reload()
                failed = await self.sync_subscriptions()
                if failed and self.channels.is_legacy:
                    self.status = "Abonelik hatası"
                    return False
                # Çok kanalda bir kanalın hatası diğerlerini bekletmesin; periyodik kontrol tekrar dener
                self._update_status()
                self.activity(self.status)
                return True
            except NotLoggedInError:
                self.status = "Giriş bekleniyor"
                self.activity(f"Bot hesabıyla tekrar giriş yapman gerekiyor: {self.config.login_url}")
                return False
            except (KickApiError, AuthError, DatabaseError, KeyError, TypeError, ValueError) as exc:
                self.status = "Bağlantı hatası, tekrar denenecek"
                self.activity(f"Kurulum hatası: {exc}")
                return False

    async def setup_loop(self) -> None:
        """Kurulum başarılı olana kadar arada bekleyerek tekrar dener."""
        delay = 5
        while not await self.setup():
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120)

    def _update_status(self) -> None:
        if self.channels.is_legacy:
            self.status = f"Hazır: {self.config.channel_slug} kanalı izleniyor"
        else:
            self.status = f"Hazır: {len(self.channels.channels())} kanal izleniyor"
        if self.failed_subscriptions:
            self.status += f" ({len(self.failed_subscriptions)} kanalda abonelik hatası)"

    # ---------- Abonelikler ----------
    async def sync_subscriptions(self) -> list[int]:
        """Her izlenen kanalın chat aboneliği var mı bakar, yoksa abone olur.

        Çok kanalda ayrıca: pasif kanalların ve aynı kanala ikinci kez yapılmış aboneliklerin
        silinmesi. Bilmediğimiz kanalların aboneliklerine dokunulmaz.
        Abone olunamayan kanal numaralarını döndürür. KickApiError/DatabaseError fırlatabilir.
        """
        async with self._sync_lock:
            legacy = self.channels.is_legacy
            watched = [c.broadcaster_user_id for c in self.channels.channels() if c.broadcaster_user_id is not None]
            if legacy:
                subs = await self.api.list_subscriptions(watched[0]) if watched else []
            else:
                subs = await self.api.list_subscriptions()
            chat_subs = [s for s in subs if s.get("event") == CHAT_EVENT]
            have = {s.get("broadcaster_user_id") for s in chat_subs}

            failed = []
            for cid in watched:
                if cid not in have and not await self._subscribe_channel(cid):
                    failed.append(cid)

            if not legacy:
                await self._remove_unneeded_subscriptions(chat_subs, set(watched))
            self.failed_subscriptions = failed
            return failed

    async def _subscribe_channel(self, broadcaster_user_id: int) -> bool:
        """Tek bir kanalın chat olaylarına abone olur. Başarılıysa True."""
        channel = self.channels.get(broadcaster_user_id)
        label = channel.label if channel else str(broadcaster_user_id)
        try:
            results = await self.api.subscribe(broadcaster_user_id, [CHAT_EVENT])
        except KickApiError as exc:
            self.activity(f"{label}: chat olaylarına abone olunamadı: {exc}")
            return False
        errors = [r.get("error") for r in results if r.get("error")]
        if errors:
            # Örn. doğrulanmamış uygulamanın 1.000 kanal sınırı dolmuş olabilir
            self.activity(f"{label}: chat olaylarına abone olunamadı: {errors}")
            return False
        self.activity(f"{label}: chat olaylarına abone olundu.")
        return True

    async def _remove_unneeded_subscriptions(self, chat_subs: list[dict[str, Any]], watched: set[int]) -> None:
        inactive = self.channels.inactive_channel_ids()
        to_delete: list[str] = []
        seen: set[Any] = set()
        for sub in chat_subs:
            cid = sub.get("broadcaster_user_id")
            sub_id = sub.get("id")
            if not isinstance(sub_id, str):
                continue
            if cid in inactive and cid not in watched:
                to_delete.append(sub_id)  # Bot bu kanaldan çıkarılmış
            elif cid in watched and cid in seen:
                to_delete.append(sub_id)  # Aynı kanala iki abonelik: mesajlar iki kez gelir
            seen.add(cid)
        if not to_delete:
            return
        try:
            await self.api.unsubscribe(to_delete)
            log.info("%s gereksiz abonelik silindi.", len(to_delete))
        except KickApiError as exc:
            self.activity(f"Gereksiz abonelikler silinemedi, sonra tekrar denenecek: {exc}")

    def prune_memory(self) -> int:
        """Bütün kanallarda !temizle'nin artık kullanmayacağı (1 saatten eski) mesaj kayıtlarını atar."""
        now = time.time()
        removed = 0
        for channel in self.channels.channels():
            removed += channel.prune_messages(now - MESSAGE_MEMORY_SECONDS)
            channel.prune_seen(now - ROLE_MAX_AGE_SECONDS)
        self.channels.prune_saved_roles()  # Veritabanındaki eski rol kayıtları da silinsin
        if removed:
            log.debug("Bellekten %d eski mesaj kaydı atıldı.", removed)
        return removed

    async def memory_prune_loop(self, interval: float = MEMORY_PRUNE_SECONDS) -> None:
        """Arada bir eski mesaj kayıtlarını bellekten atar (kalabalık kanalda bellek şişmesin)."""
        while True:
            await asyncio.sleep(interval)
            self.prune_memory()

    async def subscription_watch_loop(self, interval: float = SUBSCRIPTION_CHECK_SECONDS) -> None:
        """Arada bir kanalları ve abonelikleri kontrol eder; silinmiş aboneliği yeniler."""
        while True:
            await asyncio.sleep(interval)
            if not self.ready:
                continue  # Kurulum daha bitmedi; setup_loop ilgileniyor
            try:
                self.channels.reload()
                await self.sync_subscriptions()
            except (KickApiError, DatabaseError) as exc:
                self.activity(f"Abonelik kontrolü yapılamadı, sonra tekrar denenecek: {exc}")
                continue
            self._update_status()

    # ---------- Kanal ekleme/çıkarma (panel kullanır) ----------
    async def add_channel(self, broadcaster_user_id: int, slug: str) -> bool:
        """Botu kanala ekler ve chat olaylarına abone olur.

        Kanal her durumda kaydedilir; abonelik hemen yapılamazsa (bot hazır değil veya Kick
        hatası) False döner ve periyodik kontrol sonra tekrar dener.
        ValueError veya DatabaseError fırlatabilir.
        """
        channel = self.channels.add(broadcaster_user_id, slug)
        self.activity(f"Kanal eklendi: {channel.label}")
        if not self.ready:
            return False
        async with self._sync_lock:
            try:
                subs = await self.api.list_subscriptions(broadcaster_user_id)
            except KickApiError as exc:
                self.activity(f"{channel.label}: abonelikler okunamadı: {exc}")
                return False
            if any(s.get("event") == CHAT_EVENT for s in subs):
                # Abonelik önceden kalmış (ör. bot daha önce bu kanaldaydı); yenisi gerekmez
                self.activity(f"{channel.label}: chat aboneliği zaten var.")
                ok = True
            else:
                ok = await self._subscribe_channel(broadcaster_user_id)
        # Her iki yolda da durum metni ("N kanal izleniyor") güncellenmeli
        self._update_status()
        return ok

    async def remove_channel(self, broadcaster_user_id: int) -> bool:
        """Botu kanaldan çıkarır (ayarlar silinmez) ve aboneliği siler. Kanal kayıtlı değilse False.

        Abonelik silinemezse periyodik kontrol sonra siler. DatabaseError fırlatabilir.
        """
        channel = self.channels.get(broadcaster_user_id)
        label = channel.label if channel else str(broadcaster_user_id)
        existed = self.channels.remove(broadcaster_user_id)
        if not existed:
            return False  # Bilmediğimiz kanalın aboneliğine dokunmuyoruz
        self.activity(f"Kanal çıkarıldı: {label}")
        async with self._sync_lock:
            try:
                subs = await self.api.list_subscriptions(broadcaster_user_id)
                ids = [s["id"] for s in subs if s.get("event") == CHAT_EVENT and isinstance(s.get("id"), str)]
                await self.api.unsubscribe(ids)
            except KickApiError as exc:
                self.activity(f"{label}: abonelik silinemedi, sonra tekrar denenecek: {exc}")
        self._update_status()
        return True

    # ---------- Kick'e kanal adına yapılan işlemler (403 burada yakalanır) ----------
    @staticmethod
    def _target_may_be_mod(channel: ChannelState, target_user_id: int | None) -> bool:
        """Hedef moderatör olabilir mi? (Kick moda silme/timeout'ta 403/400 döner.)

        Bilinen mod: evet. Son 24 saatte chat'te görülmemiş kişi: rolü bilinmiyor, olabilir.
        Son 24 saatte mod rozeti olmadan görülen kişi: hayır; o zaman 403 "bot bu kanalda
        moderatör değil" demektir.
        """
        if target_user_id is None:
            return False
        if channel.is_known_mod(target_user_id):
            return True
        return not channel.role_is_known(target_user_id)

    async def _channel_call(
        self, channel: ChannelState, call: Awaitable[T], *, moderation: bool, target_user_id: int | None = None
    ) -> T:
        """Kick isteğini yapar; 403 gelirse kanala kaydeder.

        Sadece moderasyon işlemi başarılı olunca 403 uyarısı kalkar: moderatör olmayan
        bot da chat'e yazabildiği için chat başarısı "artık moderatör" demek değildir.
        Hedef moderatör olabilecekse 403 kanala yazılmaz (panelde yanlış uyarı çıkmasın).
        """
        try:
            result = await call
        except KickApiError as exc:
            if exc.status == FORBIDDEN and self._target_may_be_mod(channel, target_user_id):
                self.activity(
                    f"{channel.label}: Kick izin vermedi (403); hedef moderatör olabilir "
                    f"(Kick moderatörlere ceza verdirmiyor). Hedef mod değilse bot bu kanalda moderatör olmayabilir."
                )
            elif exc.status == FORBIDDEN and self.channels.mark_forbidden(channel):
                self.activity(
                    f"{channel.label}: Kick izin vermedi (403). Bot bu kanalda moderatör olmayabilir; "
                    f"kanal chat'inde '/mod {self.config.bot_username}' yazılmalı."
                )
            raise
        if moderation and self.channels.clear_forbidden(channel):
            self.activity(f"{channel.label}: bot tekrar moderasyon yapabiliyor.")
        return result

    async def delete_message(
        self, channel: ChannelState, message_id: str, *, author_user_id: int | None = None
    ) -> None:
        await self._channel_call(
            channel, self.api.delete_message(message_id), moderation=True, target_user_id=author_user_id
        )

    async def ban_user(
        self, channel: ChannelState, user_id: int, *, minutes: int | None = None, reason: str | None = None
    ) -> None:
        cid = self._require_id(channel)
        await self._channel_call(
            channel,
            self.api.ban(cid, user_id, minutes=minutes, reason=reason),
            moderation=True,
            target_user_id=user_id,
        )

    async def unban_user(self, channel: ChannelState, user_id: int) -> None:
        cid = self._require_id(channel)
        await self._channel_call(channel, self.api.unban(cid, user_id), moderation=True)

    async def send_message(self, channel: ChannelState, text: str, reply_to: str | None = None) -> None:
        cid = self._require_id(channel)
        await self._channel_call(channel, self.api.send_chat(cid, text, reply_to=reply_to), moderation=False)

    @staticmethod
    def _require_id(channel: ChannelState) -> int:
        if channel.broadcaster_user_id is None:
            raise KickApiError("Kanal numarası henüz bilinmiyor.")
        return channel.broadcaster_user_id

    # ---------- Hafıza ----------
    async def lookup_user_id(self, channel: ChannelState, username: str) -> int | None:
        """Kullanıcı adını numaraya çevirir: önce kanalın son chat'inden, yoksa Kick'ten sorar."""
        known = channel.known_user_id(username)
        if known is not None:
            return known
        key = username.lower()
        # Kick'te kanal adresi kullanıcı adından türetilir; alt çizgi genelde tireye dönüşür
        for slug in dict.fromkeys([key, key.replace("_", "-")]):
            try:
                found = await self.api.get_channel_by_slug(slug)
            except KickApiError as exc:
                self.activity(f"Kullanıcı aranırken hata: {exc}")
                return None
            if found and found.get("broadcaster_user_id"):
                return int(found["broadcaster_user_id"])
        return None

    async def purge_user_messages(self, channel: ChannelState, user_id: int) -> int:
        cutoff = time.time() - MESSAGE_MEMORY_SECONDS
        count = 0
        for message_id, sent_at in channel.pop_messages(user_id):
            if sent_at < cutoff:
                continue
            try:
                await self.delete_message(channel, message_id, author_user_id=user_id)
                count += 1
            except KickApiError as exc:
                # Mesaj zaten silinmiş olabilir; diğerlerine devam et
                log.info("Mesaj silinemedi (%s)", exc)
        return count

    # ---------- Chat ----------
    async def reply(self, channel: ChannelState, ctx: ChatContext, text: str) -> None:
        """Kanalın ayarlarında açıksa komutu yazana cevap verir."""
        try:
            if not channel.settings.get()["chat_replies"]:
                return
        except DatabaseError as exc:
            log.error("%s ayarları okunamadı: %s", channel.label, exc)
            return
        try:
            await self.send_message(channel, text, reply_to=ctx.message_id or None)
        except KickApiError as exc:
            self.activity(f"{channel.label}: chat'e cevap yazılamadı: {exc}")

    async def handle_chat_event(self, payload: dict[str, Any]) -> None:
        """Kick'ten gelen bir chat mesajını doğru kanala yönlendirip işler."""
        if not self.ready:
            return
        channel = self.channels.resolve(payload_broadcaster_id(payload))
        if channel is None:
            return  # Kayıtlı olmayan kanal: yok say
        ctx = parse_chat_payload(payload, channel.broadcaster_user_id)
        if ctx is None:
            return
        if ctx.sender_id == self.bot_user_id:
            return  # Botun kendi mesajları: döngüye girmemek için yok say
        self.channels.remember_chat(channel, ctx.sender_id, ctx.sender_name, ctx.message_id, ctx.is_mod)

        if await self._apply_filters(channel, ctx):
            return  # Mesaj silindi, komut olarak çalıştırma
        await self.commands.handle(ctx, channel)

    async def _apply_filters(self, channel: ChannelState, ctx: ChatContext) -> bool:
        """Kanalın filtrelerini uygular. Mesaj cezalandırıldıysa True döner."""
        decision = check_filters(
            channel.settings.get(), ctx.text, is_mod=ctx.is_mod, is_broadcaster=ctx.is_broadcaster
        )
        if decision is None:
            return False
        penalty, reason = decision
        await self._punish(channel, ctx, penalty, reason)
        return True

    async def _punish(self, channel: ChannelState, ctx: ChatContext, penalty: dict[str, Any], reason: str) -> None:
        deleted = True
        try:
            await self.delete_message(channel, ctx.message_id, author_user_id=ctx.sender_id)
        except KickApiError as exc:
            deleted = False
            self.activity(f"{channel.label}: mesaj silinemedi ({ctx.sender_name}): {exc}")
        kind = penalty.get("type")
        try:
            if kind == "ban":
                await self.ban_user(channel, ctx.sender_id, reason=reason)
            elif kind == "timeout":
                await self.ban_user(channel, ctx.sender_id, minutes=penalty.get("minutes", 5), reason=reason)
        except KickApiError as exc:
            self.activity(f"{channel.label}: ceza uygulanamadı ({ctx.sender_name}): {exc}")
            return
        detail = {"ban": "kalıcı ban", "timeout": f"{penalty.get('minutes')} dk timeout"}.get(kind, "ceza yok")
        if kind not in ("ban", "timeout") and not deleted:
            return  # Ne silindi ne ceza verildi; hata zaten yukarıda yazıldı
        action = "mesajı silindi" if deleted else "mesajı silinemedi"
        self.activity(f"{channel.label}: {reason}: {ctx.sender_name} {action}, ceza: {detail}")


def payload_broadcaster_id(payload: Any) -> int | None:
    """Mesajın hangi kanala ait olduğunu (broadcaster.user_id) güvenle okur. Yoksa/bozuksa None."""
    if not isinstance(payload, dict):
        return None
    broadcaster = payload.get("broadcaster")
    if not isinstance(broadcaster, dict):
        return None
    value = broadcaster.get("user_id")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def parse_chat_payload(payload: Any, broadcaster_id: int | None) -> ChatContext | None:
    """Kick'in gönderdiği JSON'u kontrol edip ChatContext'e çevirir. Bozuksa None."""
    if not isinstance(payload, dict):
        return None
    sender = payload.get("sender")
    broadcaster = payload.get("broadcaster")
    content = payload.get("content")
    message_id = payload.get("message_id")
    if not isinstance(sender, dict) or not isinstance(content, str) or not isinstance(message_id, str):
        return None
    if isinstance(broadcaster, dict) and broadcaster.get("user_id") != broadcaster_id:
        return None  # Başka bir kanalın mesajı
    sender_id = sender.get("user_id")
    username = sender.get("username")
    if isinstance(sender_id, bool) or not isinstance(sender_id, int) or not isinstance(username, str):
        return None
    badges = []
    identity = sender.get("identity")
    if isinstance(identity, dict) and isinstance(identity.get("badges"), list):
        badges = [b.get("type") for b in identity["badges"] if isinstance(b, dict)]
    is_broadcaster = sender_id == broadcaster_id or "broadcaster" in badges
    is_mod = is_broadcaster or "moderator" in badges
    return ChatContext(
        message_id=message_id,
        sender_id=sender_id,
        sender_name=username[:50],
        is_mod=is_mod,
        is_broadcaster=is_broadcaster,
        text=content[:2000],
    )
