"""Başlatıcı testleri."""

import pytest

from src import main as main_module
from src.channel_registry import ChannelRegistry
from src.config import Config
from src.database import Database, DatabaseError
from src.main import open_local_store
from src.settings_store import LOCAL_CHANNEL_ID, SettingsStore


def test_local_store_can_save_on_fresh_database(tmp_path):
    # Yeni veritabanında yerel kanal kaydı yokken ilk kayıt hata vermemeli
    db = Database(tmp_path / "yeni.db")
    store = open_local_store(db)
    store.update(lambda s: s.update(chat_replies=False))
    assert store.get()["chat_replies"] is False
    assert db.get_channel(LOCAL_CHANNEL_ID) is not None
    db.close()


def test_local_store_keeps_existing_settings(tmp_path):
    # İkinci açılışta kanal tekrar eklenmemeli, ayarlar korunmalı
    path = tmp_path / "var.db"
    db = Database(path)
    open_local_store(db).update(lambda s: s.update(chat_replies=False))
    db.close()
    db = Database(path)
    assert open_local_store(db).get()["chat_replies"] is False
    db.close()


# ---------- Çok kanal (sunucu) modu ----------

def test_multichannel_loads_registered_channels_but_not_local(tmp_path):
    # Önce pencere modunda açılmış (kanal 0 var), sonra panelden iki kanal eklenmiş bir veritabanı
    path = tmp_path / "ortak.db"
    db = Database(path)
    open_local_store(db)
    db.add_channel(111, "birinci")
    db.add_channel(222, "ikinci")
    db.set_channel_active(222, False)
    db.close()

    db = Database(path)
    channels = main_module.open_channels(db, multichannel=True)
    assert isinstance(channels, ChannelRegistry)
    # Kanal 0 (yerel) ve pasif kanal izlenmez
    assert [c.broadcaster_user_id for c in channels.channels()] == [111]
    db.close()


def test_single_channel_mode_unchanged(tmp_path):
    db = Database(tmp_path / "tek.db")
    channels = main_module.open_channels(db, multichannel=False)
    assert isinstance(channels, SettingsStore)
    assert db.get_channel(LOCAL_CHANNEL_ID) is not None
    db.close()


@pytest.fixture
def fake_start(tmp_path, monkeypatch):
    """main()'i gerçek sunucu açmadan çalıştırır; hangi modda başladığını yakalar."""
    started = {}
    config = Config("id", "secret", "botum", "", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path,
                    database_path=tmp_path / "m.db")

    def fake_load_config(env_file=None, *, require_channel=True):
        started["require_channel"] = require_channel
        return config

    def fake_build_server(cfg, channels, activity_log, runtime):
        started["channels"] = channels
        return "sunucu"

    monkeypatch.setattr(main_module, "load_config", fake_load_config)
    monkeypatch.setattr(main_module, "setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(main_module, "build_server", fake_build_server)
    monkeypatch.setattr(main_module, "run_headless", lambda server: started.setdefault("headless", server))
    monkeypatch.setattr(main_module, "run_with_window", lambda *a: started.setdefault("window", True))
    return started


def test_headless_starts_multichannel(fake_start, monkeypatch):
    monkeypatch.setattr("sys.argv", ["cadybot", "--headless"])
    assert main_module.main() == 0
    assert fake_start["require_channel"] is False
    assert isinstance(fake_start["channels"], ChannelRegistry)
    assert fake_start["headless"] == "sunucu"
    assert "window" not in fake_start


def test_window_mode_starts_single_channel(fake_start, monkeypatch):
    monkeypatch.setattr("sys.argv", ["cadybot"])
    assert main_module.main() == 0
    assert fake_start["require_channel"] is True
    assert isinstance(fake_start["channels"], SettingsStore)
    assert fake_start["window"] is True


def test_database_error_gives_message(fake_start, monkeypatch, capsys):
    def broken(*a, **k):
        raise DatabaseError("kilitli")

    monkeypatch.setattr(main_module, "Database", broken)
    monkeypatch.setattr("sys.argv", ["cadybot", "--headless"])
    assert main_module.main() == 1
    assert "Veritabanı açılamadı" in capsys.readouterr().err
