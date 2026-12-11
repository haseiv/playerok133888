"""Import owner-supplied products without marketplace access."""
import hashlib
import io
import json
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath

from .cards import FACT_FIELDS, build_card
from .inventory import IMAGE_EXT, MAX_BUNDLE, archive_entries, image_bytes
from .pricing import ResellError, money
from .storage import audit, require_running
from .validation import clean


MAX_PRODUCTS = 100
PREVIEW_NAMES = {"cover", "preview", "image"}


@dataclass
class PreparedProduct:
    source: dict
    cost: int
    license_type: str
    kind: str
    payload: bytes
    filename: str | None
    digest: str
    images: list[bytes]


@dataclass
class ImportResult:
    added: list[tuple[str, str]]
    duplicates: list[tuple[str, str]]
    rejected: list[tuple[str, str]]


def decode(raw, limit):
    if len(raw) > limit:
        raise ResellError("Файл описания или метаданных слишком большой.")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeError:
        raise ResellError("Описание, лицензия и ключ должны быть в UTF-8.") from None


def pop_root(files, name, default=None):
    key = next((path for path in files if path.casefold() == name), name)
    return files.pop(key, default)


def read_metadata(folder, files):
    try:
        meta = json.loads(decode(pop_root(files, "product.json", b"{}"), 32_000))
    except (json.JSONDecodeError, RecursionError):
        raise ResellError("Не удалось прочитать product.json.") from None
    if not isinstance(meta, dict):
        raise ResellError("product.json должен содержать объект.")
    description = decode(pop_root(files, "description.txt", b""), 12_000)
    rights = decode(pop_root(files, "license.txt", b""), 12_000)
    license_type = meta.get("license_type", "single")
    license_data = meta.get("rights", rights)
    if license_type not in ("single", "repeatable"):
        raise ResellError("license_type должен быть single или repeatable.")
    license_data = clean(license_data, 4000)
    if license_type == "repeatable" and meta.get("rights_confirmed") is not True:
        raise ResellError("Подтвердите право многократной перепродажи (rights_confirmed: true).")

    categories = meta.get("categories", [meta.get("category") or "Другое"])
    if not isinstance(categories, list) or not 1 <= len(categories) <= 8:
        raise ResellError("Укажите до 8 возможных категорий Playerok.")
    categories = list(dict.fromkeys(clean(category, 100) for category in categories))
    facts = {}
    for field in FACT_FIELDS:
        values = meta.get(field, [])
        if not isinstance(values, list) or len(values) > 8:
            raise ResellError(f"Поле {field} должно быть списком до 8 строк.")
        facts[field] = [clean(value, 260) for value in values]
    cost_known = meta.get("cost_rub") is not None
    return {
        "title": clean(meta.get("title", folder), 160),
        "description": clean(meta.get("description", description), 4000),
        "rights": license_data,
        "categories": categories,
        "facts": facts,
        "cost_known": cost_known,
    }, money(meta["cost_rub"]) if cost_known else 0, license_type


def split_images(files):
    images = []
    for name in sorted(list(files), key=str.casefold):
        path = PurePosixPath(name)
        designated = (path.parts[0].casefold() == "images" or
                      (len(path.parts) == 1 and path.stem.casefold() in PREVIEW_NAMES))
        if designated:
            if len(images) == 10 or path.suffix.casefold() not in IMAGE_EXT:
                raise ResellError("Используйте до 10 изображений PNG, JPEG или WebP.")
            photo = image_bytes(files.pop(name))
            if photo not in images:
                images.append(photo)
    return images


def package_files(files):
    target = io.BytesIO()
    content_hashes = []
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in sorted(files.items()):
            archive.writestr(name, content)
            content_hashes.append(hashlib.sha256(content).digest())
    digest = hashlib.sha256(b"bundle\x00" + b"".join(sorted(content_hashes))).hexdigest()
    return target.getvalue(), digest


class CatalogImport:
    def __init__(self, database, inventory, dry=False):
        self.database = database
        self.inventory = inventory
        self.dry = dry

    def _prepare(self, folder, files):
        source, cost, license_type = read_metadata(folder, files)
        images = split_images(files)
        key = pop_root(files, "key.txt")
        bundle_digest = None
        if key is not None:
            if files:
                raise ResellError("Для одного товара загрузите key.txt либо товарные файлы.")
            value, filename, kind = decode(key, 8192).strip(), None, "text"
            public = json.dumps({k: v for k, v in source.items() if k != "rights"}, ensure_ascii=False)
            if len(value) >= 5 and value.casefold() in public.casefold():
                raise ResellError("Уберите ключ из описания и открытых характеристик.")
        elif not files:
            raise ResellError("В папке нет товара.")
        elif len(files) == 1:
            path, value = next(iter(files.items()))
            filename, kind = PurePosixPath(path).name, "file"
        else:
            value, bundle_digest = package_files(files)
            filename, kind = "product.zip", "file"
        payload, name, digest = self.inventory.prepare_payload(kind, value, filename, dry=self.dry)
        return PreparedProduct(source, cost, license_type, kind, payload, name,
                               bundle_digest or digest, images)


    def upload(self, data):
        groups = defaultdict(dict)
        roots = {}
        for path, content in archive_entries(data, limit=1600, keep_path=True):
            folder, sep, subpath = path.partition("/")
            if not sep or folder.casefold() == "images":
                raise ResellError("На верхнем уровне ZIP должны быть отдельные папки с товарами.")
            key = folder.casefold()
            if key in roots and roots[key] != folder:
                raise ResellError("Две папки отличаются только регистром.")
            roots[key] = folder
            groups[folder][subpath] = content
            if len(groups) > MAX_PRODUCTS:
                raise ResellError("В архиве должно быть не больше 100 товаров.")
        if not groups:
            raise ResellError("В архиве нет папок с товарами.")

        result = ImportResult([], [], [])
        prepared = []
        output_size = 0
        with self.database.session() as db:
            require_running(db)
        for folder, files in sorted(groups.items(), key=lambda pair: pair[0].casefold()):
            try:
                item = self._prepare(folder, files)
                size = len(item.payload) + sum(map(len, item.images))
                if output_size + size > 2 * MAX_BUNDLE:
                    raise ResellError("Превышен общий размер подготовленных файлов.")
                output_size += size
                prepared.append((folder, item))
            except ResellError as exc:
                result.rejected.append((folder, str(exc)))
        with self.database.session(write=True) as db:
            require_running(db)
            last_id = db.execute(
                "SELECT COALESCE(MAX(CAST(SUBSTR(sku,4) AS INTEGER)),0) FROM rm_stock"
            ).fetchone()[0]
            for folder, item in prepared:
                existing = db.execute("SELECT sku FROM rm_stock WHERE hash=?", (item.digest,)).fetchone()
                if existing:
                    result.duplicates.append((folder, existing["sku"]))
                    continue
                last_id += 1
                sku = f"RM-{last_id:06d}"
                self.inventory.insert(db, sku, item.source, item.cost, item.license_type,
                                      item.payload, item.kind, item.filename, item.digest)
                card = json.dumps(build_card(item.source), ensure_ascii=False)
                db.execute("INSERT INTO rm_listing(sku,card) VALUES (?,?)", (sku, card))
                db.executemany("INSERT INTO rm_image VALUES (?,?,?,?)", [
                    (sku, slot, photo, hashlib.sha256(photo).hexdigest())
                    for slot, photo in enumerate(item.images, 1)
                ])
                result.added.append((folder, sku))
            audit(db, "catalog_import", f"added={len(result.added)}, duplicates={len(result.duplicates)}, "
                                        f"rejected={len(result.rejected)}")
        return result
