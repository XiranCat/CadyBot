"""gui.py testleri: pencere açmadan yapısal kontroller (Tkinter yoksa atlanır)."""

import ast
import gc
import inspect
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("tkinter")

from src import gui


def test_every_self_method_used_by_window_exists():
    """SettingsWindow içinde self.xxx(...) diye çağrılan veya düğmeye verilen her fonksiyon sınıfta olmalı.

    Bir fonksiyon yanlışlıkla sınıfın ortasına konursa altındaki metotlar sınıftan düşer (gerçek bug, 2026-12-12).
    """
    tree = ast.parse(inspect.getsource(gui.SettingsWindow))
    used = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "self"
        and node.attr.startswith("_")
        and not node.attr.startswith("__")
    }
    # Sadece metot olması gerekenler: _build_, _save, _add, _remove, _open, _report, _fill, _clear, _tick, _refresh
    prefixes = ("_build_", "_save", "_add_", "_remove_", "_open_", "_report_", "_fill_", "_clear_", "_tick",
                "_refresh_", "_ask_")
    methods = {name for name in used if name.startswith(prefixes)}
    assert methods, "hiç metot bulunamadı; test yanlış kurulmuş"
    missing = sorted(name for name in methods if not callable(getattr(gui.SettingsWindow, name, None)))
    assert missing == []


def test_build_methods_belong_to_class():
    for name in ("_build_status_tab", "_build_word_tab", "_build_link_tab", "_build_command_tab", "_build_custom_tab"):
        assert callable(getattr(gui.SettingsWindow, name, None)), name


def test_issue_url_short_input():
    url = gui.build_issue_url(["bir olay"])
    assert len(url) <= gui.MAX_ISSUE_URL
    body = parse_qs(urlparse(url).query)["body"][0]
    assert "bir olay" in body


def test_issue_url_drops_old_lines_when_too_long():
    lines = [f"{i}. olay: çğışöü ÇĞİŞÖÜ " * 10 for i in range(200)]
    url = gui.build_issue_url(lines)
    assert len(url) <= gui.MAX_ISSUE_URL
    body = parse_qs(urlparse(url).query)["body"][0]
    assert "199. olay" in body  # en yeni satır kalır
    assert "```\n0. olay" not in body and "\n0. olay" not in body  # en eski satır atılır


def test_issue_url_single_huge_line_and_empty():
    assert len(gui.build_issue_url(["ş" * 50_000])) <= gui.MAX_ISSUE_URL
    assert "(olay yok)" in parse_qs(urlparse(gui.build_issue_url([])).query)["body"][0]


# ---------- Süreler ----------


@pytest.mark.parametrize(
    "text, minutes",
    [("1 dk", 1), ("5", 5), ("45", 45), ("45dk", 45), ("6 saat", 360), ("1 gün", 1440), ("1 GÜN", 1440),
     ("2 gun", 2880), ("7 gün", 10080), ("  30 dakika ", 30)],
)
def test_parse_duration_valid(text, minutes):
    assert gui.parse_duration(text) == minutes


@pytest.mark.parametrize("text", ["", "0", "0 dk", "10081", "8 gün", "abc", "5 hafta", "-5", "1.5 saat", "٥", "5 5"])
def test_parse_duration_invalid(text):
    """Kick sınırı 1-10080 dakika; dışı ve anlaşılmayan yazılar reddedilir."""
    assert gui.parse_duration(text) is None


def test_presets_round_trip_and_within_kick_limit():
    for minutes, label in zip(gui.TIMEOUT_PRESETS, gui.TIMEOUT_CHOICES, strict=True):
        assert 1 <= minutes <= gui.MAX_TIMEOUT_MINUTES
        assert gui.parse_duration(label) == minutes
    assert gui.duration_text(1440) == "1 gün"
    assert gui.duration_text(360) == "6 saat"
    assert gui.duration_text(90) == "90 dk"


def test_penalty_text():
    assert gui.penalty_text(None) == "Sadece sil"  # bozuk/eksik ceza: bot da sadece siler
    assert gui.penalty_text({"type": "timeout", "minutes": 1440}) == "Timeout 1 gün"
    assert gui.penalty_text({"type": "ban"}) == "Kalıcı ban"


# ---------- Gerçek pencere (gizli) ----------


