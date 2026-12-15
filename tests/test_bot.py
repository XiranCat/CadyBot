"""Bot ve komut testleri. Kick yerine sahte (fake) bir API kullanılır, internet gerekmez."""

import asyncio
from pathlib import Path

import pytest

from src.bot import ActivityLog, Bot, parse_chat_payload
from src.commands import MOD_TARGET_MESSAGE, UNKNOWN_TARGET_MESSAGE
from src.config import Config
from src.kick_api import KickApiError
from src.settings_store import SettingsStore

BROADCASTER = 100
BOT_ID = 200


class FakeTokens:
    is_logged_in = True


class FakeApi:
    """Gerçek istek atmak yerine yapılan çağrıları kaydeder."""

    def __init__(self) -> None:
        self.tokens = FakeTokens()
        self.calls: list[tuple] = []
        self.channels = {"uzakkisi": {"broadcaster_user_id": 555}, "alt-cizgi": {"broadcaster_user_id": 556}}
        self.fail_delete = False

    async def delete_message(self, message_id):
        if self.fail_delete:
            raise KickApiError("silinemedi", 404)
        self.calls.append(("delete", message_id))

    async def ban(self, broadcaster_user_id, user_id, minutes=None, reason=None):
        self.calls.append(("ban", broadcaster_user_id, user_id, minutes))

    async def unban(self, broadcaster_user_id, user_id):
        self.calls.append(("unban", broadcaster_user_id, user_id))

    async def send_chat(self, broadcaster_user_id, content, reply_to=None):
        self.calls.append(("chat", content))

    async def get_channel_by_slug(self, slug):
        return self.channels.get(slug)


def make_bot(tmp_path: Path) -> tuple[Bot, FakeApi]:
    config = Config("id", "secret", "botum", "kanal", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path)
    api = FakeApi()
    bot = Bot(config, api, SettingsStore(tmp_path / "settings.json"), ActivityLog())  # type: ignore[arg-type]
    bot.broadcaster_id = BROADCASTER
    bot.bot_user_id = BOT_ID
    return bot, api


def payload(text, user_id=1, username="izleyici", badges=(), message_id="m1"):
    return {
        "message_id": message_id,
        "broadcaster": {"user_id": BROADCASTER},
        "sender": {
            "user_id": user_id,
            "username": username,
            "identity": {"badges": [{"type": b} for b in badges]},
        },
        "content": text,
    }


def run(coro):
    return asyncio.run(coro)


def test_parse_payload_rejects_bad_data():
    assert parse_chat_payload(None, BROADCASTER) is None
    assert parse_chat_payload({"sender": "x"}, BROADCASTER) is None
    other_channel = payload("hi")
    other_channel["broadcaster"]["user_id"] = 999
    assert parse_chat_payload(other_channel, BROADCASTER) is None
    bad_id = payload("hi")
    bad_id["sender"]["user_id"] = "1"
    assert parse_chat_payload(bad_id, BROADCASTER) is None


def test_broadcaster_counts_as_mod():
    ctx = parse_chat_payload(payload("x", user_id=BROADCASTER), BROADCASTER)
    assert ctx.is_mod and ctx.is_broadcaster


def test_banned_word_uses_word_penalty(tmp_path):
    bot, api = make_bot(tmp_path)
    bot.settings.update(lambda s: s["word_filter"]["words"].append({"word": "kötü", "penalty": {"type": "ban"}}))
    run(bot.handle_chat_event(payload("çok KÖTÜ")))
    assert api.calls == [("delete", "m1"), ("ban", BROADCASTER, 1, None)]


def test_banned_word_with_timeout_penalty(tmp_path):
    bot, api = make_bot(tmp_path)
    bot.settings.update(
        lambda s: s["word_filter"]["words"].append({"word": "kötü", "penalty": {"type": "timeout", "minutes": 5}})
    )
    run(bot.handle_chat_event(payload("kötü")))
    assert ("ban", BROADCASTER, 1, 5) in api.calls


def test_banned_word_without_penalty_only_deletes(tmp_path):
    # Varsayılan ceza kalktı: cezası yazılmamış kelime (yeni biçim) sadece silinir
    bot, api = make_bot(tmp_path)
    bot.settings.update(lambda s: s["word_filter"]["words"].append({"word": "kötü"}))
    run(bot.handle_chat_event(payload("kötü")))
    assert api.calls == [("delete", "m1")]


