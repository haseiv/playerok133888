from dataclasses import dataclass
from decimal import Decimal, InvalidOperation


class ResellError(ValueError):
    """Validation error safe to display to the owner."""


DEFAULT_PRICE = 9000
MIN_PRICE = 9000


def integer(value, low=0, high=100_000_000):
    if type(value) is not int or not low <= value <= high:
        raise ResellError(f"Ожидается целое число от {low} до {high}.")
    return value


def money(value):
    try:
        if isinstance(value, bool):
            raise InvalidOperation
        amount = Decimal(str(value).replace(",", "."))
        if not amount.is_finite() or not 0 <= amount <= 1_000_000:
            raise InvalidOperation
        scaled = amount * 100
        if scaled != scaled.to_integral_value():
            raise InvalidOperation
        return int(scaled)
    except (InvalidOperation, ValueError):
        raise ResellError("Укажите сумму в рублях с точностью до копейки.") from None


def rub(value):
    return "—" if value is None else f"{Decimal(value) / 100:.2f} ₽"


def ceiling(numerator, denominator):
    return -(-numerator // denominator)


@dataclass(frozen=True)
class Quote:
    price: int
    fee: int
    extra: int
    profit: int


class PricingEngine:
    def __init__(self, settings):
        self.fee_bps = settings["sale_fee_bps"]
        self.extra = settings["extra_cost"]

    def evaluate(self, price, cost):
        fee = ceiling(price * self.fee_bps, 10000)
        return Quote(price, fee, self.extra, price - cost - fee - self.extra)

    def require_viable(self, price, cost):
        result = self.evaluate(price, cost)
        if price < MIN_PRICE or price % 100 or result.profit < 0:
            raise ResellError("Укажите цену от 90 ₽ целыми рублями. Она должна покрывать себестоимость и комиссию.")
        return result
