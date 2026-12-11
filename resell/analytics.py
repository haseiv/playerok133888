import csv
import io
import json
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .pricing import ResellError, rub
from .storage import budget, committed_cost, settings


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


def csv_bytes(headers, rows):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(["'" + cell if isinstance(cell, str) and cell.lstrip().startswith(
            ("=", "+", "-", "@", "\t", "\r", "\n")) else cell for cell in row])
    return stream.getvalue().encode("utf-8-sig")


class Analytics:
    def __init__(self, database, timezone):
        self.database = database
        self.timezone = timezone

    def report(self, period):
        since = period_start(period, self.timezone)
        counts, categories = Counter(), Counter()
        gross = fees = cost = extra = refunds = fee_refunds = recognized_refunds = 0
        with self.database.session() as db:
            rows = db.execute("""
                SELECT o.*, p.snapshot FROM rm_order o JOIN rm_stock s ON o.sku=s.sku
                JOIN rm_purchase p ON s.purchase=p.id
                WHERE o.delivered>=? OR o.refunded>=?
            """, (since, since)).fetchall()
            for row in rows:
                profit = 0
                if row["delivered"] is not None and row["delivered"] >= since:
                    counts[row["sku"]] += 1
                    gross += row["gross"]
                    fees += row["fee"]
                    cost += row["cost"]
                    extra += row["extra"]
                    profit += row["gross"] - row["fee"] - row["cost"] - row["extra"]
                if row["refunded"] and row["refunded"] >= since:
                    refunds += row["refund"]
                    if row["delivered"] is not None:
                        fee_refunds += row["refund_fee"]
                        recognized_refunds += row["refund"]
                        profit += row["refund_fee"] - row["refund"]
                categories[json.loads(row["snapshot"])["category"]] += profit
            unsold = [r[0] for r in db.execute("SELECT sku FROM rm_stock ORDER BY sku") if r[0] not in counts]
            purchases = db.execute("""
                SELECT COALESCE(SUM(actual),0) FROM rm_purchase WHERE purchased_at>=?
            """, (since,)).fetchone()[0]
            ai, reserved = db.execute("""
                SELECT COALESCE(SUM(cost),0),COALESCE(SUM(reserved),0) FROM rm_ai_charge WHERE created>=?
            """, (since,)).fetchone()
        number = counts.total()
        profit = gross - fees - cost - extra + fee_refunds - recognized_refunds - ai - reserved
        invested = cost + extra + ai + reserved
        return {"gross": gross, "fees": fees - fee_refunds, "cost": cost, "extra": extra,
                "refunds": refunds, "ai": ai, "ai_reserved": reserved, "profit": profit,
                "purchases": purchases, "roi": None if invested == 0 else round(profit * 100 / invested, 2),
                "average": None if number == 0 else gross // number,
                "number": number, "leaders": counts.most_common(),
                "unsold": unsold, "categories": categories.most_common()}

    def export(self, period):
        report = self.report(period)
        rows = [("Итог", key, value) for key, value in report.items()
                if key not in {"leaders", "unsold", "categories"}]
        rows.extend(("Продажи по SKU", sku, n) for sku, n in report["leaders"])
        rows.extend(("Без продаж", sku, 0) for sku in report["unsold"])
        rows.extend(("Прибыль по категории", category, n) for category, n in report["categories"])
        return csv_bytes(("Раздел", "Показатель", "Значение (деньги в копейках)"), rows)

    def dashboard(self):
        with self.database.session() as db:
            config = settings(db)
            balance = {r["platform"]: (r["amount"], r["observed"]) for r in db.execute("SELECT * FROM rm_balance")}
            products = db.execute("SELECT COUNT(*) FROM rm_stock").fetchone()[0]
            cards, linked = db.execute("SELECT COUNT(*),COALESCE(SUM(active),0) FROM rm_listing").fetchone()
            spent = db.execute("SELECT COALESCE(SUM(actual),0) FROM rm_purchase").fetchone()[0]
            quota, committed = budget(db, config), committed_cost(db)
        def fmt(platform):
            if platform not in balance:
                return "не указан"
            value, date = balance[platform]
            at = datetime.fromtimestamp(date, ZoneInfo(self.timezone)).strftime("%d.%m %H:%M")
            return f"{rub(value)} (снимок {at})"
        report = self.report("all")
        return (
            f"FunPay: {fmt('funpay')}\nPlayerok: {fmt('playerok')}\n"
            f"Бюджет: {rub(config['budget'])} · с реинвестированием: {rub(quota)}\n"
            f"Закупки: {rub(spent)} · резерв: {rub(committed - spent)}\n"
            f"Склад: {products} · карточки: {cards} · активных лотов по учёту: {linked}\n"
            f"Продажи сегодня: {self.report('day')['number']}\n"
            f"Прибыль: {rub(report['profit'])}\n"
            f"ИИ: {rub(report['ai'])} · неразрешённый резерв: {rub(report['ai_reserved'])}"
        )
