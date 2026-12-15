"""Yasaklı kelime ve link filtreleri. Bu dosya Kick'e bağlanmaz, sadece metni inceler.

Böylece filtreleri internet olmadan test edebiliriz.
"""

from __future__ import annotations

import re
from typing import Any

# Kick, emote'ları mesaj içinde [emote:123:İsim] şeklinde gönderir; bunları kontrol dışı bırakıyoruz
EMOTE_PATTERN = re.compile(r"\[emote:\d+:[^\]]*\]")

# Yaygın alan adı uzantıları. "selam.naber" gibi normal yazıları link sanmamak için
# sadece bilinen uzantıları yakalıyoruz. Gerekirse listeye eklenebilir.
COMMON_TLDS = (
    "com|net|org|io|gg|tv|me|co|tr|de|uk|ru|xyz|info|biz|app|dev|link|live|online|site|"
    "store|shop|club|fun|top|ly|to|be|cc|ws|us|eu|fr|nl|it|es|pl|in|ai|so|sh|lol|fm|art|bet|win|vip|"
    "pro|one|click|cam|stream|social|chat|games|game|tk|ml|ga|cf|gq"
)

# Link yakalama kalıbı:
# 1) http:// veya https:// ile başlayan her şey
# 2) www. ile başlayan her şey
# 3) ornek.com, sub.ornek.com.tr/yol gibi bilinen uzantılı adresler
LINK_PATTERN = re.compile(
    r"(?:https?://[^\s]+)"
    r"|(?:\bwww\.[^\s]+)"
    rf"|(?:\b(?:[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?\.)+(?:{COMMON_TLDS})\b(?:[/:?#][^\s]*)?)",
    re.IGNORECASE,
)


def normalize_text(text: str) -> str:
    """Karşılaştırma için metni sadeleştirir.

    Türkçedeki İ/ı/I/i farkı yüzünden "KÖTÜKELİME" ile "kötükelime" eşleşmeyebilir;
    hepsini düz "i" harfine çeviriyoruz.
    """
    text = EMOTE_PATTERN.sub(" ", text)
    text = text.replace("İ", "i").replace("I", "i")
    text = text.lower().replace("ı", "i").replace("i̇", "i")
    return " ".join(text.split())


def _word_regex(word: str) -> re.Pattern[str]:
    """Kelimeyi tam kelime olarak arayan bir kalıp üretir.

    Böylece yasaklı kelime "kel" ise "kelebek" yasaklanmaz.
    """
    escaped = re.escape(normalize_text(word))
    return re.compile(rf"(?<!\w){escaped}(?!\w)")


def find_banned_word(text: str, words: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Mesajda yasaklı kelime varsa o kelimenin kaydını döndürür, yoksa None."""
    if not text or not words:
        return None
    normalized = normalize_text(text)
    for entry in words:
        word = entry.get("word", "")
        if not normalize_text(word):
            continue
        if _word_regex(word).search(normalized):
            return entry
    return None


def _host_of(link: str) -> str:
    """Linkin alan adını çıkarır: 'https://www.ornek.com/yol' -> 'ornek.com'."""
    link = re.sub(r"^https?://", "", link, flags=re.IGNORECASE)
    host = re.split(r"[/:?#]", link, maxsplit=1)[0].lower()
    return host.removeprefix("www.")


def find_links(text: str) -> list[str]:
    """Mesajdaki tüm linkleri bulur."""
    if not text:
        return []
    return LINK_PATTERN.findall(EMOTE_PATTERN.sub(" ", text))


def has_forbidden_link(text: str, allowed_domains: list[str]) -> bool:
    """Mesajda izinli siteler dışında bir link varsa True döner."""
    for link in find_links(text):
        host = _host_of(link)
        allowed = any(host == d or host.endswith("." + d) for d in allowed_domains)
        if not allowed:
            return True
    return False


NO_PENALTY: dict[str, Any] = {"type": "none"}


def check_filters(
    settings: dict[str, Any], text: str, *, is_mod: bool, is_broadcaster: bool
) -> tuple[dict[str, Any], str] | None:
    """Bir kanalın ayarlarına göre mesajın cezalandırılıp cezalandırılmayacağına karar verir.

    Ayar dışarıdan verilir (her kanal kendi ayarını yollar); Kick'e bağlanmaz.
    Ceza gerekiyorsa (ceza, sebep) döner, gerekmiyorsa None. Ceza {"type": "none"} ise
    mesaj sadece silinir.
    """
    if not isinstance(settings, dict) or not isinstance(text, str):
        return None
    wf = settings.get("word_filter")
    wf = wf if isinstance(wf, dict) else {}
    # Modlar ve yayıncı hiçbir filtreye takılmaz (Kick modlara ceza verdirmiyor)
    exempt = is_mod or is_broadcaster
    if wf.get("enabled") and not exempt:
        hit = find_banned_word(text, wf.get("words") or [])
        if hit is not None:
            # Her kelimenin kendi cezası var (validate_settings garanti eder); yine de bozuksa sadece sil
            penalty = hit.get("penalty")
            return dict(penalty if isinstance(penalty, dict) and penalty else NO_PENALTY), "Yasaklı kelime"
    lf = settings.get("link_filter")
    lf = lf if isinstance(lf, dict) else {}
    if lf.get("enabled") and not exempt and has_forbidden_link(text, lf.get("allowed_domains") or []):
        return dict(lf.get("penalty") or NO_PENALTY), "İzinsiz link"
    return None
