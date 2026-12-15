"""Ayar penceresi (Tkinter). Python ile birlikte gelir, ayrıca kurulum gerekmez.

Penceredeki her değişiklik hemen veritabanına kaydedilir ve bot onu
yeniden başlatmadan kullanır. Chat'ten !kelimeekle gibi komutlarla yapılan
değişiklikler de birkaç saniye içinde pencerede görünür.
"""

from __future__ import annotations

import platform
import re
import threading
import tkinter as tk
import webbrowser
from collections.abc import Callable
from tkinter import messagebox, ttk
from typing import Any
from urllib.parse import urlencode

from .bot import ActivityLog
from .config import APP_NAME, APP_VERSION, GITHUB_REPO, Config
from .database import DatabaseError
from .settings_store import BUILTIN_COMMANDS, MAX_TIMEOUT_MINUTES, SettingsStore
from .webhook import Runtime

PENALTY_LABELS = {"none": "Sadece sil", "timeout": "Timeout", "ban": "Kalıcı ban"}
LABEL_TO_PENALTY = {v: k for k, v in PENALTY_LABELS.items()}

# Kick'in izin verdiği timeout süresi 1 dakika ile 10080 dakika (7 gün) arası. Daha uzunu için kalıcı ban.
TIMEOUT_PRESETS = (1, 5, 10, 30, 60, 360, 1440, 4320, 10080)
DURATION_UNITS = {"dk": 1, "dakika": 1, "saat": 60, "sa": 60, "gün": 1440, "gun": 1440}
INVALID_DURATION_TEXT = (
    "Süre 1 dakika ile 7 gün arasında olmalı (ör. 5 dk, 45, 6 saat, 1 gün).\n"
    "Daha uzun bir ceza için \"Kalıcı ban\" seç."
)

COMMAND_HELP = {
    "ban": "!ban kişi [sebep]  →  kalıcı ban",
    "timeout": "!timeout kişi dakika [sebep]  →  süreli susturma",
    "unban": "!unban kişi  →  ban veya timeout kaldır",
    "kelimeekle": "!kelimeekle kelime sil|ban|timeout dakika  →  yasaklı listeye ekle",
    "kelimesil": "!kelimesil kelime  →  yasaklı listeden çıkar",
    "temizle": "!temizle kişi  →  kişinin son mesajlarını sil",
}


def duration_text(minutes: int) -> str:
    """Dakikayı okunur yazar: 1440 -> "1 gün", 360 -> "6 saat", 45 -> "45 dk"."""
    if minutes % 1440 == 0:
        return f"{minutes // 1440} gün"
    if minutes % 60 == 0:
        return f"{minutes // 60} saat"
    return f"{minutes} dk"


TIMEOUT_CHOICES = [duration_text(m) for m in TIMEOUT_PRESETS]


def parse_duration(text: str) -> int | None:
    """Süre yazısını dakikaya çevirir ("1 gün", "6 saat", "30 dk", "45"). Geçersizse veya sınır dışıysa None."""
    match = re.fullmatch(r"([0-9]{1,6})\s*([^\s0-9]*)", text.strip().casefold())
    if not match:
        return None
    factor = DURATION_UNITS.get(match.group(2) or "dk")
    if factor is None:
        return None
    minutes = int(match.group(1)) * factor
    return minutes if 1 <= minutes <= MAX_TIMEOUT_MINUTES else None


def penalty_text(penalty: dict[str, Any] | None) -> str:
    """Cezanın okunur hali. Ceza yoksa veya bozuksa "Sadece sil" (bot da öyle davranır)."""
    if not isinstance(penalty, dict) or not penalty:
        return PENALTY_LABELS["none"]
    if penalty.get("type") == "timeout":
        minutes = penalty.get("minutes")
        if isinstance(minutes, int) and not isinstance(minutes, bool) and minutes >= 1:
            return f"Timeout {duration_text(minutes)}"
        return "Timeout"
    return PENALTY_LABELS.get(penalty.get("type", "none"), "Sadece sil")


