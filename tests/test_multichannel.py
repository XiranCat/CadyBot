"""Çok kanal testleri: kanalların ayarları, editörleri ve işlem kayıtları birbirine karışmamalı."""

import asyncio

import pytest

from src.bot import ActivityLog, Bot
from src.channel_registry import ChannelRegistry
from src.config import Config
from src.database import Actor, ChannelNotFoundError, Database, VersionConflictError
from src.kick_api import KickApiError
from src.settings_store import (
    DEFAULT_SETTINGS,
    MAX_ALLOWED_DOMAINS,
    MAX_CUSTOM_COMMANDS,
    MAX_WORDS,
    SettingsStore,
)

CHANNEL_A = 1001
CHANNEL_B = 2002


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "cok_kanal.db")
    database.add_channel(CHANNEL_A, "kanal_a")
    database.add_channel(CHANNEL_B, "kanal_b")
    yield database
    database.close()


@pytest.fixture
def store_a(db):
    return SettingsStore(db, CHANNEL_A)


@pytest.fixture
def store_b(db):
    return SettingsStore(db, CHANNEL_B)


# ----- Ayarlar birbirine sızmıyor -----


def test_word_added_on_a_does_not_reach_b(db, store_a, store_b):
    store_a.update(lambda s: s["word_filter"]["words"].append({"word": "kötü"}))
    assert [w["word"] for w in store_a.get()["word_filter"]["words"]] == ["kötü"]
    assert store_b.get()["word_filter"]["words"] == []
    assert store_b.version == 0
    assert db.load_settings(CHANNEL_B) == (None, 0)


def test_full_save_on_each_channel_stays_separate(store_a, store_b):
    store_b.save({"command_prefix": "?"}, expected_version=0)
    store_a.save({"chat_replies": False, "link_filter": {"enabled": False}}, expected_version=0)
    a, b = store_a.get(), store_b.get()
    assert a["command_prefix"] == "!" and a["chat_replies"] is False and a["link_filter"]["enabled"] is False
    assert b["command_prefix"] == "?" and b["chat_replies"] is True and b["link_filter"]["enabled"] is True


def test_changing_a_copy_does_not_change_store(store_a, store_b):
    copy_a = store_a.get()
    copy_a["word_filter"]["words"].append({"word": "kayitsiz"})
    assert store_a.get()["word_filter"]["words"] == []
    assert store_b.get() == DEFAULT_SETTINGS


def test_versions_are_per_channel(store_a, store_b):
    for _ in range(3):
        store_a.update(lambda s: s.update(chat_replies=not s["chat_replies"]))
    assert store_a.version == 3
    # B'nin sürümü A'dan etkilenmez: B'nin ilk kaydı 0 ile yapılır
    assert store_b.save({}, expected_version=0) == 1


# ----- Eski sürümle kaydetme -----


def test_two_panel_tabs_on_same_channel(db, store_a):
    """Aynı kanalı iki sekmede açan iki kişi: ikinci kayıt eski sürüme dayandığı için reddedilir."""
    other_tab = SettingsStore(db, CHANNEL_A)
    assert store_a.version == other_tab.version == 0
    store_a.save({"command_prefix": "?"}, expected_version=0)
    with pytest.raises(VersionConflictError) as info:
        other_tab.save({"command_prefix": "#"}, expected_version=0)
    assert info.value.current_version == 1
    assert other_tab.get()["command_prefix"] == "?"  # Kazananın kaydı duruyor


def test_stale_update_with_version_rejected(store_a):
    store_a.save({}, expected_version=0)
    calls = []
    with pytest.raises(VersionConflictError):
        store_a.update(lambda s: calls.append(1), expected_version=0)
    assert calls == []  # Değişiklik fonksiyonu hiç çalıştırılmadı


def test_conflict_on_a_does_not_block_b(store_a, store_b):
    store_a.save({}, expected_version=0)
    with pytest.raises(VersionConflictError):
        store_a.save({}, expected_version=0)
    assert store_b.save({"command_prefix": "?"}, expected_version=0) == 1


# ----- Kayıtlı olmayan ve pasif kanallar -----


def test_unregistered_channel_cannot_store_settings(db):
    ghost = SettingsStore(db, 9999)
    assert ghost.get() == DEFAULT_SETTINGS  # Okumak hata vermez, varsayılanı görür
    with pytest.raises(ChannelNotFoundError):
        ghost.save({"command_prefix": "?"}, expected_version=0)
    with pytest.raises(ChannelNotFoundError):
        ghost.update(lambda s: s.update(chat_replies=False))
    assert db.get_channel(9999) is None
    assert db.load_settings(9999) == (None, 0)


