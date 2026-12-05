"""Emlakjet and Airbnb scraping: neighbourhood feeds and individual listing pages."""
import base64
import json
import logging
import re
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

import httpx
from bs4 import BeautifulSoup

from .config import Settings
from .models import FURNISHED, PARTIAL, UNFURNISHED, FeedItem, ListingDetail
from .textutil import extract_floor_from_text, fold, normalize_rooms, parse_number

logger = logging.getLogger(__name__)

SOURCE = "Emlakjet"
AIRBNB_SOURCE = "Airbnb"
EXTERNAL_SOURCES = ("Airbnb", "Sahibinden", "Hepsiemlak", "Zingat", "Custom")
BASE_URL = "https://www.emlakjet.com"

ACTIVE, INACTIVE = "ACTIVE", "INACTIVE"

_REMOVED_MARKERS = ("yayında değildir", "yayından kaldırılmıştır", "ilan süresi dolmuştur")
_NOT_FOUND_TITLES = ("404", "sayfa bulunamadı", "aradığınız ilan")
_TR_MONTHS = {
    "ocak": 1, "subat": 2, "mart": 3, "nisan": 4, "mayis": 5, "haziran": 6,
    "temmuz": 7, "agustos": 8, "eylul": 9, "ekim": 10, "kasim": 11, "aralik": 12,
}
_RETRY_STATUSES = {429, 500, 502, 503, 504}


class FetchError(Exception):
    """Raised when a page cannot be fetched after retries."""


def source_id_from_url(url: str) -> Optional[str]:
    match = re.search(r"/ilan/[^?#]*?-(\d+)/?(?:[?#]|$)", url)
    return match.group(1) if match else None


def airbnb_id_from_url(url: str) -> Optional[str]:
    match = re.search(r"/rooms/(\d+)", url or "")
    return match.group(1) if match else None


def detect_source_and_id(url: str) -> Tuple[str, Optional[str]]:
    """Infer (source_name, source_id) from a listing URL across supported portals."""
    u = (url or "").strip()
    low = u.lower()
    if "airbnb." in low:
        return AIRBNB_SOURCE, airbnb_id_from_url(u)
    if "sahibinden.com" in low:
        m = re.search(r"-(\d{6,})(?:/detay)?(?:[?#]|$)", u) or re.search(r"/(\d{6,})(?:[/?#]|$)", u)
        return "Sahibinden", (m.group(1) if m else None)
    if "hepsiemlak.com" in low:
        m = re.search(r"/(\d+-\d+)(?:[/?#]|$)", u) or re.search(r"-(\d{5,})(?:[/?#]|$)", u)
        return "Hepsiemlak", (m.group(1) if m else None)
    if "zingat.com" in low:
        m = re.search(r"-(\d+)i(?:[/?#]|$)", u) or re.search(r"-(\d{5,})(?:[/?#]|$)", u)
        return "Zingat", (m.group(1) if m else None)
    if "emlakjet.com" in low:
        return SOURCE, source_id_from_url(u)
    return "Custom", None


def parse_external_meta(html: str) -> Dict[str, Any]:
    """Extract best-effort OpenGraph + JSON-LD metadata from an external listing page."""
    soup = BeautifulSoup(html or "", "html.parser")
    meta: Dict[str, Any] = {}
    for prop, key in (("og:title", "title"), ("og:description", "description"), ("og:image", "image")):
        tag = soup.find("meta", property=prop) or soup.find("meta", attrs={"name": prop})
        val = (tag.get("content") or "").strip() if tag else ""
        if val:
            meta[key] = val
    if "title" not in meta and soup.title:
        t = soup.title.get_text(strip=True)
        if t:
            meta["title"] = t

    for node in _json_ld_nodes(soup):
        offer = node.get("offers")
        if isinstance(offer, dict) and "price" not in meta:
            p = parse_number(offer.get("price"))
            if p and p > 0:
                meta["price"] = p
        if "rooms" not in meta:
            r = normalize_rooms(node.get("name")) or normalize_rooms(meta.get("title"))
            if r:
                meta["rooms"] = r
        fs = node.get("floorSize")
        if isinstance(fs, dict) and "area_m2" not in meta:
            a = parse_number(fs.get("value"))
            if a and a > 0:
                meta["area_m2"] = a
    return meta


def parse_airbnb_meta(html: str) -> Dict[str, Any]:
    """Backwards-compatible alias for parse_external_meta."""
    return parse_external_meta(html)


