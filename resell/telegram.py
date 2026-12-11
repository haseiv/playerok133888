import asyncio
import io
import json
import logging
import sqlite3

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from .analytics import PERIODS, csv_bytes
from .funpay import record_balance, reference
from .inventory import MAX_FILE, unseal
from .listings import CARD_SQL, get_card
from .market import dry_catalog
from .pricing import AMOUNTS, PricingEngine, ResellError, integer, rub
from .storage import settings


LOG = logging.getLogger(__name__)
PAGE = 7
SECTIONS = {
    "market": "🔍 Анализ рынка", "found": "📋 Найденные товары", "buy": "🛒 Закупки",
    "stock": "📦 Склад", "ai": "✨ AI-генератор карточек", "images": "🖼 Изображения",
    "listing": "🏷 Объявления", "orders": "🧾 Заказы", "finance": "💰 Финансы",
    "settings": "⚙️ Настройки", "stop": "🛑 Аварийная остановка",
}
PROMPTS = {
    "import": "Пришлите JSON-массив предложений или загрузите документ .json. Пример в docs/resell.md.",
    "settings": 'Пришлите настройки JSON. Пример { "budget": 200, "max_cost": 2, "target": 100 }. Суммы в рублях, ставки в базисных пунктах (100 = 1%).',
    "balance": 'Введите подтверждённый баланс в рублях. Пример { "platform": "funpay", "amount": 200 }.',
    "approve": 'Сверьте продавца, лицензию, наличие, полную цену и баланс на FunPay. Если всё верно, пришлите { "total": 2, "balance": 200, "confirm": true }. Оплачивайте на FunPay только после ответа о резервировании.',
    "finish": 'Пришлите JSON на основе реально оплаченной сделки { "order": "ID_ЧЕКА", "receipt": "Подтверждение сделки", "actual": 2, "key": "КЛЮЧ" }. Для файла уберите key и используйте JSON как подпись к документу. JSON без файла и ключа сохраняет один чек.',
    "cancel": 'Убедитесь, что оплаты не было. Пришлите { "no_payment": true } для отмены резерва.',
    "ai": 'Пришлите {"skus":["RM-000001","RM-000002"]} для генерации выбранных карточек.',
    "image": 'Загрузите PNG, JPEG, WebP или ZIP как документ. Имена RM-000001.jpg или RM-000001__2.jpg (замена слота 2). Можно указать caption RM-000001__2. Для фото без имени обязательна подпись с SKU.',
    "price": 'Укажите новые цены в рублях. Пример { "RM-000001": 99, "RM-000002": 120 }.',
    "bind": 'Укажите ссылку или ID уже опубликованного лота, фактическую цену и способ выдачи. Пример { "sku": "RM-000001", "lot": "ID_ЛОТА", "price": 90, "delivery": "manual" }. Для «Данных товара» используйте native.',
    "native": 'Введите {"sku":"RM-000001"} для просмотра данных карточки из очереди или связанного лота native. Одноразовый ключ следует указать в одном лоте без перевыставления.',
    "intake": 'Сверьте на Playerok, что заказ оплачен. Пришлите { "order": "ID_СДЕЛКИ", "lot": "ID_ЛОТА", "paid": true }.',
    "sale": 'После выдачи пришлите суммы из сделки { "gross": 90, "fee": 18, "extra": 0, "delivered": true }. Суммы в рублях.',
    "refund": 'После возврата на площадке пришлите { "amount": 90, "fee_recovered": 0, "refunded": true }.',
    "flag": 'Введите { "reason": "Причина остановки выдачи" }.',
}


class Input(StatesGroup):
    data = State()


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=title, callback_data=data) for title, data in row] for row in rows
    ])


def encode(mode, action, arg=""):
    return f"rm:{mode}:{action}" + (f":{arg}" if arg else "")


def require_fields(data, *fields):
    if not isinstance(data, dict) or set(data) != set(fields):
        raise ResellError("Проверьте поля в отправленном JSON.")


def confirm(data, field):
    if data[field] is not True:
        raise ResellError("Подтверждение должно быть true.")


