from .validation import clean, reference
from .inventory import unseal
from .listings import get_card, lot_key
from .pricing import PricingEngine, ResellError, money
from .storage import audit, now, require_running, settings


class OrderManager:
    def __init__(self, database, dry=False):
        self.database = database
        self.dry = dry

    def intake(self, order_id, lot_id, slug=None):
        """Route only an exact external lot identifier, allocating inventory atomically."""
        first, second = lot_id.casefold(), (slug or lot_id).casefold()
        with self.database.session(write=True) as db:
            matches = db.execute("""
                SELECT sku,lot_id,delivery,published_price FROM rm_listing WHERE lot_id IN (?,?)
            """, (first, second)).fetchall()
            if not matches:
                return None
            if len(matches) > 1:
                raise ResellError("Ссылка и ID лота указывают на разные SKU.")
            match = matches[0]
            lot_id = match["lot_id"]
            previous = db.execute("SELECT sku FROM rm_order WHERE id=?", (order_id,)).fetchone()
            sku = match["sku"]
            if previous:
                return sku, None
            item = get_card(db, sku)
            config = settings(db)
            gross = match["published_price"]
            quote = PricingEngine(config).evaluate(gross, item["cost"])
            single = item["license_type"] == "single"
            consumed = single and db.execute("SELECT 1 FROM rm_allocation WHERE sku=?", (sku,)).fetchone()
            state, note = "pending", None
            if consumed:
                state, note = "blocked", "Одноразовый товар закреплён за другим заказом."
            elif config.get("stopped"):
                state, note = "blocked", "Включена аварийная остановка. Проверьте сделку на сайте."
            db.execute("""
                INSERT INTO rm_order(id,sku,lot_id,state,gross,fee,extra,cost,created,note)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (order_id, sku, lot_id, state, gross, quote.fee, quote.extra, item["cost"], now(), note))
            if single and not consumed:
                db.execute("INSERT INTO rm_allocation VALUES (?,?)", (sku, order_id))
                db.execute("UPDATE rm_listing SET active=0 WHERE sku=?", (sku,))
            audit(db, "order_received", order_id)
            instructions = note or ("Проверьте штатную выдачу через «Данные товара» в сделке."
                                    if match["delivery"] == "native"
                                    else "Товар зарезервирован. Передайте его в чате сделки.")
            return sku, instructions

    def stock_payload(self, sku, order_id=None):
        """Allow access only to the owner, for a specific order or bound native listing."""
        with self.database.session(write=True) as db:
            require_running(db)
            row = get_card(db, sku)
            if order_id is None:
                if ((not row["lot_id"] and not row["queued"]) or row["payload_kind"] != "text" or
                        (row["lot_id"] and row["delivery"] != "native")):
                    raise ResellError("Нужна карточка в очереди либо связанный лот с режимом native.")
                db.execute("UPDATE rm_listing SET delivery='native' WHERE sku=?", (sku,))
                if row["license_type"] == "single" and db.execute(
                    "SELECT 1 FROM rm_allocation WHERE sku=?", (sku,)
                ).fetchone():
                    raise ResellError("Одноразовый товар уже закреплён за заказом.")
            else:
                order = self._get(db, order_id)
                if order["sku"] != sku or order["state"] != "pending":
                    raise ResellError("Заказ не ожидает эту выдачу.")
                if row["delivery"] == "native" and not self.dry:
                    raise ResellError("Покупателю доступны данные товара в оплаченной сделке Playerok.")
            payload = unseal(row["payload"])
            audit(db, "payload_accessed", order_id or sku)
            return row["payload_kind"], payload, row["filename"]

    @staticmethod
    def _get(db, order_id):
        row = db.execute("SELECT * FROM rm_order WHERE id=?", (order_id,)).fetchone()
        if not row:
            raise ResellError("Неизвестный заказ.")
        return row

    def unblock(self, order_id):
        with self.database.session(write=True) as db:
            require_running(db)
            row = self._get(db, order_id)
            if row["state"] != "blocked":
                raise ResellError("Заказ не заблокирован.")
            item = get_card(db, row["sku"])
            if item["license_type"] == "single":
                allocation = db.execute("SELECT order_id FROM rm_allocation WHERE sku=?",
                                        (row["sku"],)).fetchone()
                if not allocation or allocation["order_id"] != order_id:
                    raise ResellError("Товар закреплён за другим заказом. Требуется возврат через площадку.")
            db.execute("UPDATE rm_order SET state='pending',note=NULL WHERE id=?", (order_id,))
            audit(db, "order_unblocked", order_id)

    def settle(self, order_id, gross, fee, extra=0):
        gross, fee, extra = money(gross), money(fee), money(extra)
        if fee > gross:
            raise ResellError("Комиссия не может превосходить выручку.")
        with self.database.session(write=True) as db:
            row = self._get(db, order_id)
            if row["state"] != "pending":
                raise ResellError("Заказ уже учтён или заблокирован.")
            previous = db.execute(
                "SELECT 1 FROM rm_order WHERE sku=? AND delivered IS NOT NULL", (row["sku"],)
            ).fetchone()
            cost = 0 if previous else row["cost"]
            db.execute("""
                UPDATE rm_order SET state='delivered',gross=?,fee=?,extra=?,cost=?,delivered=? WHERE id=?
            """, (gross, fee, extra, cost, now(), order_id))
            audit(db, "order_delivered", order_id)
            return gross - fee - extra - cost

    def refund(self, order_id, amount, fee_recovered=0):
        amount, fee = money(amount), money(fee_recovered)
        with self.database.session(write=True) as db:
            row = self._get(db, order_id)
            if (row["state"] == "refunded" or not 0 < amount <= row["gross"] or
                    fee > min(amount, row["fee"])):
                raise ResellError("Проверьте сумму возврата и статус сделки.")
            if row["delivered"] is None and amount != row["gross"]:
                raise ResellError("До учёта выдачи можно зафиксировать полный возврат.")
            db.execute("""
                UPDATE rm_order SET state='refunded',refund=?,refund_fee=?,refunded=? WHERE id=?
            """, (amount, fee, now(), order_id))
            audit(db, "order_refund", order_id)

    def simulate(self, sku):
        if not self.dry:
            raise ResellError("Симуляция доступна только в Dry Run.")
        lot_id, order_id = f"TEST-{reference(sku)}", f"SALE-{reference(sku)}"
        with self.database.session() as db:
            require_running(db)
            row = get_card(db, sku)
            if row["lot_id"] != lot_id.casefold():
                raise ResellError("Привяжите тестовый лот через очередь объявлений.")
            quote = PricingEngine(settings(db)).evaluate(row["published_price"], row["cost"])
        self.intake(order_id, lot_id)
        self.stock_payload(sku, order_id)
        # Native fulfillment is simulated here. No transport is called.
        return self.settle(order_id, str(quote.price / 100), str(quote.fee / 100), str(quote.extra / 100))

    def manual_intake(self, order_id, lot_id):
        result = self.intake(reference(order_id), lot_key(lot_id))
        if not result:
            raise ResellError("Сначала привяжите ID лота к SKU.")
        return result

    def flag(self, order_id, message):
        note = clean(message, 500)
        with self.database.session(write=True) as db:
            row = self._get(db, order_id)
            if row["state"] != "pending":
                raise ResellError("Заказ уже учтён или заблокирован.")
            db.execute("UPDATE rm_order SET state='blocked',note=? WHERE id=?", (note, order_id))
            audit(db, "order_blocked", order_id)