def test_removed_channel_hidden_but_settings_kept(db, store_a):
    store_a.save({"command_prefix": "?"}, expected_version=0)
    db.set_channel_active(CHANNEL_A, False)
    assert [c["broadcaster_user_id"] for c in db.list_channels()] == [CHANNEL_B]
    db.add_channel(CHANNEL_A, "kanal_a")  # Bot kanala geri eklendi
    assert SettingsStore(db, CHANNEL_A).get()["command_prefix"] == "?"


# ----- Liste üst sınırları (kayıt yolunda) -----


def test_list_limits_applied_when_saving(db, store_a):
    store_a.save(
        {
            "word_filter": {"words": [f"kelime{i}" for i in range(MAX_WORDS + 100)]},
            "link_filter": {"allowed_domains": [f"site{i}.com" for i in range(MAX_ALLOWED_DOMAINS + 10)]},
            "custom_commands": [{"name": f"k{i}", "response": "x"} for i in range(MAX_CUSTOM_COMMANDS + 10)],
        },
        expected_version=0,
    )
    raw, _version = db.load_settings(CHANNEL_A)  # Veritabanına yazılan hal de sınırlı olmalı
    assert len(raw["word_filter"]["words"]) == MAX_WORDS
    assert len(raw["link_filter"]["allowed_domains"]) == MAX_ALLOWED_DOMAINS
    assert len(raw["custom_commands"]) == MAX_CUSTOM_COMMANDS


def test_word_list_full_ignores_new_word(store_a):
    store_a.save({"word_filter": {"words": [f"kelime{i}" for i in range(MAX_WORDS)]}}, expected_version=0)
    store_a.update(lambda s: s["word_filter"]["words"].append({"word": "fazladan"}))
    words = [w["word"] for w in store_a.get()["word_filter"]["words"]]
    assert len(words) == MAX_WORDS
    assert "fazladan" not in words


# ----- İşlem kaydı ve editörler kanala özel -----


def test_audit_log_is_per_channel(db, store_a, store_b):
    store_a.save({}, expected_version=0, actor=Actor(CHANNEL_A, "yayinci_a"))
    store_b.save({}, expected_version=0, actor=Actor(55, "editor_b"))
    store_b.update(lambda s: s.update(chat_replies=False))  # actor yok: kayıt yazılmaz
    audit_a, audit_b = db.list_audit(CHANNEL_A), db.list_audit(CHANNEL_B)
    assert [(e["actor_user_id"], e["action"]) for e in audit_a] == [(CHANNEL_A, "settings.update")]
    assert [(e["actor_user_id"], e["action"]) for e in audit_b] == [(55, "settings.update")]


def test_rejected_save_writes_no_audit(db, store_a):
    store_a.save({}, expected_version=0, actor=Actor(1, "ilk"))
    with pytest.raises(VersionConflictError):
        store_a.save({}, expected_version=0, actor=Actor(2, "gec_kalan"))
    assert [e["actor_name"] for e in db.list_audit(CHANNEL_A)] == ["ilk"]


def test_editor_of_a_has_no_access_to_b(db):
    db.add_editor(CHANNEL_A, 77, "editor")
    assert db.is_editor(CHANNEL_A, 77) is True
    assert db.is_editor(CHANNEL_B, 77) is False
    assert [(c["slug"], c["role"]) for c in db.channels_for_user(77)] == [("kanal_a", "editor")]
    assert [(c["slug"], c["role"]) for c in db.channels_for_user(CHANNEL_B)] == [("kanal_b", "owner")]


# ----- Mesaj yönlendirme (G2) -----
BOT_ID = 9999


class FakeTokens:
    is_logged_in = True


class FakeApi:
    """Kick yerine yapılan çağrıları kaydeder. forbidden=True ise silme ve ban 403 döner."""

    def __init__(self) -> None:
        self.tokens = FakeTokens()
        self.calls: list[tuple] = []
        self.forbidden = False

    async def delete_message(self, message_id):
        if self.forbidden:
            raise KickApiError("izin yok", 403)
        self.calls.append(("delete", message_id))

    async def ban(self, broadcaster_user_id, user_id, minutes=None, reason=None):
        if self.forbidden:
            raise KickApiError("izin yok", 403)
        self.calls.append(("ban", broadcaster_user_id, user_id, minutes))

    async def unban(self, broadcaster_user_id, user_id):
        self.calls.append(("unban", broadcaster_user_id, user_id))

    async def send_chat(self, broadcaster_user_id, content, reply_to=None):
        self.calls.append(("chat", broadcaster_user_id, content))

    async def get_channel_by_slug(self, slug):
        return {"uzakkisi": {"broadcaster_user_id": 555}}.get(slug)


