import json

from .funpay import clean, reference
from .inventory import InventoryManager, seal
from .market import MarketAnalyzer
from .pricing import PricingEngine, ResellError, money, rub
from .storage import audit, budget, committed_cost, now, require_running, settings


def select(candidates, limit, capacity):
    """Exact knapsack. Maximize unique units, then aggregate score, then save budget."""
    if limit <= 0 or capacity < 0:
        return []
    top = candidates[:limit]
    if sum(o["cost"] for o in top) <= capacity and len(top) == min(limit, len(candidates)):
        return top

    # A dominated plan can never win after adding more candidates.
    states = [{0: (0, ())}] + [{} for _ in range(limit)]
    for index, candidate in enumerate(candidates):
        for count in range(min(limit, index + 1), 0, -1):
            current = states[count]
            for cost, (score, indices) in states[count - 1].items():
                amount = cost + candidate["cost"]
                value = score + candidate["score"]
                if amount <= capacity and (amount not in current or current[amount][0] < value):
                    current[amount] = value, (*indices, index)
            best = -1
            keep = {}
            for cost in sorted(current):
                if current[cost][0] > best:
                    keep[cost] = current[cost]
                    best = current[cost][0]
            states[count] = keep
    for current in reversed(states):
        if current:
            _, indices = max(current.items(), key=lambda p: (p[1][0], -p[0]))[1]
            return [candidates[i] for i in indices]
    return []