def _find_airbnb_results(obj: Any) -> Optional[List[Dict[str, Any]]]:
    if isinstance(obj, dict):
        sr = obj.get("searchResults")
        if isinstance(sr, list):
            return sr
        for v in obj.values():
            found = _find_airbnb_results(v)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_airbnb_results(v)
            if found is not None:
                return found
    return None


def _decode_airbnb_id(encoded_id: str) -> Optional[str]:
    if not encoded_id:
        return None
    if encoded_id.isdigit():
        return encoded_id
    try:
        decoded = base64.b64decode(encoded_id + "==").decode("utf-8", errors="ignore")
        m = re.search(r"(\d{5,})", decoded)
        return m.group(1) if m else None
    except Exception:
        return None


def _airbnb_monthly_price(price_node: Dict[str, Any]) -> Optional[float]:
    primary = (price_node or {}).get("primaryLine") or {}
    raw_price = parse_number(primary.get("price") or primary.get("discountedPrice") or primary.get("originalPrice"))
    if not raw_price or raw_price <= 0:
        return None
    qual = fold(primary.get("qualifier") or "")
    if "month" in qual or "ay" in qual:
        return round(raw_price, 0)
    if "night" in qual or "gece" in qual:
        m = re.search(r"(\d+)", qual)
        nights = int(m.group(1)) if m else 1
        return round(raw_price / max(1, nights) * 30.0, 0)
    return round(raw_price, 0)


def _airbnb_rooms(item: Dict[str, Any], title: str) -> Optional[str]:
    sc = (item.get("structuredContent") or {}).get("primaryLine") or []
    parts = [str(x.get("body") or "") for x in sc if isinstance(x, dict)]
    joined = fold(" ".join([title] + parts))
    if "studio" in joined or "studyo" in joined:
        return "1+0"
    r = normalize_rooms(joined)
    if r:
        return r
    m = re.search(r"(\d+)\s*(?:bedroom|yatak odasi)", joined)
    if m:
        return f"{m.group(1)}+1"
    if any(w in joined for w in ("apartment", "flat", "condo", "daire", "home")):
        return "1+1"
    return None


def parse_airbnb_feed(html: str, feed_label: str = "") -> List[Tuple[FeedItem, ListingDetail]]:
    """Extract (FeedItem, ListingDetail) pairs from an Airbnb search page's deferred state."""
    soup = BeautifulSoup(html or "", "html.parser")
    results: List[Dict[str, Any]] = []
    for script in soup.find_all("script", id=re.compile(r"^data-deferred-state")):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        found = _find_airbnb_results(data)
        if found:
            results.extend(found)

    parsed: List[Tuple[FeedItem, ListingDetail]] = []
    default_nh = feed_label.replace("Airbnb ", "").strip() if feed_label else ""
    for item in results:
        if not isinstance(item, dict):
            continue
        dm = item.get("demandStayListing") or {}
        source_id = _decode_airbnb_id(str(dm.get("id") or "")) or str(item.get("propertyId") or "")
        if not source_id or not source_id.isdigit():
            continue
        price = _airbnb_monthly_price(item.get("structuredDisplayPrice") or {})
        if not price:
            continue
        title = (item.get("subtitle") or item.get("title") or "").strip()
        if not title:
            nl = item.get("nameLocalized") or {}
            title = str(nl.get("localizedStringWithTranslationPreference") or f"Airbnb {source_id}").strip()
        coord = ((dm.get("location") or {}).get("coordinate") or {})
        lat = parse_number(coord.get("latitude"))
        lon = parse_number(coord.get("longitude"))
        pics = [
            p.get("picture") for p in (item.get("contextualPictures") or [])
            if isinstance(p, dict) and isinstance(p.get("picture"), str)
        ][:5]
        rooms = _airbnb_rooms(item, title)
        header_title = str(item.get("title") or "")
        neighborhood = default_nh
        m_in = re.search(r"\bin\s+(.+)$", header_title, flags=re.IGNORECASE)
        if m_in and m_in.group(1).strip().lower() not in ("istanbul", "türkiye", "turkey"):
            neighborhood = m_in.group(1).strip()

        url = f"https://www.airbnb.com/rooms/{source_id}"
        feed_item = FeedItem(
            source=AIRBNB_SOURCE,
            source_id=source_id,
            url=url,
            title=title,
            price=price,
            rooms=rooms,
            location=f"{neighborhood}, Istanbul" if neighborhood else "Istanbul",
            feed_label=feed_label or AIRBNB_SOURCE,
        )
        detail = ListingDetail(
            title=title,
            price=price,
            currency="TRY",
            description=f"{header_title} — {title}".strip(" —"),
            rooms=rooms,
            furnished=FURNISHED,
            neighborhood=neighborhood,
            district="Istanbul",
            lat=lat,
            lon=lon,
            photos=pics,
        )
        parsed.append((feed_item, detail))
    return parsed