class PenaltyPicker(ttk.Frame):
    """Ceza seçici: [Sadece sil / Timeout / Kalıcı ban] + dakika kutusu."""

    def __init__(self, parent: tk.Misc, on_change: Callable[[], None] | None = None) -> None:
        super().__init__(parent)
        self.on_change = on_change
        self.kind = tk.StringVar(value=PENALTY_LABELS["timeout"])
        self.minutes = tk.StringVar(value=duration_text(5))
        self.combo = ttk.Combobox(
            self, textvariable=self.kind, values=list(PENALTY_LABELS.values()), state="readonly", width=12
        )
        self.combo.pack(side="left")
        # Süre: listeden seçilir veya yazılır ("45", "6 saat", "2 gün")
        self.duration = ttk.Combobox(self, textvariable=self.minutes, values=TIMEOUT_CHOICES, width=9)
        self.duration.pack(side="left", padx=(6, 0))
        self.combo.bind("<<ComboboxSelected>>", lambda _e: self._changed())
        self.duration.bind("<<ComboboxSelected>>", lambda _e: self._changed())
        self.duration.bind("<FocusOut>", lambda _e: self._changed())
        self.duration.bind("<Return>", lambda _e: self._changed())
        self._update_duration_state()

    def _update_duration_state(self) -> None:
        is_timeout = LABEL_TO_PENALTY.get(self.kind.get()) == "timeout"
        self.duration.configure(state="normal" if is_timeout else "disabled")

    def _changed(self) -> None:
        self._update_duration_state()
        if self.on_change:
            self.on_change()

    def get(self) -> dict[str, Any] | None:
        """Seçili ceza. Timeout süresi geçersizse None (çağıran uyarır, kaydetmez)."""
        kind = LABEL_TO_PENALTY.get(self.kind.get(), "none")
        if kind != "timeout":
            return {"type": kind}
        minutes = parse_duration(self.minutes.get())
        if minutes is None:
            return None
        self.minutes.set(duration_text(minutes))
        return {"type": "timeout", "minutes": minutes}

    def is_editing(self) -> bool:
        """Kullanıcı şu an süre kutusuna yazıyor mu?"""
        try:
            return self.focus_get() is self.duration
        except (KeyError, tk.TclError):
            return False

    def set(self, penalty: dict[str, Any]) -> None:
        if self.is_editing():
            return  # Yazdığı değeri ezmeyelim; kutudan çıkınca kaydedilecek
        self.kind.set(PENALTY_LABELS.get(penalty.get("type", "none"), "Sadece sil"))
        minutes = penalty.get("minutes")
        if penalty.get("type") == "timeout" and isinstance(minutes, int) and minutes >= 1:
            self.minutes.set(duration_text(minutes))
        self._update_duration_state()


