"""Panel yetki kontrolü: bu kişi bu kanalda ne yapabilir?

Benzetme: apartman kapıcısı. Her istekte "bu daireye anahtarın var mı?" diye bakar;
paneldeki düğmenin gizli olması yetmez, kontrol her zaman sunucuda yapılır.

Roller:
- owner (sahip): kanal numarası (broadcaster_user_id) kendi Kick numarasıyla aynı olan kişi.
  Botu ekleyip çıkarabilir, editör ekleyip çıkarabilir, ayarları değiştirebilir.
- editor: sahibin eklediği kişi. Sadece ayarları okuyup değiştirebilir.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from .database import Database


class Role(StrEnum):
    OWNER = "owner"
    EDITOR = "editor"


class PermissionDenied(Exception):
    """Kullanıcının bu kanalda bu işi yapma yetkisi yok (veya kanal yok)."""

    def __init__(self, message: str, status: int = 403) -> None:
        super().__init__(message)
        self.status = status


# SQLite tam sayı sınırı; daha büyük sayı veritabanında OverflowError verir
MAX_ID = 2**63 - 1


def valid_channel_id(value: Any) -> bool:
    """Panelden gelen kanal numarası geçerli mi? 0 (yerel kanal) panelden asla kullanılamaz."""
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= MAX_ID


def get_role(db: Database, broadcaster_user_id: int, user_id: int) -> Role | None:
    """Kullanıcının kayıtlı bir kanaldaki rolü. Kanal kayıtlı değilse veya yetki yoksa None.

    DatabaseError fırlatabilir (çağıran 503 döndürür; şüphede kapı kapalı kalır).
    """
    if not valid_channel_id(broadcaster_user_id) or not valid_channel_id(user_id):
        return None
    if db.get_channel(broadcaster_user_id) is None:
        return None
    if broadcaster_user_id == user_id:
        return Role.OWNER
    if db.is_editor(broadcaster_user_id, user_id):
        return Role.EDITOR
    return None


def require_member(db: Database, broadcaster_user_id: int, user_id: int) -> Role:
    """Sahip veya editör değilse PermissionDenied. Kanalın var olup olmadığını da sızdırmaz (hep 403)."""
    role = get_role(db, broadcaster_user_id, user_id)
    if role is None:
        raise PermissionDenied("Bu kanalda yetkin yok.")
    return role


def require_owner(broadcaster_user_id: int, user_id: int) -> None:
    """Sadece kanalın sahibi geçebilir. Kanal henüz kayıtlı olmayabilir (botu ilk kez eklerken)."""
    if not valid_channel_id(broadcaster_user_id) or broadcaster_user_id != user_id:
        raise PermissionDenied("Bu işlemi sadece kanalın sahibi yapabilir.")
