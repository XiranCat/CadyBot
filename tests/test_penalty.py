"""G7: varsayılan ceza kalktı, her kelimenin kendi cezası var. Geçiş, komut ve filtre testleri."""

import pytest

from src.commands import ADD_WORD_USAGE, parse_add_word_args
from src.database import Database
from src.moderation import check_filters
from src.settings_store import DEFAULT_SETTINGS, SettingsStore, validate_settings
from tests.test_bot import make_bot, payload, run

BAN = {"type": "ban"}
ONLY_DELETE = {"type": "none"}
MOD = dict(user_id=2, username="mod", badges=["moderator"])


def timeout(minutes):
    return {"type": "timeout", "minutes": minutes}


# ----- Geçiş (eski biçim -> yeni biçim) -----


def test_default_settings_have_no_default_penalty():
    assert "default_penalty" not in DEFAULT_SETTINGS["word_filter"]
    assert "default_penalty" not in validate_settings({})["word_filter"]


def test_old_format_words_get_channel_default_penalty():
    old = {
        "word_filter": {
            "default_penalty": timeout(30),
            "words": [
                "düz yazı",
                {"word": "cezasız"},
                {"word": "banlı", "penalty": BAN},
                {"word": "bozuk", "penalty": 5},
            ],
        }
    }
    wf = validate_settings(old)["word_filter"]
    assert "default_penalty" not in wf
    assert wf["words"] == [
        {"word": "düz yazı", "penalty": timeout(30)},
        {"word": "cezasız", "penalty": timeout(30)},
        {"word": "banlı", "penalty": BAN},  # kendi cezası korunur
        {"word": "bozuk", "penalty": timeout(30)},  # bozuk ceza da eski varsayılanı alır (eskiden de öyleydi)
    ]


@pytest.mark.parametrize(
    ("old_default", "expected"),
    [
        (ONLY_DELETE, ONLY_DELETE),
        (BAN, BAN),
        (timeout(99999), timeout(10080)),  # sınırın üstü kırpılır (eski kural)
        ("bozuk", timeout(5)),  # eski varsayılan bozuksa eskiden kullanılan 5 dk
        (None, timeout(5)),
    ],
)
def test_old_default_values(old_default, expected):
    old = {"word_filter": {"default_penalty": old_default, "words": [{"word": "x"}]}}
    assert validate_settings(old)["word_filter"]["words"] == [{"word": "x", "penalty": expected}]


def test_new_format_word_without_penalty_only_deletes():
    s = validate_settings({"word_filter": {"words": [{"word": "x"}]}})
    assert s["word_filter"]["words"] == [{"word": "x", "penalty": ONLY_DELETE}]


def test_validate_is_stable():
    once = validate_settings({"word_filter": {"default_penalty": BAN, "words": ["x"]}})
    assert validate_settings(once) == once  # yeni biçim tekrar okununca değişmez


def test_migration_through_database_per_channel(tmp_path):
    db = Database(tmp_path / "g7.db")
    try:
        db.add_channel(1, "eski_a")
        db.add_channel(2, "eski_b")
        # Veritabanına doğrudan eski biçim yazılmış iki kanal, farklı varsayılan cezalarla
        db.save_settings(1, {"word_filter": {"default_penalty": BAN, "words": [{"word": "kötü"}]}}, 0)
        db.save_settings(2, {"word_filter": {"default_penalty": timeout(10), "words": [{"word": "kötü"}]}}, 0)
        store_a, store_b = SettingsStore(db, 1), SettingsStore(db, 2)
        assert store_a.get()["word_filter"]["words"] == [{"word": "kötü", "penalty": BAN}]
        assert store_b.get()["word_filter"]["words"] == [{"word": "kötü", "penalty": timeout(10)}]
        assert store_a.version == 1  # sadece okumak sürümü değiştirmez

        store_a.update(lambda s: s.update(chat_replies=False))  # bir sonraki kayıt yeni biçimde yazar
        raw, version = db.load_settings(1)
        assert version == 2
        assert "default_penalty" not in raw["word_filter"]
        assert raw["word_filter"]["words"] == [{"word": "kötü", "penalty": BAN}]
        raw_b, _ = db.load_settings(2)
        assert "default_penalty" in raw_b["word_filter"]  # B'ye dokunulmadı
    finally:
        db.close()


