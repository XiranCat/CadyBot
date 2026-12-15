"""Tünel (ngrok) istek sayacı.

ngrok'un ücretsiz planı ayda belli sayıda isteğe izin verir; sınır dolunca tünel kapanır ve
bot sessizce susar. Bu sayaç bota gelen her isteği ay ay sayar ve sınıra yaklaşınca kayıt
dosyasına (cadybot.log) uyarı yazar.

Benzetme: elektrik sayacı. Fatura gelmeden ne kadar harcadığını görürsün.

Sınırlar: ngrok'un fatura ayı takvim ayıyla aynı olmayabilir ve ngrok'un bota ulaştırmadan
reddettiği istekler burada sayılmaz. Sayı yaklaşıktır; kesin değer ngrok panelindedir.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_MONTHLY_LIMIT = 20_000
# Sınırın yüzde kaçında uyarı yazılsın (her eşik ayda bir kez)
WARN_PERCENTS = (70, 90, 100)
# Diske her istekte değil, bu kadar istekte bir yazılır (kapanırken de yazılır)
SAVE_EVERY = 50


def month_key(timestamp: float) -> str:
    """Yerel saate göre ay anahtarı, ör. '2026-12'."""
    return time.strftime("%Y-%m", time.localtime(timestamp))


class UsageCounter:
    """Aylık istek sayacı. limit <= 0 ise kapalıdır (hiçbir şey saymaz, dosya yazmaz)."""

    def __init__(
        self,
        path: Path | None,
        limit: int = DEFAULT_MONTHLY_LIMIT,
        *,
        clock: Callable[[], float] = time.time,
        save_every: int = SAVE_EVERY,
    ) -> None:
        self.path = path
        self.limit = limit
        self._clock = clock
        self._save_every = max(1, save_every)
        self._lock = threading.Lock()
        self._month = month_key(clock())
        self._count = 0
        self._warned: set[int] = set()
        self._unsaved = 0
        self._save_failed = False
        if self.enabled:
            self._load()

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    @property
    def count(self) -> int:
        with self._lock:
            self._roll_month()
            return self._count

    @property
    def month(self) -> str:
        with self._lock:
            self._roll_month()
            return self._month

    def hit(self) -> None:
        """Bir isteği sayar; gerekirse uyarı yazar ve diske kaydeder."""
        if not self.enabled:
            return
        with self._lock:
            self._roll_month()
            self._count += 1
            self._unsaved += 1
            self._check_thresholds()
            if self._unsaved >= self._save_every:
                self._save()

    def flush(self) -> None:
        """Kaydedilmemiş sayıyı diske yazar (bot kapanırken çağrılır)."""
        if not self.enabled:
            return
        with self._lock:
            if self._unsaved:
                self._save()

    # ---------- İç işler (kilit tutulurken çağrılır) ----------
    def _roll_month(self) -> None:
        current = month_key(self._clock())
        if current != self._month:
            # Yeni ay: sayaç ve uyarılar sıfırlanır
            self._month = current
            self._count = 0
            self._warned = set()
            self._unsaved += 1  # sıfırlanmış hali de kaydedilsin

    def _check_thresholds(self) -> None:
        for percent in WARN_PERCENTS:
            if percent in self._warned:
                continue
            if self._count * 100 >= self.limit * percent:
                self._warned.add(percent)
                self._unsaved = max(self._unsaved, self._save_every)  # uyarı bilgisi hemen kaydedilsin
                log.warning(
                    "Tünel istek sayısı bu ay (%s) %d oldu: aylık sınırın (%d) %%%d'i. "
                    "Sınır dolunca tünel kapanır ve bot webhook alamaz.",
                    self._month,
                    self._count,
                    self.limit,
                    percent,
                )

    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("İstek sayacı dosyası okunamadı, sıfırdan başlanıyor: %s", exc)
            return
        if not isinstance(data, dict) or data.get("month") != self._month:
            return  # başka ayın kaydı (veya bozuk): bu ay sıfırdan
        count = data.get("count")
        warned = data.get("warned")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            self._count = count
        if isinstance(warned, list):
            self._warned = {p for p in warned if p in WARN_PERCENTS}

    def _save(self) -> None:
        if self.path is None:
            self._unsaved = 0
            return
        data = {"month": self._month, "count": self._count, "warned": sorted(self._warned)}
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.path)  # yarım yazılmış dosya kalmasın
        except OSError as exc:
            if not self._save_failed:  # her istekte aynı hatayı yazıp kaydı doldurmasın
                log.error("İstek sayacı kaydedilemedi: %s", exc)
            self._save_failed = True
            self._unsaved = 0  # sayı bellekte durur; 50 istek sonra tekrar denenir
            return
        self._save_failed = False
        self._unsaved = 0
