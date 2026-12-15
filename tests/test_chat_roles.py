"""Chat rol hafızası (chat_roles tablosu): bot yeniden başlayınca kimin mod olduğunu unutmamalı."""

import asyncio
import logging
import sqlite3
import time

import pytest

from src import channel_registry
from src.bot import ActivityLog, Bot
from src.channel_registry import ChannelRegistry, ChannelState
from src.commands import MOD_TARGET_MESSAGE, UNKNOWN_TARGET_MESSAGE
from src.config import Config
from src.database import Database, DatabaseError
from src.settings_store import SettingsStore

CHANNEL_A = 1001
CHANNEL_B = 2002
BOT_ID = 9999
MOD_ISSUER = 2  # Komutu yazan mod
DAY = 24 * 3600


class FakeTokens:
    is_logged_in = True


class FakeApi:
    """Kick yerine yapılan çağrıları kaydeder."""

    def __init__(self) -> None:
        self.tokens = FakeTokens()
        self.calls: list[tuple] = []

    async def delete_message(self, message_id):
        self.calls.append(("delete", message_id))

    async def ban(self, broadcaster_user_id, user_id, minutes=None, reason=None):
        self.calls.append(("ban", broadcaster_user_id, user_id, minutes))

    async def unban(self, broadcaster_user_id, user_id):
        self.calls.append(("unban", broadcaster_user_id, user_id))

    async def send_chat(self, broadcaster_user_id, content, reply_to=None):
        self.calls.append(("chat", broadcaster_user_id, content))

    async def get_channel_by_slug(self, slug):
        return None  # Kick'te arama hiçbir şey bulmasın: numara sadece bot hafızasından gelsin


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "roller.db"
    with Database(path) as database:
        database.add_channel(CHANNEL_A, "kanal_a")
        database.add_channel(CHANNEL_B, "kanal_b")
    return path


def start_bot(db_path, tmp_path):
    """Botu (yeniden) başlatır: yeni veritabanı bağlantısı, boş bellek."""
    database = Database(db_path)
    config = Config("id", "secret", "botum", "", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path)
    registry = ChannelRegistry(database)
    registry.reload()
    api = FakeApi()
    bot = Bot(config, api, registry, ActivityLog())  # type: ignore[arg-type]
    bot.bot_user_id = BOT_ID
    return bot, api, database


def chat(channel_id, text, user_id, username, *, mod=False, message_id="m1"):
    return {
        "message_id": message_id,
        "broadcaster": {"user_id": channel_id},
        "sender": {
            "user_id": user_id,
            "username": username,
            "identity": {"badges": [{"type": "moderator"}] if mod else []},
        },
        "content": text,
    }


def mod_command(channel_id, text, message_id="k1"):
    return chat(channel_id, text, MOD_ISSUER, "komutcu", mod=True, message_id=message_id)


def penalties(api):
    return [c for c in api.calls if c[0] != "chat"]


def chats(api):
    return [c[2] for c in api.calls if c[0] == "chat"]


# ----- Veritabanı -----


def test_save_load_and_update(db_path):
    with Database(db_path) as db:
        db.save_chat_role(CHANNEL_A, 50, "Modkisi", True, 1000)
        db.save_chat_role(CHANNEL_A, 60, "izleyici", False, 900)
        db.save_chat_role(CHANNEL_B, 50, "Modkisi", False, 1100)
        assert db.load_chat_roles(CHANNEL_A) == [
            {"user_id": 60, "username": "izleyici", "is_mod": False, "last_seen": 900},
            {"user_id": 50, "username": "Modkisi", "is_mod": True, "last_seen": 1000},
        ]
        # Aynı kişi yeniden kaydedilince güncellenir (iki satır olmaz)
        db.save_chat_role(CHANNEL_A, 50, "modkisi_yeni", False, 2000)
        rows = db.load_chat_roles(CHANNEL_A)
        assert rows[-1] == {"user_id": 50, "username": "modkisi_yeni", "is_mod": False, "last_seen": 2000}
        assert len(rows) == 2
        # Kanallar karışmaz
        assert db.load_chat_roles(CHANNEL_B) == [
            {"user_id": 50, "username": "Modkisi", "is_mod": False, "last_seen": 1100}
        ]