class InlinePenaltyEditor(ttk.Frame):
    """Kelime listesinde Ceza hücresinin üstünde açılan seçici: [ceza türü ▾] [süre ▾ (sadece Timeout)].

    Sadece sil / Kalıcı ban seçilince hemen kaydeder. Timeout seçilince yanında süre listesi
    açılır; süre seçilince veya Enter'a basılınca kaydeder. Esc veya başka yere tıklamak vazgeçer.
    """

    def __init__(
        self,
        tree: ttk.Treeview,
        word: str,
        current: dict[str, Any] | None,
        on_save: Callable[[dict[str, Any]], None],
        on_close: Callable[[], None],
    ) -> None:
        super().__init__(tree)
        self.on_save = on_save
        self.on_close = on_close
        self.closed = False
        self._warning_open = False  # Uyarı kutusu açıkken odak kaybı "vazgeç" sayılmasın
        self.labels = dict(PENALTY_LABELS)
        self.label_to_kind = {v: k for k, v in self.labels.items()}

        current_type = current.get("type") if isinstance(current, dict) else None
        kind = current_type if current_type in ("none", "timeout", "ban") else "none"
        minutes = current.get("minutes") if current_type == "timeout" else None
        self.kind = tk.StringVar(value=self.labels[kind])
        self.minutes = tk.StringVar(value=duration_text(minutes if isinstance(minutes, int) and minutes >= 1 else 5))

        self.combo = ttk.Combobox(
            self, textvariable=self.kind, values=list(self.labels.values()), state="readonly",
            width=max(len(v) for v in self.labels.values()) + 1,
        )
        self.combo.pack(side="left")
        self.duration = ttk.Combobox(self, textvariable=self.minutes, values=TIMEOUT_CHOICES, width=8)

        self.combo.bind("<<ComboboxSelected>>", lambda _e: self._on_kind_selected())
        self.duration.bind("<<ComboboxSelected>>", lambda _e: self.commit())
        self.duration.bind("<Return>", lambda _e: self.commit())
        for widget in (self.combo, self.duration):
            widget.bind("<Escape>", lambda _e: self.cancel())
            widget.bind("<FocusOut>", lambda _e: self.after(150, self._close_if_focus_left))
        if kind == "timeout":
            self.duration.pack(side="left", padx=(4, 0))

    def open_list(self, widget: ttk.Combobox | None = None) -> None:
        """Açılır listeyi kendiliğinden açar (kullanıcı ayrıca oka tıklamasın)."""
        widget = widget or self.combo
        widget.focus_set()
        try:
            self.tk.call("ttk::combobox::Post", str(widget))
        except tk.TclError:
            pass  # Liste açılamazsa kullanıcı oka tıklayabilir

    def selected_kind(self) -> str:
        return self.label_to_kind.get(self.kind.get(), "none")

    def _on_kind_selected(self) -> None:
        if self.selected_kind() == "timeout":
            self.duration.pack(side="left", padx=(4, 0))
            self.after_idle(lambda: None if self.closed else self.open_list(self.duration))
        else:
            self.commit()

    def commit(self) -> None:
        kind = self.selected_kind()
        penalty: dict[str, Any]
        if kind == "timeout":
            minutes = parse_duration(self.minutes.get())
            if minutes is None:
                self._warning_open = True
                try:
                    messagebox.showwarning("Geçersiz süre", INVALID_DURATION_TEXT)
                finally:
                    self._warning_open = False
                if not self.closed:
                    self.duration.focus_set()
                return  # Seçici açık kalır, düzeltebilir
            penalty = {"type": "timeout", "minutes": minutes}
        else:
            penalty = {"type": kind}
        self.close()
        self.on_save(penalty)

    def cancel(self) -> None:
        self.close()

    def _close_if_focus_left(self) -> None:
        """Odak seçiciden (ve açılır listelerinden) çıktıysa vazgeç."""
        if self.closed or self._warning_open:
            return
        if not self._focused_path().startswith(str(self)):
            self.cancel()

    def _focused_path(self) -> str:
        """Klavye odağındaki pencere parçasının yolu (açılır listeler de seçicinin altında sayılır)."""
        try:
            return str(self.tk.call("focus"))
        except tk.TclError:
            return ""

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.destroy()
        self.on_close()


