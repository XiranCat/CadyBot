"""src/logging_setup.py testleri: dosyaya yazma, seviyeler, gizleme, çift çağrı, açılamayan klasör, dönme."""

import logging
import sys

import pytest

from src import logging_setup
from src.logging_setup import LOG_FILE_NAME, redact, setup_logging

log = logging.getLogger("cadybot.test")


@pytest.fixture(autouse=True)
def restore_logging():
    """Her testten sonra kayıt ayarlarını eski haline getirir; testler birbirini etkilemesin."""
    # Not: pytest kendi kayıt toplayıcılarını her aşamada ekleyip kaldırır; onlara dokunmuyoruz,
    # sadece setup_logging'in kurduklarını kaldırıyoruz.
    root = logging.getLogger()
    old_level = root.level
    httpx_level = logging.getLogger("httpx").level
    yield
    logging_setup._remove_our_handlers(root)  # Açık dosyaları da kapatır (Windows silebilsin)
    root.setLevel(old_level)
    logging.getLogger("httpx").setLevel(httpx_level)


def read_log(path):
    return path.read_text(encoding="utf-8") if path.exists() else ""


def our_handlers():
    return [h for h in logging.getLogger().handlers if getattr(h, logging_setup._HANDLER_MARK, False)]


# ----- Dosyaya yazma ve seviyeler -----


def test_warning_written_to_file(tmp_path):
    path = setup_logging(tmp_path / "logs")
    assert path == tmp_path / "logs" / LOG_FILE_NAME
    log.warning("uyarı mesajı ğüşıöç")
    assert "WARNING cadybot.test: uyarı mesajı ğüşıöç" in read_log(path)


def test_no_file_until_first_record(tmp_path):
    path = setup_logging(tmp_path / "logs")
    assert not path.exists()  # Hiç uyarı yoksa boş dosya oluşmaz


def test_info_not_in_file_by_default(tmp_path):
    path = setup_logging(tmp_path / "logs")
    log.info("bilgi satırı")
    log.debug("ayrıntı satırı")
    log.error("hata satırı")
    content = read_log(path)
    assert "hata satırı" in content
    assert "bilgi satırı" not in content and "ayrıntı satırı" not in content


def test_custom_file_level(tmp_path):
    path = setup_logging(tmp_path / "logs", file_level=logging.INFO)
    log.info("bilgi satırı")
    assert "bilgi satırı" in read_log(path)


def test_console_level(capsys):
    setup_logging(None, console_level=logging.WARNING)
    log.info("konsolda görünmemeli")
    log.warning("konsol uyarısı")
    err = capsys.readouterr().err
    assert "konsol uyarısı" in err
    assert "konsolda görünmemeli" not in err


def test_none_dir_means_console_only():
    assert setup_logging(None) is None
    handlers = our_handlers()
    assert len(handlers) == 1
    assert type(handlers[0]) is logging.StreamHandler


def test_httpx_info_silenced():
    setup_logging(None)
    assert logging.getLogger("httpx").getEffectiveLevel() == logging.WARNING


def test_without_stderr_only_file(tmp_path, monkeypatch):
    """pythonw ile açılınca sys.stderr None olur; çökmemeli, sadece dosyaya yazmalı."""
    monkeypatch.setattr(sys, "stderr", None)
    path = setup_logging(tmp_path / "logs")
    assert len(our_handlers()) == 1
    log.warning("konsolsuz uyarı")
    assert "konsolsuz uyarı" in read_log(path)


