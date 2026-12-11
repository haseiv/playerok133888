"""Owner-provided observations. No cookies or private endpoints are involved."""
import re
from urllib.parse import urlsplit

from .pricing import ResellError, integer, money
from .storage import audit, now


MARKETS = {"funpay": "funpay.com", "playerok": "playerok.com"}
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,59}\Z")


def clean(value, size, optional=False):
    if (not isinstance(value, str) or len(value) > size or "\x00" in value or
            (not optional and not value.strip())):
        raise ResellError(f"Ожидается текст длиной до {size} символов.")
    return value.strip()


def reference(value):
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ResellError("ID должен содержать до 60 латинских букв, цифр, '-' или '_'.")
    return value


def platform_url(value, platform):
    value = clean(value, 500)
    try:
        parts = urlsplit(value)
        if (parts.scheme != "https" or parts.netloc.lower() != MARKETS[platform] or
                not parts.path.startswith("/") or re.search(r"[\\\x00-\x20]", value)):
            raise ValueError
    except ValueError:
        raise ResellError(f"Нужна HTTPS-ссылка на {MARKETS[platform]}.") from None
    return value


def offer_id(value):
    url = platform_url(value, "funpay")
    match = re.fullmatch(r"/lots/offer/?", urlsplit(url).path)
    ids = re.findall(r"(?:^|&)id=([0-9]{1,14})(?=&|$)", urlsplit(url).query)
    if not match or len(ids) != 1 or int(ids[0]) == 0:
        raise ResellError("Нужна ссылка предложения FunPay /lots/offer?id=…")
    return str(int(ids[0]))


def record_balance(database, platform, amount, observed=None):
    if platform not in MARKETS:
        raise ResellError("Площадка должна быть funpay или playerok.")
    amount = money(amount)
    with database.session(write=True) as db:
        db.execute("INSERT OR REPLACE INTO rm_balance VALUES (?,?,?)",
                   (platform, amount, now() if observed is None else integer(observed, 0, now())))
        audit(db, "balance", platform)