class SettingsWindow:
    def __init__(
        self,
        root: tk.Tk,
        config: Config,
        store: SettingsStore,
        activity_log: ActivityLog,
        runtime: Runtime,
        server_thread: threading.Thread,
    ) -> None:
        self.root = root
        self.config = config
        self.store = store
        self.activity_log = activity_log
        self.runtime = runtime
        self.server_thread = server_thread
        self._seen_version = -1
        self._seen_log = -1
        self._penalty_editor: InlinePenaltyEditor | None = None  # Açık ceza seçicisi (aynı anda tek)

        root.title(f"{APP_NAME} {APP_VERSION} - Ayarlar")
        root.geometry("820x600")
        root.minsize(700, 500)

        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True, padx=8, pady=8)
        self._build_status_tab(notebook)
        self._build_word_tab(notebook)
        self._build_link_tab(notebook)
        self._build_command_tab(notebook)
        self._build_custom_tab(notebook)

        self._refresh_from_store(force=True)
        self._tick()

    # ---------- Genel ----------
    def _save(self, change: Callable[[dict[str, Any]], Any]) -> Any:
        try:
            return self.store.update(change)
        except (OSError, DatabaseError) as exc:
            messagebox.showerror("Kaydedilemedi", f"Ayarlar kaydedilemedi:\n{exc}")
            return None

    def _tick(self) -> None:
        """Her saniye durumu, günlüğü ve (değiştiyse) ayarları yeniler."""
        bot = self.runtime.bot
        if not self.server_thread.is_alive():
            status = f"Sunucu çalışmıyor. {self.config.port} portu başka bir program tarafından kullanılıyor olabilir."
        elif bot is None:
            status = "Başlatılıyor..."
        else:
            status = bot.status
        self.status_var.set(status)

        counter, lines = self.activity_log.snapshot()
        if counter != self._seen_log:
            self._seen_log = counter
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.insert("end", "\n".join(lines))
            self.log_text.see("end")
            self.log_text.configure(state="disabled")

        self._refresh_from_store()
        self.root.after(1000, self._tick)

    def _refresh_from_store(self, force: bool = False) -> None:
        settings = self.store.get()  # Dosya dışarıdan değiştiyse burada yeniden okunur
        if not force and self.store.version == self._seen_version:
            return
        self._seen_version = self.store.version
        self._close_penalty_editor()  # Liste yeniden çizilecek; açık seçici eski satırın üstünde kalmasın

        wf = settings["word_filter"]
        self.word_enabled.set(wf["enabled"])
        self.word_tree.delete(*self.word_tree.get_children())
        for entry in wf["words"]:
            self.word_tree.insert("", "end", values=(entry["word"], penalty_text(entry.get("penalty"))))

        lf = settings["link_filter"]
        self.link_enabled.set(lf["enabled"])
        self.link_penalty.set(lf["penalty"])
        self.domain_list.delete(0, "end")
        for domain in lf["allowed_domains"]:
            self.domain_list.insert("end", domain)

        for name, var in self.command_vars.items():
            var.set(settings["commands"].get(name, True))
        self.replies_var.set(settings["chat_replies"])

        self.custom_tree.delete(*self.custom_tree.get_children())
        for c in settings["custom_commands"]:
            self.custom_tree.insert(
                "",
                "end",
                iid=c["name"],
                values=(
                    "!" + c["name"],
                    c["response"],
                    f"{c['cooldown_seconds']} sn",
                    "Evet" if c["mod_only"] else "Hayır",
                    "Açık" if c["enabled"] else "Kapalı",
                ),
            )

    # ---------- Durum sekmesi ----------
    def _build_status_tab(self, notebook: ttk.Notebook) -> None:
        tab = ttk.Frame(notebook, padding=10)
        notebook.add(tab, text="Durum")
        self.status_var = tk.StringVar()
        ttk.Label(tab, textvariable=self.status_var, font=("TkDefaultFont", 11, "bold")).pack(anchor="w")
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=8)
        ttk.Button(row, text="Bot hesabıyla giriş yap", command=self._open_login).pack(side="left")
        ttk.Label(row, text=f"Kanal: {self.config.channel_slug}   Bot: {self.config.bot_username}").pack(
            side="left", padx=12
        )
        ttk.Button(row, text="Sorun bildir", command=self._report_issue).pack(side="right")

        ttk.Label(tab, text="Son olaylar:").pack(anchor="w")
        frame = ttk.Frame(tab)
        frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(frame, height=20, state="disabled", wrap="word")
        scroll = ttk.Scrollbar(frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

    def _open_login(self) -> None:
        webbrowser.open(self.config.login_url)

    def _report_issue(self) -> None:
        """GitHub'da hazır doldurulmuş bir sorun sayfası açar. Kullanıcı göndermeden önce okuyup düzenler."""
        _, lines = self.activity_log.snapshot()
        webbrowser.open(build_issue_url(lines[-15:]))

    # ---------- Kelime filtresi sekmesi ----------
    def _build_word_tab(self, notebook: ttk.Notebook) -> None:
        tab = ttk.Frame(notebook, padding=10)
        notebook.add(tab, text="Yasaklı Kelimeler")

        self.word_enabled = tk.BooleanVar()
        ttk.Checkbutton(
            tab, text="Kelime filtresi açık", variable=self.word_enabled,
            command=lambda: self._save(lambda s: s["word_filter"].update(enabled=self.word_enabled.get())),
        ).pack(anchor="w")
        ttk.Label(tab, text="Moderatörler ve yayıncı filtrelere takılmaz.", foreground="gray").pack(anchor="w")

        self.word_tree = ttk.Treeview(tab, columns=("word", "penalty"), show="headings", height=12)
        self.word_tree.heading("word", text="Kelime")
        self.word_tree.heading("penalty", text="Ceza")
        self.word_tree.column("penalty", width=240, anchor="center")
        self.word_tree.pack(fill="both", expand=True, pady=6)
        # Ceza sütununa tek tık veya satıra çift tık: ceza penceresi
        self.word_tree.bind("<ButtonRelease-1>", lambda e: self._on_word_click(e, any_column=False))
        self.word_tree.bind("<Double-1>", lambda e: self._on_word_click(e, any_column=True))
        # Liste kayarsa veya boyutu değişirse seçici yanlış satırda kalmasın
        for sequence in ("<MouseWheel>", "<Configure>", "<KeyPress-Up>", "<KeyPress-Down>"):
            self.word_tree.bind(sequence, lambda _e: self._close_penalty_editor(), add="+")
        ttk.Label(
            tab, text="Cezayı değiştirmek için kelimenin Ceza hücresine tıkla.", foreground="gray"
        ).pack(anchor="w")

        add_row = ttk.Frame(tab)
        add_row.pack(fill="x")
        ttk.Label(add_row, text="Kelime:").pack(side="left")
        self.new_word = tk.StringVar()
        entry = ttk.Entry(add_row, textvariable=self.new_word, width=24)
        entry.pack(side="left", padx=4)
        entry.bind("<Return>", lambda _e: self._add_word())
        ttk.Label(add_row, text="Ceza:").pack(side="left", padx=(6, 0))
        # Yeni kelimenin cezası; ön seçim "Sadece sil". Seçim değişince kaydetmez, "Ekle" ile kullanılır.
        self.new_word_penalty = PenaltyPicker(add_row)
        self.new_word_penalty.set({"type": "none"})
        self.new_word_penalty.pack(side="left", padx=4)
        ttk.Button(add_row, text="Ekle", command=self._add_word).pack(side="left", padx=4)
        ttk.Button(add_row, text="Seçileni sil", command=self._remove_words).pack(side="left", padx=4)

    def _invalid_duration(self) -> None:
        """Geçersiz süre yazıldıysa uyarır ve ekrana kayıttaki değeri geri koyar."""
        messagebox.showwarning("Geçersiz süre", INVALID_DURATION_TEXT)
        self.root.focus_set()
        self._refresh_from_store(force=True)

    def _add_word(self) -> None:
        """Kelimeyi seçili cezayla ekler. Zaten varsa cezasına dokunmaz (listeden değiştirilir)."""
        word = " ".join(self.new_word.get().split())
        if not word:
            messagebox.showinfo("Boş kelime", "Önce bir kelime yaz.")
            return
        penalty = self.new_word_penalty.get()
        if penalty is None:  # Timeout süresi geçersiz: eklemeyiz, kelime kutuda kalır
            messagebox.showwarning("Geçersiz süre", INVALID_DURATION_TEXT)
            return

        def change(s: dict[str, Any]) -> None:
            words = s["word_filter"]["words"]
            if not any(w["word"].casefold() == word.casefold() for w in words):
                words.append({"word": word, "penalty": dict(penalty)})

        self._save(change)
        self.new_word.set("")

    def _on_word_click(self, event: tk.Event, *, any_column: bool) -> None:
        tree = self.word_tree
        if tree.identify_region(event.x, event.y) != "cell":
            return
        if not any_column and tree.identify_column(event.x) != "#2":
            return
        row = tree.identify_row(event.y)
        if row:
            self._open_penalty_editor(str(tree.item(row, "values")[0]))

    def _close_penalty_editor(self) -> None:
        if self._penalty_editor is not None:
            self._penalty_editor.cancel()
            self._penalty_editor = None

    def _open_penalty_editor(self, word: str, *, auto_open: bool = True) -> InlinePenaltyEditor | None:
        """Kelimenin Ceza hücresinin üstünde seçici açar. Kelime listede yoksa None."""
        self._close_penalty_editor()  # Aynı anda tek seçici
        wf = self.store.get()["word_filter"]
        entry = next((w for w in wf["words"] if w["word"].casefold() == word.casefold()), None)
        if entry is None:
            return None
        tree = self.word_tree
        row = next((i for i in tree.get_children() if str(tree.item(i, "values")[0]).casefold() == word.casefold()), "")
        bbox: Any = ""
        if row:
            tree.see(row)
            tree.update_idletasks()
            bbox = tree.bbox(row, "penalty")
        stored_word = entry["word"]

        def forget() -> None:
            self._penalty_editor = None

        editor = InlinePenaltyEditor(
            tree, stored_word, entry.get("penalty"),
            on_save=lambda penalty: self._save_word_penalty(stored_word, penalty), on_close=forget,
        )
        if bbox:
            x, y, _width, height = bbox
            editor.place(x=x, y=y, height=height)
        else:
            editor.place(x=0, y=0)  # Satır görünmüyorsa (ör. pencere küçültülmüş) listenin başında
        self._penalty_editor = editor
        if auto_open:
            editor.open_list()
        return editor

    def _save_word_penalty(self, word: str, penalty: dict[str, Any]) -> None:
        """Kelimenin cezasını kaydeder."""
        found: bool | None = None  # None: kayıt hiç denenemedi (veritabanı hatası zaten gösterildi)

        def change(s: dict[str, Any]) -> None:
            nonlocal found
            found = False
            for w in s["word_filter"]["words"]:
                if w["word"].casefold() == word.casefold():
                    found = True
                    w["penalty"] = dict(penalty)

        self._save(change)
        if found is False:
            messagebox.showinfo("Kelime bulunamadı", f"\"{word}\" bu arada listeden silinmiş.")

    def _remove_words(self) -> None:
        selected = {self.word_tree.item(i, "values")[0].casefold() for i in self.word_tree.selection()}
        if not selected:
            return

        def change(s: dict[str, Any]) -> None:
            s["word_filter"]["words"] = [
                w for w in s["word_filter"]["words"] if w["word"].casefold() not in selected
            ]

        self._save(change)

    # ---------- Link filtresi sekmesi ----------
    def _build_link_tab(self, notebook: ttk.Notebook) -> None:
        tab = ttk.Frame(notebook, padding=10)
        notebook.add(tab, text="Link Filtresi")
        self.link_enabled = tk.BooleanVar()
        ttk.Checkbutton(
            tab, text="Moderatör olmayanların linklerini sil", variable=self.link_enabled,
            command=lambda: self._save(lambda s: s["link_filter"].update(enabled=self.link_enabled.get())),
        ).pack(anchor="w")
        row = ttk.Frame(tab)
        row.pack(anchor="w", pady=6)
        ttk.Label(row, text="Link atana ceza:").pack(side="left")
        self.link_penalty = PenaltyPicker(row, on_change=self._save_link_penalty)
        self.link_penalty.pack(side="left", padx=6)

        ttk.Label(tab, text="İzinli siteler (boşsa tüm linkler silinir):").pack(anchor="w", pady=(10, 2))
        self.domain_list = tk.Listbox(tab, height=10)
        self.domain_list.pack(fill="both", expand=True)
        add_row = ttk.Frame(tab)
        add_row.pack(fill="x", pady=6)
        self.new_domain = tk.StringVar()
        entry = ttk.Entry(add_row, textvariable=self.new_domain, width=30)
        entry.pack(side="left")
        entry.bind("<Return>", lambda _e: self._add_domain())
        ttk.Label(add_row, text="(ör. youtube.com)").pack(side="left", padx=4)
        ttk.Button(add_row, text="Ekle", command=self._add_domain).pack(side="left", padx=4)
        ttk.Button(add_row, text="Seçileni sil", command=self._remove_domain).pack(side="left", padx=4)

    def _save_link_penalty(self) -> None:
        penalty = self.link_penalty.get()
        if penalty is None:
            self._invalid_duration()
            return
        self._save(lambda s: s["link_filter"].update(penalty=penalty))

    def _add_domain(self) -> None:
        domain = self.new_domain.get().strip()
        if not domain:
            return
        self._save(lambda s: s["link_filter"]["allowed_domains"].append(domain))
        self.new_domain.set("")

    def _remove_domain(self) -> None:
        selected = {self.domain_list.get(i) for i in self.domain_list.curselection()}
        if not selected:
            return
        self._save(
            lambda s: s["link_filter"].update(
                allowed_domains=[d for d in s["link_filter"]["allowed_domains"] if d not in selected]
            )
        )

    # ---------- Komutlar sekmesi ----------
    def _build_command_tab(self, notebook: ttk.Notebook) -> None:
        tab = ttk.Frame(notebook, padding=10)
        notebook.add(tab, text="Komutlar")
        ttk.Label(tab, text="Moderatör komutları (sadece moderatörler ve yayıncı kullanabilir):").pack(anchor="w")
        self.command_vars: dict[str, tk.BooleanVar] = {}
        for name in BUILTIN_COMMANDS:
            var = tk.BooleanVar(value=True)
            self.command_vars[name] = var
            ttk.Checkbutton(
                tab, text=COMMAND_HELP[name], variable=var,
                command=lambda n=name, v=var: self._save(lambda s: s["commands"].update({n: v.get()})),
            ).pack(anchor="w", pady=2)
        ttk.Separator(tab).pack(fill="x", pady=10)
        self.replies_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            tab, text="Bot, komutlardan sonra chat'e kısa bir cevap yazsın", variable=self.replies_var,
            command=lambda: self._save(lambda s: s.update(chat_replies=self.replies_var.get())),
        ).pack(anchor="w")

    # ---------- Özel komutlar sekmesi ----------
    def _build_custom_tab(self, notebook: ttk.Notebook) -> None:
        tab = ttk.Frame(notebook, padding=10)
        notebook.add(tab, text="Özel Komutlar")
        ttk.Label(tab, text="Kod yazmadan komut ekle. Cevapta {isim} yazarsan, yazan kişinin adı konur.").pack(
            anchor="w"
        )
        cols = ("name", "response", "cooldown", "mod", "enabled")
        self.custom_tree = ttk.Treeview(tab, columns=cols, show="headings", height=10)
        for col, title, width in zip(
            cols, ("Komut", "Cevap", "Bekleme", "Sadece mod", "Durum"), (100, 360, 80, 80, 70), strict=True
        ):
            self.custom_tree.heading(col, text=title)
            self.custom_tree.column(col, width=width, anchor="w" if col == "response" else "center")
        self.custom_tree.pack(fill="both", expand=True, pady=6)
        self.custom_tree.bind("<<TreeviewSelect>>", lambda _e: self._fill_custom_form())

        form = ttk.Frame(tab)
        form.pack(fill="x")
        self.c_name = tk.StringVar()
        self.c_response = tk.StringVar()
        self.c_cooldown = tk.StringVar(value="10")
        self.c_mod = tk.BooleanVar(value=False)
        self.c_enabled = tk.BooleanVar(value=True)
        ttk.Label(form, text="Komut adı (! olmadan):").grid(row=0, column=0, sticky="w")
        ttk.Entry(form, textvariable=self.c_name, width=20).grid(row=0, column=1, sticky="w", padx=4)
        ttk.Label(form, text="Bekleme (sn):").grid(row=0, column=2, sticky="w")
        ttk.Spinbox(form, from_=0, to=3600, textvariable=self.c_cooldown, width=6).grid(row=0, column=3, sticky="w")
        ttk.Label(form, text="Cevap:").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(form, textvariable=self.c_response, width=70).grid(row=1, column=1, columnspan=4, sticky="we", padx=4)
        ttk.Checkbutton(form, text="Sadece moderatörler", variable=self.c_mod).grid(row=2, column=1, sticky="w")
        ttk.Checkbutton(form, text="Açık", variable=self.c_enabled).grid(row=2, column=2, sticky="w")
        buttons = ttk.Frame(tab)
        buttons.pack(fill="x", pady=6)
        ttk.Button(buttons, text="Kaydet (ekle / güncelle)", command=self._save_custom).pack(side="left")
        ttk.Button(buttons, text="Seçileni sil", command=self._remove_custom).pack(side="left", padx=6)
        ttk.Button(buttons, text="Formu temizle", command=self._clear_custom_form).pack(side="left")

    def _fill_custom_form(self) -> None:
        selection = self.custom_tree.selection()
        if not selection:
            return
        name = selection[0]
        for c in self.store.get()["custom_commands"]:
            if c["name"] == name:
                self.c_name.set(c["name"])
                self.c_response.set(c["response"])
                self.c_cooldown.set(str(c["cooldown_seconds"]))
                self.c_mod.set(c["mod_only"])
                self.c_enabled.set(c["enabled"])
                return

    def _clear_custom_form(self) -> None:
        self.c_name.set("")
        self.c_response.set("")
        self.c_cooldown.set("10")
        self.c_mod.set(False)
        self.c_enabled.set(True)

    def _save_custom(self) -> None:
        name = self.c_name.get().strip().lstrip("!").lower()
        response = self.c_response.get().strip()
        cooldown_text = self.c_cooldown.get().strip()
        if not name or not name.isalnum():
            messagebox.showwarning("Geçersiz ad", "Komut adı sadece harf ve rakamdan oluşmalı (ör. discord).")
            return
        if name in BUILTIN_COMMANDS:
            messagebox.showwarning("Geçersiz ad", f"'{name}' hazır bir komutun adı, başka bir ad seç.")
            return
        if not response:
            messagebox.showwarning("Boş cevap", "Komutun cevabını yaz.")
            return
        if len(response) > 500:
            messagebox.showwarning("Çok uzun", "Kick mesajları en fazla 500 karakter olabilir.")
            return
        cooldown = int(cooldown_text) if cooldown_text.isdigit() else 10
        item = {
            "name": name,
            "response": response,
            "cooldown_seconds": max(0, min(3600, cooldown)),
            "mod_only": self.c_mod.get(),
            "enabled": self.c_enabled.get(),
        }

        def change(s: dict[str, Any]) -> None:
            customs = [c for c in s["custom_commands"] if c["name"] != name]
            customs.append(item)
            s["custom_commands"] = customs

        self._save(change)

    def _remove_custom(self) -> None:
        selected = set(self.custom_tree.selection())
        if not selected:
            return
        self._save(lambda s: s.update(custom_commands=[c for c in s["custom_commands"] if c["name"] not in selected]))
        self._clear_custom_form()