def test_filter_uses_each_words_own_penalty():
    s = validate_settings({"word_filter": {"words": [{"word": "a", "penalty": BAN}, {"word": "b"}]}})
    assert check_filters(s, "a", is_mod=False, is_broadcaster=False) == (BAN, "Yasaklı kelime")
    assert check_filters(s, "b", is_mod=False, is_broadcaster=False) == (ONLY_DELETE, "Yasaklı kelime")
    # Doğrulanmamış (bozuk) ayar gelse bile çökmez, sadece siler
    raw = {"word_filter": {"enabled": True, "words": [{"word": "c", "penalty": "ban"}]}}
    assert check_filters(raw, "c", is_mod=False, is_broadcaster=False) == (ONLY_DELETE, "Yasaklı kelime")


# ----- !kelimeekle ayrıştırma -----


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["kötü", "sil"], ("kötü", ONLY_DELETE)),
        (["kötü", "ban"], ("kötü", BAN)),
        (["kötü", "BAN"], ("kötü", BAN)),
        (["kötü", "timeout", "30"], ("kötü", timeout(30))),
        (["kötü", "Timeout", "1"], ("kötü", timeout(1))),
        (["kötü", "timeout", "10080"], ("kötü", timeout(10080))),
        (["çok", "kötü", "söz", "ban"], ("çok kötü söz", BAN)),
        (["ban", "ban"], ("ban", BAN)),  # kelimenin kendisi "ban" olabilir
        (["timeout", "timeout", "5"], ("timeout", timeout(5))),
    ],
)
def test_parse_add_word_valid(args, expected):
    assert parse_add_word_args(args) == expected


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["kötü"],  # ceza yok
        ["sil"],  # kelime yok
        ["kötü", "timeout"],  # süre yok
        ["timeout", "5"],  # kelime yok
        ["kötü", "timeout", "0"],
        ["kötü", "timeout", "10081"],
        ["kötü", "timeout", "99999999999999999999"],
        ["kötü", "timeout", "abc"],
        ["kötü", "timeout", "-5"],
        ["kötü", "timeout", "٣"],  # Arapça rakam: isdigit() True der ama kabul etmeyiz
        ["kötü", "10"],  # eski biçim
        ["kötü", "yok"],  # eski biçim
        ["kötü", "kick"],
    ],
)
def test_parse_add_word_invalid(args):
    assert parse_add_word_args(args) is None


# ----- !kelimeekle chat komutu -----


def chats(api):
    return [c[1] for c in api.calls if c[0] == "chat"]


def test_chat_add_word_with_timeout(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("!kelimeekle kötü timeout 30", **MOD)))
    assert bot.settings.get()["word_filter"]["words"] == [{"word": "kötü", "penalty": timeout(30)}]
    assert chats(api) == ["Kelime eklendi (ceza: 30 dk timeout)."]


def test_chat_command_name_is_case_insensitive(tmp_path):
    bot, _api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("!kelimeEkle kötü sil", **MOD)))
    assert bot.settings.get()["word_filter"]["words"] == [{"word": "kötü", "penalty": ONLY_DELETE}]


@pytest.mark.parametrize("text", ["!kelimeekle", "!kelimeekle kötü", "!kelimeekle kötü timeout", "!kelimeekle kötü 10"])
def test_chat_missing_or_bad_penalty_shows_usage(tmp_path, text):
    bot, api = make_bot(tmp_path)
    version = bot.settings.version
    run(bot.handle_chat_event(payload(text, **MOD)))
    assert bot.settings.get()["word_filter"]["words"] == []
    assert bot.settings.version == version  # hiç kayıt yapılmadı
    assert chats(api) == [ADD_WORD_USAGE]
    assert ADD_WORD_USAGE == "Kullanım: !kelimeekle kelime sil|ban|timeout dakika"


def test_chat_existing_word_penalty_updated(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("!kelimeekle kötü sil", **MOD)))
    run(bot.handle_chat_event(payload("!kelimeekle KÖTÜ ban", **MOD)))
    assert bot.settings.get()["word_filter"]["words"] == [{"word": "kötü", "penalty": BAN}]
    assert chats(api)[-1] == "Kelime zaten listede, cezası güncellendi (ceza: kalıcı ban)."


def test_chat_non_mod_cannot_add(tmp_path):
    bot, api = make_bot(tmp_path)
    run(bot.handle_chat_event(payload("!kelimeekle kötü ban")))
    assert bot.settings.get()["word_filter"]["words"] == []
    assert api.calls == []