@pytest.mark.parametrize(
    "args",
    [
        (CHANNEL_A, 0, "x", False, 1),
        (CHANNEL_A, True, "x", False, 1),
        (CHANNEL_A, 5, None, False, 1),
        (CHANNEL_A, 5, "x", "evet", 1),
        (CHANNEL_A, 5, "x", False, -1),
        (CHANNEL_A, 5, "x", False, 1.5),
        (-1, 5, "x", False, 1),
    ],
)
def test_save_rejects_bad_values(db_path, args):
    with Database(db_path) as db:
        with pytest.raises(ValueError):
            db.save_chat_role(*args)
        assert db.load_chat_roles(CHANNEL_A) == []


def test_save_for_unknown_channel_fails(db_path):
    with Database(db_path) as db:
        with pytest.raises(DatabaseError):
            db.save_chat_role(31337, 5, "x", False, 1)


def test_prune_keeps_mods_longer(db_path):
    now = 100 * DAY
    with Database(db_path, clock=lambda: now) as db:
        db.save_chat_role(CHANNEL_A, 1, "taze_izleyici", False, now - DAY + 60)
        db.save_chat_role(CHANNEL_A, 2, "eski_izleyici", False, now - DAY - 60)
        db.save_chat_role(CHANNEL_A, 3, "eski_mod", True, now - DAY - 60)
        db.save_chat_role(CHANNEL_A, 4, "cok_eski_mod", True, now - 91 * DAY)
        removed = db.prune_chat_roles(user_max_age_seconds=DAY, mod_max_age_seconds=90 * DAY)
        assert removed == 2
        assert [r["user_id"] for r in db.load_chat_roles(CHANNEL_A)] == [3, 1]
        with pytest.raises(ValueError):
            db.prune_chat_roles(user_max_age_seconds=0, mod_max_age_seconds=1)


def test_schema_version_unchanged_and_table_added_to_old_database(tmp_path):
    """Şema sürümü 1 kalır (eski koda dönülebilsin); tablosu olmayan eski veritabanına tablo eklenir."""
    path = tmp_path / "eski.db"
    with Database(path) as db:
        db.add_channel(CHANNEL_A, "kanal_a")
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE chat_roles")  # Bu sürümden önceki veritabanı gibi
    conn.commit()
    conn.close()
    with Database(path) as db:
        db.save_chat_role(CHANNEL_A, 5, "x", True, 10)
        assert db.load_chat_roles(CHANNEL_A)[0]["is_mod"] is True
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    conn.close()


# ----- Yeniden başlatma -----


def test_mod_stays_protected_after_restart(db_path, tmp_path):
    """Gerçek olayın (2026-12-15) tersi: modu chat'te gördük, bot yeniden başladı, !ban yine gitmemeli."""
    bot, api, db = start_bot(db_path, tmp_path)
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "selam", 50, "modkisi", mod=True)))
    db.close()

    bot, api, db = start_bot(db_path, tmp_path)
    for command in ("!ban modkisi", "!timeout modkisi 5", "!temizle modkisi"):
        asyncio.run(bot.handle_chat_event(mod_command(CHANNEL_A, command)))
    assert penalties(api) == []
    assert chats(api) == [MOD_TARGET_MESSAGE] * 3
    db.close()


def test_recent_viewer_can_be_punished_after_restart(db_path, tmp_path):
    """Rozetsiz yazmış kişiye yeniden başlatmadan sonra, o tekrar yazmadan timeout verilebilmeli."""
    bot, api, db = start_bot(db_path, tmp_path)
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "selam", 60, "Izleyici60")))
    db.close()

    bot, api, db = start_bot(db_path, tmp_path)
    asyncio.run(bot.handle_chat_event(mod_command(CHANNEL_A, "!timeout izleyici60 1")))
    assert penalties(api) == [("ban", CHANNEL_A, 60, 1)]
    db.close()


