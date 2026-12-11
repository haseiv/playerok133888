from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .pricing import ResellError, rub


PERIODS = {"day": "Сегодня", "week": "7 дней", "month": "Этот месяц", "all": "Всё время"}


def period_start(period, timezone):
    local = datetime.now(ZoneInfo(timezone))
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "day":
        return int(start.timestamp())
    if period == "week":
        return int((start - timedelta(days=6)).timestamp())
    if period == "month":
        return int(start.replace(day=1).timestamp())
    if period == "all":
        return 0
    raise ResellError("Неизвестный период.")


class Analytics:
    def __init__(self, database, timezone):
        self.database = database
        self.timezone = timezone

    def report(self, period="all"):
        since = period_start(period, self.timezone)
        with self.database.session() as db:
            products = db.execute("SELECT COUNT(*) FROM rm_stock").fetchone()[0]
            sales = db.execute("""
                SELECT COUNT(*) AS number, COALESCE(SUM(o.gross),0) AS gross,
                       COALESCE(SUM(o.fee),0) AS fee, COALESCE(SUM(o.cost),0) AS cost,
                       COALESCE(SUM(o.extra),0) AS extra,
                       COALESCE(SUM(json_extract(s.source,'$.cost_known')=0),0) AS unknown
                FROM rm_order o JOIN rm_stock s ON s.sku=o.sku WHERE o.delivered>=?
            """, (since,)).fetchone()
            refunds = db.execute("""
                SELECT COALESCE(SUM(refund),0) AS total,
                       COALESCE(SUM(CASE WHEN delivered IS NOT NULL THEN refund END),0) AS recognized,
                       COALESCE(SUM(CASE WHEN delivered IS NOT NULL THEN refund_fee END),0) AS fee_recovered
                FROM rm_order WHERE refunded>=?
            """, (since,)).fetchone()
        fee = sales["fee"] - refunds["fee_recovered"]
        return {"products": products, "sales": sales["number"], "gross": sales["gross"],
                "cost": sales["cost"], "fee": fee, "extra": sales["extra"],
                "refunds": refunds["total"],
                "profit": sales["gross"] - sales["cost"] - fee - sales["extra"] - refunds["recognized"],
                "unknown_cost_sales": sales["unknown"]}

    def summary(self, period="all"):
        data = self.report(period)
        amount_labels = {"gross": "Оборот", "cost": "Себестоимость проданных товаров",
                         "fee": "Комиссии", "extra": "Дополнительные расходы",
                         "refunds": "Возвраты", "profit": "Прибыль по учтённым расходам"}
        lines = [f"Товаров: {data['products']} · продаж: {data['sales']}"]
        lines += [f"{label}: {rub(data[key])}" for key, label in amount_labels.items()]
        if data["unknown_cost_sales"]:
            lines.append(f"Продаж без указанной себестоимости: {data['unknown_cost_sales']}.")
        return "\n".join(lines)
