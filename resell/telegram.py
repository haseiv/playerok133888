import asyncio
import csv
import io
import json
import logging
import sqlite3
import zipfile

from aiogram import F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from .analytics import PERIODS
from .inventory import MAX_ARCHIVE, MAX_FILE
from .listings import CARD_SQL, get_card
from .pricing import ResellError, rub
from .validation import reference


LOG = logging.getLogger(__name__)
PAGE = 7
SECTIONS = (
    ("Импорт товаров", "in_import"), ("Генерация карточек", "generate"),
    ("Загрузка изображений", "in_images"), ("Массовое изменение цен", "in_prices"),
    ("Очередь публикации", "queue"), ("Склад", "stock"),
    ("Заказы", "orders"), ("Статистика", "stats"),
)
PROMPTS = {
    "import": ("Пришлите ZIP документом. В корне до 100 папок. В каждой — товар, "
               "description.txt и license.txt. Можно использовать product.json с описанием, "
               "лицензией, себестоимостью, категориями и характеристиками. Пример в docs/resell.md."),
    "images": ("Пришлите ZIP с файлами RM-000001.jpg, RM-000001__2.png и т. п. "
               "Суффикс __2 означает слот 2. Можно отправить отдельное фото с подписью SKU."),
    "prices": ('Пришлите JSON, например {"all": 120} или {"RM-000001": 99, "RM-000002": 120}. '
               'Цены в рублях. На сайте цены меняются отдельно.'),
    "bind": ('После публикации пришлите {"lot":"https://playerok.com/products/…","price":90,'
             '"delivery":"manual"}. Используйте native, только если уже заполнили «Данные товара» в кабинете.'),
    "intake": 'После проверки оплаты пришлите {"order":"ID_СДЕЛКИ","lot":"ID_ИЛИ_ССЫЛКА","paid":true}.',
    "sale": 'После выдачи пришлите суммы из сделки: {"gross":90,"fee":18,"extra":0,"delivered":true}.',
    "refund": 'После возврата на площадке пришлите {"amount":90,"fee_recovered":0,"refunded":true}.',
    "flag": 'Пришлите {"reason":"Причина остановки выдачи"}.',
}


class Input(StatesGroup):
    data = State()


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=str(title), callback_data=data) for title, data in row] for row in rows
    ])


def encode(mode, action, arg=""):
    return f"rm:{mode}:{action}" + (f":{arg}" if arg else "")


def require_fields(data, *fields, confirm=None):
    if not isinstance(data, dict) or set(data) != set(fields):
        raise ResellError("Проверьте поля в отправленном JSON.")
    if confirm and data[confirm] is not True:
        raise ResellError("Подтверждение должно быть true.")


def report_csv(result):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter=";")
    writer.writerow(("Папка", "Статус", "SKU или причина"))
    for label, entries in (("Добавлен", result.added), ("Уже есть", result.duplicates),
                           ("Отклонён", result.rejected)):
        for folder, detail in entries:
            if folder.lstrip().startswith(("=", "+", "-", "@")):
                folder = "'" + folder
            writer.writerow((folder, label, detail))
    return stream.getvalue().encode("utf-8-sig")