def test_stale_viewer_is_unknown_after_restart(db_path, tmp_path):
    """24 saatten önce görülen kişinin rolü bayat: yeniden başlatmadan sonra da ceza gitmez."""
    with Database(db_path) as db:
        db.save_chat_role(CHANNEL_A, 70, "eski", False, int(time.time()) - DAY - 60)
    bot, api, db = start_bot(db_path, tmp_path)
    asyncio.run(bot.handle_chat_event(mod_command(CHANNEL_A, "!ban eski")))
    assert penalties(api) == []
    assert chats(api) == [UNKNOWN_TARGET_MESSAGE]
    db.close()


def test_roles_do_not_leak_between_channels(db_path, tmp_path):
    """A'da mod olan kişi B'de mod sayılmaz (moderatörlük kanala özel)."""
    bot, api, db = start_bot(db_path, tmp_path)
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "selam", 50, "modkisi", mod=True)))
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_B, "selam", 50, "modkisi")))
    db.close()

    bot, api, db = start_bot(db_path, tmp_path)
    asyncio.run(bot.handle_chat_event(mod_command(CHANNEL_A, "!ban modkisi", "a1")))
    asyncio.run(bot.handle_chat_event(mod_command(CHANNEL_B, "!ban modkisi", "b1")))
    assert penalties(api) == [("ban", CHANNEL_B, 50, None)]
    db.close()


# ----- Ne zaman yazılır -----


def test_writes_are_throttled_but_role_change_is_immediate(db_path, tmp_path, monkeypatch):
    bot, _api, db = start_bot(db_path, tmp_path)
    saved: list[tuple] = []
    original = db.save_chat_role

    def counting_save(*args):
        saved.append(args[:4])
        original(*args)

    monkeypatch.setattr(db, "save_chat_role", counting_save)
    for i in range(3):  # Aynı mod 3 mesaj: sadece ilki yazılır
        asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "selam", 50, "modkisi", mod=True, message_id=f"m{i}")))
    assert saved == [(CHANNEL_A, 50, "modkisi", True)]
    # Modluğu alındı: rozetsiz yazdığı an (5 dakika beklemeden) kaydedilir
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "selam", 50, "modkisi", message_id="m9")))
    assert saved[-1] == (CHANNEL_A, 50, "modkisi", False)
    assert db.load_chat_roles(CHANNEL_A)[0]["is_mod"] is False
    # 5 dakika geçince yine yazılır (son görülme tazelenir)
    bot.channels.get(CHANNEL_A).role_saved_at[50] -= channel_registry.ROLE_SAVE_INTERVAL_SECONDS
    asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "selam", 50, "modkisi", message_id="m10")))
    assert len(saved) == 3
    db.close()


def test_database_failure_does_not_stop_moderation(db_path, tmp_path, monkeypatch, caplog):
    """Rol kaydı yazılamasa da filtreler çalışır; hata kayda bir kez yazılır, düzelince bildirilir."""
    bot, api, db = start_bot(db_path, tmp_path)
    SettingsStore(db, CHANNEL_A).update(
        lambda s: s["word_filter"]["words"].append({"word": "elma", "penalty": {"type": "ban"}})
    )
    broken = True

    def failing_save(*args):
        if broken:
            raise DatabaseError("disk dolu")

    monkeypatch.setattr(db, "save_chat_role", failing_save)
    with caplog.at_level(logging.INFO, logger="src.channel_registry"):
        asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "elma", 61, "a", message_id="x1")))
        asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "elma", 62, "b", message_id="x2")))
        broken = False
        asyncio.run(bot.handle_chat_event(chat(CHANNEL_A, "selam", 63, "c", message_id="x3")))
    assert ("delete", "x1") in api.calls and ("delete", "x2") in api.calls
    assert sum("yazılamadı" in r.getMessage() for r in caplog.records) == 1
    assert any("yeniden veritabanına yazılabiliyor" in r.getMessage() for r in caplog.records)
    db.close()


