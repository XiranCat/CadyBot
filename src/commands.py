"""Chat komutları: hazır moderatör komutları ve penceredeki özel komutlar."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .database import Actor, DatabaseError
from .kick_api import KickApiError
from .settings_store import MAX_TIMEOUT_MINUTES, MAX_WORDS, normalize_word

if TYPE_CHECKING:  # Sadece tip kontrolü için; döngüsel içe aktarmayı önler
    from .bot import Bot
    from .channel_registry import ChannelState

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,25}$")


@dataclass
class ChatContext:
    """Gelen bir chat mesajının bot için gerekli kısımları."""

    message_id: str
    sender_id: int
    sender_name: str
    is_mod: bool
    is_broadcaster: bool
    text: str


def parse_command(text: str, prefix: str) -> tuple[str, list[str]] | None:
    """'!ban ali spam' -> ('ban', ['ali', 'spam']). Komut değilse None."""
    text = text.strip()
    if not text.startswith(prefix) or len(text) <= len(prefix):
        return None
    parts = text[len(prefix):].split()
    if not parts:
        return None
    return parts[0].lower(), parts[1:]


ADD_WORD_USAGE = "Kullanım: !kelimeekle kelime sil|ban|timeout dakika"
# Kick moda ban/timeout/silme verdirmiyor (403/400); istek hiç gönderilmez
MOD_TARGET_MESSAGE = "Moderatörlere ve kanal sahibine ceza verilmez."
# Kick API moderatör listesi vermiyor; rolü bilinmeyen kişiye ceza göndermek bir modu banlayabilir
UNKNOWN_TARGET_MESSAGE = (
    "Bu kişiyi son 24 saatte chat'te görmedim; moderatör olup olmadığını bilemiyorum. "
    "Gerekirse Kick'in kendi /ban komutunu kullan."
)
# Kick 403 döndü: hedef mod olabilir veya bot kanalda mod değil (bot ikisini her zaman ayıramaz)
FORBIDDEN_MESSAGE = (
    "Kick izin vermedi. Hedef moderatör olabilir; değilse bot bu kanalda moderatör değil, "
    "chat'e /mod {bot} yazın."
)
GENERIC_ERROR_MESSAGE = "İşlem yapılamadı, Kick bir hata döndürdü."


def parse_minutes(arg: str) -> int | None:
    """'30' -> 30. Sadece 1-10080 arası düz rakam kabul edilir (ör. '٣' veya '1e3' değil)."""
    if not (arg.isascii() and arg.isdigit()) or len(arg) > 5:
        return None
    minutes = int(arg)
    return minutes if 1 <= minutes <= MAX_TIMEOUT_MINUTES else None


def parse_add_word_args(args: list[str]) -> tuple[str, dict[str, Any]] | None:
    """!kelimeekle argümanlarını ayırır: (kelime, ceza). Biçim yanlışsa None.

    ['çok', 'kötü', 'ban'] -> ('çok kötü', ban), ['x', 'timeout', '30'] -> ('x', 30 dk),
    ['x', 'sil'] -> ('x', sadece sil). Ceza yoksa, geçersizse veya timeout süresizse None.
    """
    if len(args) >= 3 and args[-2].lower() == "timeout":
        minutes = parse_minutes(args[-1])
        if minutes is None:
            return None
        word_parts, penalty = args[:-2], {"type": "timeout", "minutes": minutes}
    elif len(args) >= 2 and args[-1].lower() in ("sil", "ban"):
        word_parts = args[:-1]
        penalty = {"type": "ban"} if args[-1].lower() == "ban" else {"type": "none"}
    else:
        return None
    word = normalize_word(" ".join(word_parts))
    return (word, penalty) if word else None


def describe_penalty(penalty: dict[str, Any]) -> str:
    kind = penalty.get("type")
    if kind == "ban":
        return "kalıcı ban"
    if kind == "timeout":
        return f"{penalty.get('minutes')} dk timeout"
    return "sadece silme"


class CommandHandler:
    """Komutları çalıştırır. Hangi kanalda çalışacağı (ayarı, hafızası) her çağrıda dışarıdan verilir."""

    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def handle(self, ctx: ChatContext, channel: ChannelState) -> bool:
        """Mesaj bir komutsa o kanalın ayarlarıyla çalıştırır. Komut olarak işlendiyse True döner."""
        settings = channel.settings.get()
        parsed = parse_command(ctx.text, settings["command_prefix"])
        if parsed is None:
            return False
        name, args = parsed

        builtin = {
            "ban": self._cmd_ban,
            "timeout": self._cmd_timeout,
            "unban": self._cmd_unban,
            "kelimeekle": self._cmd_add_word,
            "kelimesil": self._cmd_remove_word,
            "temizle": self._cmd_purge,
        }
        if name in builtin:
            if not settings["commands"].get(name, False):
                return True  # Komut ayarlardan kapatılmış
            if not ctx.is_mod:
                return True  # Yetkisiz kişi: sessizce yok say (chat'i kirletmemek için)
            try:
                await builtin[name](channel, ctx, args)
            except KickApiError as exc:
                self.bot.activity(f"{channel.label}: '{name}' komutu başarısız: {exc}")
                if exc.status == 403:
                    text = FORBIDDEN_MESSAGE.format(bot=self.bot.config.bot_username)
                else:
                    text = GENERIC_ERROR_MESSAGE
                await self.bot.reply(channel, ctx, text)
            except DatabaseError as exc:
                self.bot.activity(f"{channel.label}: '{name}' komutu ayarları kaydedemedi: {exc}")
                await self.bot.reply(channel, ctx, "Ayar kaydedilemedi, biraz sonra tekrar dene.")
            return True

        for custom in settings["custom_commands"]:
            if custom["name"] == name and custom["enabled"]:
                await self._run_custom(channel, ctx, custom)
                return True
        return False

    # ---------- Yardımcılar ----------
    async def _resolve_target(
        self, channel: ChannelState, ctx: ChatContext, raw: str | None, *, block_mods: bool = True
    ) -> tuple[int, str] | None:
        """Komuttaki kullanıcı adını Kick kullanıcı numarasına çevirir, kontrolleri yapar.

        block_mods=True (ban, timeout, temizle) ise yayıncı yazsa bile:
        - hedef bilinen bir moderatörse None döner (modlara ceza verilmez; Kick ban'a izin veriyor),
        - hedefin rolü bilinmiyorsa (son 24 saatte chat'te görülmediyse) None döner: Kick API
          moderatör listesi vermediği için bilinmeyen kişi bir mod olabilir.
        Kanal sahibi, bot ve komutu yazan kişi her zaman reddedilir.
        """
        if not raw:
            await self.bot.reply(channel, ctx, "Kullanıcı adı yazmalısın.")
            return None
        username = raw.lstrip("@")
        if not USERNAME_PATTERN.match(username):
            await self.bot.reply(channel, ctx, "Geçersiz kullanıcı adı.")
            return None
        user_id = await self.bot.lookup_user_id(channel, username)
        if user_id is None:
            await self.bot.reply(channel, ctx, f"{username} bulunamadı.")
            return None
        if user_id in (channel.broadcaster_user_id, self.bot.bot_user_id, ctx.sender_id):
            await self.bot.reply(channel, ctx, "Bu kişiye bu işlem yapılamaz.")
            return None
        if block_mods and channel.is_known_mod(user_id):
            await self.bot.reply(channel, ctx, MOD_TARGET_MESSAGE)
            return None
        if block_mods and not channel.role_is_known(user_id):
            await self.bot.reply(channel, ctx, UNKNOWN_TARGET_MESSAGE)
            return None
        return user_id, username

    # ---------- Hazır komutlar ----------
    async def _cmd_ban(self, channel: ChannelState, ctx: ChatContext, args: list[str]) -> None:
        target = await self._resolve_target(channel, ctx, args[0] if args else None)
        if target is None:
            return
        reason = " ".join(args[1:]) or f"{ctx.sender_name} tarafından banlandı"
        await self.bot.ban_user(channel, target[0], reason=reason)
        self.bot.activity(f"{channel.label}: {ctx.sender_name}, {target[1]} kişisini banladı.")
        await self.bot.reply(channel, ctx, f"{target[1]} banlandı.")

    async def _cmd_timeout(self, channel: ChannelState, ctx: ChatContext, args: list[str]) -> None:
        if len(args) < 2 or not args[1].isdigit() or not 1 <= int(args[1]) <= MAX_TIMEOUT_MINUTES:
            await self.bot.reply(channel, ctx, f"Kullanım: !timeout kişi dakika (1-{MAX_TIMEOUT_MINUTES})")
            return
        target = await self._resolve_target(channel, ctx, args[0])
        if target is None:
            return
        minutes = int(args[1])
        reason = " ".join(args[2:]) or f"{ctx.sender_name} tarafından susturuldu"
        await self.bot.ban_user(channel, target[0], minutes=minutes, reason=reason)
        self.bot.activity(f"{channel.label}: {ctx.sender_name}, {target[1]} kişisine {minutes} dk timeout verdi.")
        await self.bot.reply(channel, ctx, f"{target[1]} {minutes} dakika susturuldu.")

    async def _cmd_unban(self, channel: ChannelState, ctx: ChatContext, args: list[str]) -> None:
        # Ban kaldırma moda da yapılabilir (zararsız), mod engeli yok
        target = await self._resolve_target(channel, ctx, args[0] if args else None, block_mods=False)
        if target is None:
            return
        await self.bot.unban_user(channel, target[0])
        self.bot.activity(f"{channel.label}: {ctx.sender_name}, {target[1]} kişisinin banını kaldırdı.")
        await self.bot.reply(channel, ctx, f"{target[1]} kişisinin banı/timeout'u kaldırıldı.")

    async def _cmd_add_word(self, channel: ChannelState, ctx: ChatContext, args: list[str]) -> None:
        parsed = parse_add_word_args(args)
        if parsed is None:
            await self.bot.reply(channel, ctx, ADD_WORD_USAGE)
            return
        word, penalty = parsed
        key = word.casefold()
        words_now = channel.settings.get()["word_filter"]["words"]
        exists = any(entry["word"].casefold() == key for entry in words_now)
        if not exists and len(words_now) >= MAX_WORDS:
            await self.bot.reply(channel, ctx, f"Yasaklı liste dolu (en fazla {MAX_WORDS} kelime).")
            return

        def change(settings: dict[str, Any]) -> bool | None:
            words = settings["word_filter"]["words"]
            for entry in words:
                if entry["word"].casefold() == key:
                    entry["penalty"] = dict(penalty)  # Zaten varsa: cezası güncellenir (eski davranış)
                    return False
            if len(words) >= MAX_WORDS:
                return None  # Bu arada liste dolmuş (başka biri eklemiş)
            words.append({"word": word, "penalty": dict(penalty)})
            return True

        actor = Actor(ctx.sender_id if ctx.sender_id >= 1 else None, ctx.sender_name)
        added = channel.settings.update(change, actor=actor)
        if added is None:
            await self.bot.reply(channel, ctx, f"Yasaklı liste dolu (en fazla {MAX_WORDS} kelime).")
            return
        self.bot.activity(f"{channel.label}: {ctx.sender_name} yasaklı kelime ekledi/güncelledi.")
        verb = "eklendi" if added else "zaten listede, cezası güncellendi"
        await self.bot.reply(channel, ctx, f"Kelime {verb} (ceza: {describe_penalty(penalty)}).")

    async def _cmd_remove_word(self, channel: ChannelState, ctx: ChatContext, args: list[str]) -> None:
        word = normalize_word(" ".join(args))
        if not word:
            await self.bot.reply(channel, ctx, "Kullanım: !kelimesil kelime")
            return

        def change(settings: dict[str, Any]) -> bool:
            words = settings["word_filter"]["words"]
            before = len(words)
            words[:] = [w for w in words if w["word"].casefold() != word.casefold()]
            return len(words) != before

        actor = Actor(ctx.sender_id if ctx.sender_id >= 1 else None, ctx.sender_name)
        removed = channel.settings.update(change, actor=actor)
        if removed:
            self.bot.activity(f"{channel.label}: {ctx.sender_name} yasaklı listeden bir kelime sildi.")
        await self.bot.reply(channel, ctx, "Kelime listeden silindi." if removed else "Bu kelime listede yok.")

    async def _cmd_purge(self, channel: ChannelState, ctx: ChatContext, args: list[str]) -> None:
        target = await self._resolve_target(channel, ctx, args[0] if args else None)
        if target is None:
            return
        count = await self.bot.purge_user_messages(channel, target[0])
        self.bot.activity(f"{channel.label}: {ctx.sender_name}, {target[1]} kişisinin {count} mesajını sildi.")
        await self.bot.reply(channel, ctx, f"{target[1]} kişisinin {count} mesajı silindi.")

    # ---------- Özel komutlar ----------
    async def _run_custom(self, channel: ChannelState, ctx: ChatContext, custom: dict[str, Any]) -> None:
        if custom["mod_only"] and not ctx.is_mod:
            return
        now = time.monotonic()
        last = channel.command_last_used.get(custom["name"])
        if last is not None and now - last < custom["cooldown_seconds"]:
            return  # Bekleme süresi dolmadı
        channel.command_last_used[custom["name"]] = now
        # format() yerine replace kullanıyoruz; cevapta { } olsa bile hata vermez
        text = custom["response"].replace("{isim}", ctx.sender_name)
        try:
            await self.bot.send_message(channel, text)
        except KickApiError as exc:
            self.bot.activity(f"{channel.label}: özel komut '{custom['name']}' gönderilemedi: {exc}")