def import_template():
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("Пример/product.json", json.dumps({
            "title": "Учебный гайд", "category": "Гайды",
            "description": "Учебный пример структуры архива.",
            "rights": "Демонстрационная лицензия только для теста.",
            "license_type": "single", "cost_rub": 2,
            "characteristics": ["Файл UTF-8"],
            "instructions": ["Откройте текстовый файл."],
        }, ensure_ascii=False, indent=2))
        archive.writestr("Пример/guide.txt", "Это тестовый файл для Dry Run.")
    return target.getvalue()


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
        dp.message.register(self.command, Command("shop", "resell"))
        inputs = (F.text & ~F.text.startswith("/")) | F.document | F.photo | F.text.startswith("/cancel")
        dp.message.register(self.receive, Input.data, inputs)
        dp.callback_query.register(self.callback, F.data.startswith("rm:"))

    async def command(self, msg, state):
        if not self._allowed(msg, msg.from_user):
            return
        await state.clear()
        text, keys = await asyncio.to_thread(self.render, "d", "home")
        await msg.answer(text, reply_markup=keys, parse_mode=None)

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
            LOG.error("Shop callback %s failed: %s", action, type(exc).__name__)
            await msg.answer("Операция прервана. Проверьте раздел перед повтором.", parse_mode=None)

    @staticmethod
    def public_error(exc):
        if isinstance(exc, ResellError):
            return str(exc)
        LOG.error("Shop storage: %s", type(exc).__name__)
        return "Не удалось сохранить операцию. Проверьте состояние и повторите."

    @staticmethod
    async def update(msg, text, keys):
        try:
            await msg.edit_text(text, reply_markup=keys, parse_mode=None)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise

    async def action(self, msg, state, mode, action, arg):
        manager = self.modes[mode]
        call = asyncio.to_thread
        if action.startswith("in_") and action[3:] in PROMPTS:
            name = action[3:]
            await state.set_state(Input.data)
            await state.set_data({"action": name, "mode": mode, "arg": arg})
            rows = [[("⬅️ В магазин", encode(mode, "home"))]]
            if name == "import":
                rows.insert(0, [("Скачать пример для Dry Run", encode(mode, "template"))])
            await self.update(msg, self.header(mode) + "\n\n" + PROMPTS[name] + "\n/cancel — отмена.",
                              keyboard(rows))
            return
        if action == "template":
            await self.document(msg, import_template(), "shop-template-dry.zip")
            return
        if action in {"generate", "prepare"}:
            skus = await call(self.pending_cards, manager)
            try:
                for offset in range(0, len(skus), 100):
                    await self.generate(msg, manager, skus[offset:offset + 100])
                if action == "generate" and not skus:
                    await msg.answer("У всех товаров уже есть карточки.", parse_mode=None)
            except ResellError as exc:
                await msg.answer(str(exc), parse_mode=None)
            if action == "prepare":
                count, rejected = await call(manager.listings.queue)
                reasons = "\n".join(f"{sku} · {reason}" for sku, reason in rejected[:10])
                await msg.answer(f"Готовых черновиков: {count}. Нужны правки: {len(rejected)}.\n{reasons}",
                                 parse_mode=None)
                action = "queue"
            else:
                action = "stock"
        elif action in {"export", "export_sku"}:
            if action == "export_sku":
                data, count = await call(manager.listings.export, 1, 0, arg)
            else:
                data, count = await call(manager.listings.export, PAGE, self.page(arg) * PAGE)
            if not count:
                raise ResellError("Готовых черновиков на этой странице нет.")
            await self.document(msg, data, f"shop-{mode}-drafts.zip")
            return
        elif action == "native":
            kind, payload, _ = await call(manager.orders.stock_payload, arg)
            await self.send_payload(msg, arg, kind, payload, None)
            return
        elif action == "payload":
            with manager.db.session() as db:
                sku = manager.orders._get(db, arg)["sku"]
            kind, payload, name = await call(manager.orders.stock_payload, sku, arg)
            await self.send_payload(msg, sku, kind, payload, name)
            return
        elif action == "unblock":
            await call(manager.orders.unblock, arg)
            action = "order"
        elif action in {"mark_active", "mark_inactive"}:
            await call(manager.listings.set_active, arg, action == "mark_active")
            action = "item"
        elif action == "resume":
            await call(manager.toggle_stop, False)
            action = "orders"
        elif action == "photo":
            sku, slot = arg.rsplit("-", 1)
            with manager.db.session() as db:
                row = db.execute("SELECT content FROM rm_image WHERE sku=? AND slot=?", (sku, slot)).fetchone()
            if not row:
                raise ResellError("Нет такого изображения.")
            await msg.answer_photo(BufferedInputFile(row[0], filename=f"{sku}.jpg"), protect_content=True)
            return
        elif action == "sim_bind" and manager.dry:
            with manager.db.session() as db:
                row = get_card(db, arg)
            mode_delivery = "native" if row["payload_kind"] == "text" else "manual"
            await call(manager.listings.bind, arg, "TEST-" + arg, row["price"] // 100, mode_delivery)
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
        mode, action, arg = flow.get("mode"), flow.get("action"), flow.get("arg")
        if mode not in self.modes or action not in PROMPTS:
            await state.clear()
            return
        if msg.text and msg.text.startswith("/cancel"):
            await state.clear()
            text, keys = await asyncio.to_thread(self.render, mode, "home")
            await msg.answer(text, reply_markup=keys, parse_mode=None)
            return
        try:
            result = await self.submit(msg, self.modes[mode], action, arg)
        except (ResellError, sqlite3.Error) as exc:
            await msg.answer(self.public_error(exc), parse_mode=None)
            return
        except (ValueError, KeyError, TypeError, UnicodeError):
            await msg.answer("Проверьте формат JSON и значения полей.", parse_mode=None)
            return
        except Exception as exc:
            LOG.error("Shop input %s failed: %s", action, type(exc).__name__)
            await msg.answer("Операция прервана. Проверьте состояние перед повтором.", parse_mode=None)
            return
        if await state.get_data() == flow:
            await state.clear()
        next_page = ("queue" if action in {"images", "prices", "bind"} else
                     "stock" if action == "import" else "orders")
        await msg.answer(self.header(mode) + "\n" + result, parse_mode=None,
                         reply_markup=keyboard([[("Открыть раздел", encode(mode, next_page)),
                                                 ("В магазин", encode(mode, "home"))]]))

    @staticmethod
    async def download(msg, file, limit=MAX_FILE):
        if not file.file_size or not 0 < file.file_size <= limit:
            raise ResellError(f"Документ должен занимать до {limit // 1024**2} МБ.")
        buf = io.BytesIO()
        await msg.bot.download(file, destination=buf, timeout=30)
        value = buf.getvalue()
        if len(value) > limit:
            raise ResellError("Документ превышает допустимый размер.")
        return value

    async def submit(self, msg, manager, action, arg):
        call = asyncio.to_thread
        if action == "import":
            file = msg.document
            if not file or not (file.file_name or "").lower().endswith(".zip"):
                raise ResellError("Загрузите ZIP документом.")
            result = await call(manager.catalog.upload, await self.download(msg, file, MAX_ARCHIVE))
            await self.document(msg, report_csv(result), "shop-import.csv")
            summary = (f"На склад добавлено: {len(result.added)}. Пропущено дублей: {len(result.duplicates)}. "
                       f"Отклонено: {len(result.rejected)}.")
            await msg.answer(summary, parse_mode=None)
            try:
                await self.generate(msg, manager, [sku for _, sku in result.added])
            except ResellError as exc:
                return summary + "\nДля генерации: " + str(exc)
            return summary
        if action == "images":
            file = msg.document or (msg.photo[-1] if msg.photo else None)
            if not file:
                raise ResellError("Приложите изображение или ZIP.")
            name = getattr(file, "file_name", None) or "photo.jpg"
            sku, slot = None, None
            if msg.caption:
                part, _, suffix = msg.caption.strip().partition("__")
                sku = reference(part.upper())
                slot = int(suffix) if suffix else None
            limit = MAX_ARCHIVE if name.lower().endswith(".zip") else MAX_FILE
            count = await call(manager.inventory.image_upload, await self.download(msg, file, limit),
                               name, sku, slot)
            return f"Сохранено изображений: {count}."

        data = json.loads(msg.text or "")
        if action == "prices":
            await call(manager.listings.change_prices, data)
        elif action == "bind":
            require_fields(data, "lot", "price", "delivery")
            await call(manager.listings.bind, arg, data["lot"], data["price"], data["delivery"])
        elif action == "intake":
            require_fields(data, "order", "lot", "paid", confirm="paid")
            await call(manager.orders.manual_intake, data["order"], data["lot"])
        elif action == "sale":
            require_fields(data, "gross", "fee", "extra", "delivered", confirm="delivered")
            profit = await call(manager.orders.settle, arg, data["gross"], data["fee"], data["extra"])
            return f"Продажа учтена. Прибыль по учтённым расходам: {rub(profit)}."
        elif action == "refund":
            require_fields(data, "amount", "fee_recovered", "refunded", confirm="refunded")
            await call(manager.orders.refund, arg, data["amount"], data["fee_recovered"])
        elif action == "flag":
            require_fields(data, "reason")
            await call(manager.orders.flag, arg, data["reason"])
        else:
            raise ResellError("Неизвестная операция.")
        return "Сохранено."

    @staticmethod
    def pending_cards(manager):
        with manager.db.session() as db:
            return [r[0] for r in db.execute("""
                SELECT s.sku FROM rm_stock s LEFT JOIN rm_listing l ON l.sku=s.sku
                WHERE l.card IS NULL ORDER BY s.sku
            """)]

    @staticmethod
    async def generate(msg, manager, skus):
        if not skus:
            return
        await msg.answer(f"Подготавливаю карточки: {len(skus)}.", parse_mode=None)
        failures = await manager.generator.generate(skus)
        text = f"Создано карточек: {len(skus) - len(failures)} из {len(skus)}."
        if failures:
            text += "\n" + "\n".join(f"{sku} · {reason}" for sku, reason in failures[:6])
        await msg.answer(text, parse_mode=None)

    async def send_payload(self, msg, sku, kind, payload, name):
        if kind == "text":
            await msg.answer(f"{sku}\n" + payload.decode("utf-8"), parse_mode=None, protect_content=True)
        else:
            await self.document(msg, payload, name)

    @staticmethod
    async def document(msg, data, name):
        await msg.answer_document(BufferedInputFile(data, filename=name), protect_content=True)

    @staticmethod
    def header(mode):
        return "Магазин · 🧪 Dry Run" if mode == "d" else "Магазин · реальные данные"

    @staticmethod
    def page(arg):
        try:
            page = int(arg or 0)
            if not 0 <= page <= 100000:
                raise ValueError
            return page
        except ValueError:
            raise ResellError("Некорректная страница.") from None

    def render(self, mode, action, arg=""):
        manager = self.modes[mode]
        lines, rows = [self.header(mode)], []
        def button(title, target, param=""):
            return title, encode(mode, target, str(param))

        if action == "home":
            labels = [button(label, name) for label, name in SECTIONS]
            rows = [labels[i:i+2] for i in range(0, len(labels), 2)]
            rows.extend([[("Перейти в реальные данные" if mode == "d" else "Перейти в Dry Run",
                           encode("r" if mode == "d" else "d", "home"))],
                         [("⬅️ Панель продавца", "panel:menu")]])
            return "\n".join(lines), keyboard(rows)
        if action in {"stock", "queue", "orders"}:
            page = self.page(arg)
            lines2, navigation = self.table(manager, mode, action, page)
            lines.extend(lines2)
            rows.extend(navigation)
            if action == "queue":
                rows.extend([[button("Подготовить все", "prepare")],
                             [button("Выгрузить ZIP этой страницы", "export", page)]])
            elif action == "orders":
                rows.append([button("Внести оплаченный заказ", "in_intake")])
                with manager.db.session() as db:
                    paused = db.execute("SELECT value FROM rm_settings WHERE key='stopped'").fetchone()
                if paused and paused["value"] == "true":
                    rows.append([button("Возобновить магазин", "resume")])
        elif action == "item":
            with manager.db.session() as db:
                row = get_card(db, arg)
                slots = [r[0] for r in db.execute("SELECT slot FROM rm_image WHERE sku=? ORDER BY slot", (arg,))]
                consumed = db.execute("SELECT 1 FROM rm_allocation WHERE sku=?", (arg,)).fetchone()
            source = json.loads(row["source"])
            card = json.loads(row["card"]) if row["card"] else None
            title = card["title"] if card else source["title"]
            cost = rub(row["cost"]) if source.get("cost_known", True) else "не указана"
            lines.extend([f"{arg} · {title}", f"Цена {rub(row['price'])} · себестоимость {cost}",
                          "Одноразовый товар" if row["license_type"] == "single" else "Многократная лицензия",
                          f"Лот: {row['lot_id'] or 'пока не привязан'} · фото: {row['images']}"])
            if consumed:
                lines.append("Одноразовая единица закреплена за заказом.")
            if card:
                lines.extend([f"Категория: {card['category']}", card["description"][:2100]])
                if card.get("instructions"):
                    lines.append("Инструкция\n" + "\n".join(card["instructions"])[:700])
            else:
                lines.extend(["Карточка ещё не создана.", source["description"][:1000]])
            for start in range(0, len(slots), 5):
                rows.append([button(f"Фото {i}", "photo", f"{arg}-{i}") for i in slots[start:start+5]])
            if row["queued"]:
                rows.append([button("Скачать черновик", "export_sku", arg),
                             button("Привязать лот", "in_bind", arg)])
                if row["payload_kind"] == "text":
                    rows.append([button("Данные товара Playerok", "native", arg)])
                if manager.dry:
                    rows.append([button("Связать тестовый лот", "sim_bind", arg)])
            if row["lot_id"] and not consumed:
                active = row["active"]
                rows.append([button("Отметить снятие" if active else "Отметить размещение",
                                    "mark_inactive" if active else "mark_active", arg)])
                if manager.dry:
                    rows.append([button("Смоделировать заказ", "sim_sale", arg)])
            rows.append([button("⬅️ Склад", "stock"), button("Очередь", "queue")])
        elif action == "order":
            with manager.db.session() as db:
                row = manager.orders._get(db, arg)
                delivery = get_card(db, row["sku"])["delivery"]
            labels = {"pending": "ожидает сверки выдачи", "delivered": "выдан",
                      "blocked": "приостановлен", "refunded": "возврат"}
            lines.extend([f"{arg} · {row['sku']} · {labels[row['state']]}",
                          f"Выручка {rub(row['gross'])} · комиссия {rub(row['fee'])}", row["note"] or ""])
            if row["state"] == "pending":
                if delivery == "manual" or manager.dry:
                    rows.append([button("Получить данные выдачи", "payload", arg)])
                rows.append([button("Учесть доставку", "in_sale", arg),
                             button("Остановить выдачу", "in_flag", arg)])
            if row["state"] == "blocked":
                rows.append([button("Возобновить заказ", "unblock", arg)])
            if row["state"] != "refunded":
                rows.append([button("Внести возврат", "in_refund", arg)])
            rows.append([button("⬅️ Заказы", "orders")])
        elif action == "stats":
            period = arg or "all"
            if period not in PERIODS:
                raise ResellError("Неизвестный период.")
            lines.extend([PERIODS[period], manager.analytics.summary(period)])
            rows.append([button(label, "stats", key) for key, label in PERIODS.items()])
        else:
            raise ResellError("Раздел изменился. Откройте /shop.")
        return "\n\n".join(line for line in lines if line)[:4000], keyboard(
            rows + [[button("⬅️ В магазин", "home")]])

    @staticmethod
    def table(manager, mode, action, page):
        titles = {"stock": "Склад", "queue": "Готовые черновики к ручной публикации", "orders": "Заказы"}
        lines, rows = [titles[action]], []
        args = (PAGE, page * PAGE)
        with manager.db.session() as db:
            if action == "orders":
                count = db.execute("SELECT COUNT(*) FROM rm_order").fetchone()[0]
                for row in db.execute("SELECT * FROM rm_order ORDER BY created DESC,id LIMIT ? OFFSET ?", args):
                    label = f"{row['sku']} · {row['id'][:14]} · {row['state']}"
                    rows.append([(label, encode(mode, "order", row["id"]))])
            else:
                where = " WHERE l.queued=1 AND l.lot_id IS NULL" if action == "queue" else ""
                count = db.execute("""
                    SELECT COUNT(*) FROM rm_stock s LEFT JOIN rm_listing l ON l.sku=s.sku
                """ + where).fetchone()[0]
                for row in db.execute(CARD_SQL + where + " ORDER BY s.sku LIMIT ? OFFSET ?", args):
                    sku = row["sku"]
                    title = json.loads(row["source"])["title"][:46]
                    lines.append(f"{sku} · {rub(row['price'])} · фото {row['images']}")
                    rows.append([(f"{sku} · {title}", encode(mode, "item", sku))])
        if count == 0:
            lines.append("Пока пусто.")
        buttons = []
        if page > 0:
            buttons.append(("‹ Назад", encode(mode, action, str(page - 1))))
        if (page + 1) * PAGE < count:
            buttons.append(("Дальше ›", encode(mode, action, str(page + 1))))
        if buttons:
            rows.append(buttons)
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
                    self.owner, f"💳 Магазин · {sku}\nСделка {order.id}\n{message}", parse_mode=None,
                    reply_markup=keyboard([[("Открыть заказ", encode("r", "order", order.id))]])
                )
            except Exception as exc:
                LOG.error("Shop order notification failed: %s", type(exc).__name__)
        return True