@pytest.fixture
def window(tmp_path, monkeypatch):
    import threading
    import tkinter as tk

    from src.bot import ActivityLog
    from src.config import Config
    from src.database import Database
    from src.main import open_local_store
    from src.webhook import Runtime

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("Ekran yok, pencere açılamıyor")
    root.withdraw()
    shown = []
    for name in ("showwarning", "showinfo", "showerror"):
        monkeypatch.setattr(gui.messagebox, name, lambda *a, _n=name, **k: shown.append((_n, a)))
    db = Database(tmp_path / "gui.db")
    store = open_local_store(db)
    config = Config("id", "secret", "botum", "kanal", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path)
    stop = threading.Event()
    alive = threading.Thread(target=stop.wait, daemon=True)
    alive.start()
    w = gui.SettingsWindow(root, config, store, ActivityLog(), Runtime(), alive)
    w.shown = shown
    root.update()
    yield w
    stop.set()
    root.destroy()
    db.close()
    # Tkinter değişkenleri burada (ana iş parçacığında) silinsin; yoksa sonradan başka bir testin
    # arka plan iş parçacığında silinirler ve her biri ~1 sn bekleyip hata verir.
    w.__dict__.clear()
    gc.collect()


def words(w):
    return w.store.get()["word_filter"]["words"]


def add(w, word):
    w.new_word.set(word)
    w._add_word()
    w.root.update()


ONLY_DELETE = {"word": "elma", "penalty": {"type": "none"}}


def test_no_default_penalty_row(window):
    assert not hasattr(window, "default_penalty")
    assert not hasattr(window, "_save_default_penalty")
    assert "default_penalty" not in window.store.get()["word_filter"]


def test_no_exempt_mods_checkbox(window):
    # G12: "Moderatörler filtreden muaf" kutusu kalktı
    assert not hasattr(window, "word_exempt")
    assert "exempt_mods" not in window.store.get()["word_filter"]


def test_new_word_picker_preselects_only_delete(window):
    assert window.new_word_penalty.kind.get() == "Sadece sil"
    assert window.new_word_penalty.get() == {"type": "none"}


def test_new_word_with_timeout_from_add_row(window):
    window.new_word_penalty.kind.set("Timeout")
    window.new_word_penalty.minutes.set("6 saat")
    add(window, "armut")
    assert words(window) == [{"word": "armut", "penalty": {"type": "timeout", "minutes": 360}}]


def test_new_word_invalid_duration_not_added(window):
    window.new_word_penalty.kind.set("Timeout")
    window.new_word_penalty.minutes.set("99999")
    add(window, "armut")
    assert words(window) == []
    assert window.shown[-1][0] == "showwarning"
    assert window.new_word.get() == "armut"  # yazdığı kelime kaybolmadı


def test_new_word_uses_only_delete_and_list_shows_it(window):
    add(window, "elma")
    assert words(window) == [ONLY_DELETE]
    window._refresh_from_store(force=True)
    rows = [window.word_tree.item(i, "values") for i in window.word_tree.get_children()]
    assert rows == [("elma", "Sadece sil")]


def open_editor(w, word):
    """Ceza hücresine tıklamanın yaptığını yapar (testte açılır liste kendiliğinden açılmaz)."""
    return w._open_penalty_editor(word, auto_open=False)


def focus_on(editor, widget):
    """Gizli pencerede gerçek odak olmadığı için "odak nerede" cevabını testte biz veriyoruz."""
    editor._focused_path = lambda: str(widget) if widget is not None else ""


def choose(editor, kind):
    editor.kind.set(editor.labels[kind])
    editor._on_kind_selected()
    editor.update()


def test_editor_opens_on_cell_with_current_penalty(window):
    add(window, "elma")
    editor = open_editor(window, "ELMA")  # büyük/küçük harf fark etmez
    assert editor.winfo_manager() == "place"  # hücrenin üstüne yerleşti, ayrı pencere değil
    assert editor.master is window.word_tree
    assert editor.kind.get() == "Sadece sil"
    assert list(editor.combo.cget("values")) == ["Sadece sil", "Timeout", "Kalıcı ban"]  # "Varsayılan" yok
    assert editor.duration.winfo_manager() == ""  # süre sadece Timeout seçilince görünür


def test_timeout_shows_duration_then_saves_one_day(window):
    add(window, "elma")
    editor = open_editor(window, "elma")
    choose(editor, "timeout")
    assert editor.duration.winfo_manager() == "pack"  # yanında süre listesi çıktı
    assert words(window) == [ONLY_DELETE]  # süre seçilmeden kaydedilmez
    editor.minutes.set("1 gün")
    editor.duration.event_generate("<<ComboboxSelected>>")
    assert words(window) == [{"word": "elma", "penalty": {"type": "timeout", "minutes": 1440}}]
    assert editor.closed and not editor.winfo_exists()
    assert window._penalty_editor is None


def test_ban_saves_immediately_and_reopens_with_it(window):
    add(window, "elma")
    choose(open_editor(window, "elma"), "ban")
    assert words(window)[0]["penalty"] == {"type": "ban"}
    editor = open_editor(window, "elma")
    assert editor.kind.get() == "Kalıcı ban"
    choose(editor, "none")
    assert words(window) == [ONLY_DELETE]


