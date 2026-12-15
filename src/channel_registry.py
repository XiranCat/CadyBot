"""Kanal kayıt defteri: bot hangi kanallarda çalışıyor, her kanalın ayarı ve hafızası.

Benzetme: apartman görevlisinin daire listesi. Gelen mektubun üstündeki daire numarasına
(broadcaster_user_id) bakılır, o dairenin kuralları (ayarları) uygulanır. Listede olmayan
dairenin mektubu açılmaz.

İki mod var:
- Çok kanal: ChannelRegistry(db). Kanallar veritabanındaki aktif kanallardır.
- Eski tek kanal: ChannelRegistry.single(store). Tek bir kanal; numarası bot kurulurken
  (.env içindeki kanal adından) öğrenilir ve bind_legacy ile bağlanır.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict, deque

from .database import Database, DatabaseError
from .settings_store import SettingsStore

log = logging.getLogger(__name__)

# Kanal başına hafıza sınırları (çok kanalda bellek şişmesin)
MAX_REMEMBERED_USERS = 2000
MAX_MESSAGES_PER_USER = 50
# Bir kişinin rolünü (mod mu değil mi) bildiğimizi saymak için en fazla bu kadar önce görülmüş olmalı.
# Kick API moderatör listesi vermiyor; rolü sadece chat mesajındaki rozetten öğreniyoruz.
ROLE_MAX_AGE_SECONDS = 24 * 3600
# Mod olarak gördüğümüz kişinin kaydı veritabanında bu kadar tutulur (son görülmeden itibaren)
MOD_ROLE_KEEP_SECONDS = 90 * 24 * 3600
# Aynı kişinin rol kaydı en fazla bu sıklıkla veritabanına yazılır (rol değişirse hemen yazılır)
ROLE_SAVE_INTERVAL_SECONDS = 300


class ChannelState:
    """Bir kanalın çalışma anındaki durumu: ayarlar + son chat'ten hatırlananlar."""

    def __init__(
        self, broadcaster_user_id: int | None, slug: str, settings: SettingsStore, *, forbidden: bool = False
    ) -> None:
        self.broadcaster_user_id = broadcaster_user_id
        self.slug = slug
        self.settings = settings
        # Kick bu kanalda 403 döndü mü (bot moderatör değil)
        self.forbidden = forbidden
        # kullanıcı adı (küçük harf) -> kullanıcı numarası
        self.users: OrderedDict[str, int] = OrderedDict()
        # Bu kanalda moderatör olduğunu gördüğümüz kullanıcılar (moderatörlük kanala özeldir)
        self.mods: set[int] = set()
        # kullanıcı numarası -> chat'te en son görüldüğü zaman (rol bilgisinin tazeliği için)
        self.seen_at: dict[int, float] = {}
        # kullanıcı numarası -> rol kaydının veritabanına en son yazıldığı zaman
        self.role_saved_at: dict[int, float] = {}
        # kullanıcı numarası -> son mesajlarının (mesaj no, zaman) listesi
        self.messages: OrderedDict[int, deque[tuple[str, float]]] = OrderedDict()
        # Özel komutların son kullanım zamanı (bekleme süresi kanal başına)
        self.command_last_used: dict[str, float] = {}

    @property
    def label(self) -> str:
        """Kayıtlarda gösterilecek kanal adı."""
        return self.slug or str(self.broadcaster_user_id)

    def remember(self, user_id: int, username: str, message_id: str, is_mod: bool) -> bool:
        """Chat'te görülen kişiyi hatırlar. Rolü (mod mu) önceki bilinenden farklıysa True döner."""
        role_changed = (user_id in self.mods) != is_mod
        key = username.lower()
        self.users[key] = user_id
        self.users.move_to_end(key)
        self.seen_at[user_id] = time.time()
        while len(self.users) > MAX_REMEMBERED_USERS:
            _, old_id = self.users.popitem(last=False)
            # Hafızadan düşen kişinin rolü artık bilinmiyor sayılır (mod ise mod kaydı kalır: güvenli taraf)
            if old_id not in self.mods and old_id != user_id:
                self.seen_at.pop(old_id, None)
                self.role_saved_at.pop(old_id, None)
        if is_mod:
            self.mods.add(user_id)
        else:
            self.mods.discard(user_id)
        if message_id:
            history = self.messages.setdefault(user_id, deque(maxlen=MAX_MESSAGES_PER_USER))
            history.append((message_id, time.time()))
            self.messages.move_to_end(user_id)
            while len(self.messages) > MAX_REMEMBERED_USERS:
                self.messages.popitem(last=False)
        return role_changed

    def load_roles(self, rows: list[dict]) -> int:
        """Veritabanındaki rol kayıtlarını belleğe alır (bot açılırken). Alınan kayıt sayısını döndürür.

        rows eskiden yeniye sıralı olmalı. Modların hepsi alınır (güvenli taraf); mod olmayanlardan
        hafıza sınırı kadar en yenisi. Bozuk satır atlanır. Bellekte daha yeni bilgi varsa dokunulmaz.
        """
        others = [r for r in rows if r.get("is_mod") is not True][-MAX_REMEMBERED_USERS:]
        keep = {id(r) for r in others}
        loaded = 0
        for row in rows:
            if row.get("is_mod") is not True and id(row) not in keep:
                continue
            user_id, username = row.get("user_id"), row.get("username")
            last_seen, is_mod = row.get("last_seen"), row.get("is_mod")
            if (
                isinstance(user_id, bool) or not isinstance(user_id, int) or user_id < 1
                or not isinstance(username, str)
                or isinstance(last_seen, bool) or not isinstance(last_seen, int)
                or not isinstance(is_mod, bool)
            ):
                continue
            if self.seen_at.get(user_id, float("-inf")) >= last_seen:
                continue  # Bu kişiyi bu çalışmada zaten daha yeni gördük
            if username:  # Adı boş kayıt da yüklenir: mod bilgisi kaybolmasın
                key = username.lower()
                self.users[key] = user_id
                self.users.move_to_end(key)
            self.seen_at[user_id] = float(last_seen)
            self.role_saved_at[user_id] = float(last_seen)
            if is_mod:
                self.mods.add(user_id)
            else:
                self.mods.discard(user_id)
            loaded += 1
        return loaded

    def is_known_mod(self, user_id: int) -> bool:
        return user_id in self.mods

    def role_is_known(self, user_id: int, max_age: float = ROLE_MAX_AGE_SECONDS) -> bool:
        """Kişi son max_age saniye içinde chat'te görüldü mü? (Görüldüyse rozetinden rolünü biliyoruz.)"""
        seen = self.seen_at.get(user_id)
        return seen is not None and seen >= time.time() - max_age

    def prune_seen(self, cutoff: float) -> int:
        """cutoff'tan önce görülmüş kişilerin görülme kaydını atar (rolleri artık bilinmiyor sayılır).

        mods kaydı silinmez: eskiden mod gördüğümüz kişiye ceza göndermemek güvenli taraftır.
        """
        old = [uid for uid, seen in self.seen_at.items() if seen < cutoff]
        for uid in old:
            del self.seen_at[uid]
            self.role_saved_at.pop(uid, None)
        return len(old)

    def known_user_id(self, username: str) -> int | None:
        return self.users.get(username.lower())

    def pop_messages(self, user_id: int) -> list[tuple[str, float]]:
        history = self.messages.pop(user_id, None)
        return list(history) if history else []

    def prune_messages(self, cutoff: float) -> int:
        """cutoff zamanından eski mesaj kayıtlarını bellekten atar; atılan kayıt sayısını döndürür.

        Mesajı kalmayan kişinin mesaj listesi de silinir. Kullanıcı adı listesine (users) ve
        mod listesine dokunulmaz: !ban kullanıcıadı ve "hedef mod olabilir mi" kontrolü onları kullanır.
        """
        removed = 0
        empty: list[int] = []
        for user_id, history in self.messages.items():
            # Mesajlar geliş sırasıyla eklenir: en eskiler baştadır
            while history and history[0][1] < cutoff:
                history.popleft()
                removed += 1
            if not history:
                empty.append(user_id)
        for user_id in empty:
            del self.messages[user_id]
        return removed


