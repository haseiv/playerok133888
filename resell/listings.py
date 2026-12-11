import io
import json
import zipfile
from urllib.parse import unquote, urlsplit

from .cards import build_card
from .validation import clean, playerok_url
from .pricing import PricingEngine, ResellError, money
from .storage import audit, now, require_running, settings


CARD_SQL = """
    SELECT s.*,l.card,l.queued,l.lot_id,l.delivery,l.published_price,l.active,
           (SELECT COUNT(*) FROM rm_image i WHERE i.sku=s.sku) AS images
    FROM rm_stock s
    LEFT JOIN rm_listing l ON l.sku=s.sku
"""


def lot_key(value):
    value = clean(value, 500)
    if value.startswith("https://"):
        url = playerok_url(value)
        parts = urlsplit(url).path.strip("/").split("/")
        if len(parts) != 2 or parts[0] != "products":
            raise ResellError("Укажите ссылку на товар Playerok.")
        value = unquote(parts[1])
    if not 1 <= len(value) <= 250 or not all(c.isalnum() or c in "-_" for c in value):
        raise ResellError("Укажите ID лота или его ссылку с Playerok.")
    return value.casefold()


def get_card(db, sku):
    row = db.execute(CARD_SQL + " WHERE s.sku=?", (sku,)).fetchone()
    if not row:
        raise ResellError("Неизвестный SKU.")
    return row


