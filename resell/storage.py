import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from .pricing import DEFAULTS, ResellError, parse_settings


SCHEMA = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")


class Database:
    def __init__(self, path):
        self.path = Path(path)

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with self.session() as db:
            db.execute("PRAGMA journal_mode = WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nPRAGMA user_version = 1;\nCOMMIT;")
            elif version != 1:
                raise ResellError("Версия базы Resell Manager не поддерживается.")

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

    def configure(self, changes):
        changes = parse_settings(changes)
        with self.session(write=True) as db:
            current = settings(db)
            new = current | changes
            if new["sale_fee_bps"] + new["margin_bps"] >= 10000:
                raise ResellError("Комиссия и минимальная маржа в сумме должны быть ниже 100%.")
            committed = committed_cost(db)
            if ("budget" in changes or "reinvest" in changes) and budget(db, new) < committed:
                raise ResellError("Новый бюджет ниже расходов и действующих резервов.")
            db.executemany("INSERT OR REPLACE INTO rm_settings VALUES (?,?)",
                           [(k, json.dumps(v)) for k, v in changes.items()])
            audit(db, "settings", ",".join(sorted(changes)))


def now():
    return int(time.time())


def settings(db):
    return DEFAULTS | {r["key"]: json.loads(r["value"]) for r in db.execute("SELECT * FROM rm_settings")}


def stopped(db):
    return bool(settings(db).get("stopped", False))


def require_running(db):
    if stopped(db):
        raise ResellError("Ресейл остановлен. Сначала возобновите работу.")


def committed_cost(db):
    return db.execute("""
        SELECT COALESCE(SUM(CASE state WHEN 'purchased' THEN actual
                                      WHEN 'approved' THEN approved ELSE 0 END), 0)
          FROM rm_purchase
    """).fetchone()[0]


def budget(db, config):
    if not config["reinvest"]:
        return config["budget"]
    net = db.execute("""
        SELECT COALESCE(SUM(gross - fee - extra - cost
                           - COALESCE(refund, 0) + COALESCE(refund_fee, 0)), 0)
          FROM rm_order WHERE delivered IS NOT NULL
    """).fetchone()[0]
    ai = db.execute("SELECT COALESCE(SUM(cost + reserved), 0) FROM rm_ai_charge").fetchone()[0]
    return config["budget"] + max(0, net - ai)


def audit(db, event, subject):
    db.execute("INSERT INTO rm_log(event,subject,created) VALUES (?,?,?)", (event, str(subject), now()))