def test_unreadable_roles_mean_unknown(db_path, tmp_path, monkeypatch, caplog):
    """Roller okunamazsa bot açılır ama herkes bilinmiyor sayılır (ceza gitmez)."""
    with Database(db_path) as db:
        db.save_chat_role(CHANNEL_A, 60, "izleyici", False, int(time.time()))

    def failing_load(self, broadcaster_user_id):
        raise DatabaseError("okunamadı")

    monkeypatch.setattr(Database, "load_chat_roles", failing_load)
    with caplog.at_level(logging.ERROR, logger="src.channel_registry"):
        bot, api, db = start_bot(db_path, tmp_path)
    asyncio.run(bot.handle_chat_event(mod_command(CHANNEL_A, "!ban izleyici")))
    assert penalties(api) == []
    assert any("okunamadı" in r.getMessage() for r in caplog.records)
    db.close()


def test_legacy_mode_does_not_write(db_path):
    with Database(db_path) as db:
        registry = ChannelRegistry.single(SettingsStore(db, CHANNEL_A))
        registry.bind_legacy(CHANNEL_A)
        registry.remember_chat(registry.legacy_channel, 50, "modkisi", "m1", True)
        assert db.load_chat_roles(CHANNEL_A) == []
        assert registry.legacy_channel.is_known_mod(50)
        assert registry.prune_saved_roles() == 0


def test_prune_memory_also_prunes_database(db_path, tmp_path):
    with Database(db_path) as db:
        db.save_chat_role(CHANNEL_A, 70, "eski", False, int(time.time()) - DAY - 60)
        db.save_chat_role(CHANNEL_A, 71, "taze", False, int(time.time()))
    bot, _api, db = start_bot(db_path, tmp_path)
    bot.prune_memory()
    assert [r["user_id"] for r in db.load_chat_roles(CHANNEL_A)] == [71]
    db.close()


# ----- Belleğe yükleme -----


def make_state():
    return ChannelState(CHANNEL_A, "kanal_a", None)  # type: ignore[arg-type]


def test_load_roles_skips_bad_rows():
    state = make_state()
    now = int(time.time())
    rows = [
        {"user_id": "50", "username": "a", "is_mod": True, "last_seen": now},
        {"user_id": 0, "username": "a", "is_mod": True, "last_seen": now},
        {"user_id": 51, "username": None, "is_mod": True, "last_seen": now},
        {"user_id": 52, "username": "b", "is_mod": 1, "last_seen": now},
        {"user_id": 53, "username": "c", "is_mod": True, "last_seen": "dün"},
        {"user_id": 54, "username": "", "is_mod": True, "last_seen": now},  # Adı boş: mod bilgisi yine alınır
        {"user_id": 55, "username": "Iyi", "is_mod": False, "last_seen": now},
    ]
    assert state.load_roles(rows) == 2
    assert state.mods == {54}
    assert state.known_user_id("iyi") == 55 and state.role_is_known(55)
    assert "" not in state.users


def test_load_roles_does_not_override_newer_memory():
    state = make_state()
    state.remember(50, "modkisi", "m1", False)  # Bu çalışmada az önce rozetsiz gördük
    state.load_roles([{"user_id": 50, "username": "modkisi", "is_mod": True, "last_seen": int(time.time()) - 600}])
    assert not state.is_known_mod(50)


def test_load_roles_keeps_all_mods_when_memory_is_full(monkeypatch):
    monkeypatch.setattr(channel_registry, "MAX_REMEMBERED_USERS", 2)
    state = make_state()
    now = int(time.time())
    rows = [{"user_id": 1, "username": "eski_mod", "is_mod": True, "last_seen": now - 5 * DAY}] + [
        {"user_id": uid, "username": f"u{uid}", "is_mod": False, "last_seen": now - 100 + uid} for uid in (10, 11, 12)
    ]
    state.load_roles(rows)
    assert state.is_known_mod(1)
    assert state.known_user_id("u10") is None  # En eski izleyici sınır yüzünden alınmadı
    assert state.known_user_id("u12") == 12