def make_multi_bot(db, tmp_path):
    config = Config("id", "secret", "botum", "", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path)
    registry = ChannelRegistry(db)
    registry.reload()
    api = FakeApi()
    bot = Bot(config, api, registry, ActivityLog())  # type: ignore[arg-type]
    bot.bot_user_id = BOT_ID
    return bot, api


def chat(channel_id, text, message_id="m1", user_id=1):
    return {
        "message_id": message_id,
        "broadcaster": {"user_id": channel_id},
        "sender": {"user_id": user_id, "username": "izleyici", "identity": {"badges": []}},
        "content": text,
    }


def ban_word(store, word):
    store.update(lambda s: s["word_filter"]["words"].append({"word": word, "penalty": {"type": "ban"}}))


def test_message_uses_its_own_channel_settings(db, store_a, store_b, tmp_path):
    """A kanalına gelen mesaj A'nın yasaklı kelimesiyle, B'ye gelen B'ninkiyle denetlenmeli."""
    ban_word(store_a, "elma")
    ban_word(store_b, "armut")
    bot, api = make_multi_bot(db, tmp_path)
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "armut", "a1")))  # B'nin kelimesi A'da serbest
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_B, "elma", "b1")))  # A'nın kelimesi B'de serbest
    assert api.calls == []
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "elma", "a2")))
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_B, "armut", "b2")))
    assert api.calls == [("delete", "a2"), ("ban", CHANNEL_A, 1, None), ("delete", "b2"), ("ban", CHANNEL_B, 1, None)]


def test_message_from_unregistered_channel_is_ignored(db, store_a, tmp_path):
    """broadcaster.user_id kayıtlı değilse bot hiçbir Kick isteği yapmamalı (silme, ban, cevap yok)."""
    ban_word(store_a, "elma")
    bot, api = make_multi_bot(db, tmp_path)
    for broken in (chat(31337, "elma"), chat(None, "elma"), chat("1001", "elma"), {"content": "elma"}):
        asyncio.run(bot.handle_chat_event(broken))
    assert api.calls == []


def test_message_from_inactive_channel_is_ignored(db, store_b, tmp_path):
    """Pasif yapılmış (bot çıkarılmış) kanalın mesajı yok sayılmalı."""
    ban_word(store_b, "armut")
    db.set_channel_active(CHANNEL_B, False)
    bot, api = make_multi_bot(db, tmp_path)
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_B, "armut")))
    assert api.calls == []


def test_forbidden_response_is_recorded_on_channel(db, store_a, tmp_path):
    """Kick 403 dönerse sadece o kanalın last_forbidden_at alanı dolmalı."""
    ban_word(store_a, "elma")
    bot, api = make_multi_bot(db, tmp_path)
    api.forbidden = True
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "elma")))
    assert db.get_channel(CHANNEL_A)["last_forbidden_at"] is not None
    assert db.get_channel(CHANNEL_B)["last_forbidden_at"] is None
    # Bot moderatör yapılınca (silme başarılı) uyarı kalkmalı
    api.forbidden = False
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "elma", "m2")))
    assert db.get_channel(CHANNEL_A)["last_forbidden_at"] is None


def mod_chat(channel_id, text, user_id, username, message_id="x1"):
    return {
        "message_id": message_id,
        "broadcaster": {"user_id": channel_id},
        "sender": {"user_id": user_id, "username": username, "identity": {"badges": [{"type": "moderator"}]}},
        "content": text,
    }


def test_forbidden_on_known_mod_target_not_recorded(db, store_a, tmp_path):
    """G12: hedef bilinen modken gelen 403 kanala yazılmaz (bot mod değil uyarısı çıkmaz)."""
    bot, api = make_multi_bot(db, tmp_path)
    asyncio.run(bot.handle_chat_event(mod_chat(CHANNEL_A, "selam", 3, "digermod")))
    channel = bot.channels.get(CHANNEL_A)
    api.forbidden = True
    with pytest.raises(KickApiError):
        asyncio.run(bot.ban_user(channel, 3, minutes=5))
    with pytest.raises(KickApiError):
        asyncio.run(bot.delete_message(channel, "x1", author_user_id=3))
    assert db.get_channel(CHANNEL_A)["last_forbidden_at"] is None
    assert not channel.forbidden
    assert any("hedef moderatör olabilir" in line for line in bot.log.snapshot()[1])


