"""Ayar doğrulama ve SQLite'a ayar okuma/yazma testleri."""

import json

import pytest

from src.database import Actor, Database, VersionConflictError
from src.settings_store import (
    DEFAULT_SETTINGS,
    MAX_ALLOWED_DOMAINS,
    MAX_CUSTOM_COMMANDS,
    MAX_WORDS,
    SettingsStore,
    normalize_penalty,
    validate_settings,
)


def test_creates_default_settings(tmp_path):
    store = SettingsStore(tmp_path / "settings.json")
    assert (tmp_path / "settings.db").exists()
    assert store.get() == DEFAULT_SETTINGS
    assert store.version == 0


def test_validate_fixes_bad_values():
    raw = {
        "word_filter": {"words": ["kötü", {"word": "KÖTÜ"}, {"word": ""}, 5, {"word": "x", "penalty": {"type": "?"}}]},
        "link_filter": {"allowed_domains": ["https://www.YouTube.com/kanal", "youtube.com", 3]},
        "commands": {"ban": "evet"},
        "custom_commands": [
            {"name": "!Discord", "response": "link"},
            {"name": "discord", "response": "tekrar"},
            {"name": "ban", "response": "olmaz"},
            {"name": "boş", "response": ""},
        ],
    }
    s = validate_settings(raw)
    assert [w["word"] for w in s["word_filter"]["words"]] == ["kötü", "x"]
    assert s["link_filter"]["allowed_domains"] == ["youtube.com"]
    assert s["commands"]["ban"] is True
    assert [c["name"] for c in s["custom_commands"]] == ["discord"]


def test_penalty_limits():
    assert normalize_penalty({"type": "timeout", "minutes": 999999}) == {"type": "timeout", "minutes": 10080}
    assert normalize_penalty({"type": "timeout", "minutes": 0}) == {"type": "timeout", "minutes": 1}
    assert normalize_penalty({"type": "timeout", "minutes": True}) == {"type": "timeout", "minutes": 5}
    assert normalize_penalty("ban") == {"type": "none"}


def test_update_persists_and_other_connection_sees_it(tmp_path):
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    store.update(lambda s: s["word_filter"]["words"].append({"word": "deneme"}))
    assert store.version == 1
    other = SettingsStore(path)  # İkinci bağlantı (ör. ayrı süreç) aynı veriyi görmeli
    assert other.get()["word_filter"]["words"] == [{"word": "deneme", "penalty": {"type": "none"}}]

    # Biri değiştirirse diğeri bir sonraki get() çağrısında fark etmeli
    other.update(lambda s: s.update(chat_replies=False))
    assert store.get()["chat_replies"] is False
    assert store.version == 2
    store.close()
    other.close()


def test_expected_version_conflict(tmp_path):
    db = Database(tmp_path / "x.db")
    db.add_channel(111, "kanal_a")
    store = SettingsStore(db, 111)
    version = store.save({"chat_replies": False}, expected_version=0)
    assert version == 1
    with pytest.raises(VersionConflictError) as info:
        store.save({"chat_replies": True}, expected_version=0)
    assert info.value.current_version == 1
    assert store.get()["chat_replies"] is False  # Reddedilen kayıt hiçbir şeyi değiştirmedi


def test_update_without_version_retries_on_conflict(tmp_path):
    db_path = tmp_path / "x.db"
    db = Database(db_path)
    db.add_channel(111, "kanal_a")
    store = SettingsStore(db, 111)
    other = SettingsStore(Database(db_path), 111)
    calls = []

    def change(s):
        calls.append(1)
        if len(calls) == 1:  # İlk denemede araya başka bir kayıt girsin
            other.update(lambda o: o.update(chat_replies=False))
        s["command_prefix"] = "?"

    store.update(change)
    result = store.get()
    assert len(calls) == 2
    assert result["command_prefix"] == "?" and result["chat_replies"] is False


def test_channels_do_not_share_settings(tmp_path):
    db = Database(tmp_path / "x.db")
    db.add_channel(1, "a")
    db.add_channel(2, "b")
    a, b = SettingsStore(db, 1), SettingsStore(db, 2)
    a.update(lambda s: s.update(command_prefix="?"))
    assert b.get()["command_prefix"] == "!"


def test_audit_written_with_actor(tmp_path):
    db = Database(tmp_path / "x.db")
    db.add_channel(1, "a")
    SettingsStore(db, 1).save({}, expected_version=0, actor=Actor(42, "yayinci"))
    log = db.list_audit(1)
    assert log[0]["actor_user_id"] == 42 and log[0]["action"] == "settings.update"


