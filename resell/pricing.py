from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from statistics import median_low


class ResellError(ValueError):
    """A validation error safe to display to the owner."""


def integer(value, low=0, high=100_000_000):
    if type(value) is not int or not low <= value <= high:
        raise ResellError(f"Ожидается целое число от {low} до {high}.")
    return value


def money(value):
    """Parse RUB and return integer kopecks, without silent rounding."""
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


DEFAULTS = {
    "budget": 20000, "max_cost": 200, "target": 100, "min_price": 9000,
    "currency": "RUB", "min_profit": 1, "margin_bps": 1000, "reinvest": False,
    "sale_fee_bps": 2000, "buy_fee_bps": 0, "extra_cost": 0,
    "max_risk_bps": 4000, "ai_budget": 0
}
AMOUNTS = {"budget", "max_cost", "min_price", "min_profit", "extra_cost", "ai_budget"}
BPS = {"margin_bps", "sale_fee_bps", "buy_fee_bps", "max_risk_bps"}


def parse_settings(changes):
    if not isinstance(changes, dict) or not changes or changes.keys() - DEFAULTS.keys():
        raise ResellError("Неизвестный параметр. Сверьте имена со списком настроек.")
    result = {}
    for key, value in changes.items():
        if key in AMOUNTS:
            result[key] = money(value)
        elif key in BPS:
            result[key] = integer(value, high=9900 if key != "max_risk_bps" else 10000)
        elif key == "target":
            result[key] = integer(value, 1, 100)
        elif key == "reinvest" and type(value) is bool:
            result[key] = value
        elif key == "currency" and value == "RUB":
            result[key] = value
        else:
            raise ResellError("Валюта должна быть RUB, а reinvest — true или false.")
    return result


def ceiling(numerator, denominator):
    return -(-numerator // denominator)


@dataclass(frozen=True)
class Quote:
    price: int
    cost: int
    fee: int
    extra: int
    profit: int
    margin_bps: int
    market_price: int | None = None

    @property
    def competitive(self):
        return None if self.market_price is None else self.price <= self.market_price


class PricingEngine:
    def __init__(self, settings):
        self.settings = settings

    def acquisition(self, price):
        return price + ceiling(price * self.settings["buy_fee_bps"], 10000)

    def evaluate(self, price, cost, competitors=()):
        fee = ceiling(price * self.settings["sale_fee_bps"], 10000)
        extra = self.settings["extra_cost"]
        profit = price - cost - fee - extra
        market = median_low(competitors) if competitors else None
        return Quote(price, cost, fee, extra, profit, profit * 10000 // max(price, 1), market)

    def require_viable(self, price, cost):
        quote = self.evaluate(price, cost)
        if (price < max(1, self.settings["min_price"]) or
                quote.profit < max(0, self.settings["min_profit"]) or
                quote.margin_bps < self.settings["margin_bps"]):
            raise ResellError("Цена не покрывает расходы или ниже заданных ограничений.")
        return quote

    def recommend(self, cost, competitors=()):
        s = self.settings
        net = 10000 - s["sale_fee_bps"]
        after_margin = net - s["margin_bps"]
        if after_margin <= 0:
            raise ResellError("Сумма комиссии и минимальной маржи должна быть меньше 100%.")
        fixed = cost + s["extra_cost"]
        floor = max(s["min_price"], 1,
                    ceiling((fixed + s["min_profit"]) * 10000, net),
                    ceiling(fixed * 10000, after_margin))
        # Playerok карточки используют целые рубли. Учтите округление комиссии.
        price = ceiling(max(floor, median_low(competitors) if competitors else 0), 100) * 100
        quote = self.evaluate(price, cost, competitors)
        while quote.margin_bps < s["margin_bps"]:
            price += 100
            quote = self.evaluate(price, cost, competitors)
        return quote
