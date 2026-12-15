"""Filtre testleri: internet gerekmez."""

from src.moderation import find_banned_word, find_links, has_forbidden_link, normalize_text


def test_normalize_turkish_i():
    assert normalize_text("KÖTÜKELİME") == normalize_text("kötükelime")
    assert normalize_text("IŞIK") == normalize_text("ışık")


def test_banned_word_whole_word_only():
    words = [{"word": "kel"}]
    assert find_banned_word("sen bir kel misin", words) == {"word": "kel"}
    assert find_banned_word("kelebek uçtu", words) is None


def test_banned_word_case_and_phrase():
    words = [{"word": "Çok Kötü"}]
    assert find_banned_word("bu ÇOK   KÖTÜ bir şey", words) is not None
    assert find_banned_word("", words) is None
    assert find_banned_word("merhaba", []) is None


def test_banned_word_ignores_emotes():
    words = [{"word": "kekw"}]
    assert find_banned_word("[emote:37226:KEKW]", words) is None
    assert find_banned_word("kekw", words) is not None


def test_banned_word_special_characters():
    # Kelimede regex karakterleri olsa bile çökmemeli
    words = [{"word": "a+b(c"}]
    assert find_banned_word("x a+b(c y", words) is not None


def test_links_detected():
    assert has_forbidden_link("bak https://ornek.com/x", [])
    assert has_forbidden_link("www.site.net", [])
    assert has_forbidden_link("gel discord.gg/abc", [])
    assert has_forbidden_link("Ornek.COM.TR", [])


def test_normal_text_is_not_link():
    assert not has_forbidden_link("selam.naber nasılsın", [])
    assert not has_forbidden_link("saat 3.45 te", [])
    assert not has_forbidden_link("", [])
    assert not has_forbidden_link("[emote:1:site.com]", [])


def test_allowed_domains():
    allowed = ["youtube.com"]
    assert not has_forbidden_link("https://www.youtube.com/watch?v=1", allowed)
    assert not has_forbidden_link("m.youtube.com/x", allowed)
    assert has_forbidden_link("fakeyoutube.com", allowed)
    assert has_forbidden_link("youtube.com.evil.io", allowed)


def test_find_links_multiple():
    assert len(find_links("a.com ve b.net")) == 2
