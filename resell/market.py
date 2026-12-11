import hashlib
import json
import re
import unicodedata

from .funpay import clean, offer_id, platform_url
from .pricing import PricingEngine, ResellError, integer, money
from .storage import audit, now, settings


MARKET_MAX_AGE = 7 * 86400
MAX_ACTIVE_OFFERS = 500
PRIORITIES = ("ресурспак", "карты minecraft", "схематик", "сборк", "настройк",
              "fps", "гайд", "discord", "шаблон")
FACT_FIELDS = ("characteristics", "contents", "benefits", "instructions")


def _bool(data, key):
    value = data.get(key, False)
    if type(value) is not bool:
        raise ResellError(f"{key} должен быть true или false.")
    return value


def parse_offer(data):
    if not isinstance(data, dict):
        raise ResellError("Предложение должно быть объектом JSON.")
    id_ = offer_id(data.get("url"))
    license_type = data.get("license_type")
    if license_type not in ("single", "repeatable"):
        raise ResellError("Лицензия должна быть single или repeatable.")
    listing_urls = data.get("comparables", [])
    if not isinstance(listing_urls, list) or len(listing_urls) > 30:
        raise ResellError("Укажите до 30 сопоставимых предложений.")
    rivals = {}
    for item in listing_urls:
        if not isinstance(item, dict):
            raise ResellError("Сравнение должно содержать url и price.")
        url = platform_url(item.get("url"), "playerok")
        rivals[url.split("?")[0].rstrip("/")] = money(item.get("price"))
    facts = data.get("facts", {})
    if not isinstance(facts, dict) or facts.keys() - set(FACT_FIELDS):
        raise ResellError("Неверные поля facts.")
    for key, items in facts.items():
        if not isinstance(items, list) or len(items) > 8:
            raise ResellError("Характеристики должны быть списком до 8 строк.")
        facts[key] = [clean(item, 240) for item in items]
    sales = data.get("sales_30d")
    evidence = data.get("demand_url")
    if sales is not None:
        sales = integer(sales)
        evidence = platform_url(evidence, "playerok")
    risk = data.get("risk_bps")
    rating = data.get("seller_rating_bps")
    title = clean(data.get("title"), 160)
    normalized = unicodedata.normalize("NFKC", title).casefold().replace("ё", "е")
    fingerprint = hashlib.sha256(re.sub(r"[\W_]+", "", normalized).encode()).hexdigest()
    if not re.search(r"[^\W_]", normalized):
        raise ResellError("Название должно содержать буквы или цифры.")
    return {
        "id": id_, "fingerprint": fingerprint, "url": f"https://funpay.com/lots/offer?id={id_}",
        "title": title, "category": clean(data.get("category"), 100),
        "description": clean(data.get("description", ""), 2000, True),
        "seller": clean(data.get("seller"), 120),
        "seller_rating_bps": None if rating is None else integer(rating, high=10000),
        "reviews": integer(data.get("reviews", 0)),
        "price": money(data.get("price")), "facts": facts,
        "available": _bool(data, "available"), "allowed": _bool(data, "allowed"),
        "rights_verified": _bool(data, "rights_verified"), "license_type": license_type,
        "license": clean(data.get("license", ""), 1500, True),
        "comparables": rivals, "sales_30d": sales, "demand_url": evidence if sales is not None else None,
        "risk_bps": None if risk is None else integer(risk, high=10000),
    }


class MarketAnalyzer:
    def __init__(self, database):
        self.database = database

    def import_snapshot(self, values):
        if not isinstance(values, list) or not 1 <= len(values) <= 500:
            raise ResellError("Загрузите JSON-массив от 1 до 500 предложений.")
        offers = [parse_offer(data) for data in values]
        if len({offer["id"] for offer in offers}) != len(offers):
            raise ResellError("Повторяющиеся ID в импорте.")
        timestamp = now()
        with self.database.session(write=True) as db:
            db.executemany("INSERT OR REPLACE INTO rm_offer VALUES (?,?,?,?)", [
                (o["id"], o["fingerprint"], json.dumps(o, ensure_ascii=False), timestamp) for o in offers
            ])
            cutoff = timestamp - MARKET_MAX_AGE
            active = db.execute("SELECT COUNT(*) FROM rm_offer WHERE observed>=?", (cutoff,)).fetchone()[0]
            if active > MAX_ACTIVE_OFFERS:
                raise ResellError("В рынке уже 500 актуальных предложений.")
            db.execute("""
                DELETE FROM rm_offer WHERE observed<? AND NOT EXISTS (
                    SELECT 1 FROM rm_purchase p WHERE p.offer_id=rm_offer.id
                )
            """, (cutoff,))
            audit(db, "market_import", len(offers))
        return len(offers)

    @staticmethod
    def rank(db, config):
        engine = PricingEngine(config)
        seen = set()
        candidates = []
        for row in db.execute("SELECT data, observed FROM rm_offer WHERE observed >= ?",
                              (now() - MARKET_MAX_AGE,)):
            offer = json.loads(row["data"])
            cost = engine.acquisition(offer["price"])
            if (not (offer["available"] and offer["allowed"] and offer["rights_verified"] and offer["license"])
                    or cost > config["max_cost"] or offer["risk_bps"] is None
                    or offer["risk_bps"] > config["max_risk_bps"]):
                continue
            quote = engine.recommend(cost, list(offer["comparables"].values()))
            if quote.competitive is False:
                continue
            sales = offer["sales_30d"]
            seller = offer["seller_rating_bps"]
            # Zero and unknown demand remain distinguishable in all reports.
            demand = 0 if sales is None else min(sales, 30)
            profit = min(25, quote.margin_bps * 25 // 10000)
            supply = 0 if seller is None else seller * min(offer["reviews"], 25) * 15 // 250000
            risk = (10000 - offer["risk_bps"]) * 15 // 10000
            competition = max(0, 10 - len(offer["comparables"])) if offer["comparables"] else 0
            priority = 5 if any(k in offer["category"].casefold() for k in PRIORITIES) else 0
            candidates.append(offer | {"score": demand + profit + supply + risk + competition + priority,
                                       "cost": cost, "recommended": quote.price,
                                       "profit": quote.profit, "observed": row["observed"]})
        for offer in sorted(candidates, key=lambda o: (-o["score"], o["cost"], int(o["id"]))):
            if offer["fingerprint"] not in seen:
                seen.add(offer["fingerprint"])
                yield offer

    def find(self):
        with self.database.session() as db:
            return list(self.rank(db, settings(db)))


def dry_catalog():
    categories = ("Ресурспаки Minecraft", "Карты Minecraft", "Схематики", "Сборки модов",
                  "Игровые настройки", "Конфигурации FPS", "Игровые гайды",
                  "Шаблоны Discord", "Цифровые шаблоны")
    return [
        {"url": f"https://funpay.com/lots/offer?id={900000000 + i}",
         "title": f"ТЕСТ · {categories[i % len(categories)]} · набор {i + 1}",
         "category": categories[i % len(categories)], "description": "Синтетический пример.",
         "seller": "TEST", "seller_rating_bps": 9400, "reviews": 30, "price": "2.00",
         "available": True, "allowed": True, "rights_verified": True,
         "license": "Синтетическая лицензия для теста.",
         "license_type": "single" if i % 2 == 0 else "repeatable",
         "risk_bps": 1000, "sales_30d": i % 12, "demand_url": "https://playerok.com/",
         "comparables": [{"url": "https://playerok.com/", "price": "90"}],
         "facts": {"contents": ["Тестовая инструкция"], "instructions": ["Откройте текстовый файл."]}}
        for i in range(100)
    ]
