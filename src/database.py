"""SQLite veritabanı katmanı: kanallar, kanal ayarları, editörler, işlem kaydı ve oturumlar.

Neden böyle yazıldı:
- Tek bağlantı + kilit: aynı programın iki parçası (bot, panel) aynı anda yazarsa sırayla yazar.
- WAL modu + bekleme süresi: başka bir program dosyayı tutuyorsa hemen hata vermek yerine biraz bekler.
- Her yazma "transaction" içinde: ya hepsi kaydedilir ya hiçbiri (havale gibi, yarıda kalmaz).
- Ayarların sürüm numarası var: eski sürüme dayanan kayıt reddedilir (iki kişi aynı anda düzenlerse).

Not: Fonksiyonlar senkron (beklemeli) çalışır. Sorgular küçük olduğu için async kodda da
kısa süre bloklar; ileride yük artarsa bir iş parçacığına (thread) taşınabilir.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1

# Dışarıdan gelen değerler için sınırlar
MAX_USERNAME_LENGTH = 64
MAX_ACTION_LENGTH = 64
MAX_AUDIT_DETAILS_LENGTH = 4000
SLUG_PATTERN = re.compile(r"[a-z0-9_-]{1,25}")
TOKEN_HASH_PATTERN = re.compile(r"[0-9a-f]{64}")  # SHA-256 özeti, küçük harf hex

_SCHEMA = """
BEGIN;
CREATE TABLE IF NOT EXISTS channels (
    broadcaster_user_id INTEGER PRIMARY KEY,
    slug TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    added_at INTEGER NOT NULL,
    last_forbidden_at INTEGER
);
CREATE INDEX IF NOT EXISTS channels_slug ON channels(slug);

CREATE TABLE IF NOT EXISTS channel_settings (
    broadcaster_user_id INTEGER PRIMARY KEY
        REFERENCES channels(broadcaster_user_id) ON DELETE CASCADE,
    data TEXT NOT NULL,
    version INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_editors (
    broadcaster_user_id INTEGER NOT NULL
        REFERENCES channels(broadcaster_user_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    added_at INTEGER NOT NULL,
    PRIMARY KEY (broadcaster_user_id, user_id)
);
CREATE INDEX IF NOT EXISTS channel_editors_user ON channel_editors(user_id);

-- Kanal silinse bile kayıt kalsın diye burada yabancı anahtar (FOREIGN KEY) yok
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    broadcaster_user_id INTEGER,
    actor_user_id INTEGER,
    actor_name TEXT NOT NULL,
    action TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_log_channel ON audit_log(broadcaster_user_id, id);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    last_used_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);

PRAGMA user_version = 1;
COMMIT;
"""

# Chat rol hafızası: bot kimi, ne zaman, mod rozetiyle mi gördü. Yeniden başlayınca rol bilgisi
# kaybolmasın diye. Şema sürümü (user_version) bilerek yükseltilmedi: tablo her açılışta "yoksa
# oluştur" ile eklenir; böylece eski koda veya eski yedeğe dönülse de veritabanı açılır.
_CHAT_ROLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_roles (
    broadcaster_user_id INTEGER NOT NULL
        REFERENCES channels(broadcaster_user_id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL,
    username TEXT NOT NULL,
    is_mod INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (broadcaster_user_id, user_id)
)
"""


class DatabaseError(Exception):
    """Veritabanıyla ilgili anlaşılır hata."""


class VersionConflictError(DatabaseError):
    """Ayarlar, kaydedenin bildiği sürümden sonra başka biri tarafından değiştirilmiş."""

    def __init__(self, current_version: int) -> None:
        super().__init__(
            f"Ayarlar başka yerden değişti (güncel sürüm: {current_version}). Sayfayı yenileyip tekrar dene."
        )
        self.current_version = current_version


class ChannelNotFoundError(DatabaseError):
    """İstenen kanal veritabanında kayıtlı değil."""


@dataclass(frozen=True)
class Actor:
    """İşlemi yapan kişi (audit_log için). Bot kendisi yaptıysa user_id None olabilir."""

    user_id: int | None
    name: str


def _check_id(value: Any, name: str = "broadcaster_user_id") -> int:
    """Kanal numarasını kontrol eder. 0 sadece yerel tek kanal modu içindir."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} 0 veya pozitif bir tam sayı olmalı.")
    return value


def _check_user_id(value: Any, name: str = "user_id") -> int:
    """Kick kullanıcı numarasını kontrol eder. 0 kabul edilmez: yerel kanalın (0) sahibi sanılmasın."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} pozitif bir tam sayı olmalı.")
    return value