def identifier(value):
    return reference(value)


class ResellPanel:
    def __init__(self):
        self.owner = None
        self.modes = {}

    def init(self, owner, modes):
        self.owner, self.modes = owner, modes

    @property
    def enabled(self):
        return self.owner is not None

    def _allowed(self, message, user):
        return (self.enabled and user and user.id == self.owner and message and
                message.chat.type == "private" and message.chat.id == self.owner)

    def register(self, dp):
        dp.message.register(self.command, Command("resell"))
        inputs = (F.text & ~F.text.startswith("/")) | F.document | F.photo | F.text.startswith("/cancel")
        dp.message.register(self.receive, Input.data, inputs)
        dp.callback_query.register(self.callback, F.data.startswith("rm:"))

    async def command(self, msg, state):
        if not self._allowed(msg, msg.from_user):
            return
        await state.clear()
        text, keys = await asyncio.to_thread(self.render, "d", "home")
        await msg.answer(text, reply_markup=keys, parse_mode=None)

    async def update(self, msg, text, keys):
        try:
            await msg.edit_text(text, reply_markup=keys, parse_mode=None)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise

    async def callback(self, query, state):
        msg = query.message
        if not self._allowed(msg, query.from_user) or not hasattr(msg, "edit_text"):
            await query.answer("Нет доступа.", show_alert=True)
            return
        parts = query.data.split(":", 3)
        if len(parts) < 3 or parts[1] not in self.modes:
            await query.answer()
            return
        mode, action, arg = parts[1], parts[2], parts[3] if len(parts) == 4 else ""
        await query.answer()
        await state.clear()
        try:
            await self.action(msg, state, mode, action, arg)
        except (ResellError, sqlite3.Error) as exc:
            await msg.answer(self.public_error(exc), parse_mode=None)
        except Exception as exc:
            LOG.error("Resell callback %s failed: %s", action, type(exc).__name__)
            await msg.answer("Операция прервана. Проверьте раздел и журнал перед повтором.", parse_mode=None)

    @staticmethod
    def public_error(exc):
        if isinstance(exc, ResellError):
            return str(exc)
        LOG.error("Resell storage: %s", type(exc).__name__)
        return "Не удалось сохранить операцию. Проверьте состояние и повторите."

    async def action(self, msg, state, mode, action, arg):
        manager = self.modes[mode]
        call = asyncio.to_thread
        if action.startswith("input_"):
            name = action[6:]
            if name not in PROMPTS:
                raise ResellError("Неизвестная операция.")
            await state.set_state(Input.data)
            await state.set_data({"action": name, "mode": mode, "arg": arg})
            await self.update(msg, self.header(mode) + "\n\n" + PROMPTS[name] + "\n/cancel — отмена.",
                              keyboard([[("⬅️ В раздел", encode(mode, "home"))]]))
            return
        if action == "seed" and manager.dry:
            count = await call(manager.market.import_snapshot, dry_catalog())
            await msg.answer(f"Загружено тестовых предложений: {count}.", parse_mode=None)
            action = "market"
        elif action == "plan":
            count = await call(manager.procurement.plan)
            await msg.answer(f"Добавлено в очередь: {count}.", parse_mode=None)
            action = "buy"
        elif action == "sim_buy" and manager.dry:
            count = await call(manager.procurement.simulate)
            await msg.answer(f"Смоделировано покупок: {count}.", parse_mode=None)
            action = "buy"
        elif action == "ai_batch":
            with manager.db.session() as db:
                skus = [r[0] for r in db.execute("""
                    SELECT s.sku FROM rm_stock s LEFT JOIN rm_listing l ON l.sku=s.sku
                    WHERE l.card IS NULL ORDER BY s.sku LIMIT 100
                """)]
            await self.generate(msg, manager, skus)
            action = "ai"
        elif action == "queue":
            count = await call(manager.listings.queue)
            await msg.answer(f"В очереди на публикацию: {count}.", parse_mode=None)
            action = "listing"
        elif action == "export":
            offset = (int(arg) if arg else 0) * PAGE
            data, count = await call(manager.listings.export, PAGE, offset)
            if count == 0:
                raise ResellError("На этой странице нет карточек в очереди.")
            await self.document(msg, data, f"resell-{mode}-cards-{offset}.zip")
            return
        elif action == "missing":
            await self.document(msg, await call(self.missing, manager), f"resell-{mode}-images.csv")
            return
        elif action == "history":
            await self.document(msg, await call(self.history, manager), f"resell-{mode}-history.csv")
            return
        elif action == "csv":
            await self.document(msg, await call(manager.analytics.export, arg), f"resell-{mode}-{arg}.csv")
            return
        elif action in {"enable_stop", "resume"}:
            await call(manager.toggle_stop, action == "enable_stop")
            action = "stop"
        elif action in {"mark_active", "mark_inactive"}:
            await call(manager.listings.set_active, arg, action == "mark_active")
            action = "item"
        elif action == "unblock":
            await call(manager.orders.unblock, arg)
            action = "order"
        elif action == "receipt":
            with manager.db.session() as db:
                row = db.execute("SELECT reference,receipt FROM rm_purchase WHERE id=?", (arg,)).fetchone()
            if not row or not row["receipt"]:
                raise ResellError("Чек не найден.")
            receipt = await call(unseal, row["receipt"])
            await msg.answer(f"Чек {row['reference']}\n" + receipt.decode("utf-8"),
                             parse_mode=None, protect_content=True)
            return
        elif action == "payload":
            with manager.db.session() as db:
                sku = manager.orders._get(db, arg)["sku"]
            await self.payload(msg, manager, sku, arg)
            return
        elif action == "preview_image":
            with manager.db.session() as db:
                sku, slot = arg.rsplit("-", 1)
                row = db.execute("SELECT content FROM rm_image WHERE sku=? AND slot=?", (sku, slot)).fetchone()
            if not row:
                raise ResellError("Нет такого изображения.")
            await msg.answer_photo(BufferedInputFile(row[0], filename=f"{sku}.jpg"), protect_content=True)
            return
        elif action == "sim_bind" and manager.dry:
            with manager.db.session() as db:
                price = get_card(db, arg)["price"]
            await call(manager.listings.bind, arg, "TEST-" + arg, price // 100, "native")
            action = "item"
        elif action == "sim_sale" and manager.dry:
            profit = await call(manager.orders.simulate, arg)
            await msg.answer(f"Тестовая выдача учтена. Прибыль {rub(profit)}.", parse_mode=None)
            action, arg = "orders", ""
        text, keys = await call(self.render, mode, action, arg)
        await self.update(msg, text, keys)

    async def receive(self, msg, state):
        if not self._allowed(msg, msg.from_user):
            return
        flow = await state.get_data()
        if msg.text and msg.text.startswith("/cancel"):
            await state.clear()
            text, keys = await asyncio.to_thread(self.render, flow.get("mode", "d"), "home")
            await msg.answer(text, reply_markup=keys, parse_mode=None)
            return
        mode, action, arg = flow.get("mode"), flow.get("action"), flow.get("arg")
        if mode not in self.modes or action not in PROMPTS:
            await state.clear()
            return
        # The operation may contain a digital key or receipt. Remove the source message where possible.
        if action == "finish":
            try:
                await msg.delete()
            except TelegramBadRequest:
                pass
        try:
            manager = self.modes[mode]
            result = await self.submit(msg, manager, action, arg)
        except (ResellError, sqlite3.Error) as exc:
            await msg.answer(self.public_error(exc), parse_mode=None)
            return
        except (ValueError, KeyError, TypeError, UnicodeError):
            await msg.answer("Проверьте формат JSON и значения полей.", parse_mode=None)
            return
        except Exception as exc:
            LOG.error("Resell input %s failed: %s", action, type(exc).__name__)
            await msg.answer("Операция прервана. Проверьте состояние перед повтором.", parse_mode=None)
            return
        await state.clear()
        await msg.answer(self.header(mode) + "\n" + result, parse_mode=None,
                         reply_markup=keyboard([[("⬅️ В нужный раздел", encode(mode, self.return_to(action)))],
                                                [("Дашборд", encode(mode, "home"))]]))

    @staticmethod
    def return_to(action):
        return {
            "import": "market", "settings": "settings", "balance": "home", "approve": "buy",
            "finish": "buy", "cancel": "buy", "ai": "ai", "image": "images", "price": "listing",
            "bind": "listing", "native": "listing", "intake": "orders",
            "sale": "orders", "refund": "orders", "flag": "orders",
        }[action]

    @staticmethod
    async def download(msg, file):
        if not file.file_size or not 0 < file.file_size <= MAX_FILE:
            raise ResellError("Документ должен занимать до 10 МБ.")
        buf = io.BytesIO()
        await msg.bot.download(file, destination=buf, timeout=30)
        value = buf.getvalue()
        if len(value) > MAX_FILE:
            raise ResellError("Документ больше 10 МБ.")
        return value

    async def submit(self, msg, manager, action, arg):
        call = asyncio.to_thread
        if action == "image":
            file = msg.document or (msg.photo[-1] if msg.photo else None)
            if not file:
                raise ResellError("Приложите изображение или ZIP.")
            name = getattr(file, "file_name", None) or "photo.jpg"
            sku, slot = None, None
            if msg.caption:
                part, _, suffix = msg.caption.strip().partition("__")
                sku = reference(part)
                if suffix:
                    slot = integer(int(suffix), 1, 10)
            count = await call(manager.inventory.image_upload, await self.download(msg, file), name, sku, slot)
            return f"Сохранено изображений: {count}."

        raw = msg.text or msg.caption or ""
        if action == "import" and msg.document:
            if not msg.document.file_size or msg.document.file_size > 2 * 1024 * 1024:
                raise ResellError("JSON-файл должен занимать до 2 МБ.")
            raw = (await self.download(msg, msg.document)).decode("utf-8-sig")
        data = json.loads(raw)
        match action:
            case "import":
                return f"Обновлено предложений: {await call(manager.market.import_snapshot, data)}."
            case "settings":
                await call(manager.db.configure, data)
            case "balance":
                require_fields(data, "platform", "amount")
                await call(record_balance, manager.db, data["platform"], data["amount"])
            case "approve":
                require_fields(data, "total", "balance", "confirm")
                confirm(data, "confirm")
                await call(manager.procurement.approve, int(arg), data["total"], data["balance"])
                return "Сумма зарезервирована. Завершите покупку на FunPay, если цена не изменилась."
            case "finish":
                if msg.document:
                    require_fields(data, "order", "receipt", "actual")
                    kind, value, name = "file", await self.download(msg, msg.document), msg.document.file_name
                elif isinstance(data, dict) and "key" not in data:
                    require_fields(data, "order", "receipt", "actual")
                    await call(manager.procurement.record_purchase, int(arg), data["order"],
                               data["receipt"], data["actual"])
                    return "Чек учтён. Добавьте товар в этой же закупке."
                else:
                    require_fields(data, "order", "receipt", "actual", "key")
                    kind, value, name = "text", data["key"], None
                sku = await call(manager.procurement.complete, int(arg), data["order"], data["receipt"],
                                 data["actual"], kind, value, name)
                return f"Покупка учтена. На складе: {sku}."
            case "cancel":
                require_fields(data, "no_payment")
                confirm(data, "no_payment")
                await call(manager.procurement.cancel, int(arg), True)
            case "ai":
                require_fields(data, "skus")
                if not isinstance(data["skus"], list):
                    raise ResellError("Укажите список SKU.")
                await self.generate(msg, manager, [identifier(sku) for sku in data["skus"]])
            case "price":
                await call(manager.listings.change_prices, data)
            case "bind":
                require_fields(data, "sku", "lot", "price", "delivery")
                await call(manager.listings.bind, identifier(data["sku"]), data["lot"],
                           data["price"], data["delivery"])
            case "native":
                require_fields(data, "sku")
                await self.payload(msg, manager, identifier(data["sku"]))
            case "intake":
                require_fields(data, "order", "lot", "paid")
                confirm(data, "paid")
                await call(manager.orders.manual_intake, data["order"], data["lot"])
            case "sale":
                require_fields(data, "gross", "fee", "extra", "delivered")
                confirm(data, "delivered")
                profit = await call(manager.orders.settle, arg, data["gross"], data["fee"], data["extra"])
                return f"Продажа учтена. Прибыль {rub(profit)}."
            case "refund":
                require_fields(data, "amount", "fee_recovered", "refunded")
                confirm(data, "refunded")
                await call(manager.orders.refund, arg, data["amount"], data["fee_recovered"])
            case "flag":
                require_fields(data, "reason")
                await call(manager.orders.flag, arg, data["reason"])
            case _:
                raise ResellError("Неизвестная операция.")
        return "Сохранено."

    async def generate(self, msg, manager, skus):
        if not skus:
            await msg.answer("Нет товаров без карточек.")
            return
        await msg.answer(f"Генерация поставлена в работу: {len(skus)}.", parse_mode=None)
        failures = await manager.generator.generate(skus)
        if failures:
            text = "\n".join(f"{sku} · {reason}" for sku, reason in failures[:10])
            await msg.answer("Часть карточек не подготовлена.\n" + text, parse_mode=None)
        else:
            await msg.answer(f"Подготовлено карточек: {len(skus)}.", parse_mode=None)

    async def payload(self, msg, manager, sku, order=None):
        kind, payload, name = await asyncio.to_thread(manager.orders.stock_payload, sku, order)
        if kind == "text":
            await msg.answer(f"{sku}\n" + payload.decode("utf-8"), parse_mode=None, protect_content=True)
        else:
            await self.document(msg, payload, name)

    @staticmethod
    async def document(msg, data, name):
        await msg.answer_document(BufferedInputFile(data, filename=name), protect_content=True)

    @staticmethod
    def missing(manager):
        with manager.db.session() as db:
            rows = [(r["sku"], json.loads(r["snapshot"])["title"]) for r in db.execute(
                CARD_SQL + " WHERE NOT EXISTS (SELECT 1 FROM rm_image WHERE sku=s.sku) ORDER BY s.sku")]
        return csv_bytes(("SKU", "Название"), rows)

    @staticmethod
    def history(manager):
        with manager.db.session() as db:
            rows = [("Цена", r["sku"], r["old"], r["new"], r["created"])
                    for r in db.execute("SELECT * FROM rm_price ORDER BY id")]
            rows.extend((r["event"], r["subject"], "", "", r["created"])
                        for r in db.execute("SELECT * FROM rm_log ORDER BY id"))
        return csv_bytes(("Операция", "Объект", "Старая цена", "Новая цена", "Время UNIX"), rows)

    @staticmethod
    def header(mode):
        return "Ресейл · 🧪 Dry Run" if mode == "d" else "Ресейл · реальные данные"

    def render(self, mode, action, arg=""):
        manager = self.modes[mode]
        heading = self.header(mode)
        def button(title, target, param=""):
            return title, encode(mode, target, str(param))
        back = [button("⬅️ Дашборд", "home")]
        rows, lines = [], [heading, SECTIONS.get(action, "")]
        if action == "home":
            lines = [heading, manager.analytics.dashboard()]
            section_buttons = [button(label, name) for name, label in SECTIONS.items()]
            rows = [section_buttons[i:i+2] for i in range(0, len(section_buttons), 2)]
            rows.append([("Перейти в реальные данные" if mode == "d" else "Перейти в Dry Run",
                         encode("r" if mode == "d" else "d", "home"))])
            rows.append([("⬅️ Панель продавца", "panel:menu")])
            return "\n\n".join(lines), keyboard(rows)

        if action in {"market", "found"}:
            offers = manager.market.find()
            if action == "market":
                known = sum(offer["sales_30d"] is not None for offer in offers)
                lines.extend([f"Прошли фильтры: {len(offers)} · известный спрос: {known}.",
                              "Рынок оценивается по загруженным снимкам. Данные действуют 7 дней."])
                rows = [[button("Загрузить снимок", "input_import"),
                         button("Посмотреть товары", "found")], [button("Сформировать очередь", "plan")]]
                if manager.dry:
                    rows.append([button("Загрузить 100 тестовых товаров", "seed")])
            else:
                page = self.page(arg)
                sample = offers[page * PAGE:(page + 1) * PAGE]
                for item in sample:
                    demand = "—" if item["sales_30d"] is None else str(item["sales_30d"])
                    lines.append(f"{item['score']}/100 · {item['title'][:80]}\n"
                                 f"{rub(item['cost'])} → {rub(item['recommended'])} · спрос/30 дней: {demand}")
                    rows.append([button(f"Смотреть · {item['title'][:35]}", "offer", item["id"])])
                rows.extend(self.nav(mode, action, page, len(offers)))
        elif action == "offer":
            offer = next((o for o in manager.market.find() if o["id"] == arg), None)
            if not offer:
                raise ResellError("Предложение неактуально.")
            quote = PricingEngine(self.config(manager)).evaluate(
                offer["recommended"], offer["cost"], list(offer["comparables"].values()))
            lines.extend([offer["title"], offer["category"], offer["description"][:900], offer["url"],
                          f"Поставщик: {offer['seller']} · отзывов: {offer['reviews']}",
                          f"Лицензия: {offer['license'][:350]}",
                          f"Конкуренты: {len(offer['comparables'])} · медиана: {rub(quote.market_price)}",
                          f"Оценка {offer['score']}/100 · комиссия {rub(quote.fee)} · прибыль {rub(quote.profit)}"])
            rows.append([button("⬅️ К предложениям", "found")])
        elif action in {"buy", "stock", "listing", "orders"}:
            page = self.page(arg)
            lines2, navigation = self.table(manager, mode, action, page)
            lines.extend(lines2)
            rows.extend(navigation)
            if action == "buy":
                rows.append([button("Сформировать очередь", "plan")])
                if manager.dry:
                    rows.append([button("Смоделировать покупки", "sim_buy")])
            elif action == "listing":
                rows.extend([[button("В очередь публикации", "queue"), button("Экспорт ZIP", "export", page)],
                             [button("Пакет цен", "input_price"), button("Связать лот", "input_bind")],
                             [button("Данные товара Playerok", "input_native")]])
            elif action == "orders":
                rows.append([button("Внести оплаченный заказ", "input_intake")])
        elif action == "purchase":
            with manager.db.session() as db:
                row = db.execute("""
                    SELECT p.*,s.sku FROM rm_purchase p LEFT JOIN rm_stock s ON s.purchase=p.id
                    WHERE p.id=?
                """, (arg,)).fetchone()
            if not row:
                raise ResellError("Закупка не найдена.")
            offer = json.loads(row["snapshot"])
            lines.extend([offer["title"], offer["url"],
                          f"{row['state']} · итог {rub(row['actual'] if row['actual'] is not None else row['estimate'])}",
                          f"Поставщик: {offer['seller']}", f"Лицензия: {offer['license'][:500]}"])
            if row["state"] == "queued":
                rows.append([button("Подтвердить цену и баланс", "input_approve", arg)])
            if row["state"] in {"approved", "purchased"} and not row["sku"]:
                rows.append([button("Внести чек и товар", "input_finish", arg)])
            if row["receipt"]:
                rows.append([button("Посмотреть чек", "receipt", arg)])
            if row["sku"]:
                rows.append([button("На склад", "item", row["sku"])])
            if row["state"] in {"queued", "approved"}:
                rows.append([button("Отменить закупку", "input_cancel", arg)])
            rows.append([button("⬅️ К закупкам", "buy")])
        elif action == "item":
            with manager.db.session() as db:
                row = get_card(db, arg)
                slots = [r[0] for r in db.execute("SELECT slot FROM rm_image WHERE sku=? ORDER BY slot", (arg,))]
                sales, profit = db.execute("""
                    SELECT COUNT(*),COALESCE(SUM(gross-fee-cost-extra-COALESCE(refund,0)
                                                  + COALESCE(refund_fee,0)),0)
                    FROM rm_order WHERE sku=? AND delivered IS NOT NULL
                """, (arg,)).fetchone()
                consumed = db.execute("SELECT 1 FROM rm_allocation WHERE sku=?", (arg,)).fetchone()
            card, offer = json.loads(row["card"]) if row["card"] else None, json.loads(row["snapshot"])
            state = "зарезервирован/выдан" if consumed else "доступен"
            lines.extend([str(arg), f"{state} · {row['license_type']} · продаж {sales} · прибыль {rub(profit)}",
                          f"Цена {rub(row['price'])} · себестоимость {rub(row['cost'])}",
                          f"Лот: {row['lot_id'] or '—'} · изображений {len(slots)}",
                          (card["description"][:2000] if card else offer["title"] + "\n" + offer["description"][:900])])
            if card and card["instructions"]:
                lines.append("Покупателю\n" + "\n".join(card["instructions"])[:700])
            if slots:
                rows.append([button(str(i), "preview_image", f"{arg}-{i}") for i in slots[:5]])
                if len(slots) > 5:
                    rows.append([button(str(i), "preview_image", f"{arg}-{i}") for i in slots[5:]])
            if row["lot_id"] and not consumed:
                active = row["active"]
                rows.append([button("Отметить снятие" if active else "Отметить размещение",
                                    "mark_inactive" if active else "mark_active", arg)])
            if manager.dry and row["queued"]:
                rows.append([button("Связать тестовый лот", "sim_bind", arg)])
            if manager.dry and row["lot_id"] and not consumed and not sales:
                rows.append([button("Смоделировать заказ", "sim_sale", arg)])
            rows.append([button("⬅️ На склад", "stock"), button("К объявлениям", "listing")])
        elif action == "order":
            with manager.db.session() as db:
                row = manager.orders._get(db, arg)
            lines.extend([f"{arg} · {row['sku']} · {row['state']}",
                          f"Выручка {rub(row['gross'])} · комиссия {rub(row['fee'])}",
                          row["note"] or ""])
            if row["state"] == "pending":
                rows.extend([[button("Получить данные выдачи", "payload", arg)],
                             [button("Учесть доставку", "input_sale", arg),
                              button("Остановить выдачу", "input_flag", arg)]])
            if row["state"] == "blocked":
                rows.append([button("Возобновить этот заказ", "unblock", arg)])
            if row["state"] != "refunded":
                rows.append([button("Внести возврат", "input_refund", arg)])
            rows.append([button("⬅️ К заказам", "orders")])
        elif action == "ai":
            lines.append("До 100 карточек за запуск. ИИ подбирает структуру и порядок подтверждённых фактов.")
            rows = [[button("Сгенерировать до 100 карточек", "ai_batch")],
                    [button("Выбрать SKU", "input_ai")]]
        elif action == "images":
            lines.append("Форматы PNG, JPEG, WebP. До 10 фото на SKU. Подпись RM-000001__2 заменяет слот 2.")
            rows = [[button("Загрузить фото или ZIP", "input_image")],
                    [button("Список товаров без фото", "missing")]]
        elif action == "finance":
            period = arg or "day"
            report = manager.analytics.report(period)
            lines.append(PERIODS[period])
            labels = {"gross": "Оборот", "purchases": "Закупки", "fees": "Комиссии",
                      "refunds": "Возвраты", "ai": "Расходы AI", "ai_reserved": "Резерв AI",
                      "profit": "Прибыль", "average": "Средний чек"}
            lines.append("\n".join(f"{label}: {rub(report[key])}" for key, label in labels.items()))
            roi = "—" if report["roi"] is None else f"{report['roi']}%"
            lines.append(f"ROI: {roi} · без продаж за период: {len(report['unsold'])}")
            lines.extend(f"{sku} · {count} продаж" for sku, count in report["leaders"][:4])
            lines.extend(f"{category} · {rub(profit)}" for category, profit in report["categories"][:4])
            rows = [[button(label, "finance", key) for key, label in PERIODS.items()],
                    [button("Экспорт CSV", "csv", period), button("Журнал и цены", "history")]]
        elif action == "settings":
            config = self.config(manager)
            lines.append("\n".join(f"{key}: {rub(val) if key in AMOUNTS else val}"
                                    for key, val in config.items() if key != "stopped"))
            rows = [[button("Изменить параметры", "input_settings"), button("Внести баланс", "input_balance")]]
        elif action == "stop":
            active = self.config(manager).get("stopped", False)
            lines.append("Приостановлены новые резервы, генерация и доступ к данным выдачи."
                         if active else "Работа разрешена.")
            lines.append("Внешние сделки и штатная выдача Playerok управляются в кабинете площадки.")
            rows = [[button("Возобновить" if active else "Остановить",
                            "resume" if active else "enable_stop")]]
        else:
            raise ResellError("Раздел не найден.")
        return "\n\n".join(line for line in lines if line)[:4000], keyboard(rows + [back])

    @staticmethod
    def config(manager):
        with manager.db.session() as db:
            return settings(db)

    @staticmethod
    def page(arg):
        try:
            return integer(int(arg or 0), 0, 100000)
        except ValueError:
            raise ResellError("Некорректная страница.") from None

    @staticmethod
    def nav(mode, action, page, count):
        buttons = []
        if page > 0:
            buttons.append(("‹ Назад", encode(mode, action, str(page - 1))))
        if (page + 1) * PAGE < count:
            buttons.append(("Дальше ›", encode(mode, action, str(page + 1))))
        return [buttons] if buttons else []

    def table(self, manager, mode, action, page):
        lines, rows = [], []
        with manager.db.session() as db:
            filter_ = " FROM rm_purchase" if action == "buy" else (
                " FROM rm_order" if action == "orders" else " FROM rm_stock s")
            if action == "listing":
                filter_ += " JOIN rm_listing l ON l.sku=s.sku"
            count = db.execute("SELECT COUNT(*)" + filter_).fetchone()[0]
            args = (PAGE, page * PAGE)
            if action == "buy":
                records = db.execute("SELECT *" + filter_ + " ORDER BY id DESC LIMIT ? OFFSET ?", args)
                for r in records:
                    offer = json.loads(r["snapshot"])
                    label = f"#{r['id']} · {r['state']} · {offer['title'][:38]}"
                    rows.append([(label, encode(mode, "purchase", str(r["id"])))])
            elif action == "orders":
                records = db.execute("SELECT *" + filter_ + " ORDER BY created DESC,id LIMIT ? OFFSET ?", args)
                for r in records:
                    label = f"{r['sku']} · {r['id'][:14]} · {r['state']}"
                    rows.append([(label, encode(mode, "order", r["id"]))])
            else:
                condition = " WHERE l.card IS NOT NULL" if action == "listing" else ""
                order = " ORDER BY l.queued DESC,s.sku" if action == "listing" else " ORDER BY s.sku"
                records = db.execute(CARD_SQL + condition + order + " LIMIT ? OFFSET ?", args)
                for r in records:
                    lines.append(f"{r['sku']} · {rub(r['price'])} · фото {r['images']}"
                                 + (" · в очереди" if r["queued"] else " · связан" if r["lot_id"] else ""))
                    label = json.loads(r["snapshot"])["title"][:46]
                    rows.append([(f"{r['sku']} · {label}", encode(mode, "item", r["sku"]))])
        if count == 0:
            lines.append("Пока пусто.")
        rows.extend(self.nav(mode, action, page, count))
        return lines, rows

    async def paid_order(self, order, bot):
        if not self.enabled:
            return False
        mode = self.modes["r"]
        outcome = await asyncio.to_thread(mode.orders.intake, order.id, order.item_id, order.item_slug)
        if not outcome:
            return False
        sku, message = outcome
        if message:
            try:
                await bot.send_message(
                    self.owner, f"💳 Ресейл · {sku}\nСделка {order.id}\n{message}", parse_mode=None,
                    reply_markup=keyboard([[("Открыть заказ", encode("r", "order", order.id))]])
                )
            except Exception as exc:
                LOG.error("Resell order notification failed: %s", type(exc).__name__)
        return True
