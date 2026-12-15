"""src/database.py testleri: kanallar, ayar sürümleri, editörler, audit_log, oturumlar, şema."""

import sqlite3
import threading

import pytest

from src.database import (
    Actor,
    ChannelNotFoundError,
    Database,
    DatabaseError,
    VersionConflictError,
)

# Geçerli biçimde sahte oturum özetleri (64 karakter, küçük harf hex)
HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64


class FakeClock:
    """Testlerde saati elle ileri almak için sahte saat."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def db(tmp_path, clock):
    database = Database(tmp_path / "test.db", clock=clock)
    yield database
    database.close()


# ----- Kanallar -----


def test_add_channel_returns_clean_row(db, clock):
    row = db.add_channel(10, "  Kanal_A ")
    assert row == {
        "broadcaster_user_id": 10,
        "slug": "kanal_a",
        "active": True,
        "added_at": int(clock.now),
        "last_forbidden_at": None,
    }
    assert db.get_channel(10) == row
    assert db.get_channel(11) is None


def test_add_channel_again_reactivates_and_keeps_settings(db, clock):
    first = db.add_channel(10, "eski_ad")
    db.save_settings(10, {"x": 1}, 0)
    db.set_channel_active(10, False)
    clock.advance(100)
    again = db.add_channel(10, "yeni_ad")
    assert again["slug"] == "yeni_ad"
    assert again["active"] is True
    assert again["added_at"] == first["added_at"]  # Eklenme zamanı değişmez
    assert db.load_settings(10) == ({"x": 1}, 1)  # Ayarlar silinmedi


@pytest.mark.parametrize("slug", ["", "   ", "a" * 26, "kötü", "a b", "a.b", None, 5])
def test_invalid_slug_rejected(db, slug):
    with pytest.raises(ValueError):
        db.add_channel(10, slug)
    assert db.list_channels(active_only=False) == []


@pytest.mark.parametrize("bad_id", [-1, True, "5", 1.5, None])
def test_invalid_channel_id_rejected(db, bad_id):
    with pytest.raises(ValueError):
        db.add_channel(bad_id, "kanal")


def test_list_channels_active_only(db, clock):
    db.add_channel(1, "bir")
    clock.advance(1)
    db.add_channel(2, "iki")
    assert db.set_channel_active(2, False) is True
    assert [c["broadcaster_user_id"] for c in db.list_channels()] == [1]
    assert [c["broadcaster_user_id"] for c in db.list_channels(active_only=False)] == [1, 2]


def test_set_active_on_missing_channel_returns_false(db):
    assert db.set_channel_active(999, False) is False


def test_record_and_clear_forbidden(db, clock):
    db.add_channel(10, "kanal")
    clock.advance(50)
    db.record_forbidden(10)
    assert db.get_channel(10)["last_forbidden_at"] == int(clock.now)
    db.clear_forbidden(10)
    assert db.get_channel(10)["last_forbidden_at"] is None


# ----- Ayarlar ve sürümler -----


def test_load_missing_settings(db):
    db.add_channel(10, "kanal")
    assert db.load_settings(10) == (None, 0)
    assert db.load_settings(999) == (None, 0)


def test_version_increases_on_each_save(db):
    db.add_channel(10, "kanal")
    assert db.save_settings(10, {"n": 1}, 0) == 1
    assert db.save_settings(10, {"n": 2}, 1) == 2
    assert db.load_settings(10) == ({"n": 2}, 2)


@pytest.mark.parametrize("stale", [0, 2, 5, -1])
def test_wrong_version_rejected_and_nothing_changes(db, stale):
    db.add_channel(10, "kanal")
    db.save_settings(10, {"n": 1}, 0)
    with pytest.raises(VersionConflictError) as info:
        db.save_settings(10, {"n": 99}, stale, actor=Actor(5, "biri"))
    assert info.value.current_version == 1
    assert db.load_settings(10) == ({"n": 1}, 1)
    assert db.list_audit(10) == []  # Reddedilen kayıt işlem kaydına da yazılmaz


def test_first_save_must_expect_version_zero(db):
    db.add_channel(10, "kanal")
    with pytest.raises(VersionConflictError) as info:
        db.save_settings(10, {"n": 1}, 1)
    assert info.value.current_version == 0


def test_save_to_unregistered_channel(db):
    with pytest.raises(ChannelNotFoundError):
        db.save_settings(999, {"n": 1}, 0)
    # ChannelNotFoundError da bir DatabaseError: çağıran tek except ile yakalayabilir
    assert issubclass(ChannelNotFoundError, DatabaseError)
    assert issubclass(VersionConflictError, DatabaseError)


@pytest.mark.parametrize("bad_version", [True, None, "0", 0.0])
def test_expected_version_must_be_int(db, bad_version):
    db.add_channel(10, "kanal")
    with pytest.raises(ValueError):
        db.save_settings(10, {}, bad_version)


def test_corrupt_settings_row(db):
    db.add_channel(10, "kanal")
    db.save_settings(10, {"n": 1}, 0)
    db._conn.execute("UPDATE channel_settings SET data = '{bozuk' WHERE broadcaster_user_id = 10")
    assert db.load_settings(10) == (None, 1)
    # Sürüm bilindiği için bozuk kayıt üstüne yeni kayıt yazılabilir
    assert db.save_settings(10, {"n": 2}, 1) == 2


def test_two_connections_saving_at_once_only_one_wins(tmp_path):
    """İki kişi aynı sürümü okuyup aynı anda kaydederse biri kazanır, diğeri çakışma hatası alır."""
    path = tmp_path / "ayni_anda.db"
    setup = Database(path)
    setup.add_channel(10, "kanal")
    setup.close()

    first, second = Database(path), Database(path)
    barrier = threading.Barrier(2)
    results: list[str] = []
    errors: list[BaseException] = []

    def worker(database: Database, value: int) -> None:
        barrier.wait()
        try:
            database.save_settings(10, {"n": value}, 0)
            results.append("ok")
        except VersionConflictError:
            results.append("conflict")
        except BaseException as exc:  # Beklenmeyen hata testte görünsün
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(d, i)) for i, d in enumerate((first, second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert sorted(results) == ["conflict", "ok"]
    data, version = first.load_settings(10)
    assert version == 1 and data["n"] in (0, 1)
    first.close()
    second.close()


# ----- Editörler -----


def test_add_editor_to_unregistered_channel(db):
    with pytest.raises(ChannelNotFoundError):
        db.add_editor(999, 5, "editor")


def test_editor_add_update_remove(db):
    db.add_channel(10, "kanal")
    db.add_editor(10, 5, "eski_ad")
    db.add_editor(10, 5, "  yeni_ad  ")  # İkinci kez: sadece ad güncellenir
    editors = db.list_editors(10)
    assert len(editors) == 1 and editors[0]["user_id"] == 5 and editors[0]["username"] == "yeni_ad"
    assert db.is_editor(10, 5) is True
    assert db.remove_editor(10, 5) is True
    assert db.remove_editor(10, 5) is False
    assert db.is_editor(10, 5) is False


@pytest.mark.parametrize("bad_user", [0, -3, True, "5"])
def test_editor_user_id_must_be_positive(db, bad_user):
    db.add_channel(10, "kanal")
    with pytest.raises(ValueError):
        db.add_editor(10, bad_user, "x")


def test_channels_for_user_roles(db):
    db.add_channel(100, "zzz_kendi")  # Kullanıcı 100'ün kendi kanalı
    db.add_channel(200, "aaa_baskasi")
    db.add_channel(300, "mmm_ilgisiz")
    db.add_editor(200, 100, "kullanici")
    result = [(c["slug"], c["role"]) for c in db.channels_for_user(100)]
    assert result == [("aaa_baskasi", "editor"), ("zzz_kendi", "owner")]
    assert db.channels_for_user(999) == []


def test_user_zero_cannot_own_local_channel(db):
    """Yerel mod kanalı 0'dır; kullanıcı 0 kabul edilmediği için kimse onun sahibi sayılamaz."""
    db.add_channel(0, "local")
    with pytest.raises(ValueError):
        db.channels_for_user(0)


