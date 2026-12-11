"""Build Playerok drafts directly from the shop's source metadata."""
import re


FACT_FIELDS = ("characteristics", "contents", "benefits", "instructions")
LINK_OR_CONTACT = re.compile(
    r"(?i)(?:https?://|www\.|t\.me/)\S+|\b[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\w)@\w+"
)


def public_text(value):
    return LINK_OR_CONTACT.sub("", value).strip() if isinstance(value, str) else ""


def build_card(source):
    title = public_text(source.get("title"))
    categories = [public_text(value) for value in source.get("categories", [])]
    category = next((value for value in categories if value), "Другое")
    facts = source.get("facts") or {}
    fields = {name: [text for value in facts.get(name, []) if (text := public_text(value))]
              for name in FACT_FIELDS}
    blocks = [public_text(source.get("description"))]
    for label, field in (("Характеристики", "characteristics"), ("В комплекте", "contents"),
                         ("Преимущества", "benefits")):
        if fields[field]:
            blocks.append(label + "\n" + "\n".join(f"• {value}" for value in fields[field]))
    return {"title": title, "category": category,
            "description": "\n\n".join(block for block in blocks if block), **fields}
