"""Botu başlatan dosya.

Bilgisayarda (pencereyle):   python -m src.main
Sunucuda (pencere olmadan):   python -m src.main --headless

Pencere modu tek kanallıdır (.env'deki KICK_CHANNEL_SLUG). Sunucu modu çok kanallıdır:
kanallar yayıncı panelinden eklenir ve veritabanından yüklenir.
"""

from __future__ import annotations

import argparse
import sys
import threading
import webbrowser
from urllib.parse import urlparse

import uvicorn

from .bot import ActivityLog
from .channel_registry import ChannelRegistry
from .config import Config, ConfigError, load_config
from .database import Database, DatabaseError
from .logging_setup import setup_logging
from .settings_store import LOCAL_CHANNEL_ID, LOCAL_CHANNEL_SLUG, SettingsStore
from .webhook import Runtime, create_app


def open_local_store(db: Database) -> SettingsStore:
    """Tek kanal (pencere) modu için yerel kanalın ayarlarını açar. Kanal kaydı yoksa oluşturur.

    Kayıt olmadan ilk ayar kaydı ChannelNotFoundError verirdi.
    """
    if db.get_channel(LOCAL_CHANNEL_ID) is None:
        db.add_channel(LOCAL_CHANNEL_ID, LOCAL_CHANNEL_SLUG)
    return SettingsStore(db, LOCAL_CHANNEL_ID)


def open_channels(db: Database, *, multichannel: bool) -> ChannelRegistry | SettingsStore:
    """Çok kanal modunda kayıtlı kanalları, tek kanal modunda yerel kanalı açar.

    DatabaseError fırlatabilir (dosya kilitli/bozuk).
    """
    if not multichannel:
        return open_local_store(db)
    registry = ChannelRegistry(db)
    registry.reload()  # Kanal 0 (yerel mod) burada atlanır
    return registry


def build_server(config: Config, channels: ChannelRegistry | SettingsStore, activity_log: ActivityLog,
                 runtime: Runtime) -> uvicorn.Server:
    app = create_app(config, channels, activity_log, runtime)
    server_config = uvicorn.Config(
        # log_config=None: uvicorn kendi kayıt ayarını kurmasın, hataları bizim kayıt dosyamıza düşsün
        app, host=config.host, port=config.port, log_level="warning", log_config=None
    )
    return uvicorn.Server(server_config)


def run_headless(server: uvicorn.Server) -> None:
    """Pencere olmadan çalıştırır (sunucular için). Ctrl+C ile durur."""
    server.run()


def run_with_window(config: Config, server: uvicorn.Server, store: SettingsStore,
                    activity_log: ActivityLog, runtime: Runtime) -> None:
    # Tkinter'ı sadece pencere modunda içe aktarıyoruz; sunucularda Tkinter kurulu olmayabilir
    import tkinter as tk

    from .gui import SettingsWindow

    # Web sunucusu arka planda (ayrı iş parçacığında), pencere ön planda çalışır
    try:
        root = tk.Tk()
    except tk.TclError:
        # Ekranı olmayan bir bilgisayarda pencere açılamaz
        print("Pencere açılamadı (ekran yok). Sunucuda --headless ile çalıştır.", file=sys.stderr)
        raise SystemExit(1) from None

    server_thread = threading.Thread(target=server.run, name="kick-bot-server", daemon=True)
    server_thread.start()

    SettingsWindow(root, config, store, activity_log, runtime, server_thread)

    # İlk açılışta giriş yapılmamışsa tarayıcıda giriş sayfasını aç (sadece bu bilgisayardaysa)
    host = urlparse(config.redirect_uri).hostname
    if not (config.data_dir / "tokens.json").exists() and host in {"localhost", "127.0.0.1"}:
        root.after(2000, lambda: webbrowser.open(config.login_url))

    def on_close() -> None:
        server.should_exit = True  # Sunucuya "kapan" de
        server_thread.join(timeout=5)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


def main() -> int:
    parser = argparse.ArgumentParser(description="Kick moderasyon botu")
    parser.add_argument("--headless", action="store_true", help="Pencere açmadan çalıştır (sunucu modu)")
    args = parser.parse_args()

    # Sunucu modu çok kanallı: KICK_CHANNEL_SLUG gerekmez
    multichannel = args.headless
    try:
        config = load_config(require_channel=not multichannel)
    except ConfigError as exc:
        print(f"\nAyar hatası: {exc}\n", file=sys.stderr)
        return 1

    setup_logging(config.data_dir / "logs")

    try:
        channels = open_channels(Database(config.db_path), multichannel=multichannel)
    except DatabaseError as exc:
        # Dosya kilitli, bozuk veya klasör yazılamıyorsa anlaşılır mesaj ver
        print(f"\nVeritabanı açılamadı: {exc}\n", file=sys.stderr)
        return 1
    activity_log = ActivityLog()
    runtime = Runtime()
    server = build_server(config, channels, activity_log, runtime)

    print(f"Bot başlıyor: http://{config.host}:{config.port}  (bot hesabı girişi: {config.login_url})")
    if isinstance(channels, ChannelRegistry):
        print(f"Çok kanal modu: {len(channels.channels())} kanal yüklendi. "
              f"Yayıncı girişi dönüş adresi: {config.streamer_callback_url}")
        run_headless(server)
    else:
        try:
            run_with_window(config, server, channels, activity_log, runtime)
        except ImportError:
            print("Tkinter bulunamadı. Pencere olmadan çalıştırmak için --headless kullan.", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
