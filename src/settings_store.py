"""Kanal başına ayarları kontrol eder ve SQLite veritabanında saklar.

- validate_settings: dışarıdan gelen her ayarı kontrol eder, bozuk kısımları varsayılanla doldurur.
- SettingsStore: bir kanalın ayarlarını veritabanından okur/yazar. Her kayıtta sürüm numarası artar;
  eski sürüme dayanan kayıt VersionConflictError ile reddedilir (iki kişi aynı anda düzenlerse).
"""

from __future__ import annotations

import copy
import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .database import Actor, Database, DatabaseError, VersionConflictError

log = logging.getLogger(__name__)

# Tek kanallı eski kullanım (SettingsStore(yol)) için sabit kanal numarası.
# Kick numaraları 1'den başladığı için gerçek bir kanalla çakışmaz.
LOCAL_CHANNEL_ID = 0
LOCAL_CHANNEL_SLUG = "local"

# Liste üst sınırları: kimse binlerce kayıt ekleyip botu yavaşlatamasın
MAX_WORDS = 500
MAX_ALLOWED_DOMAINS = 100
MAX_CUSTOM_COMMANDS = 100
# Sürüm çakışmasında (sürüm verilmeden yapılan kayıtlarda) kaç kez yeniden denensin
_UPDATE_RETRIES = 3

# Komut anahtarları ve varsayılan açık/kapalı durumları
BUILTIN_COMMANDS = ("ban", "timeout", "unban", "kelimeekle", "kelimesil", "temizle")

MAX_TIMEOUT_MINUTES = 10080  # Kick'in izin verdiği en uzun timeout (7 gün)

# Kelimeye ceza yazılmamışsa (yeni biçimde) uygulanacak ceza: sadece mesajı sil
NO_PENALTY: dict[str, Any] = {"type": "none"}
# Eski biçimde "default_penalty" bozuksa eskiden kullanılan değer (davranış değişmesin)
_LEGACY_DEFAULT_PENALTY: dict[str, Any] = {"type": "timeout", "minutes": 5}

DEFAULT_SETTINGS: dict[str, Any] = {
    "command_prefix": "!",
    "chat_replies": True,
    "word_filter": {
        "enabled": True,
        # Her kelime {"word": ..., "penalty": {...}}; ceza her kelimede zorunlu (varsayılan ceza yok)
        "words": [],
    },
    "link_filter": {
        "enabled": True,
        "penalty": {"type": "none"},
        "allowed_domains": [],
    },
    "commands": {name: True for name in BUILTIN_COMMANDS},
    "custom_commands": [],
}