def parse_turkish_date(text: Optional[str]) -> Optional[str]:
    """'12 Ekim 2026' or '2026-10-12T17:12:47+03:00' -> '2026-10-12'."""
    if not text:
        return None
    iso = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if iso:
        return iso.group(0)
    match = re.match(r"(\d{1,2})\s+(\S+)\s+(\d{4})", fold(text))
    if match and match.group(2) in _TR_MONTHS:
        return f"{match.group(3)}-{_TR_MONTHS[match.group(2)]:02d}-{int(match.group(1)):02d}"
    return None


def _json_ld_nodes(soup: BeautifulSoup) -> Iterator[Dict[str, Any]]:
    """Yield every JSON-LD object on the page, flattening @graph containers."""
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        for node in data if isinstance(data, list) else [data]:
            if not isinstance(node, dict):
                continue
            graph = node.get("@graph")
            if isinstance(graph, list):
                yield from (g for g in graph if isinstance(g, dict))
            else:
                yield node


def _properties(node: Dict[str, Any]) -> Dict[str, Any]:
    """additionalProperty list -> {folded name: value}."""
    props = node.get("additionalProperty") or []
    return {fold(p.get("name")): p.get("value") for p in props if isinstance(p, dict)}


def parse_feed(html: str, feed_label: str = "") -> List[FeedItem]:
    """Extract listing summaries from a search/category page's JSON-LD."""
    soup = BeautifulSoup(html, "html.parser")
    items: List[FeedItem] = []
    for node in _json_ld_nodes(soup):
        if node.get("@type") != "RealEstateListing":
            continue
        url = node.get("url") or (node.get("offers") or {}).get("url") or ""
        source_id = source_id_from_url(url)
        if not source_id:
            continue
        props = _properties(node)
        items.append(FeedItem(
            source=SOURCE,
            source_id=source_id,
            url=url,
            title=node.get("name", ""),
            price=parse_number((node.get("offers") or {}).get("price")),
            rooms=normalize_rooms(props.get("oda sayisi")) or normalize_rooms(node.get("name")),
            area_m2=parse_number(props.get("metrekare")),
            location=props.get("konum") or "",
            date_posted=parse_turkish_date(node.get("datePosted")),
            feed_label=feed_label,
        ))
    return items


def _furnishing(value: Optional[str]) -> Optional[int]:
    folded = fold(value)
    if not folded:
        return None
    if "yari" in folded or "kismen" in folded:
        return PARTIAL
    if "esyasiz" in folded or "mobilyasiz" in folded:
        return UNFURNISHED
    if "esyali" in folded or "mobilyali" in folded:
        return FURNISHED
    if folded == "bos":  # "Eşya Durumu: Boş" = no furniture
        return UNFURNISHED
    return None


def _yes_no(value: Optional[str]) -> Optional[bool]:
    folded = fold(value)
    if folded in ("var", "evet"):
        return True
    if folded in ("yok", "hayir"):
        return False
    return None