def test_mod_exempt_from_word_filter(tmp_path):
    bot, api = make_bot(tmp_path)
    bot.settings.update(lambda s: s["word_filter"]["words"].append({"word": "kötü", "penalty": {"type": "ban"}}))
    run(bot.handle_chat_event(payload("kötü", badges=["moderator"])))
    run(bot.handle_chat_event(payload("kötü", user_id=BROADCASTER, username="kanal")))
    assert api.calls == []


def test_mod_exempt_even_if_old_setting_said_no(tmp_path):
    # G12: eski kayıtta exempt_mods false olsa da modlar muaf
    bot, api = make_bot(tmp_path)
    old = {"word_filter": {"exempt_mods": False, "words": [{"word": "kötü", "penalty": {"type": "ban"}}]}}
    bot.settings.save(old, expected_version=bot.settings.version)
    run(bot.handle_chat_event(payload("kötü site.com", badges=["moderator"])))
    assert api.calls == []
    run(bot.handle_chat_event(payload("kötü")))  # sıradan izleyici yine cezalanır
    assert api.calls == [("delete", "m1"), ("ban", BROADCASTER, 1, None)]


def test_ban_still_applied_if_delete_fails(tmp_path):
    bot, api = make_bot(tmp_path)
    api.fail_delete = True
    bot.settings.update(lambda s: s["word_filter"]["words"].append({"word": "kötü", "penalty": {"type": "ban"}}))
    run(bot.handle_chat_event(payload("kötü")))
    assert ("ban", BROADCASTER, 1, None) in api.calls


def test_link_deleted_without_penalty(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("bak site.com")))
    assert api.calls == [("delete", "m1")]


def test_link_allowed_for_mods_and_when_disabled(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("site.com", badges=["moderator"])))
    bot.settings.update(lambda s: s["link_filter"].update(enabled=False))
    run(bot.handle_chat_event(payload("site.com")))
    assert api.calls == []


def test_bot_ignores_own_messages(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("site.com", user_id=BOT_ID)))
    assert api.calls == []


def test_non_mod_cannot_ban(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("!ban uzakkisi")))
    assert api.calls == []


def test_mod_ban_seen_user_but_not_unseen_user(tmp_path):
    """Chat'te görülen (rozetsiz) kişi banlanır; hiç görülmemiş kişi mod olabileceği için banlanmaz."""
    bot, api = make_bot(tmp_path)
    mod = dict(user_id=2, username="mod", badges=["moderator"])
    run(bot.handle_chat_event(payload("merhaba", user_id=7, username="Hedef", message_id="h1")))
    run(bot.handle_chat_event(payload("!ban @hedef spam", **mod)))
    run(bot.handle_chat_event(payload("!ban uzakkisi", **mod)))
    run(bot.handle_chat_event(payload("!ban alt_cizgi", **mod)))
    assert [c for c in api.calls if c[0] == "ban"] == [("ban", BROADCASTER, 7, None)]
    assert ("chat", UNKNOWN_TARGET_MESSAGE) in api.calls
    # Kişi chat'e yazınca rolü bilinir ve banlanabilir
    run(bot.handle_chat_event(payload("selam", user_id=555, username="uzakkisi", message_id="u1")))
    run(bot.handle_chat_event(payload("!ban uzakkisi", **mod)))
    assert ("ban", BROADCASTER, 555, None) in api.calls


def test_cannot_ban_broadcaster_or_bot_or_mod(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("selam", user_id=BROADCASTER, username="kanal")))
    run(bot.handle_chat_event(payload("selam", user_id=3, username="digermod", badges=["moderator"])))
    for name in ("kanal", "digermod"):
        run(bot.handle_chat_event(payload(f"!ban {name}", user_id=2, username="mod", badges=["moderator"])))
    assert not [c for c in api.calls if c[0] == "ban"]


