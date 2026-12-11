import asyncio
import io
import itertools
import json
import random
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from PIL import Image

import bot
import crypto
from config import cfg
from playerok import Order
from resell.ai import AIProductGenerator
from resell.inventory import archive_entries, unseal
from resell.market import dry_catalog
from resell.pricing import DEFAULTS, PricingEngine, ResellError, money
from resell.procurement import select
from resell.service import ResellManager
from resell.storage import Database, committed_cost
from resell.telegram import ResellPanel


class PricingTests(unittest.TestCase):
    def test_fee_rounding_price_floor_and_market_comparison(self):
        engine = PricingEngine(DEFAULTS | {"sale_fee_bps": 1999, "margin_bps": 7654})
        quote = engine.recommend(201, [3000, 8900, 12000])
        self.assertGreaterEqual(quote.margin_bps, 7654)
        self.assertGreaterEqual(quote.profit, 1)
        self.assertFalse(quote.competitive)
        self.assertEqual(0, quote.price % 100)
        with self.assertRaises(ResellError):
            money("1.001")

    def test_optimizer_matches_exhaustive_search(self):
        rng = random.Random(738)
        for _ in range(50):
            offers = [{"cost": rng.randrange(1, 25), "score": rng.randrange(0, 101)} for _ in range(8)]
            offers.sort(key=lambda o: (-o["score"], o["cost"]))
            limit = rng.randrange(1, 7)
            capacity = rng.randrange(1, 60)

            def objective(plan):
                return len(plan), sum(o["score"] for o in plan), -sum(o["cost"] for o in plan)

            optimum = max(objective(group) for size in range(limit + 1)
                          for group in itertools.combinations(offers, size)
                          if sum(o["cost"] for o in group) <= capacity)
            self.assertEqual(optimum, objective(select(offers, limit, capacity)))


class ResellTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        for item in [patch.object(cfg, "fernet_key", Fernet.generate_key().decode()),
                     patch.object(crypto, "_fernet", None)]:
            item.start()
            self.addCleanup(item.stop)
        self.live = self.manager("live")
        self.dry = self.manager("dry")

    def manager(self, mode):
        m = ResellManager(Path(self.home.name) / f"{mode}.db", dry=mode == "dry",
                          timezone="Europe/Samara", key_hash_secret="test-unique-secret")
        m.db.initialize()
        return m

    @staticmethod
    def pictures(names):
        out = io.BytesIO()
        img = io.BytesIO()
        Image.new("RGB", (64, 48), "brown").save(img, "PNG")
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in names:
                archive.writestr(name, img.getvalue())
        return out.getvalue()

    async def test_full_dry_run_100_and_restart_backup(self):
        m = self.dry
        self.assertEqual(100, m.market.import_snapshot(dry_catalog()))
        self.assertEqual(100, len(m.market.find()))
        self.assertEqual(100, m.procurement.plan())
        self.assertEqual(0, m.procurement.plan())
        m.procurement.approve(1, 2, 200)
        m.procurement.record_purchase(1, "TEST-1", "Учебный чек", 2)
        m = self.manager("dry")
        self.assertEqual(100, m.procurement.simulate())
        self.assertEqual(0, m.procurement.simulate())
        skus = [f"RM-{i:06d}" for i in range(1, 101)]
        self.assertEqual([], await m.generator.generate(skus))
        self.assertEqual(100, m.inventory.image_upload(
            self.pictures(f"{sku}__1.png" for sku in skus), "cards.zip"))
        self.assertEqual(100, m.listings.queue())
        bundle, count = m.listings.export(limit=100)
        with zipfile.ZipFile(io.BytesIO(bundle)) as exported:
            self.assertEqual(100, count)
            self.assertEqual(200, len(exported.namelist()))
            card = json.loads(exported.read(f"{skus[0]}/card.json"))
            self.assertEqual(90, card["price_rub"])
        sku = skus[0]
        m.listings.bind(sku, f"TEST-{sku}", "90", "native")
        self.assertEqual(7000, m.orders.simulate(sku))
        with self.assertRaises(ResellError):
            m.orders.simulate(sku)
        m = self.manager("dry")
        self.assertIsNone(m.orders.intake(f"SALE-{sku}", f"TEST-{sku}")[1])
        self.assertEqual(0, self.live.analytics.report("all")["purchases"])
        summary = m.analytics.report("all")
        self.assertEqual((20000, 7000, 1800, 1, 0), tuple(
            summary[k] for k in ("purchases", "profit", "fees", "number", "ai")))
        backup = Path(self.home.name) / "backup.db"
        m.db.backup(backup)
        with Database(backup).session() as db:
            self.assertEqual(100, db.execute("SELECT COUNT(*) FROM rm_stock").fetchone()[0])
            self.assertEqual("ok", db.execute("PRAGMA quick_check").fetchone()[0])

    async def test_price_balance_kill_switch_and_concurrent_approval(self):
        m = self.live
        m.db.configure({"budget": 4})
        m.market.import_snapshot(dry_catalog()[:2])
        m.procurement.plan()
        with self.assertRaises(ResellError):
            m.procurement.approve(1, 3, 10)
        with self.assertRaises(ResellError):
            m.procurement.approve(1, 2, 1)
        m.toggle_stop(True)
        with self.assertRaises(ResellError):
            m.procurement.approve(1, 2, 3)
        m.toggle_stop(False)
        results = await asyncio.gather(
            *(asyncio.to_thread(m.procurement.approve, i, 2, 4) for i in (1, 2)),
            return_exceptions=True)
        self.assertEqual(1, sum(isinstance(exc, ResellError) for exc in results))
        with m.db.session() as db:
            self.assertEqual(200, committed_cost(db))
            approved = db.execute("SELECT id FROM rm_purchase WHERE state='approved'").fetchone()[0]
        with self.assertRaises(ResellError):
            m.db.configure({"budget": "1.99"})
        with self.assertRaises(ResellError):
            m.procurement.complete(approved, "CHECK1", "Receipt", "2.01", "text", "KEY")
        # A paid, rejected download must still count against budget after restart.
        with self.assertRaisesRegex(ResellError, "антивирус"):
            m.procurement.complete(approved, "CHECK1", "Receipt", 2, "file", b"test", "guide.txt")
        m = self.manager("live")
        with m.db.session() as db:
            self.assertEqual(200, committed_cost(db))
            row = db.execute("SELECT receipt,state FROM rm_purchase WHERE id=?", (approved,)).fetchone()
            self.assertEqual("purchased", row["state"])
            self.assertEqual(b"Receipt", unseal(row["receipt"]))
        sku = m.procurement.complete(approved, "CHECK1", "Receipt", 2, "text", "KEY")
        self.assertEqual(sku, m.procurement.complete(approved, "CHECK1", "Receipt", 2, "text", "ignored"))

    async def test_rights_demand_dedup_and_archive_paths(self):
        offers = dry_catalog()[:4]
        offers[0]["rights_verified"] = False
        offers[1].pop("demand_url")
        offers[1].pop("sales_30d")
        offers[3]["title"] = offers[2]["title"].replace(" · ", " _ ")
        self.dry.market.import_snapshot(offers)
        found = self.dry.market.find()
        self.assertEqual(2, len(found))
        self.assertTrue(any(x["sales_30d"] is None for x in found))
        with self.assertRaises(ResellError):
            list(archive_entries(self.pictures(["../escape.png"])))

    async def test_routing_concurrent_keys_and_repeat_license(self):
        m = self.dry
        m.market.import_snapshot(dry_catalog()[:2])
        m.procurement.plan()
        m.procurement.simulate()
        skus = ["RM-000001", "RM-000002"]
        await m.generator.generate(skus)
        m.inventory.image_upload(self.pictures(f"{s}.png" for s in skus), "images.zip")
        m.listings.queue()
        with m.db.session() as db:
            single = db.execute("SELECT sku FROM rm_stock WHERE license_type='single'").fetchone()[0]
        repeat = next(s for s in skus if s != single)
        m.listings.bind(single, "LOT-" + single, 90, "manual")
        m.listings.bind(repeat, "https://playerok.com/products/test-repeat", 90, "manual")
        candidates = await asyncio.gather(*(asyncio.to_thread(m.orders.intake, f"C{i}", "LOT-" + single)
                                           for i in range(12)))
        self.assertEqual(1, sum("зарезервирован" in c[1] for c in candidates))
        with m.db.session() as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM rm_allocation").fetchone()[0])
        panel = ResellPanel()
        panel.init(1234, {"r": m, "d": m})
        fake_bot = AsyncMock()
        with patch.object(bot, "resell_panel", panel), patch.object(bot, "bot", fake_bot, create=True), patch.object(
            bot.storage, "delivery_complete", AsyncMock(return_value=False)
        ), patch.object(bot.storage, "resolve_product", AsyncMock()) as legacy:
            for i in range(2):
                await bot.handle_order(Order(f"R{i}", "item-uuid", "Legacy Title", "chat", "buyer", "test-repeat"))
                m.orders.stock_payload(repeat, f"R{i}")
                self.assertEqual(7000 if i == 0 else 7200, m.orders.settle(f"R{i}", 90, 18))
            legacy.assert_not_awaited()
        self.assertEqual(2, fake_bot.send_message.await_count)
        self.assertEqual(1234, fake_bot.send_message.call_args.args[0])
        self.assertNotIn("ТЕСТОВЫЙ ТОВАР", str(fake_bot.send_message.call_args))
        m.orders.refund("R0", 90, 18)
        self.assertEqual(7000, m.analytics.report("all")["profit"])

    async def test_refund_before_delivery_keeps_key_allocated(self):
        m = self.dry
        m.market.import_snapshot(dry_catalog()[:1])
        m.procurement.plan()
        m.procurement.simulate()
        sku = "RM-000001"
        await m.generator.generate([sku])
        m.inventory.image_upload(self.pictures([f"{sku}.png"]), "images.zip")
        self.assertEqual(1, m.listings.queue())
        m.orders.stock_payload(sku)
        with self.assertRaises(ResellError):
            m.listings.bind(sku, "lot", 90, "manual")
        m.listings.bind(sku, "lot", 90, "native")
        m.orders.intake("cancelled", "lot")
        m.orders.refund("cancelled", 90, 18)
        _, note = m.orders.intake("later", "lot")
        self.assertIn("закреплён", note)
        report = m.analytics.report("all")
        self.assertEqual((0, 9000, 0), (report["gross"], report["refunds"], report["profit"]))

    async def test_telegram_owner_only_and_mode_context(self):
        panel = ResellPanel()
        panel.init(1234, {"r": self.live, "d": self.dry})
        state = AsyncMock()
        foreign = SimpleNamespace(from_user=SimpleNamespace(id=7777), chat=SimpleNamespace(
            type="private", id=7777), answer=AsyncMock())
        await panel.command(foreign, state)
        foreign.answer.assert_not_awaited()
        state.clear.assert_not_awaited()
        group = SimpleNamespace(from_user=SimpleNamespace(id=1234), chat=SimpleNamespace(
            type="group", id=1234), answer=AsyncMock())
        await panel.command(group, state)
        group.answer.assert_not_awaited()
        owner = SimpleNamespace(from_user=SimpleNamespace(id=1234), chat=SimpleNamespace(
            type="private", id=1234), answer=AsyncMock(), text='{"budget": 49}')
        state.get_data.return_value = {"mode": "r", "action": "settings", "arg": ""}
        await panel.receive(owner, state)
        self.assertEqual(4900, panel.config(self.live)["budget"])
        self.assertEqual(20000, panel.config(self.dry)["budget"])
        await panel.command(owner, state)
        self.assertIn("Dry Run", owner.answer.call_args.args[0])

    async def test_live_ai_structured_response_cache_and_cap(self):
        m = self.live
        m.market.import_snapshot(dry_catalog()[:1])
        m.procurement.plan()
        m.procurement.approve(1, 2, 4)
        sku = m.procurement.complete(1, "ID", "Квитанция", 2, "text", "VERY-SECRET-PAYLOAD")
        env = {
            "RESELL_AI_URL": "https://provider.invalid/v1", "RESELL_AI_MODEL": "test",
            "RESELL_AI_KEY": "safe-test-key", "RESELL_AI_INPUT_RUB_PER_M": "1000",
            "RESELL_AI_OUTPUT_RUB_PER_M": "2000",
        }
        generator = m.generator
        result = {"style": "plain", "layout": "example", "title_order": "title",
                  "characteristics": [], "contents": [0], "benefits": [], "instructions": [0]}
        data = {"usage": {"prompt_tokens": 200, "completion_tokens": 40},
                "choices": [{"message": {"content": json.dumps(result)}}]}
        response = AsyncMock()
        response.status = 200
        response.content.readexactly.side_effect = asyncio.IncompleteReadError(json.dumps(data).encode(), 65537)
        session = AsyncMock()
        session.__aenter__.return_value = session
        # aiohttp's post returns a context manager rather than a coroutine.
        from unittest.mock import MagicMock
        session.post = MagicMock()
        session.post.return_value.__aenter__.return_value = response
        with patch.dict("os.environ", env), patch("resell.ai.aiohttp.ClientSession", return_value=session):
            self.assertIn("лимит", (await generator.generate([sku]))[0][1])
            session.post.assert_not_called()
            m.db.configure({"ai_budget": 100})
            self.assertEqual([], await generator.generate([sku]))
            self.assertEqual([], await generator.generate([sku]))
        self.assertEqual(1, session.post.call_count)
        self.assertNotIn("VERY-SECRET-PAYLOAD", str(session.post.call_args))
        self.assertEqual(28, m.analytics.report("all")["ai"])
        with self.assertRaises(ResellError):
            AIProductGenerator._render(dry_catalog()[0], result | {"contents": [99]})


if __name__ == "__main__":
    unittest.main()