# ----- İşlem kaydı (audit_log) -----


def test_save_with_actor_writes_audit(db, clock):
    db.add_channel(10, "kanal")
    db.save_settings(10, {}, 0, actor=Actor(42, "yayinci"))
    entry = db.list_audit(10)[0]
    assert entry["actor_user_id"] == 42
    assert entry["actor_name"] == "yayinci"
    assert entry["action"] == "settings.update"
    assert entry["details"] == {"version": 1}
    assert entry["created_at"] == int(clock.now)


def test_save_without_actor_writes_no_audit(db):
    db.add_channel(10, "kanal")
    db.save_settings(10, {}, 0)
    assert db.list_audit(10) == []


def test_audit_newest_first_and_limit(db):
    db.add_channel(10, "kanal")
    for name in ("a1", "a2", "a3"):
        db.add_audit(10, Actor(None, "bot"), name)
    assert [e["action"] for e in db.list_audit(10)] == ["a3", "a2", "a1"]
    assert len(db.list_audit(10, limit=2)) == 2
    assert len(db.list_audit(10, limit=0)) == 1  # En az 1'e çekilir
    assert len(db.list_audit(10, limit="çok")) == 3  # Geçersiz limit: varsayılan 50


def test_audit_long_details_truncated(db):
    db.add_channel(10, "kanal")
    db.add_audit(10, Actor(1, "x"), "uzun", {"text": "x" * 5000})
    details = db.list_audit(10)[0]["details"]
    assert details["truncated"] is True
    assert len(details["preview"]) == 500


