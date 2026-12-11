import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .pricing import ResellError


SCHEMA = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
STOCK_SCHEMA = Path(__file__).with_name("stock-v2.sql").read_text(encoding="utf-8")
SCHEMA_VERSION = 2
DEFAULTS = {"sale_fee_bps": 2000, "extra_cost": 0, "ai_budget": 0}


class Database:
    def __init__(self, path):
        self.path = Path(path)

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("PRAGMA journal_mode = WAL")
            # A parent table must be rebuilt for v1. Check all foreign keys before committing.
            db.execute("PRAGMA foreign_keys = OFF")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                for statement in (STOCK_SCHEMA + SCHEMA).split(";"):
                    if statement.strip():
                        db.execute(statement)
            elif version == 1:
                self._migrate_stock(db)
            elif version != SCHEMA_VERSION:
                raise ResellError("Версия базы магазина не поддерживается.")
            if version < SCHEMA_VERSION:
                if db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ResellError("Нарушена целостность базы магазина. Миграция отменена.")
                db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _migrate_stock(db):
        db.execute(STOCK_SCHEMA.replace("CREATE TABLE rm_stock", "CREATE TABLE rm_stock_next", 1))
        db.execute("""
            INSERT INTO rm_stock_next
            SELECT s.sku,
                   json_object('title',json_extract(p.snapshot,'$.title'),
                               'description',COALESCE(json_extract(p.snapshot,'$.description'),''),
                               'categories',json_array(json_extract(p.snapshot,'$.category')),
                               'facts',json(COALESCE(json_extract(p.snapshot,'$.facts'),'{}')),
                               'rights',json_extract(p.snapshot,'$.license')),
                   s.cost,s.price,s.license_type,s.payload,s.payload_kind,s.filename,s.hash,s.created
            FROM rm_stock s JOIN rm_purchase p ON p.id=s.purchase
        """)
        db.execute("DROP TABLE rm_stock")
        db.execute("ALTER TABLE rm_stock_next RENAME TO rm_stock")
        # Previous purchase rows are historical and remain available in the database.
        audit(db, "shop_migration", SCHEMA_VERSION)

    @contextmanager
    def session(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        finally:
            db.close()

    def backup(self, destination):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
        target = sqlite3.connect(destination)
        try:
            with self.session() as db:
                db.backup(target)
            if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ResellError("Проверка резервной копии не прошла.")
        except Exception:
            target.close()
            destination.unlink()
            raise
        finally:
            target.close()

def now():
    return int(time.time())


def settings(db):
    return DEFAULTS | {r["key"]: json.loads(r["value"]) for r in db.execute(
        "SELECT * FROM rm_settings WHERE key IN ('sale_fee_bps','extra_cost','ai_budget','stopped')"
    )}


def require_running(db):
    if settings(db).get("stopped"):
        raise ResellError("Магазин на паузе. Возобновите работу в разделе «Заказы».")


def audit(db, event, subject):
    db.execute("INSERT INTO rm_log(event,subject,created) VALUES (?,?,?)", (event, str(subject), now()))
