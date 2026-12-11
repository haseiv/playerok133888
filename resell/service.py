import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from .ai import AIProductGenerator
from .analytics import Analytics
from .inventory import InventoryManager
from .listings import ListingManager
from .market import MarketAnalyzer
from .orders import OrderManager
from .pricing import ResellError
from .procurement import ProcurementManager
from .storage import Database, audit


class ResellManager:
    def __init__(self, path, *, dry, timezone, scanner=(), key_hash_secret=""):
        self.dry = dry
        self.db = Database(path)
        self.market = MarketAnalyzer(self.db)
        self.inventory = InventoryManager(self.db, scanner, key_hash_secret)
        self.procurement = ProcurementManager(self.db, self.inventory, dry)
        self.generator = AIProductGenerator(self.db, dry)
        self.listings = ListingManager(self.db)
        self.orders = OrderManager(self.db, dry)
        self.analytics = Analytics(self.db, timezone)

    def toggle_stop(self, stop):
        with self.db.session(write=True) as db:
            db.execute("INSERT OR REPLACE INTO rm_settings VALUES ('stopped',?)", (json.dumps(stop),))
            audit(db, "emergency_stop" if stop else "resume", "resell")


def managers(db_path, owner_ids):
    raw = os.getenv("RESELL_OWNER_ID", "")
    if not raw:
        return None, {}
    if not raw.isascii() or not raw.isdecimal() or int(raw) not in owner_ids:
        raise ResellError("RESELL_OWNER_ID должен входить в ADMIN_IDS.")
    folder = Path(db_path).parent / "resell"
    timezone = os.getenv("RESELL_TIMEZONE", "Europe/Samara")
    ZoneInfo(timezone)
    try:
        scanner = json.loads(os.getenv("RESELL_SCAN_COMMAND", "[]"))
    except json.JSONDecodeError:
        raise ResellError("RESELL_SCAN_COMMAND должен быть JSON-массивом аргументов.") from None
    if not isinstance(scanner, list) or any(not isinstance(s, str) or not s for s in scanner):
        raise ResellError("RESELL_SCAN_COMMAND должен быть JSON-массивом аргументов.")
    secret = os.getenv("RESELL_KEY_HASH_SECRET", "")
    if len(secret) < 32:
        raise ResellError("Задайте RESELL_KEY_HASH_SECRET (минимум 32 случайных символа).")
    result = {
        "r": ResellManager(folder / "live.db", dry=False, timezone=timezone,
                           scanner=scanner, key_hash_secret=secret),
        "d": ResellManager(folder / "dry.db", dry=True, timezone=timezone,
                           key_hash_secret=secret + "/dry-run"),
    }
    for manager in result.values():
        manager.db.initialize()
    return int(raw), result