def test_forbidden_on_unseen_target_not_recorded(db, store_a, tmp_path):
    """Chat'te hiç görülmemiş kişiye !ban 403 dönerse (mod olabilir) uyarı kanala yazılmaz."""
    bot, api = make_multi_bot(db, tmp_path)
    api.forbidden = True
    asyncio.run(bot.handle_chat_event(mod_chat(CHANNEL_A, "!ban uzakkisi", 2, "mod")))
    assert db.get_channel(CHANNEL_A)["last_forbidden_at"] is None
    # Ama sıradan izleyicinin mesajı silinemezse bot gerçekten mod değildir: uyarı yazılır
    ban_word(store_a, "elma")
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "elma")))
    assert db.get_channel(CHANNEL_A)["last_forbidden_at"] is not None


def test_forbidden_on_seen_non_mod_target_by_command_recorded(db, store_a, tmp_path):
    """Chat'te mod rozeti olmadan görülen kişiye !timeout 403 dönerse bot mod değildir."""
    bot, api = make_multi_bot(db, tmp_path)
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "merhaba", "h1", user_id=7)))
    api.forbidden = True
    asyncio.run(bot.handle_chat_event(mod_chat(CHANNEL_A, "!timeout izleyici 5", 2, "mod")))
    assert db.get_channel(CHANNEL_A)["last_forbidden_at"] is not None


def chat_texts(api):
    return [call[2] for call in api.calls if call[0] == "chat"]


def seen_viewer(bot, channel_id=CHANNEL_A, user_id=555, username="uzakkisi"):
    """Hedefin chat'te (rozetsiz) yazdığını taklit eder: rolü bilinir, komut Kick'e gider."""
    message = chat(channel_id, "selam", f"s{user_id}", user_id=user_id)
    message["sender"]["username"] = username
    asyncio.run(bot.handle_chat_event(message))


def test_forbidden_command_explains_both_reasons_in_chat(db, store_a, tmp_path):
    """!ban'a Kick 403 dönerse chat'e iki ihtimali anlatan mesaj ve /mod <bot> yazılır."""
    bot, api = make_multi_bot(db, tmp_path)
    seen_viewer(bot)
    api.forbidden = True
    asyncio.run(bot.handle_chat_event(mod_chat(CHANNEL_A, "!ban uzakkisi", 2, "mod")))
    texts = chat_texts(api)
    assert len(texts) == 1
    assert "Hedef moderatör olabilir" in texts[0] and "/mod botum" in texts[0]
    # Hedef rozetsiz görüldüğü için 403 = bot mod değil: panel uyarısı yazılır
    assert db.get_channel(CHANNEL_A)["last_forbidden_at"] is not None


def test_other_kick_error_keeps_generic_message(db, store_a, tmp_path):
    """403 dışındaki Kick hatalarında eski genel mesaj kalır."""
    bot, api = make_multi_bot(db, tmp_path)
    seen_viewer(bot)

    async def broken_ban(*args, **kwargs):
        raise KickApiError("sunucu hatası", 500)

    api.ban = broken_ban
    asyncio.run(bot.handle_chat_event(mod_chat(CHANNEL_A, "!ban uzakkisi", 2, "mod")))
    assert chat_texts(api) == ["İşlem yapılamadı, Kick bir hata döndürdü."]


def test_forbidden_message_respects_chat_replies_off(db, store_a, tmp_path):
    """Kanalda 'chat'e cevap yaz' kapalıysa 403 mesajı da yazılmaz."""
    store_a.update(lambda s: s.update(chat_replies=False))
    bot, api = make_multi_bot(db, tmp_path)
    seen_viewer(bot)
    api.forbidden = True
    asyncio.run(bot.handle_chat_event(mod_chat(CHANNEL_A, "!ban uzakkisi", 2, "mod")))
    assert chat_texts(api) == []


def test_role_seen_in_one_channel_does_not_count_in_other(db, store_a, store_b, tmp_path):
    """A kanalında görülen kişi B'de bilinmiyor sayılır (modluk kanala özeldir)."""
    bot, api = make_multi_bot(db, tmp_path)
    seen_viewer(bot, channel_id=CHANNEL_A)
    asyncio.run(bot.handle_chat_event(mod_chat(CHANNEL_B, "!ban uzakkisi", 2, "mod")))
    assert not [c for c in api.calls if c[0] == "ban"]