def test_timeout_and_unban(tmp_path):
    bot, api = make_bot(tmp_path)
    mod = dict(user_id=2, username="mod", badges=["moderator"])
    # !unban zarar vermez: hiç görülmemiş kişide de çalışır
    run(bot.handle_chat_event(payload("!unban uzakkisi", **mod)))
    assert ("unban", BROADCASTER, 555) in api.calls
    run(bot.handle_chat_event(payload("!timeout uzakkisi 10", **mod)))  # görülmemiş: gönderilmez
    assert not [c for c in api.calls if c[0] == "ban"]
    run(bot.handle_chat_event(payload("selam", user_id=555, username="uzakkisi", message_id="u1")))
    run(bot.handle_chat_event(payload("!timeout uzakkisi 10", **mod)))
    run(bot.handle_chat_event(payload("!timeout uzakkisi abc", **mod)))
    assert ("ban", BROADCASTER, 555, 10) in api.calls
    assert len([c for c in api.calls if c[0] == "ban"]) == 1


def test_add_and_remove_word(tmp_path):
    bot, _api = make_bot(tmp_path)
    mod = dict(user_id=2, username="mod", badges=["moderator"])
    run(bot.handle_chat_event(payload("!kelimeekle çok kötü ban", **mod)))
    run(bot.handle_chat_event(payload("!kelimeekle ban sil", **mod)))
    run(bot.handle_chat_event(payload("!kelimeekle ban", **mod)))  # ceza yok: eklenmez, değişmez
    words = bot.settings.get()["word_filter"]["words"]
    assert {"word": "çok kötü", "penalty": {"type": "ban"}} in words
    assert {"word": "ban", "penalty": {"type": "none"}} in words
    assert len(words) == 2
    run(bot.handle_chat_event(payload("!kelimesil ÇOK KÖTÜ", **mod)))
    assert [w["word"] for w in bot.settings.get()["word_filter"]["words"]] == ["ban"]


def test_disabled_command_does_nothing(tmp_path):
    bot, api = make_bot(tmp_path)
    bot.settings.update(lambda s: s["commands"].update(ban=False))
    run(bot.handle_chat_event(payload("!ban uzakkisi", user_id=2, username="mod", badges=["moderator"])))
    assert api.calls == []


def test_purge_deletes_recent_messages(tmp_path):
    bot, api = make_bot(tmp_path)
    for i in range(3):
        run(bot.handle_chat_event(payload("selam", user_id=9, username="spamci", message_id=f"s{i}")))
    run(bot.handle_chat_event(payload("!temizle spamci", user_id=2, username="mod", badges=["moderator"])))
    assert [c for c in api.calls if c[0] == "delete"] == [("delete", "s0"), ("delete", "s1"), ("delete", "s2")]


def test_custom_command_with_cooldown_and_name(tmp_path):
    bot, api = make_bot(tmp_path)
    bot.settings.update(
        lambda s: s["custom_commands"].append(
            {"name": "selam", "response": "Hoş geldin {isim} {bozuk}", "cooldown_seconds": 30}
        )
    )
    run(bot.handle_chat_event(payload("!selam", username="Ali")))
    run(bot.handle_chat_event(payload("!selam", username="Veli")))
    assert api.calls == [("chat", "Hoş geldin Ali {bozuk}")]


def test_mod_only_custom_command(tmp_path):
    bot, api = make_bot(tmp_path)
    bot.settings.update(
        lambda s: s["custom_commands"].append(
            {"name": "gizli", "response": "ok", "mod_only": True, "cooldown_seconds": 0}
        )
    )
    run(bot.handle_chat_event(payload("!gizli")))
    run(bot.handle_chat_event(payload("!gizli", user_id=2, username="mod", badges=["moderator"])))
    assert api.calls == [("chat", "ok")]


def test_not_ready_bot_ignores_messages(tmp_path):
    bot, api = make_bot(tmp_path)
    bot.bot_user_id = None
    run(bot.handle_chat_event(payload("site.com")))
    assert api.calls == []


@pytest.mark.parametrize("text", ["!", "!   ", "", "!!!"])
def test_weird_commands_do_not_crash(tmp_path, text):
    bot, _api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload(text, user_id=2, username="mod", badges=["moderator"])))


def test_login_server_error_becomes_api_error():
    """Kick giriş sunucusuna ulaşılamazsa bot çökmemeli, KickApiError almalı (bulunan bug için test)."""
    from src.auth import AuthError
    from src.kick_api import KickApi

    class BrokenTokens:
        async def get_app_token(self, force_refresh=False):
            raise AuthError("ulaşılamadı")

    api = KickApi(http=None, tokens=BrokenTokens())  # type: ignore[arg-type]
    with pytest.raises(KickApiError):
        run(api.get_channel_by_slug("kanal"))


