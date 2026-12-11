import asyncio
import io
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.fernet import Fernet
from PIL import Image

import bot
import crypto
from config import cfg
from playerok import Order
from resell.ai import AIProductGenerator
from resell.inventory import archive_entries, seal, unseal
from resell.listings import get_card
from resell.pricing import ResellError
from resell.service import ResellManager
from resell.telegram import ResellPanel, import_template, report_csv


def archive(entries):
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as out:
        for path, data in entries:
            out.writestr(path, data)
    return target.getvalue()


def photo(color="brown"):
    stream = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(stream, "PNG")
    return stream.getvalue()


def product(folder, *, payload="KEY-TEST-1", preview=False, repeat=False, **edits):
    meta = {"title": f"Гайд {folder}", "description": "Подробный источник товара.",
            "rights": "Демонстрационная лицензия.",
            "license_type": "repeatable" if repeat else "single", "rights_confirmed": repeat,
            "categories": ["Гайды", "Другое"], "cost_rub": 2, "characteristics": ["Формат UTF-8"],
            "contents": ["Учебный материал"], "instructions": ["Откройте справку."]}
    entries = [(f"{folder}/product.json", json.dumps(meta | edits, ensure_ascii=False))]
    if isinstance(payload, dict):
        entries.extend((f"{folder}/{name}", data) for name, data in payload.items())
    else:
        entries.append((f"{folder}/key.txt", payload))
    if preview:
        entries.append((f"{folder}/cover.png", photo()))
    return entries


class ShopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        for setting in (patch.object(cfg, "fernet_key", Fernet.generate_key().decode()),
                        patch.object(crypto, "_fernet", None)):
            setting.start()
            self.addCleanup(setting.stop)
        self.live = self.manager("live")
        self.dry = self.manager("dry")

    def manager(self, mode, scanner=()):
        name = f"{mode}.db"
        m = ResellManager(Path(self.home.name) / name, dry=mode == "dry", timezone="Europe/Samara",
                          scanner=scanner, key_hash_secret="a-test-hash-secret-not-for-deployment")
        m.db.initialize()
        return m

    async def test_full_dry_run_100_via_telegram_import_without_network(self):
        m = self.dry
        entries = [e for i in range(100) for e in product(
            f"Item{i:03}", payload=f"SECRET-PAYLOAD-{i}", preview=i == 0)]
        content = archive(entries)
        msg = AsyncMock()
        msg.document = SimpleNamespace(file_size=len(content), file_name="catalog.zip")

        async def download(_file, destination, timeout):
            destination.write(content)

        msg.bot.download = AsyncMock(side_effect=download)
        panel = ResellPanel()
        panel.init(1234, {"r": self.live, "d": m})
        with patch.object(m.generator, "_request", AsyncMock()) as api:
            reply = await panel.submit(msg, m, "import", "")
            self.assertIn("добавлено: 100", reply)
            api.assert_not_awaited()
        msg.answer_document.assert_awaited_once()
        expected = [f"RM-{i:06d}" for i in range(1, 101)]
        self.assertEqual(0, len(panel.pending_cards(m)))
        self.assertEqual(100, len(m.catalog.upload(content).duplicates))
        pictures = archive([(f"{sku}.png", photo()) for sku in expected[1:]])
        self.assertEqual(99, m.inventory.image_upload(pictures, "photos.zip"))
        self.assertEqual(1, m.inventory.image_upload(
            archive([("RM-000001__1.png", photo("green"))]), "replacement.zip"))
        self.assertEqual((100, []), m.listings.queue())
        bundle, count = m.listings.export(limit=100)
        self.assertEqual(100, count)
        with zipfile.ZipFile(io.BytesIO(bundle)) as exported:
            self.assertEqual(300, len(exported.namelist()))
            card = json.loads(exported.read(f"{expected[0]}/card.json"))
            self.assertEqual(90, card["price_rub"])
            self.assertEqual(["Откройте справку."], card["instructions"])
            self.assertNotIn("SECRET-PAYLOAD", repr(card))
        m.listings.change_prices({"all": 110})
        with m.db.session() as db:
            self.assertEqual([11000], [r[0] for r in db.execute("SELECT DISTINCT price FROM rm_stock")])
        sku = expected[0]
        m.listings.bind(sku, f"TEST-{sku}", "110", "native")
        self.assertEqual(8600, m.orders.simulate(sku))
        with self.assertRaises(ResellError):
            m.orders.simulate(sku)
        m = self.manager("dry")
        self.assertEqual(0, self.live.analytics.report()["products"])
        stats = m.analytics.report()
        self.assertEqual((100, 1, 11000, 200, 2200, 8600),
                         tuple(stats[k] for k in ("products", "sales", "gross", "cost", "fee", "profit")))
        with m.db.session() as db:
            self.assertEqual(100, db.execute("SELECT COUNT(*) FROM rm_listing").fetchone()[0])

    async def test_archive_validation_skips_bad_products_and_keeps_good_ones(self):
        report = self.dry.catalog.upload(archive(
            product("ok", payload={"data/a.cfg": "a", "data/b.cfg": "b"}, preview=True) +
            product("bad_rights", rights="") +
            product("bad_file", payload={"evil.exe": b"MZtest"}) +
            product("unknown_repeat", repeat=True, rights_confirmed=False)
        ))
        self.assertEqual([("ok", "RM-000001")], report.added)
        self.assertEqual({"bad_rights", "bad_file", "unknown_repeat"}, {folder for folder, _ in report.rejected})
        bundle = product("Duplicate", payload={"x/new.txt": "b", "y/name.txt": "a"})
        self.assertEqual([("Duplicate", "RM-000001")], self.dry.catalog.upload(archive(bundle)).duplicates)
        with self.assertRaisesRegex(ResellError, "100"):
            self.dry.catalog.upload(archive([(f"p{i}/description.txt", "x") for i in range(101)]))
        with self.assertRaises(ResellError):
            self.dry.catalog.upload(archive([("../escape.txt", "file")]))
        with self.assertRaises(ResellError):
            list(archive_entries(archive([("a.png", photo()), (" A.png", photo())])))
        link = zipfile.ZipInfo("folder/link.txt")
        link.create_system = 3
        link.external_attr = (0o120777 << 16)
        with self.assertRaises(ResellError):
            self.dry.catalog.upload(archive([(link, "outside")]))
        self.assertIn("bad_rights", report_csv(report).decode("utf-8-sig"))
        self.assertEqual(1, len(self.dry.catalog.upload(import_template()).added))

    async def test_real_file_requires_scanner_and_checks_exit_status(self):
        content = archive(product("file", payload={"guide.txt": "CONTENT"}, repeat=True))
        self.assertEqual(0, len(self.live.catalog.upload(content).added))
        manager = self.manager("live", [sys.executable, "-c", "import sys; sys.exit(1)"])
        self.assertIn("проверку", manager.catalog.upload(content).rejected[0][1])
        scanner = "import pathlib,sys; sys.exit(pathlib.Path(sys.argv[1]).read_bytes() != b'CONTENT')"
        manager = self.manager("live", [sys.executable, "-c", scanner])
        self.assertEqual([("file", "RM-000001")], manager.catalog.upload(content).added)

    async def test_native_routing_prevents_double_allocation_and_duplicate_listing(self):
        m = self.dry
        inputs = product("a", preview=True) + product("b", payload={"data.txt": "file"}, repeat=True)
        self.assertEqual(2, len(m.catalog.upload(archive(inputs)).added))
        self.assertEqual([], await m.generator.generate(["RM-000001", "RM-000002"]))
        self.assertEqual((1, [("RM-000002", "Добавьте изображение.")]), m.listings.queue())
        m.inventory.image_upload(archive([("RM-000002.png", photo())]), "images.zip")
        self.assertEqual((2, []), m.listings.queue())
        m.orders.stock_payload("RM-000001")
        url = "https://playerok.com/products/test-listing"
        m.listings.bind("RM-000001", url, 90, "native")
        with self.assertRaises(ResellError):
            m.listings.bind("RM-000002", url + "?source=other", 90, "manual")
        with self.assertRaises(ResellError):
            m.listings.bind("RM-000001", "different-lot", 90, "native")
        m.listings.bind("RM-000002", "repeatable-lot", 90, "manual")

        panel = ResellPanel()
        panel.init(1234, {"r": m, "d": m})
        remote = AsyncMock()
        with patch.object(bot, "resell_panel", panel), patch.object(bot, "bot", remote, create=True), patch.object(
            bot.storage, "delivery_complete", AsyncMock(return_value=False)
        ), patch.object(bot.storage, "resolve_product", AsyncMock()) as legacy:
            event = Order("sale-first", "private-uuid", "A listing", "chat", "buyer", "test-listing")
            await bot.handle_order(event)
            await bot.handle_order(event)
            legacy.assert_not_awaited()
        self.assertEqual(1, remote.send_message.await_count)
        self.assertNotIn("KEY-TEST-1", str(remote.send_message.call_args))

        attempts = await asyncio.gather(*(asyncio.to_thread(
            m.orders.intake, f"C{i}", "test-listing") for i in range(6)))
        for _, note in attempts:
            self.assertIn("закреплён за другим", note)
        with m.db.session() as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM rm_allocation").fetchone()[0])

        for i in range(2):
            order_id = f"repeat-{i}"
            m.orders.intake(order_id, "repeatable-lot")
            self.assertEqual(b"file", m.orders.stock_payload("RM-000002", order_id)[1])
            self.assertEqual(7000 if i == 0 else 7200, m.orders.settle(order_id, 90, 18))
        m.orders.refund("repeat-0", 90, 18)
        self.assertEqual(7000, m.analytics.report()["profit"])

    async def test_structured_ai_never_sends_stock_keys_and_caches(self):
        m = self.live

        data = archive(product("test", preview=True, payload="VERY-SECRET-PAYLOAD",
                               description="Подробный источник товара.\nЗапустите редактор.", instructions=[]))
        self.assertEqual(1, len(m.catalog.upload(data).added))
        sku = "RM-000001"
        env = {"RESELL_AI_URL": "https://provider.invalid/v1", "RESELL_AI_MODEL": "test",
               "RESELL_AI_KEY": "test-api-key", "RESELL_AI_INPUT_RUB_PER_M": "1000",
               "RESELL_AI_OUTPUT_RUB_PER_M": "2000", "RESELL_AI_BUDGET_RUB": "100"}
        result = {"style": "plain", "category": 0, "title_order": "category_last", "title_detail": 0,
                  "description": [0], "characteristics": [0], "contents": [0],
                  "benefits": [], "instructions": [],
                  "extract": {"characteristics": [], "contents": [], "benefits": [], "instructions": [1]}}
        data = {"usage": {"prompt_tokens": 200, "completion_tokens": 40},
                "choices": [{"message": {"content": json.dumps(result)}}]}
        response = AsyncMock()
        response.status = 200
        response.content.readexactly.side_effect = asyncio.IncompleteReadError(json.dumps(data).encode(), 65537)
        session = AsyncMock()
        session.__aenter__.return_value = session
        session.post = MagicMock()
        session.post.return_value.__aenter__.return_value = response
        with patch.dict("os.environ", env | {"RESELL_AI_BUDGET_RUB": "0"}), patch(
            "resell.ai.aiohttp.ClientSession", return_value=session
        ):
            self.assertIn("лимит", (await m.generator.generate([sku]))[0][1])
            session.post.assert_not_called()
        with patch.dict("os.environ", env), patch("resell.ai.aiohttp.ClientSession", return_value=session):
            self.assertEqual([], await m.generator.generate([sku]))
            self.assertEqual([], await m.generator.generate([sku]))
        self.assertEqual(1, session.post.call_count)
        self.assertNotIn("VERY-SECRET-PAYLOAD", str(session.post.call_args))
        with m.db.session() as db:
            row = get_card(db, sku)
            card = json.loads(row["card"])
            self.assertEqual("Гайды", card["category"])
            self.assertIn("Формат UTF-8", card["title"])
            self.assertIn("Подробный источник", card["description"])
            self.assertEqual(["Запустите редактор."], card["instructions"])
            self.assertEqual(28, db.execute("SELECT SUM(cost) FROM rm_ai_charge").fetchone()[0])
        public = AIProductGenerator._public(json.loads(row["source"]))
        with self.assertRaises(ResellError):
            AIProductGenerator._render(public, result | {"contents": [99]})
        with self.assertRaises(ResellError):
            AIProductGenerator._render(public, result | {
                "extract": result["extract"] | {"instructions": [99]}
            })


    async def test_migration_preserves_stock_card_images_and_paid_order(self):
        path = Path(self.home.name) / "old.db"
        db = sqlite3.connect(path)
        fixture = Path(__file__).with_name("fixtures") / "resell-v1.sql"
        db.executescript(fixture.read_text(encoding="utf-8"))
        db.execute("PRAGMA user_version=1")
        sku = "RM-000123"
        snapshot = json.dumps({"title": "Старый товар", "description": "Лицензионный гайд",
                               "category": "Гайды", "license": "Разрешение владельца", "facts": {}})
        db.execute("INSERT INTO rm_offer VALUES ('1','same',?,1)", (snapshot,))
        db.execute("""INSERT INTO rm_purchase(id,offer_id,fingerprint,snapshot,estimate,actual,state,created)
                       VALUES (123,'1','same',?,300,300,'purchased',1)""", (snapshot,))
        db.execute("INSERT INTO rm_stock VALUES (?,123,300,9000,'single',?,'text',NULL,'hash',1)",
                   (sku, seal(b"old key")))
        card = '{"title":"Старая карточка","category":"Гайды","description":"Описание"}'
        db.execute("""INSERT INTO rm_listing VALUES (?, ?,0,'published','native',9000,0)""", (sku, card))
        db.execute("INSERT INTO rm_image VALUES (?,1,?,'image-hash')", (sku, photo()))
        db.execute("""INSERT INTO rm_order(id,sku,lot_id,state,gross,fee,extra,cost,created,delivered)
                      VALUES ('OLD-ORDER',?,'published','delivered',9000,1800,0,300,1,1)""", (sku,))
        db.execute("INSERT INTO rm_allocation VALUES (?,'OLD-ORDER')", (sku,))
        db.commit()
        db.close()

        m = self.manager("old")
        with m.db.session() as db:
            row = get_card(db, sku)
            self.assertEqual("Старый товар", json.loads(row["source"])["title"])
            self.assertEqual(b"old key", unseal(row["payload"]))
            self.assertEqual(card, row["card"])
            self.assertEqual(1, row["images"])
            self.assertEqual([], db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(2, db.execute("PRAGMA user_version").fetchone()[0])
        self.assertIsNone(m.orders.intake("OLD-ORDER", "published")[1])
        self.assertEqual(6900, m.analytics.report()["profit"])
        self.assertEqual([("next", "RM-000124")], m.catalog.upload(archive(product("next"))).added)

    async def test_owner_only_shop_menu(self):
        panel = ResellPanel()
        panel.init(1234, {"r": self.live, "d": self.dry})
        state = AsyncMock()
        msg = SimpleNamespace(from_user=SimpleNamespace(id=7777), chat=SimpleNamespace(
            type="private", id=7777), answer=AsyncMock())
        await panel.command(msg, state)
        msg.answer.assert_not_awaited()
        msg.from_user.id = msg.chat.id = 1234
        await panel.command(msg, state)
        self.assertIn("Магазин", msg.answer.call_args.args[0])
        rendered = [button.text for row in msg.answer.call_args.kwargs[
            "reply_markup"].inline_keyboard for button in row]
        self.assertIn("Импорт товаров", rendered)
        self.assertNotIn("Закупки", rendered)


if __name__ == "__main__":
    unittest.main()