# Tarayıcıların ve Windows'un güvenle açabildiği adres uzunluğu (kodlanmış hali)
MAX_ISSUE_URL = 6000


def build_issue_url(lines: list[str]) -> str:
    """Hazır doldurulmuş GitHub sorun adresi. Adres çok uzarsa en eski satırlar atılır."""
    lines = list(lines)
    while True:
        recent = "\n".join(lines) or "(olay yok)"
        body = (
            "## Sorun\n(Ne oldu? Ne bekliyordun? Buraya yaz.)\n\n"
            f"## Bilgiler\n- {APP_NAME} sürümü: {APP_VERSION}\n"
            f"- İşletim sistemi: {platform.system()} {platform.release()}\n"
            f"- Python: {platform.python_version()}\n\n"
            "## Son olaylar\n(Göndermeden önce paylaşmak istemediğin satırları silebilirsin.)\n"
            f"```\n{recent}\n```\n"
        )
        url = f"https://github.com/{GITHUB_REPO}/issues/new?" + urlencode({"title": "Sorun: ", "body": body})
        if len(url) <= MAX_ISSUE_URL:
            return url
        if len(lines) > 1:
            lines.pop(0)
        elif lines:
            # Tek satır bile sığmıyorsa kısalt
            lines[0] = lines[0][: len(lines[0]) // 2] + " …"
        else:
            return url