def test_audit_name_and_action_trimmed(db):
    db.add_channel(10, "kanal")
    db.add_audit(10, Actor(1, "   "), "  " + "a" * 100 + "  ")
    entry = db.list_audit(10)[0]
    assert entry["actor_name"] == "?"  # Boş ad yerine "?"
    assert entry["action"] == "a" * 64


@pytest.mark.parametrize("bad_action", ["", "   ", None])
def test_audit_empty_action_rejected(db, bad_action):
    db.add_channel(10, "kanal")
    with pytest.raises(ValueError):
        db.add_audit(10, Actor(1, "x"), bad_action)
    assert db.list_audit(10) == []


def test_audit_actor_id_zero_rejected(db):
    db.add_channel(10, "kanal")
    with pytest.raises(ValueError):
        db.add_audit(10, Actor(0, "x"), "deneme")


def test_audit_without_channel(db):
    db.add_audit(None, Actor(None, "bot"), "sistem.basladi")
    count = db._conn.execute("SELECT COUNT(*) FROM audit_log WHERE broadcaster_user_id IS NULL").fetchone()[0]
    assert count == 1


# ----- Oturumlar -----


def test_session_create_and_get_refreshes_last_used(db, clock):
    db.create_session(HASH_A, 5, "kullanici")
    clock.advance(10)
    session = db.get_session(HASH_A, max_idle_seconds=3600)
    assert session["user_id"] == 5 and session["username"] == "kullanici"
    assert session["last_used_at"] == int(clock.now)


def test_session_idle_expiry_deletes(db, clock):
    db.create_session(HASH_A, 5)
    clock.advance(3601)
    assert db.get_session(HASH_A, max_idle_seconds=3600) is None
    # Silindiği için daha uzun süreyle sorulsa da gelmez
    assert db.get_session(HASH_A, max_idle_seconds=999_999) is None


def test_session_use_keeps_it_alive(db, clock):
    db.create_session(HASH_A, 5)
    for _ in range(3):
        clock.advance(3000)
        assert db.get_session(HASH_A, max_idle_seconds=3600) is not None


