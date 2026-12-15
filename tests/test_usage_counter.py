"""Tünel istek sayacı testleri: sayma, kaydetme, ay değişimi, uyarılar, bozuk dosya."""

import json
import logging
import time

from src.usage_counter import UsageCounter, month_key


class FakeClock:
    """Elle ilerletilen saat (ay değişimini denemek için)."""

    def __init__(self, when: float) -> None:
        self.now = when

    def __call__(self) -> float:
        return self.now


DEC = time.mktime((2026, 12, 15, 12, 0, 0, 0, 0, -1))
JAN = time.mktime((2027, 1, 2, 12, 0, 0, 0, 0, -1))


def test_counts_and_saves_every_n(tmp_path):
    path = tmp_path / "usage.json"
    counter = UsageCounter(path, 1000, clock=FakeClock(DEC), save_every=3)
    counter.hit()
    counter.hit()
    assert counter.count == 2
    assert not path.exists()  # henüz 3'e ulaşmadı
    counter.hit()
    assert json.loads(path.read_text(encoding="utf-8")) == {"month": "2026-12", "count": 3, "warned": []}


def test_flush_writes_remaining_and_restart_continues(tmp_path):
    path = tmp_path / "usage.json"
    first = UsageCounter(path, 1000, clock=FakeClock(DEC), save_every=50)
    for _ in range(7):
        first.hit()
    first.flush()
    # Bot yeniden başladı: sayım kaldığı yerden devam eder
    second = UsageCounter(path, 1000, clock=FakeClock(DEC))
    assert second.count == 7


def test_new_month_resets_count_and_warnings(tmp_path):
    path = tmp_path / "usage.json"
    clock = FakeClock(DEC)
    counter = UsageCounter(path, 10, clock=clock, save_every=1)
    for _ in range(8):
        counter.hit()
    assert counter.count == 8
    clock.now = JAN
    assert counter.month == "2027-01"
    assert counter.count == 0
    counter.hit()
    assert json.loads(path.read_text(encoding="utf-8")) == {"month": "2027-01", "count": 1, "warned": []}


def test_old_month_file_is_ignored(tmp_path):
    path = tmp_path / "usage.json"
    path.write_text(json.dumps({"month": "2026-11", "count": 19000, "warned": [70, 90]}), encoding="utf-8")
    counter = UsageCounter(path, 20000, clock=FakeClock(DEC))
    assert counter.count == 0


def test_warns_once_per_threshold(tmp_path, caplog):
    counter = UsageCounter(tmp_path / "usage.json", 10, clock=FakeClock(DEC), save_every=100)
    with caplog.at_level(logging.WARNING, logger="src.usage_counter"):
        for _ in range(12):
            counter.hit()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 3  # %70, %90, %100 birer kez
    assert "%70" in warnings[0] and "%90" in warnings[1] and "%100" in warnings[2]


def test_warnings_not_repeated_after_restart(tmp_path, caplog):
    path = tmp_path / "usage.json"
    first = UsageCounter(path, 10, clock=FakeClock(DEC), save_every=100)
    for _ in range(7):
        first.hit()  # %70 uyarısı (hemen kaydedilir)
    second = UsageCounter(path, 10, clock=FakeClock(DEC))
    caplog.clear()  # ilk sayacın %70 uyarısı sayılmasın
    with caplog.at_level(logging.WARNING, logger="src.usage_counter"):
        second.hit()
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
    assert second.count == 8


def test_corrupt_file_starts_fresh(tmp_path, caplog):
    path = tmp_path / "usage.json"
    for bad in ("{bozuk", json.dumps([1, 2]), json.dumps({"month": month_key(DEC), "count": "çok"})):
        path.write_text(bad, encoding="utf-8")
        with caplog.at_level(logging.WARNING, logger="src.usage_counter"):
            counter = UsageCounter(path, 100, clock=FakeClock(DEC))
        assert counter.count == 0
        counter.hit()  # bozuk dosyayla da çalışmaya devam eder


def test_disabled_counter_does_nothing(tmp_path):
    path = tmp_path / "usage.json"
    counter = UsageCounter(path, 0, clock=FakeClock(DEC), save_every=1)
    for _ in range(5):
        counter.hit()
    counter.flush()
    assert counter.count == 0
    assert not path.exists()


def test_unwritable_path_does_not_crash(tmp_path, caplog):
    # Klasör yerine dosya olan bir yol: yazma hata verir ama sayaç çalışmaya devam eder
    blocker = tmp_path / "engel"
    blocker.write_text("x", encoding="utf-8")
    counter = UsageCounter(blocker / "usage.json", 100, clock=FakeClock(DEC), save_every=1)
    with caplog.at_level(logging.ERROR, logger="src.usage_counter"):
        for _ in range(3):
            counter.hit()
        counter.flush()
    assert counter.count == 3
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1  # aynı hata kaydı doldurmaz
