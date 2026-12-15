"""Gizli bilgileri ve temel ayarları .env dosyasından okur."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

# Proje kök klasörü (src klasörünün bir üstü)
PROJECT_ROOT = Path(__file__).resolve().parent.parent

APP_NAME = "CadyBot"
APP_VERSION = "1.0.0"
# GitHub deposu ("Sorun bildir" düğmesi buraya yönlendirir). Ad büyük/küçük harfiyle birebir aynı olmalı.
GITHUB_REPO = "XiranCat/CadyBot"
# Yayıncı girişinin dönüş yolu (src/api.py'deki GET /auth/callback ile aynı olmalı)
STREAMER_CALLBACK_PATH = "/auth/callback"


class ConfigError(Exception):
    """Ayarlarda eksik veya hatalı bir değer olduğunda fırlatılır."""


@dataclass(frozen=True)
class Config:
    client_id: str
    client_secret: str
    bot_username: str
    channel_slug: str
    redirect_uri: str
    host: str
    port: int
    data_dir: Path
    # SQLite veritabanı dosyası. None ise data_dir / "cadybot.db" kullanılır.
    database_path: Path | None = None
    # Yayıncı girişi (panel) için Kick'in döneceği adres. Boşsa bot adresinden türetilir.
    streamer_redirect_uri: str = ""
    # Tünelin (ngrok) aylık istek sınırı; sayaç buna yaklaşınca uyarır. 0 = sayaç kapalı.
    tunnel_monthly_limit: int = 20_000

    @property
    def streamer_callback_url(self) -> str:
        """Yayıncı girişinin dönüş adresi: .env'deki değer ya da bot sunucusunda /auth/callback."""
        if self.streamer_redirect_uri:
            return self.streamer_redirect_uri
        parsed = urlparse(self.redirect_uri)
        return f"{parsed.scheme}://{parsed.netloc}{STREAMER_CALLBACK_PATH}"

    @property
    def panel_origin(self) -> str:
        """Panelin kökeni (ör. https://bot.alan-adi). CSRF için Origin başlığı bununla karşılaştırılır."""
        parsed = urlparse(self.streamer_callback_url)
        return f"{parsed.scheme}://{parsed.netloc}".lower()

    @property
    def db_path(self) -> Path:
        """Kullanılacak veritabanı dosyasının yolu."""
        return self.database_path or self.data_dir / "cadybot.db"

    @property
    def login_url(self) -> str:
        """Kullanıcının giriş için açacağı adres (redirect adresiyle aynı sunucu)."""
        parsed = urlparse(self.redirect_uri)
        return f"{parsed.scheme}://{parsed.netloc}/login"


def _require(name: str) -> str:
    """Zorunlu bir değeri okur; boşsa veya örnek değer bırakılmışsa anlaşılır hata verir."""
    value = os.getenv(name, "").strip()
    if not value or value.startswith("buraya_") or value in {"bot_hesabinin_adi", "senin_kanal_adin"}:
        raise ConfigError(
            f"'{name}' değeri .env dosyasında eksik. "
            f".env.example dosyasına bakıp doldurman gerekiyor."
        )
    return value


def load_config(env_file: Path | None = None, *, require_channel: bool = True) -> Config:
    """.env dosyasını okuyup Config nesnesi döndürür.

    require_channel=False: çok kanal (sunucu) modu; KICK_CHANNEL_SLUG boş bırakılabilir.
    """
    load_dotenv(env_file or PROJECT_ROOT / ".env")

    redirect_uri = os.getenv("KICK_REDIRECT_URI", "http://localhost:8000/callback").strip()
    parsed = urlparse(redirect_uri)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError("KICK_REDIRECT_URI geçerli bir adres değil (http:// veya https:// ile başlamalı).")

    # Yayıncı girişinin dönüş adresi (isteğe bağlı). Yol /auth/callback olmalı, yoksa giriş geri dönemez.
    streamer_redirect_uri = os.getenv("STREAMER_REDIRECT_URI", "").strip()
    if streamer_redirect_uri:
        streamer_parsed = urlparse(streamer_redirect_uri)
        if streamer_parsed.scheme not in {"http", "https"} or not streamer_parsed.netloc:
            raise ConfigError("STREAMER_REDIRECT_URI geçerli bir adres değil (http:// veya https:// ile başlamalı).")
        if streamer_parsed.path != STREAMER_CALLBACK_PATH or streamer_parsed.query or streamer_parsed.fragment:
            raise ConfigError(f"STREAMER_REDIRECT_URI '{STREAMER_CALLBACK_PATH}' ile bitmeli (ör. https://bot.alan-adi{STREAMER_CALLBACK_PATH}).")

    port_text = os.getenv("PORT", "8000").strip()
    if not port_text.isdigit() or not (1 <= int(port_text) <= 65535):
        raise ConfigError("PORT 1 ile 65535 arasında bir sayı olmalı.")

    # Tünel istek sınırı (isteğe bağlı): boşsa 20000, 0 yazılırsa sayaç kapanır
    limit_text = os.getenv("TUNNEL_MONTHLY_LIMIT", "").strip()
    if limit_text and not limit_text.isdigit():
        raise ConfigError("TUNNEL_MONTHLY_LIMIT 0 veya pozitif bir tam sayı olmalı (ör. 20000).")
    tunnel_monthly_limit = int(limit_text) if limit_text else 20_000

    if require_channel:
        slug = _require("KICK_CHANNEL_SLUG").lower()
    else:
        # Çok kanal modunda kanallar panelden eklenir; örnek değer bırakıldıysa da boş say
        slug = os.getenv("KICK_CHANNEL_SLUG", "").strip().lower()
        if slug == "senin_kanal_adin":
            slug = ""
    # Kanal adı sadece harf, rakam, alt çizgi ve tire içerebilir
    if (slug or require_channel) and not re.fullmatch(r"[a-z0-9_-]{1,25}", slug):
        raise ConfigError("KICK_CHANNEL_SLUG geçersiz görünüyor (kick.com/ adresinden sonraki kısmı yaz).")


    data_dir = Path(os.getenv("DATA_DIR", "data").strip() or "data")
    if not data_dir.is_absolute():
        data_dir = PROJECT_ROOT / data_dir

    # Veritabanı yolu (göreli yazılırsa proje klasörüne göre). Boşsa data_dir içinde cadybot.db
    db_text = os.getenv("DATABASE_PATH", "").strip()
    database_path = Path(db_text) if db_text else None
    if database_path is not None and not database_path.is_absolute():
        database_path = PROJECT_ROOT / database_path

    return Config(
        client_id=_require("KICK_CLIENT_ID"),
        client_secret=_require("KICK_CLIENT_SECRET"),
        bot_username=_require("KICK_BOT_USERNAME"),
        channel_slug=slug,
        redirect_uri=redirect_uri,
        host=os.getenv("HOST", "127.0.0.1").strip() or "127.0.0.1",
        port=int(port_text),
        data_dir=data_dir,
        database_path=database_path,
        streamer_redirect_uri=streamer_redirect_uri,
        tunnel_monthly_limit=tunnel_monthly_limit,
    )