def test_corrupt_row_keeps_last_settings(tmp_path):
    db_path = tmp_path / "x.db"
    db = Database(db_path)
    db.add_channel(1, "a")
    store = SettingsStore(db, 1)
    store.update(lambda s: s.update(chat_replies=False))
    db._conn.execute("UPDATE channel_settings SET data = '{bozuk', version = version + 1")
    assert store.get()["chat_replies"] is False
    store.update(lambda s: s.update(command_prefix="?"))  # Sonraki kayıt bozuk veriyi düzeltir
    assert SettingsStore(Database(db_path), 1).get()["chat_replies"] is False


def test_unchanged_update_is_not_saved(tmp_path):
    """Değişiklik yoksa kaydedilmez: sürüm artmaz, işlem kaydı yazılmaz; sürüm kontrolü yine yapılır."""
    db = Database(tmp_path / "x.db")
    db.add_channel(1, "a")
    store = SettingsStore(db, 1)
    store.update(lambda s: s.update(chat_replies=False), actor=Actor(42, "yayinci"))
    version, audits = store.version, len(db.list_audit(1))
    assert store.update(lambda s: "sonuç") == "sonuç"  # Hiçbir şeye dokunmayan değişiklik
    assert store.update(lambda s: s.update(chat_replies=False)) is None  # Aynı değer
    assert store.save(store.get(), expected_version=version) == version  # Panel: aynı ayar
    assert store.version == version and db.load_settings(1)[1] == version
    assert len(db.list_audit(1)) == audits
    with pytest.raises(VersionConflictError):
        store.save(store.get(), expected_version=version - 1)  # Eski sürüm yine reddedilir
    db.close()


def test_unchanged_update_still_fixes_corrupt_row(tmp_path):
    db_path = tmp_path / "x.db"
    db = Database(db_path)
    db.add_channel(1, "a")
    store = SettingsStore(db, 1)
    store.update(lambda s: s.update(chat_replies=False))
    db._conn.execute("UPDATE channel_settings SET data = '{bozuk', version = version + 1")
    store.get()  # Bozuk kaydı gördü, son geçerli ayarla devam ediyor
    store.update(lambda s: None)  # Değişiklik yok ama bozuk kayıt yine de düzeltilmeli
    raw, _ = Database(db_path).load_settings(1)
    assert raw is not None
    assert SettingsStore(Database(db_path), 1).get()["chat_replies"] is False


def test_legacy_json_is_imported_once(tmp_path):
    (tmp_path / "settings.json").write_text(json.dumps({"command_prefix": "?"}), encoding="utf-8")
    store = SettingsStore(tmp_path / "settings.json")
    assert store.get()["command_prefix"] == "?" and store.version == 1
    store.close()
    (tmp_path / "settings.json").write_text(json.dumps({"command_prefix": "#"}), encoding="utf-8")
    assert SettingsStore(tmp_path / "settings.json").get()["command_prefix"] == "?"


def test_list_limits():
    raw = {
        "word_filter": {"words": [f"kelime{i}" for i in range(MAX_WORDS + 50)]},
        "link_filter": {"allowed_domains": [f"site{i}.com" for i in range(MAX_ALLOWED_DOMAINS + 5)]},
        "custom_commands": [{"name": f"k{i}", "response": "x"} for i in range(MAX_CUSTOM_COMMANDS + 5)],
    }
    s = validate_settings(raw)
    assert len(s["word_filter"]["words"]) == MAX_WORDS
    assert len(s["link_filter"]["allowed_domains"]) == MAX_ALLOWED_DOMAINS
    assert len(s["custom_commands"]) == MAX_CUSTOM_COMMANDS


def test_old_exempt_mods_key_dropped(tmp_path):
    """G12: eski kayıttaki exempt_mods (false bile olsa) okunurken yok sayılır, sonraki kayıtta yazılmaz."""
    assert "exempt_mods" not in DEFAULT_SETTINGS["word_filter"]
    db = Database(tmp_path / "x.db")
    db.add_channel(1, "a")
    store = SettingsStore(db, 1)
    store.update(lambda s: s.update(chat_replies=True))
    words = [{"word": "elma", "penalty": {"type": "ban"}}]
    old = {"word_filter": {"enabled": True, "exempt_mods": False, "words": words}}
    db._conn.execute("UPDATE channel_settings SET data = ?, version = version + 1", (json.dumps(old),))
    version = store.version
    wf = store.get()["word_filter"]
    assert "exempt_mods" not in wf
    assert wf["words"] == [{"word": "elma", "penalty": {"type": "ban"}}]
    store.update(lambda s: s.update(command_prefix="?"))
    raw, new_version = db.load_settings(1)
    raw = json.loads(raw) if isinstance(raw, str) else raw
    assert "exempt_mods" not in raw["word_filter"] and new_version > version
    db.close()