class ProcurementManager:
    def __init__(self, database, inventory, dry=False):
        self.database = database
        self.inventory = inventory
        self.dry = dry

    def plan(self):
        with self.database.session(write=True) as db:
            require_running(db)
            config = settings(db)
            existing = db.execute("""
                SELECT offer_id,fingerprint,state,estimate FROM rm_purchase WHERE state <> 'cancelled'
            """).fetchall()
            ids = {x["offer_id"] for x in existing}
            fingerprints = {x["fingerprint"] for x in existing}
            candidates = [o for o in MarketAnalyzer.rank(db, config)
                          if o["id"] not in ids and o["fingerprint"] not in fingerprints]
            queued = sum(x["estimate"] for x in existing if x["state"] == "queued")
            selected = select(candidates, config["target"] - len(existing),
                              budget(db, config) - committed_cost(db) - queued)
            db.executemany("""
                INSERT INTO rm_purchase(offer_id,fingerprint,snapshot,estimate,state,created)
                VALUES (?,?,?,?,'queued',?)
            """, [(o["id"], o["fingerprint"], json.dumps(o, ensure_ascii=False), o["cost"], now())
                  for o in selected])
            audit(db, "purchase_plan", len(selected))
            return len(selected)

    def pending(self, db, purchase, state):
        row = db.execute("SELECT * FROM rm_purchase WHERE id=?", (purchase,)).fetchone()
        if not row or row["state"] != state:
            raise ResellError(f"Закупка должна находиться в состоянии {state}.")
        return row

    def approve(self, purchase, current_total, balance):
        total, available = money(current_total), money(balance)
        with self.database.session(write=True) as db:
            require_running(db)
            row = self.pending(db, purchase, "queued")
            config = settings(db)
            snapshot = json.loads(row["snapshot"])
            engine = PricingEngine(config)
            offer = next((o for o in MarketAnalyzer.rank(db, config)
                          if o["id"] == row["offer_id"] and o["fingerprint"] == row["fingerprint"]), None)
            if offer is None or any(offer[key] != snapshot[key]
                                    for key in ("seller", "license", "license_type")):
                raise ResellError("Предложение изменилось или устарело. Отмените и пересоберите очередь.")
            if (total != row["estimate"] or total != offer["cost"] or
                    engine.acquisition(offer["price"]) != total):
                raise ResellError("Итоговая цена изменилась. Обновите снимок рынка и пересоберите очередь.")
            if db.execute("SELECT 1 FROM rm_purchase WHERE state='approved'").fetchone():
                raise ResellError("Сначала завершите или отмените предыдущую подтверждённую закупку.")
            if (total > config["max_cost"] or total > available or
                    total > budget(db, config) - committed_cost(db)):
                raise ResellError("Нарушен лимит или недостаточно средств.")
            db.execute("UPDATE rm_purchase SET state='approved',approved=?,approved_at=? WHERE id=?",
                       (total, now(), purchase))
            db.execute("INSERT OR REPLACE INTO rm_balance VALUES ('funpay',?,?)", (available, now()))
            audit(db, "purchase_approved", purchase)

    def cancel(self, purchase, no_payment=False):
        with self.database.session(write=True) as db:
            row = db.execute("SELECT state FROM rm_purchase WHERE id=?", (purchase,)).fetchone()
            if not row or row["state"] not in ("queued", "approved") or (
                    row["state"] == "approved" and no_payment is not True):
                raise ResellError("Отмена подтверждённой закупки требует подтверждения, что оплаты не было.")
            db.execute("UPDATE rm_purchase SET state='cancelled' WHERE id=?", (purchase,))
            audit(db, "purchase_cancelled", purchase)

    def record_purchase(self, purchase, order_id, receipt, actual):
        order_id, actual = reference(order_id), money(actual)
        receipt = seal(clean(receipt, 4000).encode("utf-8"))
        with self.database.session(write=True) as db:
            prior = db.execute("SELECT * FROM rm_purchase WHERE id=?", (purchase,)).fetchone()
            if prior and prior["state"] == "purchased":
                if (prior["reference"], prior["actual"]) != (order_id, actual):
                    raise ResellError("Покупка уже учтена с другим чеком или суммой.")
                return
            row = self.pending(db, purchase, "approved")
            if actual > row["approved"]:
                raise ResellError("Сумма в чеке превышает подтверждённый лимит.")
            if db.execute("SELECT 1 FROM rm_purchase WHERE reference=?", (order_id,)).fetchone():
                raise ResellError("Этот номер покупки уже использован.")
            db.execute("""
                UPDATE rm_purchase SET state='purchased',actual=?,reference=?,receipt=?,purchased_at=?
                WHERE id=?
            """, (actual, order_id, receipt, now(), purchase))
            db.execute("UPDATE rm_balance SET amount=MAX(0,amount-?),observed=? WHERE platform='funpay'",
                       (actual, now()))
            audit(db, "purchase_completed", purchase)

    def complete(self, purchase, order_id, receipt, actual, kind, value, filename=None):
        self.record_purchase(purchase, order_id, receipt, actual)
        with self.database.session() as db:
            existing = db.execute("SELECT sku FROM rm_stock WHERE purchase=?", (purchase,)).fetchone()
            if existing:
                return existing["sku"]
        payload, name, digest = self.inventory.prepare_payload(kind, value, filename, dry=self.dry)
        with self.database.session(write=True) as db:
            row = self.pending(db, purchase, "purchased")
            existing = db.execute("SELECT sku FROM rm_stock WHERE purchase=?", (purchase,)).fetchone()
            if existing:
                return existing["sku"]
            offer = json.loads(row["snapshot"])
            engine = PricingEngine(settings(db))
            quote = engine.recommend(row["actual"], list(offer["comparables"].values()))
            sku = InventoryManager.insert(db, purchase, row["actual"], quote.price, offer["license_type"],
                                          payload, kind, name, digest)
            audit(db, "stock_added", sku)
            return sku

    def simulate(self):
        if not self.dry:
            raise ResellError("Симуляция доступна только в Dry Run.")
        with self.database.session() as db:
            queue = db.execute("""
                SELECT p.id,p.state,p.estimate FROM rm_purchase p
                WHERE p.state IN ('queued','approved')
                   OR (p.state='purchased' AND NOT EXISTS (
                       SELECT 1 FROM rm_stock s WHERE s.purchase=p.id
                   ))
                ORDER BY CASE p.state WHEN 'approved' THEN 0 ELSE 1 END,p.id
            """).fetchall()
        for row in queue:
            with self.database.session() as db:
                require_running(db)
                config = settings(db)
                remaining = budget(db, config) - committed_cost(db)
            estimate = row["estimate"]
            if row["state"] == "queued":
                self.approve(row["id"], rub(estimate).split()[0], rub(remaining).split()[0])
            self.complete(row["id"], f"TEST-{row['id']}", "Учебный чек",
                          rub(estimate).split()[0], "text", f"ТЕСТОВЫЙ ТОВАР {row['id']}")
        return len(queue)