# ----- Bellek temizliği -----
def test_prune_drops_old_messages_keeps_new_and_users(db, store_a, tmp_path):
    """1 saatten eski mesaj kayıtları atılır; yeniler, kullanıcı adları ve modlar kalır."""
    from src.channel_registry import ChannelState

    channel = ChannelState(CHANNEL_A, "kanal_a", store_a)
    channel.remember(1, "eski", "e1", is_mod=False)
    channel.remember(2, "karisik", "k1", is_mod=True)
    channel.remember(2, "karisik", "k2", is_mod=True)
    # Zamanları elle ayarla: e1 ve k1 eski, k2 yeni
    channel.messages[1][0] = ("e1", 100.0)
    channel.messages[2][0] = ("k1", 100.0)
    channel.messages[2][1] = ("k2", 5000.0)
    assert channel.prune_messages(cutoff=1000.0) == 2
    assert 1 not in channel.messages  # mesajı kalmayan kişi listeden çıktı
    assert list(channel.messages[2]) == [("k2", 5000.0)]
    assert channel.known_user_id("eski") == 1 and channel.known_user_id("karisik") == 2
    assert channel.is_known_mod(2)


def test_bot_prune_memory_keeps_recent_for_purge(db, store_a, store_b, tmp_path):
    """Bot temizliği yeni mesajlara dokunmaz: !temizle hâlâ onları siler; diğer kanal da temizlenir."""
    bot, api = make_multi_bot(db, tmp_path)
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "yeni", "a1", user_id=7)))
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_B, "eski", "b1", user_id=8)))
    channel_b = bot.channels.get(CHANNEL_B)
    channel_b.messages[8][0] = ("b1", 0.0)  # B'deki mesaj çok eski
    assert bot.prune_memory() == 1
    assert 8 not in channel_b.messages
    asyncio.run(bot.handle_chat_event(mod_chat(CHANNEL_A, "!temizle izleyici", 2, "mod")))
    assert ("delete", "a1") in api.calls


def test_memory_prune_loop_runs_periodically(db, store_a, tmp_path):
    """Döngü her turda temizlik yapar (kısa aralıkla denenir)."""
    bot, _ = make_multi_bot(db, tmp_path)
    calls = []
    bot.prune_memory = lambda: calls.append(1) or 0

    async def run_briefly():
        task = asyncio.create_task(bot.memory_prune_loop(interval=0.01))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_briefly())
    assert len(calls) >= 2


# ----- Kanal ekleme ve abonelik (müdür) -----
class SubscribingApi(FakeApi):
    """Abonelik listesini ve yeni abonelikleri taklit eder."""

    def __init__(self, existing: dict[int, list[dict]] | None = None) -> None:
        super().__init__()
        self.existing = existing or {}

    async def list_subscriptions(self, broadcaster_user_id=None):
        return list(self.existing.get(broadcaster_user_id, []))

    async def subscribe(self, broadcaster_user_id, events):
        self.calls.append(("subscribe", broadcaster_user_id))
        return [{"name": events[0], "subscription_id": "yeni", "error": None}]


def make_subscribing_bot(db, tmp_path, existing=None):
    bot, _ = make_multi_bot(db, tmp_path)
    api = SubscribingApi(existing)
    bot.api = api
    return bot, api


def test_add_channel_with_existing_subscription_updates_status(db, tmp_path):
    """Kanalın aboneliği zaten varsa yenisi yapılmamalı ama durum metni yine güncellenmeli."""
    bot, api = make_subscribing_bot(db, tmp_path, {3003: [{"event": "chat.message.sent", "id": "eski"}]})
    bot._update_status()
    assert bot.status.startswith("Hazır: 2 kanal")
    assert asyncio.run(bot.add_channel(3003, "kanal_c")) is True
    assert ("subscribe", 3003) not in api.calls
    assert bot.status.startswith("Hazır: 3 kanal")
    _, lines = bot.log.snapshot()
    assert any("kanal_c: chat aboneliği zaten var" in line for line in lines)


def test_add_channel_without_subscription_subscribes(db, tmp_path):
    bot, api = make_subscribing_bot(db, tmp_path)
    assert asyncio.run(bot.add_channel(3003, "kanal_c")) is True
    assert ("subscribe", 3003) in api.calls
    assert bot.status.startswith("Hazır: 3 kanal")