class ListingManager:
    def __init__(self, database):
        self.database = database

    def change_prices(self, values):
        if not isinstance(values, dict) or not 1 <= len(values) <= 100:
            raise ResellError("Укажите цены для 1–100 SKU.")
        with self.database.session(write=True) as db:
            engine = PricingEngine(settings(db))
            if set(values) == {"all"}:
                values = {row["sku"]: values["all"] for row in db.execute("SELECT sku FROM rm_stock")}
            for sku, value in values.items():
                price = money(value)
                row = get_card(db, sku)
                engine.require_viable(price, row["cost"])
                if row["price"] == price:
                    continue
                db.execute("UPDATE rm_stock SET price=? WHERE sku=?", (price, sku))
                db.execute("INSERT INTO rm_price(sku,old,new,created) VALUES (?,?,?,?)",
                           (sku, row["price"], price, now()))
            audit(db, "price_batch", len(values))

    @staticmethod
    def _check_draft(row, engine):
        if not row["card"]:
            raise ResellError("Нужна карточка.")
        card = json.loads(row["card"])
        if any(not isinstance(card.get(key), str) or not card[key].strip()
               for key in ("title", "category", "description")):
            raise ResellError("Заполните название, категорию и описание.")
        if not row["images"]:
            raise ResellError("Добавьте изображение.")
        engine.require_viable(row["price"], row["cost"])

    def queue(self):
        with self.database.session(write=True) as db:
            require_running(db)
            missing = db.execute("""
                SELECT s.sku,s.source FROM rm_stock s LEFT JOIN rm_listing l ON l.sku=s.sku
                WHERE l.sku IS NULL
            """)
            db.executemany("INSERT INTO rm_listing(sku,card) VALUES (?,?)", [
                (row["sku"], json.dumps(build_card(json.loads(row["source"])), ensure_ascii=False))
                for row in missing
            ])
            rows = db.execute(CARD_SQL + " WHERE l.lot_id IS NULL ORDER BY s.sku").fetchall()
            engine = PricingEngine(settings(db))
            count, rejected = 0, []
            for row in rows:
                try:
                    self._check_draft(row, engine)
                except ResellError as exc:
                    rejected.append((row["sku"], str(exc)))
                    if row["queued"]:
                        db.execute("UPDATE rm_listing SET queued=0 WHERE sku=?", (row["sku"],))
                    continue
                db.execute("UPDATE rm_listing SET queued=1 WHERE sku=?", (row["sku"],))
                count += 1
            audit(db, "listing_queue", count)
            return count, rejected

    def bind(self, sku, lot_id, price, delivery):
        lot_id, price = lot_key(lot_id), money(price)
        if delivery not in ("manual", "native") or price % 100:
            raise ResellError("Режим должен быть manual или native, цена в целых рублях.")
        with self.database.session(write=True) as db:
            require_running(db)
            row = get_card(db, sku)
            if not row["queued"] and not row["lot_id"]:
                raise ResellError("Сначала подготовьте и поставьте карточку в очередь.")
            if not row["lot_id"]:
                self._check_draft(row, PricingEngine(settings(db)))
            if row["lot_id"] and (row["lot_id"], row["delivery"]) != (lot_id, delivery):
                raise ResellError("SKU уже связан с другим объявлением или способом выдачи.")
            if row["delivery"] == "native" and delivery != "native":
                raise ResellError("Данные уже раскрыты для штатной выдачи. Выберите native.")
            if delivery == "native" and row["payload_kind"] != "text":
                raise ResellError("Для хранения файлов выберите ручную выдачу.")
            if db.execute("SELECT 1 FROM rm_listing WHERE lot_id=? AND sku<>?", (lot_id, sku)).fetchone():
                raise ResellError("Такой лот уже связан с другим SKU.")
            PricingEngine(settings(db)).require_viable(price, row["cost"])
            self._check_stock(db, row)
            db.execute("""
                UPDATE rm_listing SET lot_id=?,delivery=?,published_price=?,queued=0,active=1 WHERE sku=?
            """, (lot_id, delivery, price, sku))
            audit(db, "listing_bound", sku)

    @staticmethod
    def _check_stock(db, row):
        if row["license_type"] == "single" and db.execute(
            "SELECT 1 FROM rm_allocation WHERE sku=?", (row["sku"],)
        ).fetchone():
            raise ResellError("Одноразовый товар закреплён за заказом.")

    def set_active(self, sku, active):
        with self.database.session(write=True) as db:
            row = get_card(db, sku)
            if not row["lot_id"]:
                raise ResellError("У карточки нет связанного объявления.")
            if active:
                require_running(db)
                self._check_stock(db, row)
                PricingEngine(settings(db)).require_viable(row["published_price"], row["cost"])
            db.execute("UPDATE rm_listing SET active=? WHERE sku=?", (int(active), sku))
            audit(db, "listing_active" if active else "listing_inactive", sku)

    def export(self, limit=7, offset=0, sku=None):
        with self.database.session() as db:
            result = io.BytesIO()
            engine = PricingEngine(settings(db))
            clauses = " WHERE l.queued=1 AND l.lot_id IS NULL"
            args = []
            if sku:
                clauses += " AND s.sku=?"
                args.append(sku)
            cards = db.execute(CARD_SQL + clauses + " ORDER BY s.sku LIMIT ? OFFSET ?",
                               [*args, limit, offset]).fetchall()
            with zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as out:
                total_bytes = 0
                for row in cards:
                    self._check_draft(row, engine)
                    sku = row["sku"]
                    photos = []
                    for image in db.execute("SELECT * FROM rm_image WHERE sku=? ORDER BY slot", (sku,)):
                        total_bytes += len(image["content"])
                        if total_bytes > 35 * 1024 * 1024:
                            raise ResellError("Архив слишком большой. Экспортируйте меньше карточек.")
                        name = f"image-{image['slot']}.jpg"
                        out.writestr(f"{sku}/{name}", image["content"])
                        photos.append(name)
                    data = json.loads(row["card"]) | {
                        "sku": sku, "price_rub": row["price"] // 100, "images": photos,
                        "license_type": row["license_type"],
                        "delivery": "Данные товара Playerok или ручная выдача в чате сделки",
                    }
                    out.writestr(f"{sku}/card.json", json.dumps(data, ensure_ascii=False, indent=2))
                    lines = [data["title"], f"Категория: {data['category']}",
                             f"Цена: {data['price_rub']} ₽", "", data["description"]]
                    if data.get("instructions"):
                        lines += ["", "Инструкция покупателю", *data["instructions"]]
                    out.writestr(f"{sku}/Карточка.txt", "\n".join(lines))

        return result.getvalue(), len(cards)