class ChannelRegistry:
    """Botun çalıştığı kanalların listesi. Bot ve panel aynı nesneyi kullanır."""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._channels: dict[int, ChannelState] = {}
        self._legacy: ChannelState | None = None
        self._lock = threading.RLock()
        # Rol kaydı yazılamıyorsa hata bir kez yazılsın (her mesajda değil)
        self._role_save_failed = False

    @classmethod
    def single(cls, store: SettingsStore, slug: str = "") -> ChannelRegistry:
        """Eski tek kanal modu: verilen ayar deposu tek kanalın ayarıdır."""
        registry = cls(store.db)
        registry._legacy = ChannelState(None, slug, store)
        return registry

    @property
    def is_legacy(self) -> bool:
        return self._legacy is not None

    @property
    def legacy_channel(self) -> ChannelState | None:
        return self._legacy

    def bind_legacy(self, broadcaster_user_id: int | None) -> None:
        """Tek kanal modunda kanalın Kick numarasını bağlar (kurulumda öğrenilir)."""
        if self._legacy is None:
            raise RuntimeError("bind_legacy sadece tek kanal modunda kullanılır.")
        with self._lock:
            self._legacy.broadcaster_user_id = broadcaster_user_id

    # ---------- Okuma ----------
    def resolve(self, broadcaster_user_id: int | None) -> ChannelState | None:
        """Gelen mesajın kanal numarasına göre kanalı bulur. Kayıtlı değilse None.

        Tek kanal modunda numara yoksa (eski mesaj biçimi) tek kanal kabul edilir.
        """
        with self._lock:
            if self._legacy is not None:
                bound = self._legacy.broadcaster_user_id
                if bound is None:
                    return None
                if broadcaster_user_id is None or broadcaster_user_id == bound:
                    return self._legacy
                return None
            if broadcaster_user_id is None:
                return None
            return self._channels.get(broadcaster_user_id)

    def get(self, broadcaster_user_id: int) -> ChannelState | None:
        if broadcaster_user_id is None:
            return None
        return self.resolve(broadcaster_user_id)

    def channels(self) -> list[ChannelState]:
        """Şu an izlenen kanallar (tek kanal modunda numarası bağlanmışsa o kanal)."""
        with self._lock:
            if self._legacy is not None:
                return [self._legacy] if self._legacy.broadcaster_user_id is not None else []
            return list(self._channels.values())

    # ---------- Veritabanıyla eşitleme ----------
    def reload(self) -> tuple[list[int], list[int]]:
        """Aktif kanalları veritabanından yeniden okur. (eklenenler, çıkarılanlar) döndürür.

        Panel başka bir süreçte kanal eklediyse/çıkardıysa bot böyle fark eder.
        DatabaseError fırlatabilir.
        """
        if self._legacy is not None:
            return [], []
        rows = self.db.list_channels(active_only=True)
        with self._lock:
            # Kanal 0 sadece yerel tek kanal modu içindir; çok kanalda izlenmez
            wanted = {r["broadcaster_user_id"]: r for r in rows if r["broadcaster_user_id"] >= 1}
            removed = [cid for cid in self._channels if cid not in wanted]
            for cid in removed:
                del self._channels[cid]
            added = []
            for cid, row in wanted.items():
                state = self._channels.get(cid)
                if state is None:
                    self._channels[cid] = self._make_state(row)
                    added.append(cid)
                else:
                    state.slug = row["slug"]
                    state.forbidden = row["last_forbidden_at"] is not None
            return added, removed

    def _make_state(self, row: dict) -> ChannelState:
        cid = row["broadcaster_user_id"]
        state = ChannelState(
            cid, row["slug"], SettingsStore(self.db, cid), forbidden=row["last_forbidden_at"] is not None
        )
        try:
            loaded = state.load_roles(self.db.load_chat_roles(cid))
            if loaded:
                log.info("%s: %d kişinin chat rolü veritabanından yüklendi.", state.label, loaded)
        except (DatabaseError, ValueError) as exc:
            # Okunamazsa herkes "bilinmiyor" sayılır: ceza gitmez (güvenli taraf), bot çalışmaya devam eder
            log.error("%s: chat rolleri okunamadı: %s", state.label, exc)
        return state

    # ---------- Chat rol hafızası ----------
    def remember_chat(self, state: ChannelState, user_id: int, username: str, message_id: str, is_mod: bool) -> None:
        """Chat'te görülen kişiyi belleğe ve (gerekiyorsa) veritabanına yazar.

        Veritabanına yazma: kişi ilk kez görüldüyse, rolü değiştiyse veya son yazmadan bu yana
        ROLE_SAVE_INTERVAL_SECONDS geçtiyse. Yazılamazsa bot çalışmaya devam eder.
        """
        role_changed = state.remember(user_id, username, message_id, is_mod)
        # Tek kanal modunda gerçek kanal veritabanında yok; sadece bellek kullanılır
        if self._legacy is not None or state.broadcaster_user_id is None:
            return
        now = time.time()
        last_saved = state.role_saved_at.get(user_id)
        if not role_changed and last_saved is not None and now - last_saved < ROLE_SAVE_INTERVAL_SECONDS:
            return
        # Başarısız olsa da işaretlenir: her mesajda tekrar denenip kayıt dosyası dolmasın
        state.role_saved_at[user_id] = now
        try:
            self.db.save_chat_role(state.broadcaster_user_id, user_id, username, is_mod, int(now))
        except (DatabaseError, ValueError) as exc:
            if not self._role_save_failed:
                log.error("%s: chat rolü veritabanına yazılamadı (sadece bellekte): %s", state.label, exc)
            self._role_save_failed = True
            return
        if self._role_save_failed:
            log.info("Chat rolleri yeniden veritabanına yazılabiliyor.")
            self._role_save_failed = False

    def prune_saved_roles(self) -> int:
        """Veritabanındaki eski rol kayıtlarını siler (mod olmayan 24 saat, mod 90 gün)."""
        if self._legacy is not None:
            return 0
        try:
            return self.db.prune_chat_roles(
                user_max_age_seconds=ROLE_MAX_AGE_SECONDS, mod_max_age_seconds=MOD_ROLE_KEEP_SECONDS
            )
        except DatabaseError as exc:
            log.error("Eski chat rolleri silinemedi: %s", exc)
            return 0

    def add(self, broadcaster_user_id: int, slug: str) -> ChannelState:
        """Kanalı veritabanına ekler (veya yeniden aktif yapar) ve izlemeye başlar.

        ValueError (geçersiz numara/ad) veya DatabaseError fırlatabilir.
        """
        if self._legacy is not None:
            raise RuntimeError("Tek kanal modunda kanal eklenemez.")
        if isinstance(broadcaster_user_id, bool) or not isinstance(broadcaster_user_id, int) or broadcaster_user_id < 1:
            raise ValueError("broadcaster_user_id pozitif bir tam sayı olmalı.")
        row = self.db.add_channel(broadcaster_user_id, slug)
        with self._lock:
            state = self._channels.get(broadcaster_user_id)
            if state is None:
                state = self._make_state(row)
                self._channels[broadcaster_user_id] = state
            else:
                state.slug = row["slug"]
            return state

    def remove(self, broadcaster_user_id: int) -> bool:
        """Kanalı pasif yapar (ayarlar silinmez) ve izlemeyi bırakır. Kanal yoksa False."""
        if self._legacy is not None:
            raise RuntimeError("Tek kanal modunda kanal çıkarılamaz.")
        existed = self.db.set_channel_active(broadcaster_user_id, False)
        with self._lock:
            self._channels.pop(broadcaster_user_id, None)
        return existed

    def inactive_channel_ids(self) -> set[int]:
        """Veritabanında kayıtlı ama pasif kanallar (aboneliği silinmesi gerekenler)."""
        if self._legacy is not None:
            return set()
        return {
            c["broadcaster_user_id"] for c in self.db.list_channels(active_only=False) if not c["active"]
        }

    # ---------- 403 (bot moderatör değil) ----------
    def mark_forbidden(self, state: ChannelState) -> bool:
        """403 durumunu kaydeder. Durum yeni değiştiyse True (uyarı bir kez yazılsın diye)."""
        with self._lock:
            if state.forbidden:
                return False
            state.forbidden = True
        self._write_forbidden(state, True)
        return True

    def clear_forbidden(self, state: ChannelState) -> bool:
        """Bot tekrar işlem yapabildiyse 403 durumunu kaldırır. Durum değiştiyse True."""
        with self._lock:
            if not state.forbidden:
                return False
            state.forbidden = False
        self._write_forbidden(state, False)
        return True

    def _write_forbidden(self, state: ChannelState, forbidden: bool) -> None:
        # Tek kanal modunda gerçek kanal veritabanında yok (orada kanal 0 var); yazmaya gerek yok
        if self._legacy is not None or state.broadcaster_user_id is None:
            return
        try:
            if forbidden:
                self.db.record_forbidden(state.broadcaster_user_id)
            else:
                self.db.clear_forbidden(state.broadcaster_user_id)
        except (DatabaseError, ValueError) as exc:
            # Kayıt yazılamasa da bot çalışmaya devam etsin
            log.error("Kanal %s için 403 durumu kaydedilemedi: %s", state.label, exc)