def _check_seconds(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} pozitif bir tam sayı (saniye) olmalı.")
    return value


def _check_username(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Kullanıcı adı metin olmalı.")
    return value.strip()[:MAX_USERNAME_LENGTH]


def _check_slug(value: Any) -> str:
    slug = value.strip().lower() if isinstance(value, str) else ""
    if not SLUG_PATTERN.fullmatch(slug):
        raise ValueError("Kanal adı (slug) geçersiz.")
    return slug


def _check_token_hash(value: Any) -> str:
    if not isinstance(value, str) or not TOKEN_HASH_PATTERN.fullmatch(value):
        raise ValueError("token_hash 64 karakterlik küçük harf SHA-256 özeti olmalı.")
    return value


def _channel_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "broadcaster_user_id": row["broadcaster_user_id"],
        "slug": row["slug"],
        "active": bool(row["active"]),
        "added_at": row["added_at"],
        "last_forbidden_at": row["last_forbidden_at"],
    }


class Database:
    """Botun tüm kalıcı verisi. Bir kere açılır, program boyunca kullanılır."""

    def __init__(self, path: Path | str, *, clock: Callable[[], float] = time.time) -> None:
        self.path = str(path)
        self._clock = clock  # Testlerde saati ileri almak için değiştirilebilir
        self._lock = threading.RLock()
        in_memory = self.path == ":memory:"
        if not in_memory:
            file_path = Path(self.path)
            file_path.parent.mkdir(parents=True, exist_ok=True)
            if "onedrive" in str(file_path.resolve()).lower():
                log.warning(
                    "Veritabanı OneDrive klasöründe (%s). OneDrive eşitlemesi SQLite dosyasını bozabilir; "
                    ".env içindeki DATABASE_PATH'i OneDrive dışına al.",
                    file_path,
                )
        try:
            # isolation_level=None: transaction'ları kendimiz BEGIN/COMMIT ile yönetiyoruz
            self._conn = sqlite3.connect(self.path, timeout=5, check_same_thread=False, isolation_level=None)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 5000")
            if not in_memory:
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._migrate()
        except sqlite3.Error as exc:
            raise DatabaseError(f"Veritabanı açılamadı ({self.path}): {exc}") from exc

    # ----- Genel -----

    def _now(self) -> int:
        return int(self._clock())

    def _migrate(self) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise DatabaseError(
                f"Veritabanı bu programdan daha yeni bir sürümle oluşturulmuş (şema {version}). Botu güncelle."
            )
        if version < 1:
            self._conn.executescript(_SCHEMA)
        self._conn.execute(_CHAT_ROLES_SCHEMA)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Yazma işlemi: ya hepsi olur ya hiçbiri. IMMEDIATE: başlarken yazma hakkını alır."""
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
            except sqlite3.Error as exc:
                raise DatabaseError(f"Veritabanı meşgul veya erişilemiyor: {exc}") from exc
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # COMMIT/ROLLBACK zaten bittiyse açık transaction yoktur
                if isinstance(exc, sqlite3.Error):
                    raise DatabaseError(f"Veritabanına yazılamadı: {exc}") from exc
                raise

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            try:
                return self._conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                raise DatabaseError(f"Veritabanı okunamadı: {exc}") from exc

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Database:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ----- Kanallar -----

    def add_channel(self, broadcaster_user_id: int, slug: str) -> dict[str, Any]:
        """Kanalı ekler; zaten varsa adını günceller ve yeniden aktif yapar (ayarlar korunur)."""
        channel_id = _check_id(broadcaster_user_id)
        slug = _check_slug(slug)
        with self._transaction() as conn:
            conn.execute(
                """INSERT INTO channels (broadcaster_user_id, slug, active, added_at) VALUES (?, ?, 1, ?)
                   ON CONFLICT(broadcaster_user_id) DO UPDATE SET slug = excluded.slug, active = 1""",
                (channel_id, slug, self._now()),
            )
            row = conn.execute("SELECT * FROM channels WHERE broadcaster_user_id = ?", (channel_id,)).fetchone()
        return _channel_row(row)

    def get_channel(self, broadcaster_user_id: int) -> dict[str, Any] | None:
        rows = self._query("SELECT * FROM channels WHERE broadcaster_user_id = ?", (_check_id(broadcaster_user_id),))
        return _channel_row(rows[0]) if rows else None

    def list_channels(self, *, active_only: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM channels" + (" WHERE active = 1" if active_only else "") + " ORDER BY added_at, slug"
        return [_channel_row(r) for r in self._query(sql)]

    def set_channel_active(self, broadcaster_user_id: int, active: bool) -> bool:
        """Botu kanaldan çıkarmak = pasif yapmak (ayarlar silinmez). Kanal yoksa False döner."""
        with self._transaction() as conn:
            cur = conn.execute(
                "UPDATE channels SET active = ? WHERE broadcaster_user_id = ?",
                (1 if active else 0, _check_id(broadcaster_user_id)),
            )
        return cur.rowcount > 0

    def record_forbidden(self, broadcaster_user_id: int) -> None:
        """Kick 403 döndüyse (bot moderatör değil) zamanı kaydeder; panel uyarı gösterir."""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE channels SET last_forbidden_at = ? WHERE broadcaster_user_id = ?",
                (self._now(), _check_id(broadcaster_user_id)),
            )

    def clear_forbidden(self, broadcaster_user_id: int) -> None:
        """Bot tekrar başarılı işlem yapabildiğinde 403 uyarısını kaldırır."""
        with self._transaction() as conn:
            conn.execute(
                "UPDATE channels SET last_forbidden_at = NULL WHERE broadcaster_user_id = ?",
                (_check_id(broadcaster_user_id),),
            )

    # ----- Kanal ayarları -----

    def load_settings(self, broadcaster_user_id: int) -> tuple[Any, int]:
        """(ayar verisi, sürüm) döndürür. Kayıt yoksa (None, 0). Veri bozuksa (None, sürüm)."""
        rows = self._query(
            "SELECT data, version FROM channel_settings WHERE broadcaster_user_id = ?",
            (_check_id(broadcaster_user_id),),
        )
        if not rows:
            return None, 0
        try:
            return json.loads(rows[0]["data"]), rows[0]["version"]
        except (TypeError, ValueError) as exc:
            log.error("Kanal %s ayarları bozuk (%s).", broadcaster_user_id, exc)
            return None, rows[0]["version"]

    def save_settings(
        self,
        broadcaster_user_id: int,
        data: dict[str, Any],
        expected_version: int,
        *,
        actor: Actor | None = None,
    ) -> int:
        """Ayarları kaydeder, yeni sürümü döndürür.

        expected_version, kaydedenin okuduğu sürümdür (hiç kayıt yoksa 0). Uymazsa
        VersionConflictError fırlatılır ve hiçbir şey değişmez. actor verilirse aynı
        transaction içinde audit_log'a da yazılır.
        """
        channel_id = _check_id(broadcaster_user_id)
        if isinstance(expected_version, bool) or not isinstance(expected_version, int):
            raise ValueError("expected_version tam sayı olmalı.")
        text = json.dumps(data, ensure_ascii=False)
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM channels WHERE broadcaster_user_id = ?", (channel_id,)).fetchone() is None:
                raise ChannelNotFoundError(f"Kanal {channel_id} kayıtlı değil.")
            row = conn.execute(
                "SELECT version FROM channel_settings WHERE broadcaster_user_id = ?", (channel_id,)
            ).fetchone()
            current = row["version"] if row else 0
            if current != expected_version:
                raise VersionConflictError(current)
            new_version = current + 1
            conn.execute(
                """INSERT INTO channel_settings (broadcaster_user_id, data, version, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(broadcaster_user_id) DO UPDATE SET
                   data = excluded.data, version = excluded.version, updated_at = excluded.updated_at""",
                (channel_id, text, new_version, self._now()),
            )
            if actor is not None:
                self._insert_audit(conn, channel_id, actor, "settings.update", {"version": new_version})
        return new_version

    # ----- Editörler -----

    def add_editor(self, broadcaster_user_id: int, user_id: int, username: str) -> None:
        """Kanala editör ekler; zaten editörse sadece adını günceller."""
        channel_id = _check_id(broadcaster_user_id)
        with self._transaction() as conn:
            if conn.execute("SELECT 1 FROM channels WHERE broadcaster_user_id = ?", (channel_id,)).fetchone() is None:
                raise ChannelNotFoundError(f"Kanal {channel_id} kayıtlı değil.")
            conn.execute(
                """INSERT INTO channel_editors (broadcaster_user_id, user_id, username, added_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(broadcaster_user_id, user_id) DO UPDATE SET username = excluded.username""",
                (channel_id, _check_user_id(user_id), _check_username(username), self._now()),
            )

    def remove_editor(self, broadcaster_user_id: int, user_id: int) -> bool:
        with self._transaction() as conn:
            cur = conn.execute(
                "DELETE FROM channel_editors WHERE broadcaster_user_id = ? AND user_id = ?",
                (_check_id(broadcaster_user_id), _check_user_id(user_id)),
            )
        return cur.rowcount > 0

    def list_editors(self, broadcaster_user_id: int) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT user_id, username, added_at FROM channel_editors WHERE broadcaster_user_id = ? ORDER BY added_at",
            (_check_id(broadcaster_user_id),),
        )
        return [dict(r) for r in rows]

    def is_editor(self, broadcaster_user_id: int, user_id: int) -> bool:
        rows = self._query(
            "SELECT 1 FROM channel_editors WHERE broadcaster_user_id = ? AND user_id = ?",
            (_check_id(broadcaster_user_id), _check_user_id(user_id)),
        )
        return bool(rows)

    def channels_for_user(self, user_id: int) -> list[dict[str, Any]]:
        """Kullanıcının sahibi (kendi kanalı) veya editörü olduğu kanallar. Her birine "role" eklenir."""
        uid = _check_user_id(user_id)
        rows = self._query(
            """SELECT c.*, CASE WHEN c.broadcaster_user_id = ? THEN 'owner' ELSE 'editor' END AS role
               FROM channels c
               WHERE c.broadcaster_user_id = ?
                  OR EXISTS (SELECT 1 FROM channel_editors e
                             WHERE e.broadcaster_user_id = c.broadcaster_user_id AND e.user_id = ?)
               ORDER BY c.slug""",
            (uid, uid, uid),
        )
        return [{**_channel_row(r), "role": r["role"]} for r in rows]

    # ----- Chat rol hafızası -----

    def save_chat_role(
        self, broadcaster_user_id: int, user_id: int, username: str, is_mod: bool, seen_at: int | None = None
    ) -> None:
        """Kişiyi kanalda (mod mu değil mi) gördüğümüzü kaydeder; varsa günceller.

        Kanal kayıtlı değilse DatabaseError (yabancı anahtar) fırlar.
        """
        if not isinstance(is_mod, bool):
            raise ValueError("is_mod True/False olmalı.")
        if seen_at is None:
            seen_at = self._now()
        elif isinstance(seen_at, bool) or not isinstance(seen_at, int) or seen_at < 0:
            raise ValueError("seen_at 0 veya pozitif bir tam sayı (saniye) olmalı.")
        with self._transaction() as conn:
            conn.execute(
                """INSERT INTO chat_roles (broadcaster_user_id, user_id, username, is_mod, last_seen)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(broadcaster_user_id, user_id) DO UPDATE SET
                       username = excluded.username, is_mod = excluded.is_mod, last_seen = excluded.last_seen""",
                (
                    _check_id(broadcaster_user_id),
                    _check_user_id(user_id),
                    _check_username(username),
                    int(is_mod),
                    seen_at,
                ),
            )

    def load_chat_roles(self, broadcaster_user_id: int) -> list[dict[str, Any]]:
        """Kanalın kayıtlı rollerini eskiden yeniye döndürür (user_id, username, is_mod, last_seen)."""
        rows = self._query(
            """SELECT user_id, username, is_mod, last_seen FROM chat_roles
               WHERE broadcaster_user_id = ? ORDER BY last_seen, user_id""",
            (_check_id(broadcaster_user_id),),
        )
        return [
            {
                "user_id": r["user_id"],
                "username": r["username"],
                "is_mod": bool(r["is_mod"]),
                "last_seen": r["last_seen"],
            }
            for r in rows
        ]

    def prune_chat_roles(self, *, user_max_age_seconds: int, mod_max_age_seconds: int) -> int:
        """Eski rol kayıtlarını siler: mod olmayanlar user_max_age, modlar mod_max_age saniyeden eskiyse."""
        _check_seconds(user_max_age_seconds, "user_max_age_seconds")
        _check_seconds(mod_max_age_seconds, "mod_max_age_seconds")
        now = self._now()
        with self._transaction() as conn:
            cur = conn.execute(
                "DELETE FROM chat_roles WHERE (is_mod = 0 AND last_seen < ?) OR (is_mod = 1 AND last_seen < ?)",
                (now - user_max_age_seconds, now - mod_max_age_seconds),
            )
        return cur.rowcount

    # ----- İşlem kaydı (audit_log) -----

    def _insert_audit(
        self, conn: sqlite3.Connection, broadcaster_user_id: int | None, actor: Actor, action: str, details: Any
    ) -> None:
        if not isinstance(action, str) or not action.strip():
            raise ValueError("action boş olamaz.")
        try:
            details_text = json.dumps(details if details is not None else {}, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            details_text = '{"error": "details kaydedilemedi"}'
        if len(details_text) > MAX_AUDIT_DETAILS_LENGTH:
            details_text = json.dumps({"truncated": True, "preview": details_text[:500]}, ensure_ascii=False)
        actor_id = None if actor.user_id is None else _check_user_id(actor.user_id, "actor.user_id")
        conn.execute(
            """INSERT INTO audit_log (broadcaster_user_id, actor_user_id, actor_name, action, details, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                broadcaster_user_id,
                actor_id,
                _check_username(actor.name) or "?",
                action.strip()[:MAX_ACTION_LENGTH],
                details_text,
                self._now(),
            ),
        )

    def add_audit(self, broadcaster_user_id: int | None, actor: Actor, action: str, details: Any = None) -> None:
        """Kim, ne zaman, ne yaptı. details JSON'a çevrilebilen bir değer olmalı (çok uzunsa kısaltılır)."""
        channel_id = None if broadcaster_user_id is None else _check_id(broadcaster_user_id)
        with self._transaction() as conn:
            self._insert_audit(conn, channel_id, actor, action, details)

    def list_audit(self, broadcaster_user_id: int, limit: int = 50) -> list[dict[str, Any]]:
        """En yeni kayıtlar önce."""
        limit = max(1, min(500, limit)) if isinstance(limit, int) and not isinstance(limit, bool) else 50
        rows = self._query(
            "SELECT * FROM audit_log WHERE broadcaster_user_id = ? ORDER BY id DESC LIMIT ?",
            (_check_id(broadcaster_user_id), limit),
        )
        result = []
        for r in rows:
            item = dict(r)
            try:
                item["details"] = json.loads(item["details"])
            except (TypeError, ValueError):
                pass
            result.append(item)
        return result

    # ----- Oturumlar -----
    # Veritabanında oturum anahtarının kendisi değil, sadece SHA-256 özeti tutulur.

    def create_session(self, token_hash: str, user_id: int, username: str = "") -> None:
        """Yeni oturum kaydeder. Aynı özet zaten varsa DatabaseError fırlatılır."""
        now = self._now()
        with self._transaction() as conn:
            conn.execute(
                """INSERT INTO sessions (token_hash, user_id, username, created_at, last_used_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (_check_token_hash(token_hash), _check_user_id(user_id), _check_username(username), now, now),
            )

    def get_session(
        self, token_hash: str, *, max_idle_seconds: int, max_age_seconds: int | None = None
    ) -> dict[str, Any] | None:
        """Oturumu bulur ve son kullanım zamanını yeniler.

        Süresi dolmuşsa (boşta kalma veya toplam ömür) silinir ve None döner.
        Geçersiz biçimli anahtar için de None döner (hata fırlatmaz).
        """
        _check_seconds(max_idle_seconds, "max_idle_seconds")
        if max_age_seconds is not None:
            _check_seconds(max_age_seconds, "max_age_seconds")
        if not isinstance(token_hash, str) or not TOKEN_HASH_PATTERN.fullmatch(token_hash):
            return None
        now = self._now()
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)).fetchone()
            if row is None:
                return None
            expired = now - row["last_used_at"] > max_idle_seconds or (
                max_age_seconds is not None and now - row["created_at"] > max_age_seconds
            )
            if expired:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
                return None
            conn.execute("UPDATE sessions SET last_used_at = ? WHERE token_hash = ?", (now, token_hash))
        return {**dict(row), "last_used_at": now}

    def delete_session(self, token_hash: str) -> bool:
        """Çıkış yapma."""
        if not isinstance(token_hash, str):
            return False
        with self._transaction() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        return cur.rowcount > 0

    def delete_user_sessions(self, user_id: int) -> int:
        """Kullanıcının tüm oturumlarını kapatır (her yerden çıkış)."""
        with self._transaction() as conn:
            cur = conn.execute("DELETE FROM sessions WHERE user_id = ?", (_check_user_id(user_id),))
        return cur.rowcount

    def purge_sessions(self, *, max_idle_seconds: int, max_age_seconds: int | None = None) -> int:
        """Süresi dolmuş oturumları siler (periyodik temizlik), silinen sayısını döndürür."""
        _check_seconds(max_idle_seconds, "max_idle_seconds")
        if max_age_seconds is not None:
            _check_seconds(max_age_seconds, "max_age_seconds")
        now = self._now()
        with self._transaction() as conn:
            cur = conn.execute(
                "DELETE FROM sessions WHERE last_used_at < ? OR (? IS NOT NULL AND created_at < ?)",
                (
                    now - max_idle_seconds,
                    max_age_seconds,
                    now - max_age_seconds if max_age_seconds is not None else 0,
                ),
            )
        return cur.rowcount