# ----- Gizli değerleri gizleme (redact) -----


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Authorization: Bearer abc.DEF-123_~+/==", "Authorization: Bearer ***"),
        ("authorization: bearer xyz", "authorization: bearer ***"),
        ("access_token=xyz&expires_in=3600", "access_token=***&expires_in=3600"),
        ("ACCESS_TOKEN=xyz", "ACCESS_TOKEN=***"),
        ('{"refresh_token": "r-123", "x": 1}', '{"refresh_token": "***", "x": 1}'),
        ("{'access_token': 'tok'}", "{'access_token': '***'}"),
        ("client_secret: s3cr3t", "client_secret: ***"),
        ("code_verifier=abc123", "code_verifier=***"),
        ("GET /callback?code=KOD123&state=abc", "GET /callback?code=***&state=abc"),
        (
            "access_token=a1 refresh_token=r2 client_secret=c3",
            "access_token=*** refresh_token=*** client_secret=***",
        ),
    ],
)
def test_redact_hides_secrets(text, expected):
    assert redact(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "HTTP status code: 403",
        "Kick 403 döndü, bot moderatör değil",
        "postcode=34000",
        "token süresi doldu, yeniden giriş gerekli",
        "",
    ],
)
def test_redact_leaves_normal_text(text):
    assert redact(text) == text


def test_secret_hidden_in_file(tmp_path):
    path = setup_logging(tmp_path / "logs")
    log.error("İstek başarısız: %s", "Authorization: Bearer gizli123")
    content = read_log(path)
    assert "gizli123" not in content
    assert "Bearer ***" in content


def test_secret_hidden_in_traceback(tmp_path):
    path = setup_logging(tmp_path / "logs")
    try:
        raise ValueError("access_token=sizdi999")
    except ValueError:
        log.exception("Beklenmeyen hata")
    content = read_log(path)
    assert "Traceback" in content and "ValueError" in content
    assert "sizdi999" not in content


def test_secret_hidden_on_console(capsys):
    setup_logging(None)
    log.warning("client_secret=konsoldagizli")
    err = capsys.readouterr().err
    assert "konsoldagizli" not in err and "client_secret=***" in err


# ----- Çift çağrı -----


def test_double_call_writes_each_line_once(tmp_path):
    setup_logging(tmp_path / "logs")
    path = setup_logging(tmp_path / "logs")
    log.warning("tek satır")
    assert read_log(path).count("tek satır") == 1
    assert len(our_handlers()) == 2  # Bir konsol + bir dosya


def test_second_call_moves_to_new_dir(tmp_path):
    first = setup_logging(tmp_path / "ilk")
    second = setup_logging(tmp_path / "ikinci")
    log.warning("yeni yere")
    assert "yeni yere" in read_log(second)
    assert "yeni yere" not in read_log(first)


def test_other_handlers_left_alone(tmp_path):
    foreign = logging.NullHandler()
    root = logging.getLogger()
    root.addHandler(foreign)
    try:
        setup_logging(tmp_path / "logs")
        setup_logging(tmp_path / "logs")
        assert foreign in root.handlers
    finally:
        root.removeHandler(foreign)


# ----- Açılamayan klasör -----


def test_unopenable_dir_does_not_crash(tmp_path, caplog):
    blocker = tmp_path / "dosya"
    blocker.write_text("klasör değil", encoding="utf-8")
    result = setup_logging(blocker / "logs")  # Dosyanın içinde klasör açılamaz
    assert result is None
    assert "Kayıt dosyası açılamadı" in caplog.text
    log.warning("hala çalışıyor")  # Kayıt yine de çalışmaya devam eder
    assert len(our_handlers()) == 1  # Sadece konsol


# ----- Dosya dönmesi (rotation) -----


def test_file_rotates_and_keeps_limited_backups(tmp_path, monkeypatch):
    monkeypatch.setattr(logging_setup, "MAX_BYTES", 500)
    monkeypatch.setattr(logging_setup, "BACKUP_COUNT", 2)
    path = setup_logging(tmp_path / "logs")
    for i in range(60):
        log.warning("satır %02d %s", i, "x" * 40)
    folder = path.parent
    assert (folder / f"{LOG_FILE_NAME}.1").exists()
    assert (folder / f"{LOG_FILE_NAME}.2").exists()
    assert not (folder / f"{LOG_FILE_NAME}.3").exists()  # En fazla 2 eski dosya
    assert path.stat().st_size <= 500
    assert "satır 59" in read_log(path)  # En yeni satır ana dosyada
