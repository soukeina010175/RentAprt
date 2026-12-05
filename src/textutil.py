"""Turkish-aware text helpers used for keyword matching and number parsing."""
import re
from typing import Iterable, Optional

_TR_ASCII = str.maketrans({
    "ı": "i", "ş": "s", "ğ": "g", "ü": "u", "ö": "o", "ç": "c",
    "â": "a", "î": "i", "û": "u", "̇": "",
})


def fold(text: Optional[str]) -> str:
    """Lowercase Turkish text correctly and strip diacritics for keyword matching.

    Plain str.lower() turns "İ" into "i̇" (i + combining dot), so "SADECE AİLE"
    would never match "sadece aile".
    """
    if not text:
        return ""
    text = text.replace("İ", "i").replace("I", "ı").lower()
    return re.sub(r"\s+", " ", text.translate(_TR_ASCII)).strip()


def contains_any(folded_text: str, phrases: Iterable[str]) -> bool:
    """True if any phrase (folded first) occurs in already-folded text."""
    return any(fold(p) in folded_text for p in phrases)


def parse_number(text) -> Optional[float]:
    """Parse '35.000 TL', '1,200 TL', '75 m²', 30000 into a float. Returns None if absent."""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    match = re.search(r"\d[\d.,]*", str(text))
    if not match:
        return None
    digits = re.sub(r"[.,](?=\d{3}\b)", "", match.group())  # thousands separators
    digits = digits.replace(",", ".")
    try:
        return float(digits)
    except ValueError:
        return None


def normalize_rooms(text: Optional[str]) -> Optional[str]:
    """Extract a room layout like '1+1' from free text; studios map to '1+0'."""
    folded = fold(text)
    if not folded:
        return None
    match = re.search(r"(?<!\d)(\d)\s*\+\s*(\d)(?!\d)", folded)  # also matches "2+1esyali"
    if match:
        return f"{match.group(1)}+{match.group(2)}"
    if "studyo" in folded or "studio" in folded:
        return "1+0"
    return None


def extract_floor_from_text(text: Optional[str]) -> str:
    """Extract a floor description like '3. Kat' or 'Bodrum Kat' from title/description."""
    folded = fold(text)
    if not folded:
        return ""
    for phrase, label in (
        ("bodrum", "Bodrum Kat"),
        ("kot ", "Kot"),
        ("yuksek giris", "Yüksek Giriş"),
        ("bahce kat", "Bahçe Katı"),
        ("giris kat", "Giriş Kat"),
        ("zemin kat", "Zemin Kat"),
        ("cati kat", "Çatı Katı"),
        ("teras kat", "Teras Katı"),
    ):
        if phrase in folded:
            return label
    m = re.search(r"\b(\d{1,2})\.\s*kat\b", folded)
    if m:
        return f"{m.group(1)}. Kat"
    return ""


def classify_floor(floor: Optional[str], fallback_text: Optional[str] = None) -> str:
    """Bucket a floor string into Ground/Basement, Low (1-2), Mid (3-5), High (6+), or Unknown."""
    raw = (floor or "").strip() or extract_floor_from_text(fallback_text)
    folded = fold(raw)
    if not folded:
        return "Unknown"
    if any(k in folded for k in ("bodrum", "kot", "giris", "zemin", "bahce", "0.")):
        return "Ground / Basement"
    if any(k in folded for k in ("cati", "teras", "penthouse")):
        return "High (6+)"
    m = re.search(r"\b(\d{1,2})\b", folded)
    if m:
        num = int(m.group(1))
        if num <= 0:
            return "Ground / Basement"
        if num <= 2:
            return "Low (1–2)"
        if num <= 5:
            return "Mid (3–5)"
        return "High (6+)"
    return "Unknown"


def detect_kitchen_type(text: Optional[str]) -> str:
    """Return 'Separate', 'Kitchenette / Open', or 'Unknown' from Turkish/English text."""
    folded = fold(text)
    if not folded:
        return "Unknown"
    if any(k in folded for k in ("ayri mutfak", "kapali mutfak", "separate kitchen")):
        return "Separate"
    if any(k in folded for k in ("amerikan mutfak", "acik mutfak", "kitchenette", "acik mutfakli")):
        return "Kitchenette / Open"
    return "Unknown"


def detect_amenities(
    title: Optional[str],
    description: Optional[str],
    heating: Optional[str] = "",
    elevator=None,
    balcony=None,
    bills_included=None,
    metrobus_walk_min=None,
) -> set:
    """Return a set of normalized amenity/nearby tags for a listing."""
    folded = fold(f"{title or ''} {description or ''} {heating or ''}")
    tags = set()
    if elevator or "asansor" in folded:
        tags.add("elevator")
    if balcony or "balkon" in folded or "teras" in folded:
        tags.add("balcony")
    if bills_included or any(k in folded for k in ("faturalar dahil", "fatura dahil")):
        tags.add("bills")
    if any(k in folded for k in ("klima", "klimali", "air condition", "a/c")):
        tags.add("ac")
    if any(k in folded for k in ("otopark", "garaj", "parking")):
        tags.add("parking")
    if any(k in folded for k in ("guvenlik", "site ici", "site icerisinde", "24 saat", "kamera")):
        tags.add("security")
    if any(k in folded for k in ("beyaz esya", "buzdolabi", "camasir", "bulasik")):
        tags.add("appliances")
    if any(k in folded for k in ("fiber", "internet", "wifi", "wi-fi")):
        tags.add("internet")
    if any(k in folded for k in ("evcil hayvan", "pet friendly")):
        tags.add("pets")
    if (metrobus_walk_min is not None and metrobus_walk_min <= 10) or "metrobus" in folded:
        tags.add("near_metrobus")
    if any(k in folded for k in ("metro", "marmaray", "tramvay")):
        tags.add("near_metro")
    if any(k in folded for k in ("avm", "alisveris", "aqua florya", "flyinn", "pelican", "torium", "marmara park", "mall")):
        tags.add("near_mall")
    if any(k in folded for k in ("deniz", "sahil", "park", "yesil alan")):
        tags.add("near_coast")
    if any(k in folded for k in ("bodrum", "kot")):
        tags.add("underground")
    return tags
