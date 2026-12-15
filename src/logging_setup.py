"""Kayıt (logging) ayarları.

- Konsola: INFO ve üstü (eskisi gibi).
- Dosyaya: WARNING ve üstü (uyarılar ve hatalar), `<log_dir>/cadybot.log`.
  Dosya "dönen" (rotating) yapıdadır: 1 MB dolunca cadybot.log.1, cadybot.log.2 ...
  diye kenara konur, en fazla 5 eski dosya saklanır; böylece disk hiç dolmaz.
- Token ve şifre gibi gizli değerler kayda yazılmadan önce *** ile gizlenir.

Kullanım:
    from .logging_setup import setup_logging
    setup_logging(config.data_dir / "logs")
"""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
LOG_FILE_NAME = "cadybot.log"
MAX_BYTES = 1_000_000
BACKUP_COUNT = 5

# Bu işareti taşıyan handler'lar bizim kurduklarımızdır; tekrar çağrılınca bunları
# kaldırıp yeniden kurarız, böylece her satır iki kez yazılmaz.
_HANDLER_MARK = "_cadybot_handler"

# Gizlenecek kalıplar: 1. grup (anahtar kısmı) kalır, değer *** olur.
_SECRET_PATTERNS = [
    # Authorization başlığı: "Bearer abc.def"
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*"),
    # access_token=..., "refresh_token": "...", client_secret: ...
    re.compile(
        r"(?i)((?:access_token|refresh_token|client_secret|code_verifier)[\"']?\s*[=:]\s*[\"']?)[^\s&\"',}]+"
    ),
    # OAuth geri dönüş adresindeki ?code=... (sadece "=" ile; "status code: 403" gizlenmesin)
    re.compile(r"(?i)(\bcode=)[^\s&\"',}]+"),
]


def redact(text: str) -> str:
    """Metindeki token/şifre benzeri değerleri *** ile değiştirir."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(r"\1***", text)
    return text


class RedactingFormatter(logging.Formatter):
    """Mesajı ve hata ayrıntısını (traceback) tamamen biçimlendirdikten sonra gizli değerleri siler."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def _remove_our_handlers(root: logging.Logger) -> None:
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)
            handler.close()


def setup_logging(
    log_dir: Path | None,
    *,
    console_level: int = logging.INFO,
    file_level: int = logging.WARNING,
) -> Path | None:
    """Konsol ve (log_dir verilirse) dönen kayıt dosyasını kurar.

    Birden çok kez çağrılabilir; her çağrı öncekini değiştirir.
    Dönen değer: kayıt dosyasının yolu, dosya açılamadıysa veya log_dir None ise None.
    Dosya açılamazsa bot çökmez, sadece konsola yazmaya devam eder.
    """
    root = logging.getLogger()
    _remove_our_handlers(root)
    root.setLevel(min(console_level, file_level))
    formatter = RedactingFormatter(LOG_FORMAT)

    # pythonw ile (konsolsuz) açılınca sys.stderr None olur; o durumda konsol handler'ı kurmayız
    if sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setLevel(console_level)
        console.setFormatter(formatter)
        setattr(console, _HANDLER_MARK, True)
        root.addHandler(console)

    # httpx her isteği INFO olarak yazıp kalabalık yapmasın
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if log_dir is None:
        return None

    log_path = Path(log_dir) / LOG_FILE_NAME
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=MAX_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
            delay=True,  # Dosya ilk kayıt gelince açılır; hiç hata yoksa boş dosya oluşmaz
        )
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "Kayıt dosyası açılamadı (%s), sadece konsola yazılacak: %s", log_path, exc
        )
        return None

    file_handler.setLevel(file_level)
    file_handler.setFormatter(formatter)
    setattr(file_handler, _HANDLER_MARK, True)
    root.addHandler(file_handler)
    return log_path