def test_existing_timeout_opens_with_duration_visible(window):
    add(window, "elma")
    editor = open_editor(window, "elma")
    choose(editor, "timeout")
    editor.minutes.set("6 saat")
    editor.commit()
    editor = open_editor(window, "elma")
    assert editor.kind.get() == "Timeout"
    assert editor.duration.winfo_manager() == "pack"
    assert editor.minutes.get() == "6 saat"


@pytest.mark.parametrize("bad", ["0", "8 gün", "abc", ""])
def test_invalid_duration_keeps_editor_open(window, bad):
    add(window, "elma")
    editor = open_editor(window, "elma")
    choose(editor, "timeout")
    editor.minutes.set(bad)
    editor.commit()
    assert window.shown and window.shown[-1][0] == "showwarning"
    assert words(window) == [ONLY_DELETE]
    assert not editor.closed  # düzeltebilir
    focus_on(editor, editor.duration)  # odak süre kutusuna geri verildi: açık kalır
    editor._close_if_focus_left()
    assert not editor.closed
    focus_on(editor, window.word_tree)  # sonra başka yere tıklarsa vazgeçer
    editor._close_if_focus_left()
    assert editor.closed


def test_warning_does_not_close_editor(window, monkeypatch):
    """Uyarı kutusu açılınca odak ona geçer; bu, seçiciyi kapatmamalı."""
    add(window, "elma")
    editor = open_editor(window, "elma")
    choose(editor, "timeout")
    editor.minutes.set("0")
    focus_on(editor, None)  # uyarı kutusu odakta

    def warning_with_focus_loss(*_a, **_k):
        editor._close_if_focus_left()  # uyarı açıkken gecikmeli odak kontrolü çalıştı

    monkeypatch.setattr(gui.messagebox, "showwarning", warning_with_focus_loss)
    editor.commit()
    assert not editor.closed


def test_escape_cancels(window):
    add(window, "elma")
    version = window.store.version
    editor = open_editor(window, "elma")
    editor.kind.set(editor.labels["ban"])  # seçildi ama onaylanmadı
    editor.cancel()
    assert window.store.version == version and words(window) == [ONLY_DELETE]
    assert window._penalty_editor is None


def test_focus_leaving_cancels(window):
    add(window, "elma")
    editor = open_editor(window, "elma")
    focus_on(editor, editor.combo)
    editor._close_if_focus_left()
    assert not editor.closed  # odak seçicideyken açık kalır
    editor._focused_path = lambda: str(editor.combo) + ".popdown.f.l"
    editor._close_if_focus_left()
    assert not editor.closed  # açılır listesi de seçicinin parçası
    focus_on(editor, window.word_tree)
    editor._close_if_focus_left()
    assert editor.closed and words(window) == [ONLY_DELETE]


def test_only_one_editor_at_a_time(window):
    add(window, "elma")
    add(window, "armut")
    first = open_editor(window, "elma")
    second = open_editor(window, "armut")
    assert first.closed and not second.closed and window._penalty_editor is second


def test_outside_change_closes_editor(window):
    add(window, "elma")
    editor = open_editor(window, "elma")
    window.store.update(lambda s: s["word_filter"].update(enabled=False))  # chat komutu gibi
    window._refresh_from_store()
    assert editor.closed


def test_word_removed_meanwhile(window):
    add(window, "elma")
    editor = open_editor(window, "elma")
    window.store.update(lambda s: s["word_filter"].update(words=[]))  # chat'ten !kelimesil gibi
    choose(editor, "ban")
    assert words(window) == []
    assert window.shown[-1][0] == "showinfo"


def test_readding_word_keeps_its_penalty(window):
    add(window, "elma")
    choose(open_editor(window, "elma"), "ban")
    add(window, "  Elma ")
    assert words(window) == [{"word": "elma", "penalty": {"type": "ban"}}]


def test_unknown_word_opens_nothing(window):
    assert open_editor(window, "yok") is None


def test_old_format_shows_migrated_penalty(window):
    # Eski kayıt: cezasız kelime + kanalın varsayılan cezası 1 gün timeout
    old = {"word_filter": {"default_penalty": {"type": "timeout", "minutes": 1440}, "words": [{"word": "elma"}]}}
    window.store.save(old, expected_version=window.store.version)
    window._refresh_from_store(force=True)
    rows = [window.word_tree.item(i, "values") for i in window.word_tree.get_children()]
    assert rows == [("elma", "Timeout 1 gün")]
    editor = open_editor(window, "elma")
    assert editor.kind.get() == "Timeout" and editor.minutes.get() == "1 gün"
