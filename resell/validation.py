import re
from urllib.parse import urlsplit

from .pricing import ResellError


ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}\Z")


def clean(value, size, optional=False):
    if (not isinstance(value, str) or len(value) > size or "\x00" in value or
            (not optional and not value.strip())):
        raise ResellError(f"Ожидается текст длиной до {size} символов.")
    return value.strip()


def reference(value):
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ResellError("ID должен содержать до 48 латинских букв, цифр, '-' или '_'.")
    return value


def playerok_url(value):
    value = clean(value, 500)
    try:
        parts = urlsplit(value)
        if (parts.scheme != "https" or parts.netloc.lower() != "playerok.com" or
                not parts.path.startswith("/") or re.search(r"[\\\x00-\x20]", value)):
            raise ValueError
    except ValueError:
        raise ResellError("Нужна HTTPS-ссылка на playerok.com.") from None
    return value