def test_long_emoji_message_is_shortened_to_byte_limit():
    from src.kick_api import MAX_CHAT_BYTES, KickApi

    sent = []

    class Api(KickApi):
        async def _request(self, method, path, token="user", *, params=None, json=None):
            sent.append(json)

    run(Api(http=None, tokens=None).send_chat(1, "😀" * 600))  # type: ignore[arg-type]
    content = sent[0]["content"]
    assert len(content.encode("utf-8")) <= MAX_CHAT_BYTES
    assert len(content) <= 500


# ----- G12: Kick modlara ceza verdirmiyor -----


@pytest.mark.parametrize("command", ["!ban digermod", "!timeout digermod 10", "!temizle digermod"])
@pytest.mark.parametrize("sender", ["mod", "yayinci"])
def test_known_mod_target_never_sent_to_kick(tmp_path, command, sender):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("selam", user_id=3, username="digermod", badges=["moderator"])))
    issuer = (
        dict(user_id=2, username="mod", badges=["moderator"])
        if sender == "mod"
        else dict(user_id=BROADCASTER, username="kanal")
    )
    run(bot.handle_chat_event(payload(command, message_id="k1", **issuer)))
    assert [c for c in api.calls if c[0] != "chat"] == []
    assert ("chat", MOD_TARGET_MESSAGE) in api.calls


@pytest.mark.parametrize("command", ["!ban uzakkisi", "!timeout uzakkisi 10", "!temizle uzakkisi"])
@pytest.mark.parametrize("sender", ["mod", "yayinci"])
def test_unseen_target_never_sent_to_kick(tmp_path, command, sender):
    """Gerçek olay (2026-12-15): yeniden başlatmadan sonra hiç yazmamış bir mod !ban ile banlandı.
    Kick API mod listesi vermediği için rolü bilinmeyen hedefe ceza hiç gönderilmemeli."""
    bot, api = make_bot(tmp_path)
    issuer = (
        dict(user_id=2, username="mod", badges=["moderator"])
        if sender == "mod"
        else dict(user_id=BROADCASTER, username="kanal")
    )
    run(bot.handle_chat_event(payload(command, message_id="k1", **issuer)))
    assert [c for c in api.calls if c[0] != "chat"] == []
    assert ("chat", UNKNOWN_TARGET_MESSAGE) in api.calls


def test_role_info_expires_after_24_hours(tmp_path):
    """Kişi 24 saatten önce görüldüyse rolü bayat sayılır (bu arada mod yapılmış olabilir)."""
    bot, api = make_bot(tmp_path)
    mod = dict(user_id=2, username="mod", badges=["moderator"])
    run(bot.handle_chat_event(payload("selam", user_id=555, username="uzakkisi", message_id="u1")))
    channel = bot.channels.legacy_channel
    channel.seen_at[555] -= 24 * 3600 + 1
    run(bot.handle_chat_event(payload("!ban uzakkisi", **mod)))
    assert not [c for c in api.calls if c[0] == "ban"]
    # Bellek temizliği bayat kaydı da atar
    bot.prune_memory()
    assert 555 not in channel.seen_at


def test_mod_who_lost_badge_can_be_banned(tmp_path):
    """Modluğu alınan kişi (rozetsiz yazınca) artık korunmaz."""
    bot, api = make_bot(tmp_path)
    mod = dict(user_id=2, username="mod", badges=["moderator"])
    run(bot.handle_chat_event(payload("selam", user_id=3, username="eskimod", badges=["moderator"])))
    run(bot.handle_chat_event(payload("!ban eskimod", **mod)))
    assert not [c for c in api.calls if c[0] == "ban"]
    run(bot.handle_chat_event(payload("selam", user_id=3, username="eskimod", message_id="e2")))
    run(bot.handle_chat_event(payload("!ban eskimod", **mod)))
    assert ("ban", BROADCASTER, 3, None) in api.calls


def test_unban_works_on_known_mod(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("selam", user_id=3, username="digermod", badges=["moderator"])))
    run(bot.handle_chat_event(payload("!unban digermod", user_id=2, username="mod", badges=["moderator"])))
    assert ("unban", BROADCASTER, 3) in api.calls
