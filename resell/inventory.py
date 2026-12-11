import base64
import hashlib
import hmac
import io
import json
import re
import stat
import subprocess
import warnings
import zipfile
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from PIL import Image, ImageOps

from crypto import decrypt, encrypt

from .validation import clean
from .pricing import DEFAULT_PRICE, ResellError, integer
from .storage import audit, now


MAX_FILE = 10 * 1024 * 1024
MAX_ARCHIVE = 20 * 1024 * 1024
MAX_BUNDLE = 40 * 1024 * 1024
MAX_PIXELS = 16_000_000
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
TEXT_EXT = {".txt", ".json", ".cfg", ".ini", ".mcmeta", ".lang", ".properties", ".md"}
DATA_EXT = {".nbt", ".mca", ".dat", ".schem", ".litematic", ".schematic", ".mcpack", ".mcworld"}
BINARY_EXT = {".pdf", ".jar"} | DATA_EXT


def seal(data):
    return encrypt(base64.b64encode(data).decode("ascii"))


def unseal(blob):
    return base64.b64decode(decrypt(blob), validate=True)


def safe_name(name):
    name = clean(name, 180)
    if (re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or name in (".", "..") or
            name.endswith((".", " ")) or
            re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", name)):
        raise ResellError("Недопустимое имя файла.")
    return name


def by_hash(data):
    return hashlib.sha256(data).hexdigest()


def image_bytes(data):
    if not 0 < len(data) <= MAX_FILE:
        raise ResellError("Изображение должно занимать до 10 МБ.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as img:
                if getattr(img, "n_frames", 1) != 1 or img.width * img.height > MAX_PIXELS:
                    raise ResellError("Загрузите статичное изображение до 16 мегапикселей.")
                converted = ImageOps.exif_transpose(img).convert("RGB")
                out = io.BytesIO()
                converted.save(out, format="JPEG", quality=92)
    except (OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ResellError("Не удалось прочитать PNG, JPEG или WebP.") from None
    if out.tell() > MAX_FILE:
        raise ResellError("Подготовленное изображение больше 10 МБ.")
    return out.getvalue()


def archive_entries(data, limit=500, *, keep_path=False):
    if not 0 < len(data) <= MAX_ARCHIVE:
        raise ResellError("ZIP должен занимать до 20 МБ.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > limit or sum(m.file_size for m in members) > MAX_BUNDLE:
                raise ResellError("Слишком много файлов или слишком большой распакованный ZIP.")
            seen = set()
            for item in members:
                if ("\x00" in item.orig_filename or "\\" in item.filename or ":" in item.filename or
                        item.filename.startswith("/") or re.search(r"[\x00-\x1f]", item.filename) or
                        item.flag_bits & 1 or stat.S_ISLNK(item.external_attr >> 16)):
                    raise ResellError("ZIP содержит недопустимый путь, ссылку или пароль.")
                name = item.filename.removesuffix("/")
                if len(name) > 240:
                    raise ResellError("Путь файла внутри ZIP слишком длинный.")
                parts = [safe_name(part) for part in name.split("/")]
                if item.is_dir():
                    continue
                path = "/".join(parts).casefold()
                if path in seen or item.file_size > MAX_FILE:
                    raise ResellError("Файл слишком большой или имя повторяется внутри ZIP.")
                seen.add(path)
                yield ("/".join(parts) if keep_path else parts[-1]), archive.read(item)
    except ResellError:
        raise
    except (RuntimeError, ValueError, OSError, zipfile.BadZipFile, NotImplementedError):
        raise ResellError("Не удалось безопасно прочитать ZIP.") from None


class InventoryManager:
    def __init__(self, database, scan_command=(), key_hash_secret=""):
        self.database = database
        self.scan_command = scan_command
        self.key_hash_secret = key_hash_secret

    def _scan(self, name, data):
        if not self.scan_command:
            raise ResellError("Для файлов требуется настроенный антивирус RESELL_SCAN_COMMAND.")
        try:
            with TemporaryDirectory() as folder:
                path = Path(folder) / name
                path.write_bytes(data)
                subprocess.run([*self.scan_command, str(path)], timeout=25, check=True,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            raise ResellError("Файл не прошёл проверку или сканер недоступен.") from None

    def prepare_payload(self, kind, value, filename=None, dry=False):
        if kind == "text":
            text = clean(value, 2048)
            # No external links or contact handles in the native delivery field.
            if re.search(r"(?i)https?://|www\.|(?:^|\s)@\w+|\b[\w.+-]+@[\w.-]+\.[a-z]{2,}", text):
                raise ResellError("Уберите внешние ссылки и контакты из данных выдачи.")
            raw = text.encode("utf-8")
            if not self.key_hash_secret:
                raise ResellError("Не задан секрет проверки дубликатов ключей.")
            digest = hmac.new(self.key_hash_secret.encode(), raw, "sha256").hexdigest()
            return seal(raw), None, digest
        if kind != "file" or not isinstance(value, bytes) or not 0 < len(value) <= MAX_FILE:
            raise ResellError("Требуется ключ либо файл до 10 МБ.")
        filename = safe_name(filename)
        ext = PurePosixPath(filename).suffix.lower()
        if ext == ".zip":
            entries = list(archive_entries(value))
            if not entries:
                raise ResellError("Архив пуст.")
            for member, content in entries:
                self._validate_file(member, content, nested=True)
        else:
            self._validate_file(filename, value, nested=False)
        if not dry:
            self._scan(filename, value)
        return seal(value), filename, by_hash(value)

    @staticmethod
    def _validate_file(name, data, nested):
        ext = PurePosixPath(name).suffix.lower()
        if ext in IMAGE_EXT:
            image_bytes(data)
        elif ext in TEXT_EXT:
            try:
                if "\x00" in data.decode("utf-8-sig"):
                    raise UnicodeError
            except UnicodeError:
                raise ResellError("Текстовые файлы должны быть в UTF-8.") from None
        elif ext not in BINARY_EXT or (nested and ext in {".jar", ".mcpack", ".mcworld"}):
            raise ResellError(f"Недопустимый тип файла {ext or 'без расширения'}.")
        if data.startswith((b"MZ", b"\x7fELF", b"#!")):
            raise ResellError("Исполняемый файл недопустим.")

    @staticmethod
    def insert(db, sku, source, cost, license_type, payload, kind, filename, digest):
        db.execute("""INSERT INTO rm_stock(sku,source,cost,price,license_type,payload,
                                           payload_kind,filename,hash,created)
                      VALUES (?,?,?,?,?,?,?,?,?,?)""",
                   (sku, json.dumps(source, ensure_ascii=False), cost, DEFAULT_PRICE,
                    license_type, payload, kind, filename, digest, now()))
        db.execute("INSERT INTO rm_price(sku,new,created) VALUES (?,?,?)",
                   (sku, DEFAULT_PRICE, now()))

    def image_upload(self, data, name, sku=None, slot=None):
        # Resolve all names and validate everything before updating any rows.
        if name.lower().endswith(".zip"):
            if sku or slot is not None:
                raise ResellError("В ZIP имена изображений определяют SKU и слот.")
            files = list(archive_entries(data, limit=1100))
            if not files:
                raise ResellError("ZIP не содержит изображений.")
        else:
            files = [(name, data)]
        with self.database.session() as db:
            rows = db.execute("""
                SELECT sku, source FROM rm_stock
            """).fetchall()
        names = {}
        for row in rows:
            title = json.loads(row["source"])["title"].casefold()
            names.setdefault(title, set()).add(row["sku"])
            names.setdefault(row["sku"].casefold(), set()).add(row["sku"])

        prepared = []
        total_prepared = 0
        for filename, image in files:
            path = PurePosixPath(filename)
            if path.suffix.lower() not in IMAGE_EXT:
                raise ResellError("Используйте PNG, JPEG или WebP.")
            stem, divider, suffix = path.stem.rpartition("__")
            target = sku
            position = slot
            if target is None:
                matches = names.get((stem if divider else path.stem).casefold(), set())
                if len(matches) != 1:
                    raise ResellError(f"Нет однозначной привязки для {filename[:100]}.")
                target = next(iter(matches))
                if divider:
                    if not suffix.isascii() or not suffix.isdecimal() or len(suffix) > 2:
                        raise ResellError("Слот в имени файла должен быть числом от 1 до 10.")
                    position = int(suffix)
            if position is not None:
                integer(position, 1, 10)
            prepared_image = image_bytes(image)
            total_prepared += len(prepared_image)
            if total_prepared > MAX_BUNDLE:
                raise ResellError("Подготовленные изображения занимают больше 40 МБ.")
            prepared.append((target, position, prepared_image))
        with self.database.session(write=True) as db:
            used = set()
            for target, position, image in prepared:
                if not db.execute("SELECT 1 FROM rm_stock WHERE sku=?", (target,)).fetchone():
                    raise ResellError("Неизвестный SKU.")
                slots = {r["slot"]: r["hash"] for r in db.execute(
                    "SELECT slot,hash FROM rm_image WHERE sku=?", (target,))}
                digest = by_hash(image)
                if digest in slots.values():
                    if position is None or slots.get(position) == digest:
                        continue
                    raise ResellError("Такое изображение уже назначено другому слоту.")
                if position is None:
                    position = next((i for i in range(1, 11) if i not in slots), None)
                if position is None or (target, position) in used:
                    raise ResellError("Повтор слота или более 10 изображений на карточку.")
                used.add((target, position))
                db.execute("""
                    INSERT INTO rm_image VALUES (?,?,?,?)
                    ON CONFLICT(sku,slot) DO UPDATE SET content=excluded.content,hash=excluded.hash
                """, (target, position, image, digest))
            audit(db, "image_upload", len(used))
        return len(used)