def test_session_max_age(db, clock):
    db.create_session(HASH_A, 5)
    for _ in range(4):  # Sürekli kullanılsa bile toplam ömür (4000 sn) dolunca biter
        clock.advance(1000)
        assert db.get_session(HASH_A, max_idle_seconds=3600, max_age_seconds=4000) is not None
    clock.advance(1000)
    assert db.get_session(HASH_A, max_idle_seconds=3600, max_age_seconds=4000) is None


@pytest.mark.parametrize("bad_hash", ["abc", "A" * 64, "g" * 64, "", None, 123])
def test_get_session_bad_hash_returns_none(db, bad_hash):
    assert db.get_session(bad_hash, max_idle_seconds=60) is None


@pytest.mark.parametrize("bad_hash", ["abc", "A" * 64, None])
def test_create_session_bad_hash_rejected(db, bad_hash):
    with pytest.raises(ValueError):
        db.create_session(bad_hash, 5)


@pytest.mark.parametrize("bad_seconds", [0, -1, True, 1.5, None])
def test_session_seconds_must_be_positive(db, bad_seconds):
    with pytest.raises(ValueError):
        db.get_session(HASH_A, max_idle_seconds=bad_seconds)


def test_duplicate_session_rejected(db):
    db.create_session(HASH_A, 5)
    with pytest.raises(DatabaseError):
        db.create_session(HASH_A, 6)
    assert db.get_session(HASH_A, max_idle_seconds=60)["user_id"] == 5


def test_delete_session(db):
    db.create_session(HASH_A, 5)
    assert db.delete_session(HASH_A) is True
    assert db.delete_session(HASH_A) is False
    assert db.delete_session(None) is False
    assert db.get_session(HASH_A, max_idle_seconds=60) is None


def test_delete_user_sessions(db):
    db.create_session(HASH_A, 5)
    db.create_session(HASH_B, 5)
    db.create_session(HASH_C, 6)
    assert db.delete_user_sessions(5) == 2
    assert db.get_session(HASH_C, max_idle_seconds=60) is not None


def test_purge_sessions(db, clock):
    db.create_session(HASH_A, 5)  # Eski, kullanılmıyor
    clock.advance(5000)
    db.create_session(HASH_B, 6)  # Yeni
    assert db.purge_sessions(max_idle_seconds=3600) == 1
    assert db.get_session(HASH_B, max_idle_seconds=60) is not None


def test_purge_sessions_max_age(db, clock):
    db.create_session(HASH_A, 5)
    clock.advance(5000)
    db.get_session(HASH_A, max_idle_seconds=10_000)  # Kullanıldı ama çok eski
    db.create_session(HASH_B, 6)
    assert db.purge_sessions(max_idle_seconds=3600, max_age_seconds=4000) == 1
    assert db.get_session(HASH_A, max_idle_seconds=10_000) is None
    assert db.get_session(HASH_B, max_idle_seconds=60) is not None


# ----- Şema ve dosya -----


def test_data_survives_reopen(tmp_path):
    path = tmp_path / "kalici.db"
    with Database(path) as first:
        first.add_channel(10, "kanal")
        first.save_settings(10, {"n": 1}, 0)
    with Database(path) as second:
        assert second.get_channel(10)["slug"] == "kanal"
        assert second.load_settings(10) == ({"n": 1}, 1)


def test_newer_schema_rejected(tmp_path):
    path = tmp_path / "yeni.db"
    Database(path).close()
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(DatabaseError):
        Database(path)


def test_unopenable_path_gives_database_error(tmp_path):
    folder = tmp_path / "klasor"
    folder.mkdir()
    with pytest.raises(DatabaseError):
        Database(folder)  # Klasör, veritabanı dosyası olarak açılamaz


def test_in_memory_database():
    with Database(":memory:") as memory:
        memory.add_channel(1, "bellek")
        assert memory.save_settings(1, {}, 0) == 1