def normalize_penalty(raw: Any, fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    """Ceza ayarını kontrol edip düzgün hale getirir.

    Geçerli türler: none (ceza yok), timeout (dakika ile), ban (kalıcı).
    """
    fallback = fallback or {"type": "none"}
    if not isinstance(raw, dict):
        return dict(fallback)
    kind = raw.get("type")
    if kind == "ban":
        return {"type": "ban"}
    if kind == "none":
        return {"type": "none"}
    if kind == "timeout":
        minutes = raw.get("minutes")
        if isinstance(minutes, bool) or not isinstance(minutes, int):
            minutes = 5
        minutes = max(1, min(MAX_TIMEOUT_MINUTES, minutes))
        return {"type": "timeout", "minutes": minutes}
    return dict(fallback)


def normalize_word(word: Any) -> str:
    """Yasaklı kelimeyi kayıt için temizler (baş/son boşluk, fazla boşluk)."""
    if not isinstance(word, str):
        return ""
    return " ".join(word.split())[:100]


def _bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def validate_settings(raw: Any) -> dict[str, Any]:
    """Dosyadan gelen ayarları kontrol eder; bozuk/eksik kısımları varsayılanla doldurur."""
    result = copy.deepcopy(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return result

    prefix = raw.get("command_prefix")
    if isinstance(prefix, str) and len(prefix.strip()) == 1:
        result["command_prefix"] = prefix.strip()
    result["chat_replies"] = _bool(raw.get("chat_replies"), True)

    # Kelime filtresi
    wf_raw = raw.get("word_filter") if isinstance(raw.get("word_filter"), dict) else {}
    wf = result["word_filter"]
    wf["enabled"] = _bool(wf_raw.get("enabled"), True)
    # "exempt_mods" artık yok: modlar ve yayıncı her zaman muaf. Eski kayıttaki anahtar
    # okunurken yok sayılır, bir sonraki kayıtta yazılmaz.
    # Geçiş: eski kayıtlarda kanalın "default_penalty" değeri vardı. Cezası olmayan (veya cezası
    # bozuk) kelimeler bu değeri kendi cezası olarak alır, anahtar ise sonuçta hiç yer almaz.
    # Yeni biçimde (anahtar yoksa) cezasız kelime "sadece sil" olur.
    if "default_penalty" in wf_raw:
        fallback_penalty = normalize_penalty(wf_raw.get("default_penalty"), _LEGACY_DEFAULT_PENALTY)
    else:
        fallback_penalty = dict(NO_PENALTY)
    seen: set[str] = set()
    for item in wf_raw.get("words", []) if isinstance(wf_raw.get("words"), list) else []:
        if len(wf["words"]) >= MAX_WORDS:
            break
        if isinstance(item, str):  # Not Defteri ile sadece kelime yazılmışsa
            item = {"word": item}
        if not isinstance(item, dict):
            continue
        word = normalize_word(item.get("word"))
        key = word.casefold()
        if not word or key in seen:
            continue
        seen.add(key)
        wf["words"].append({"word": word, "penalty": normalize_penalty(item.get("penalty"), fallback_penalty)})

    # Link filtresi
    lf_raw = raw.get("link_filter") if isinstance(raw.get("link_filter"), dict) else {}
    lf = result["link_filter"]
    lf["enabled"] = _bool(lf_raw.get("enabled"), True)
    lf["penalty"] = normalize_penalty(lf_raw.get("penalty"), {"type": "none"})
    domains = lf_raw.get("allowed_domains")
    if isinstance(domains, list):
        cleaned = []
        for d in domains:
            if len(cleaned) >= MAX_ALLOWED_DOMAINS:
                break
            if isinstance(d, str):
                d = d.strip().lower().removeprefix("https://").removeprefix("http://")
                d = d.removeprefix("www.").split("/")[0]
                if d and d not in cleaned:
                    cleaned.append(d)
        lf["allowed_domains"] = cleaned

    # Hazır komutların açık/kapalı durumu
    cmd_raw = raw.get("commands") if isinstance(raw.get("commands"), dict) else {}
    for name in BUILTIN_COMMANDS:
        result["commands"][name] = _bool(cmd_raw.get(name), True)


    # Özel komutlar
    names: set[str] = set()
    customs = raw.get("custom_commands")
    for item in customs if isinstance(customs, list) else []:
        if len(result["custom_commands"]) >= MAX_CUSTOM_COMMANDS:
            break
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        response = item.get("response")
        if not isinstance(name, str) or not isinstance(response, str):
            continue
        name = name.strip().lstrip("!").lower()[:30]
        response = response.strip()[:500]
        if not name or not name.isalnum() or not response or name in names or name in BUILTIN_COMMANDS:
            continue
        names.add(name)
        cooldown = item.get("cooldown_seconds", 10)
        if isinstance(cooldown, bool) or not isinstance(cooldown, int):
            cooldown = 10
        result["custom_commands"].append(
            {
                "name": name,
                "response": response,
                "cooldown_seconds": max(0, min(3600, cooldown)),
                "mod_only": _bool(item.get("mod_only"), False),
                "enabled": _bool(item.get("enabled"), True),
            }
        )
    return result


class SettingsStore:
    """Bir kanalın ayarları için kilitli okuma/yazma (kayıt yeri: SQLite).

    İki kullanım:
    - Çok kanal: SettingsStore(db, broadcaster_user_id). Kanal önceden db.add_channel ile eklenmiş olmalı.
    - Eski tek kanal (geçiş dönemi): SettingsStore(yol). O yolda veritabanı açılır (".json" verilirse
      ".db" uzantısıyla), sabit yerel kanal kullanılır. Eski settings.json varsa bir kez içeri aktarılır.

    `version` veritabanındaki sürümdür (hiç kayıt yoksa 0). get() her çağrıda güncel sürümü okur.
    """

    def __init__(self, db: Database | Path | str, broadcaster_user_id: int = LOCAL_CHANNEL_ID) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS)
        self.version = 0
        # Veritabanındaki kayıt okunamadıysa True: o zaman değişiklik olmasa da kaydedilir (bozuk veri düzelsin)
        self._stored_corrupt = False
        self.broadcaster_user_id = broadcaster_user_id
        legacy_json: Path | None = None
        if isinstance(db, Database):
            self.db = db
            self._owns_db = False
        else:
            path = Path(db)
            if path.suffix.lower() == ".json":
                legacy_json = path
                path = path.with_suffix(".db")
            self.db = Database(path)
            self._owns_db = True
            if self.db.get_channel(broadcaster_user_id) is None:
                self.db.add_channel(broadcaster_user_id, LOCAL_CHANNEL_SLUG)
        self._refresh()
        if legacy_json is not None and self.version == 0:
            self._import_legacy_json(legacy_json)

    def _import_legacy_json(self, path: Path) -> None:
        """Eski botun settings.json dosyasını (varsa) veritabanına bir kez taşır. Dosya silinmez."""
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.error("Eski %s okunamadı (%s), varsayılan ayarlarla devam ediliyor.", path.name, exc)
            return
        try:
            self.save(validate_settings(raw), expected_version=0)
            log.info("Eski %s veritabanına aktarıldı.", path.name)
        except VersionConflictError:
            self._refresh()  # Başka bir süreç aynı anda aktardı; onunkini kullan

    def _refresh(self) -> None:
        """Veritabanındaki sürüm değiştiyse ayarları yeniden okur."""
        with self._lock:
            raw, version = self.db.load_settings(self.broadcaster_user_id)
            if version == self.version and version != 0:
                return
            self._stored_corrupt = version != 0 and raw is None
            if version == 0:
                self._data = copy.deepcopy(DEFAULT_SETTINGS)
            elif raw is None:
                # Veri bozuk: son geçerli ayarlarla devam; bir sonraki kayıt bozuk veriyi düzeltir
                log.error(
                    "Kanal %s ayarları okunamadı, son geçerli ayarlarla devam ediliyor.", self.broadcaster_user_id
                )
            else:
                self._data = validate_settings(raw)
            self.version = version

    def get(self) -> dict[str, Any]:
        """Ayarların bir kopyasını döndürür (kopya üzerinde değişiklik kaydı etkilemez)."""
        with self._lock:
            self._refresh()
            return copy.deepcopy(self._data)

    def update(
        self,
        change: Callable[[dict[str, Any]], Any],
        *,
        expected_version: int | None = None,
        actor: Actor | None = None,
    ) -> Any:
        """Ayarları değiştirip kaydeder. `change` fonksiyonu ayar sözlüğünü yerinde düzenler.

        expected_version verilirse (panel): o sürüm güncel değilse VersionConflictError fırlatılır.
        Verilmezse (chat komutları): en güncel ayarın üstüne uygulanır; arada başka kayıt olursa
        birkaç kez yeniden denenir.
        """
        with self._lock:
            attempts = 1 if expected_version is not None else _UPDATE_RETRIES
            for attempt in range(attempts):
                self._refresh()
                if expected_version is not None and expected_version != self.version:
                    raise VersionConflictError(self.version)
                draft = copy.deepcopy(self._data)
                result = change(draft)
                validated = validate_settings(draft)
                if validated == self._data and self.version != 0 and not self._stored_corrupt:
                    # Hiçbir şey değişmedi: kaydetme, sürümü artırma, işlem kaydı yazma
                    # (ör. liste doluyken ekleme, olmayan kelimeyi silme, aynı cezayı tekrar seçme)
                    return result
                try:
                    self.version = self.db.save_settings(
                        self.broadcaster_user_id, validated, self.version, actor=actor
                    )
                except VersionConflictError:
                    if attempt + 1 >= attempts:
                        raise
                    continue
                self._data = validated
                return result
            raise DatabaseError("Ayarlar kaydedilemedi.")  # Buraya ulaşılmaz; tip denetçisi için

    def save(self, new_settings: Any, *, expected_version: int, actor: Actor | None = None) -> int:
        """Ayarların tamamını değiştirir (panel için). Doğrulanmış halini kaydeder, yeni sürümü döndürür."""
        validated = validate_settings(new_settings)

        def replace(draft: dict[str, Any]) -> None:
            draft.clear()
            draft.update(validated)

        self.update(replace, expected_version=expected_version, actor=actor)
        return self.version

    def close(self) -> None:
        """Veritabanını bu nesne açtıysa kapatır."""
        if self._owns_db:
            self.db.close()