def parse_listing(html: str, final_url: str) -> Tuple[str, Optional[ListingDetail], str]:
    """Parse a listing page. Returns (ACTIVE | INACTIVE, detail, reason)."""
    if "/ilan/" not in final_url:
        return INACTIVE, None, "redirected away from the listing page"

    soup = BeautifulSoup(html, "html.parser")
    page_title = soup.title.get_text(strip=True) if soup.title else ""
    if any(m in page_title.lower() for m in _NOT_FOUND_TITLES):
        return INACTIVE, None, "listing page not found"
    lowered = html.lower()
    if any(m in lowered for m in _REMOVED_MARKERS):
        return INACTIVE, None, "listing marked as removed or expired"

    product, estate = None, None
    for node in _json_ld_nodes(soup):
        if node.get("@type") == "Product" and product is None:
            product = node
        elif node.get("@type") == "RealEstateListing" and estate is None:
            estate = node
    if product is None:
        return INACTIVE, None, "no structured listing data on page"

    offer = product.get("offers") or {}
    if "OutOfStock" in str(offer.get("availability", "")):
        return INACTIVE, None, "listing is no longer available (OutOfStock)"
    price = parse_number(offer.get("price"))
    if not price:
        return INACTIVE, None, "listing has no price"

    estate = estate or {}
    offered = estate.get("itemOffered") or {}
    props = _properties(offered)
    address = estate.get("address") or {}
    geo_node = estate.get("geo") or offered.get("geo") or {}
    lat = parse_number(geo_node.get("latitude")) if isinstance(geo_node, dict) else None
    lon = parse_number(geo_node.get("longitude")) if isinstance(geo_node, dict) else None
    images = product.get("image") or []
    if isinstance(images, (str, dict)):
        images = [images]
    photo_urls: List[str] = []
    for img in images:
        if isinstance(img, str) and img:
            photo_urls.append(img)
        elif isinstance(img, dict):
            u = img.get("url") or img.get("contentUrl")
            if isinstance(u, str) and u:
                photo_urls.append(u)
        if len(photo_urls) >= 5:
            break
    age = parse_number(props.get("bina yasi"))

    detail = ListingDetail(
        title=product.get("name", "").strip(),
        price=price,
        currency=offer.get("priceCurrency", "TRY"),
        description=(product.get("description") or "").strip(),
        rooms=normalize_rooms(page_title) or normalize_rooms(product.get("name")),
        area_m2=parse_number((offered.get("floorSize") or {}).get("value")),
        furnished=_furnishing(props.get("esya durumu")),
        elevator=_yes_no(props.get("asansor")),
        balcony=_yes_no(props.get("balkon")),
        heating=props.get("isitma tipi") or "",
        aidat=parse_number(props.get("aidat")),
        deposit=parse_number(props.get("depozito")),
        building_age=int(age) if age is not None else None,
        floor=(
            str(props.get("bulundugu kat") or props.get("kat") or "").strip()
            or extract_floor_from_text(f"{product.get('name', '')} {product.get('description', '')}")
        ),
        neighborhood=(address.get("streetAddress") or "").strip(),
        district=(address.get("addressLocality") or "").strip(),
        lat=lat,
        lon=lon,
        updated_date=parse_turkish_date(props.get("ilan guncelleme tarihi"))
        or parse_turkish_date(estate.get("dateModified")),
        photos=photo_urls,
    )
    return ACTIVE, detail, "active"


class EmlakjetClient:
    """HTTP access to Emlakjet with retries and a polite delay between requests."""

    def __init__(self, settings: Settings, http: Optional[httpx.Client] = None,
                 sleep=time.sleep, retries: int = 2):
        self.settings = settings
        self.http = http or httpx.Client(
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            timeout=settings.request_timeout_seconds,
            follow_redirects=True,
        )
        self._sleep = sleep
        self._retries = retries
        self._last_request = 0.0

    def close(self):
        self.http.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _get(self, url: str, headers: Optional[Dict[str, str]] = None) -> httpx.Response:
        last_error = ""
        for attempt in range(self._retries + 1):
            wait = self.settings.request_delay_seconds - (time.monotonic() - self._last_request)
            if wait > 0:
                self._sleep(wait)
            self._last_request = time.monotonic()
            try:
                resp = self.http.get(url, headers=headers)
            except httpx.HTTPError as e:
                last_error = f"{type(e).__name__}: {e}"
            else:
                if resp.status_code not in _RETRY_STATUSES:
                    return resp
                last_error = f"HTTP {resp.status_code}"
            if attempt < self._retries:
                self._sleep(2 ** attempt * 2)
        raise FetchError(f"{url}: {last_error}")

    def fetch_feed(self, url: str, label: str = "") -> List[FeedItem]:
        resp = self._get(url)
        if resp.status_code != 200:
            raise FetchError(f"{url}: HTTP {resp.status_code}")
        return parse_feed(resp.text, label)

    def fetch_airbnb_feed(self, url: str, label: str = "") -> List[Tuple[FeedItem, ListingDetail]]:
        resp = self._get(url, headers={"Accept-Language": "en-US,en;q=0.9"})
        if resp.status_code != 200:
            raise FetchError(f"{url}: HTTP {resp.status_code}")
        return parse_airbnb_feed(resp.text, label)

    def fetch_listing(self, url: str) -> Tuple[str, Optional[ListingDetail], str]:
        resp = self._get(url)
        if resp.status_code in (404, 410):
            return INACTIVE, None, f"HTTP {resp.status_code}"
        if resp.status_code != 200:
            raise FetchError(f"{url}: HTTP {resp.status_code}")
        return parse_listing(resp.text, str(resp.url))
