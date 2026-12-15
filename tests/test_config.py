"""config.py testleri: yayıncı girişi dönüş adresi (STREAMER_REDIRECT_URI)."""

import pytest

from src.config import Config, ConfigError, load_config


@pytest.fixture
def env(monkeypatch, tmp_path):
    """Zorunlu değerleri doldurur; gerçek .env dosyası okunmasın diye boş bir dosya verir."""
    values = {
        "KICK_CLIENT_ID": "id",
        "KICK_CLIENT_SECRET": "secret",
        "KICK_BOT_USERNAME": "botum",
        "KICK_CHANNEL_SLUG": "kanal",
        "KICK_REDIRECT_URI": "https://bot.ornek.com/callback",
        "DATA_DIR": str(tmp_path),
        "DATABASE_PATH": "",
        "STREAMER_REDIRECT_URI": "",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    env_file = tmp_path / "bos.env"
    env_file.write_text("", encoding="utf-8")
    return env_file


def test_streamer_redirect_derived_from_bot_address(env):
    config = load_config(env)
    assert config.streamer_redirect_uri == ""
    assert config.streamer_callback_url == "https://bot.ornek.com/auth/callback"
    assert config.panel_origin == "https://bot.ornek.com"


def test_streamer_redirect_from_env(env, monkeypatch):
    monkeypatch.setenv("STREAMER_REDIRECT_URI", "  https://Panel.Ornek.com/auth/callback ")
    config = load_config(env)
    assert config.streamer_callback_url == "https://Panel.Ornek.com/auth/callback"
    # Origin karşılaştırması küçük harfle yapılıyor
    assert config.panel_origin == "https://panel.ornek.com"


@pytest.mark.parametrize(
    "value",
    [
        "panel.ornek.com/auth/callback",  # şema yok
        "ftp://panel.ornek.com/auth/callback",  # yanlış şema
        "https:///auth/callback",  # alan adı yok
        "https://panel.ornek.com/callback",  # botun dönüş yolu, yayıncınınki değil
        "https://panel.ornek.com/auth/callback/",  # sonda fazladan /
        "https://panel.ornek.com/auth/callback?x=1",  # sorgu parametresi
    ],
)
def test_invalid_streamer_redirect_rejected(env, monkeypatch, value):
    monkeypatch.setenv("STREAMER_REDIRECT_URI", value)
    with pytest.raises(ConfigError, match="STREAMER_REDIRECT_URI"):
        load_config(env)


def test_tunnel_limit_default_and_custom(env, monkeypatch):
    monkeypatch.delenv("TUNNEL_MONTHLY_LIMIT", raising=False)
    assert load_config(env).tunnel_monthly_limit == 20000
    monkeypatch.setenv("TUNNEL_MONTHLY_LIMIT", " 5000 ")
    assert load_config(env).tunnel_monthly_limit == 5000
    monkeypatch.setenv("TUNNEL_MONTHLY_LIMIT", "0")
    assert load_config(env).tunnel_monthly_limit == 0  # sayaç kapalı


@pytest.mark.parametrize("value", ["-1", "on bin", "20000.5"])
def test_invalid_tunnel_limit_rejected(env, monkeypatch, value):
    monkeypatch.setenv("TUNNEL_MONTHLY_LIMIT", value)
    with pytest.raises(ConfigError, match="TUNNEL_MONTHLY_LIMIT"):
        load_config(env)


def test_config_positional_calls_still_work(tmp_path):
    """Eski testlerdeki gibi konumsal argümanlarla Config kurulabilmeli (yeni alanın varsayılanı var)."""
    config = Config("id", "secret", "botum", "kanal", "http://localhost:8000/callback", "127.0.0.1", 8000, tmp_path)
    assert config.streamer_callback_url == "http://localhost:8000/auth/callback"
    assert config.panel_origin == "http://localhost:8000"


def test_channel_slug_optional_in_multichannel_mode(env, monkeypatch):
    monkeypatch.setenv("KICK_CHANNEL_SLUG", "")
    with pytest.raises(ConfigError, match="KICK_CHANNEL_SLUG"):
        load_config(env)  # pencere modunda zorunlu
    assert load_config(env, require_channel=False).channel_slug == ""


def test_placeholder_slug_treated_as_empty_in_multichannel(env, monkeypatch):
    monkeypatch.setenv("KICK_CHANNEL_SLUG", "senin_kanal_adin")
    assert load_config(env, require_channel=False).channel_slug == ""


def test_invalid_slug_still_rejected_in_multichannel(env, monkeypatch):
    monkeypatch.setenv("KICK_CHANNEL_SLUG", "kick.com/kanal")
    with pytest.raises(ConfigError, match="KICK_CHANNEL_SLUG"):
        load_config(env, require_channel=False)
