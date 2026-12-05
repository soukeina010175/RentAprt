"""Local Streamlit dashboard for Hermes Rental Monitor (read-only SQLite + WAL)."""
import hashlib
import json
import math
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Ensure project root is importable when invoked via `streamlit run src/web_dashboard.py`
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pandas as pd
import streamlit as st

from src import geo
from src.config import DEFAULT_CAMPUS, METROBUS_STATIONS, TARGET_ANCHORS, Settings, load_settings
from src.database import USER_STATUSES, Database, ro_connect
from src.models import FURNISHED, PARTIAL, UNFURNISHED, Listing, days_between
from src.notifier import (NEW_MATCH, EmailNotifier, TelegramNotifier, format_alert,
                          format_digest, format_email, translate_url)
from src.pipeline import Monitor
from src.scoring import score_listing
from src.scraper import (AIRBNB_SOURCE, EXTERNAL_SOURCES, EmlakjetClient,
                         airbnb_id_from_url, detect_source_and_id, parse_external_meta)
from src.textutil import (classify_floor, detect_amenities, detect_kitchen_type,
                          extract_floor_from_text, fold)


def _furnishing_label(code) -> str:
    return {FURNISHED: "Furnished", PARTIAL: "Partial"}.get(code, "Unfurnished / Unknown")


@st.cache_data(ttl=3600, show_spinner=False)
def _fetch_photo_bytes(url: str, user_agent: str) -> Optional[bytes]:
    """Fetch an Emlakjet photo server-side with the required Referer header."""
    try:
        resp = httpx.get(
            url,
            headers={"User-Agent": user_agent, "Referer": "https://www.emlakjet.com/"},
            timeout=4.0,
            follow_redirects=True,
        )
        if resp.status_code == 200 and resp.headers.get("content-type", "").startswith("image/"):
            return resp.content
    except httpx.HTTPError:
        pass
    return None


@st.cache_data(ttl=3600, show_spinner=False)
def _fetch_photos_concurrent(urls: Tuple[str, ...], user_agent: str) -> List[bytes]:
    """Fetch up to 5 listing photos concurrently while preserving order."""
    if not urls:
        return []
    fetch_fn = getattr(_fetch_photo_bytes, "__wrapped__", _fetch_photo_bytes)
    with ThreadPoolExecutor(max_workers=min(5, len(urls))) as pool:
        results = list(pool.map(lambda u: fetch_fn(u, user_agent), urls))
    return [b for b in results if b]


@st.cache_data(ttl=86400, show_spinner=False)
def _geocode_location(query: str) -> Optional[Tuple[str, Tuple[float, float]]]:
    """Resolve a user-typed location via local tables first, then OpenStreetMap Nominatim."""
    cleaned = (query or "").strip()
    if not cleaned:
        return None
    q_fold = fold(cleaned)
    for name, coords in TARGET_ANCHORS.items():
        if q_fold in fold(name):
            return name, coords
    local = geo.locate(cleaned)
    if local:
        return cleaned.title(), local
    try:
        resp = httpx.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": f"{cleaned}, Istanbul, Turkey", "format": "json", "limit": 1},
            headers={"User-Agent": "HermesRentalMonitor/1.0"},
            timeout=5.0,
        )
        if resp.status_code == 200:
            items = resp.json() or []
            if items:
                lat, lon = float(items[0]["lat"]), float(items[0]["lon"])
                label = str(items[0].get("display_name") or cleaned).split(",")[0].strip()
                return label, (lat, lon)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    return None


@st.cache_data(ttl=86400, show_spinner=False)
def _translate_tr_to_en(text: str) -> str:
    """Translate Turkish listing text to English, falling back to original text on error."""
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    try:
        resp = httpx.get(
            "https://translate.googleapis.com/translate_a/single",
            params={"client": "gtx", "sl": "tr", "tl": "en", "dt": "t", "q": cleaned[:2000]},
            timeout=6.0,
        )
        if resp.status_code == 200:
            data = resp.json()
            translated = "".join(seg[0] for seg in (data[0] or []) if seg and seg[0])
            if translated:
                return translated
    except (httpx.HTTPError, ValueError, IndexError, TypeError):
        pass
    return cleaned


def _jitter(seed_key: str, radius: float = 0.0022) -> Tuple[float, float]:
    digest = hashlib.md5(str(seed_key).encode("utf-8")).digest()
    a = int.from_bytes(digest[:4], "big") / 2**32
    b = int.from_bytes(digest[4:8], "big") / 2**32
    angle = 2 * math.pi * a
    dist = radius * math.sqrt(b)
    return dist * math.cos(angle), dist * math.sin(angle)


def _load_tables(db_path: Path) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    conn = ro_connect(db_path)
    try:
        listings = pd.read_sql_query("SELECT * FROM listings", conn)
        price_hist = pd.read_sql_query("SELECT * FROM listing_price_history ORDER BY changed_at ASC", conn)
        alerts = pd.read_sql_query("SELECT * FROM alert_log ORDER BY sent_at DESC", conn)
        runs = pd.read_sql_query("SELECT * FROM cycle_runs ORDER BY id DESC", conn)
    finally:
        conn.close()

    if not listings.empty:
        listings["furnishing_label"] = listings["furnished"].map(_furnishing_label)
        listings["below_market_flag"] = listings["below_market"].fillna(0).astype(int) == 1
        listings["floor_display"] = [
            (str(f or "").strip() or extract_floor_from_text(f"{t or ''} {d or ''}") or "—")
            for f, t, d in zip(listings["floor"], listings["title"], listings["description"])
        ]
        listings["floor_bucket"] = [
            classify_floor(f, f"{t or ''} {d or ''}")
            for f, t, d in zip(listings["floor"], listings["title"], listings["description"])
        ]
        listings["kitchen_type"] = [
            detect_kitchen_type(f"{t or ''} {d or ''}")
            for t, d in zip(listings["title"], listings["description"])
        ]
        listings["amenity_tags"] = [
            detect_amenities(t, d, h, el, ba, bi, mw)
            for t, d, h, el, ba, bi, mw in zip(
                listings["title"], listings["description"], listings["heating"],
                listings["elevator"], listings["balcony"], listings["bills_included"],
                listings["metrobus_walk_min"],
            )
        ]
        listings["highlights"] = [
            " ".join(
                badge for tag, badge in (
                    ("ac", "❄️AC"), ("parking", "🅿️"), ("elevator", "🛗"),
                    ("balcony", "🌿"), ("bills", "💡"), ("appliances", "🧺"),
                    ("internet", "📶"), ("near_mall", "🛍️"),
                )
                if tag in tags
            )
            for tags in listings["amenity_tags"]
        ]
        listings["days_on_market"] = [
            days_between(ld or fs or ud, ra)
            for ld, fs, ud, ra in zip(
                listings["listing_date"], listings["first_seen"],
                listings["updated_date"], listings["removed_at"],
            )
        ]
    return listings, price_hist, alerts, runs


def _page_overview(listings: pd.DataFrame, price_hist: pd.DataFrame):
    st.header("Overview")
    active = listings[listings["status"] == "ACTIVE"] if not listings.empty else listings
    now = datetime.now(timezone.utc)
    cutoff_24h = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    cutoff_7d = (now - timedelta(days=7)).isoformat(timespec="seconds")

    new_24h = int((listings["first_seen"] >= cutoff_24h).sum()) if not listings.empty else 0
    drops_7d = 0
    if not price_hist.empty:
        drops_7d = int(((price_hist["new_price"] < price_hist["old_price"])
                        & (price_hist["changed_at"] >= cutoff_7d)).sum())

    avg_score = round(float(active["score"].mean()), 1) if not active.empty else 0.0
    median_rent = int(active["effective_cost"].median()) if not active.empty else 0

    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Active Listings", len(active))
    c2.metric("New (24h)", new_24h)
    c3.metric("Price Drops (7d)", drops_7d)
    c4.metric("Average Score", f"{avg_score}/100")
    c5.metric("Median Cost (TL)", f"{median_rent:,}")

    col_left, col_right = st.columns(2)
    with col_left:
        st.subheader("Active Listings by Classification")
        if not active.empty:
            counts = active["classification"].value_counts().rename_axis("Classification").to_frame("Count")
            st.bar_chart(counts)
        else:
            st.info("No active listings yet.")

    with col_right:
        st.subheader("New Listings per Day")
        if not listings.empty and "first_seen" in listings:
            daily = listings["first_seen"].astype(str).str.slice(0, 10).value_counts().sort_index()
            st.line_chart(daily.rename_axis("Date").to_frame("Listings"))
        else:
            st.info("No listing history yet.")


def _send_results_panel(settings: Settings, db_path: Path, listing_ids: List[int], key_prefix: str):
    """Render Send via Email and Send to Telegram controls for `listing_ids`."""
    if not listing_ids:
        return
    st.subheader("Send Results")
    target_ids = listing_ids[:15]
    col_mail, col_tg = st.columns([2, 1])

    def _load_listings() -> List[Listing]:
        conn = ro_connect(db_path)
        try:
            placeholders = ", ".join("?" * len(target_ids))
            rows = conn.execute(f"SELECT * FROM listings WHERE id IN ({placeholders})", target_ids).fetchall()
        finally:
            conn.close()
        by_id = {int(r["id"]): Database._from_row(r) for r in rows}
        return [by_id[i] for i in target_ids if i in by_id]

    with col_mail:
        public_mode = os.environ.get("PUBLIC_MODE", "").lower() in ("1", "true", "yes")
        recipient = st.text_input(
            "Recipient Email",
            value="" if public_mode else settings.alert_recipient_email,
            placeholder="you@example.com",
            key=f"{key_prefix}_email",
        ).strip()
        if st.button("Send Email", key=f"{key_prefix}_send_email"):
            if "@" not in recipient or "." not in recipient.split("@", 1)[-1]:
                st.error("Please enter a valid email address.")
            else:
                items = [(p, NEW_MATCH) for p in _load_listings()]
                ok, err = EmailNotifier(settings).send(*format_email(items), to_email=recipient)
                if ok:
                    st.success(f"Sent {len(items)} listing(s) to {recipient}.")
                else:
                    st.error(f"Email failed: {err} (set SMTP_USERNAME & SMTP_PASSWORD in .env)")

    with col_tg:
        st.write("")
        st.write("")
        if st.button("Send to Telegram", key=f"{key_prefix}_send_tg"):
            items = _load_listings()
            tg = TelegramNotifier(settings)
            if len(items) == 1:
                ok, err = tg.send_listing(items[0], format_alert(items[0], NEW_MATCH))
            else:
                ok, err = tg.send(format_digest(Database(db_path).statistics(), items))
            if ok:
                st.success(f"Sent {len(items)} listing(s) to Telegram.")
            else:
                st.error(f"Telegram failed: {err} (set TELEGRAM_BOT_TOKEN & TELEGRAM_CHAT_ID in .env)")


def _fetch_external_prefill(url: str, user_agent: str) -> Dict:
    """Best-effort OpenGraph + JSON-LD fetch for an external listing URL; returns {} if blocked."""
    try:
        resp = httpx.get(url, headers={"User-Agent": user_agent}, timeout=5.0, follow_redirects=True)
        if resp.status_code == 200:
            return parse_external_meta(resp.text)
    except httpx.HTTPError:
        pass
    return {}


def _save_external_listing(
    settings: Settings,
    db_path: Path,
    url: str,
    title: str,
    monthly_cost: float,
    rooms: str,
    area_m2: float,
    neighborhood: str,
    furnished_code: int,
    bills_included: bool,
    source: Optional[str] = None,
    photo_url: str = "",
    description: str = "",
    notes: str = "",
) -> Listing:
    """Score and persist a listing from Airbnb, Sahibinden, Hepsiemlak, Zingat, or Custom."""
    clean_url = (url or "").strip()
    detected_src, detected_id = detect_source_and_id(clean_url)
    final_source = (source or "").strip() or detected_src
    sid = detected_id or hashlib.md5(f"{final_source}:{clean_url or title}".encode("utf-8")).hexdigest()[:10]
    if not clean_url:
        clean_url = f"https://www.airbnb.com/rooms/{sid}" if final_source == AIRBNB_SOURCE else f"custom://{sid}"
    coords = geo.locate(neighborhood)
    univ_walk = geo.campus_walk_minutes(*coords, settings.campus) if coords else None
    station, mbus_walk = geo.nearest_station(*coords) if coords else (None, None)
    listing = Listing(
        source=final_source,
        source_id=sid,
        url=clean_url,
        title=title.strip() or f"{final_source} {rooms} ({neighborhood or 'Istanbul'})",
        price=float(monthly_cost),
        effective_cost=float(monthly_cost),
        rooms=rooms,
        area_m2=float(area_m2),
        furnished=furnished_code,
        bills_included=bills_included,
        neighborhood=neighborhood.strip(),
        district="Istanbul",
        description=description.strip(),
        photos=[photo_url.strip()] if photo_url.strip() else [],
        univ_walk_min=univ_walk,
        metrobus_station=station,
        metrobus_walk_min=mbus_walk,
        notes=notes.strip() or None,
    )
    score_listing(listing, settings)
    db = Database(db_path)
    db.upsert(listing)
    if notes.strip() and listing.id is not None:
        db.set_user_status(listing.id, listing.user_status or "NONE", notes.strip())
    db.recompute_below_market()
    return listing


def _save_airbnb_listing(
    settings: Settings,
    db_path: Path,
    url: str,
    title: str,
    monthly_cost: float,
    rooms: str,
    area_m2: float,
    neighborhood: str,
    furnished_code: int,
    bills_included: bool,
    photo_url: str = "",
    description: str = "",
    notes: str = "",
) -> Listing:
    """Backwards-compatible wrapper for saving an Airbnb listing."""
    return _save_external_listing(
        settings, db_path, url, title, monthly_cost, rooms, area_m2, neighborhood,
        furnished_code, bills_included, source=AIRBNB_SOURCE, photo_url=photo_url,
        description=description, notes=notes,
    )


def _render_add_external_panel(settings: Settings, db_path: Path):
    with st.expander("➕ Add Listing from Other Websites (Airbnb / Sahibinden / Hepsiemlak / Zingat)", expanded=False):
        ext_url = st.text_input(
            "Listing URL",
            placeholder="https://www.airbnb.com/rooms/... or https://www.sahibinden.com/...",
            key="ab_url",
        ).strip()
        detected_src, _ = detect_source_and_id(ext_url)
        src_opts = list(EXTERNAL_SOURCES)
        default_src_idx = src_opts.index(detected_src) if detected_src in src_opts else 0

        c_src, c_btn = st.columns([2, 1])
        chosen_source = c_src.selectbox("Source Website", src_opts, index=default_src_idx, key="ext_source")
        c_btn.write("")
        if c_btn.button("Prefill from URL", key="ab_prefill"):
            if not ext_url:
                st.warning("Paste a listing URL first.")
            else:
                meta = _fetch_external_prefill(ext_url, settings.user_agent)
                if meta:
                    st.session_state["ab_title"] = meta.get("title", "")
                    st.session_state["ab_desc"] = meta.get("description", "")
                    st.session_state["ab_photo"] = meta.get("image", "")
                    if meta.get("price"):
                        st.session_state["ab_price"] = int(meta["price"])
                    if meta.get("area_m2"):
                        st.session_state["ab_area"] = int(meta["area_m2"])
                    st.success(f"Prefilled metadata from {chosen_source}! Review and submit below.")
                else:
                    st.info(f"{chosen_source} blocked or returned no metadata — fill in the fields below manually.")

        with st.form("add_airbnb_form"):
            c1, c2, c3 = st.columns([2, 1, 1])
            title = c1.text_input("Title", key="ab_title", placeholder="Cozy 1+1 near Florya / IAU")
            price = c2.number_input("Monthly Cost (TL)", min_value=1000, max_value=200000,
                                    value=int(st.session_state.get("ab_price", 25000)), step=500)
            room_opts = list(settings.allowed_rooms) or ["1+0", "1+1", "2+1"]
            rooms = c3.selectbox("Rooms", room_opts, index=min(1, len(room_opts) - 1))

            c4, c5, c6 = st.columns([2, 1, 1])
            neighborhood = c4.text_input(
                "Neighbourhood", value="Beşyol",
                help="Beşyol, Kartaltepe, Şenlikköy, Florya, Cennet, İnönü, Kemalpaşa, Tevfikbey, "
                     "Halkalı, Yeşilköy, Yenibosna, Şirinevler, Ataköy, Avcılar, Bahçelievler, etc.",
            )
            area_m2 = c5.number_input("Area (m²)", min_value=10, max_value=500,
                                      value=int(st.session_state.get("ab_area", 45)), step=5)
            furn_map = {"Furnished": FURNISHED, "Partial": PARTIAL, "Unfurnished": UNFURNISHED}
            furn_choice = c6.selectbox("Furnishing", list(furn_map.keys()), index=0)

            bills_included = st.checkbox("Bills Included", value=(chosen_source == AIRBNB_SOURCE))
            photo_url = st.text_input("Photo URL (optional)", key="ab_photo")
            notes = st.text_input("Notes (optional)", key="ab_notes")
            if st.form_submit_button("Add to List", type="primary"):
                if not ext_url and not title.strip():
                    st.error("Please enter a listing URL or a title.")
                else:
                    added = _save_external_listing(
                        settings, db_path, ext_url, title, price, rooms, area_m2,
                        neighborhood, furn_map[furn_choice], bills_included,
                        source=chosen_source, photo_url=photo_url,
                        description=st.session_state.get("ab_desc", ""), notes=notes,
                    )
                    st.success(f"Added {added.source} listing [{added.id}] ({added.score}/100)!")
                    st.rerun()


_AMENITY_CHECKS = (
    ("crit_ac", "ac", "❄️ AC (Klima)"),
    ("crit_parking", "parking", "🅿️ Parking (Otopark)"),
    ("crit_elevator", "elevator", "🛗 Elevator"),
    ("crit_balcony", "balcony", "🌿 Balcony / Terrace"),
    ("crit_bills", "bills", "💡 Bills Included"),
    ("crit_appliances", "appliances", "🧺 White Goods"),
    ("crit_internet", "internet", "📶 Fiber / Wi-Fi"),
    ("crit_security", "security", "🛡️ Security / Site"),
    ("crit_pets", "pets", "🐾 Pet Friendly"),
)
_NEARBY_CHECKS = (
    ("crit_near_metrobus", "near_metrobus", "🚇 Near Metrobüs (≤10m)"),
    ("crit_near_metro", "near_metro", "🚈 Near Metro / Marmaray"),
    ("crit_near_mall", "near_mall", "🛍️ Near Mall / AVM"),
    ("crit_near_coast", "near_coast", "🌊 Near Coast / Park"),
)


def _clear_explorer_criteria():
    """Reset all top-bar explorer criteria widgets in session_state."""
    for k in list(st.session_state.keys()):
        if k.startswith("crit_"):
            del st.session_state[k]


def _page_explorer(settings: Settings, db_path: Path, listings: pd.DataFrame):
    st.header("Listings Explorer")
    _render_add_external_panel(settings, db_path)
    if listings.empty:
        st.info("No listings in database yet.")
        return

    source_opts = sorted(
        set(listings["source"].dropna().unique().tolist()) | {"Emlakjet", "Airbnb"} | set(EXTERNAL_SOURCES)
    )
    statuses = sorted(listings["status"].dropna().unique().tolist())
    default_statuses = ["ACTIVE"] if "ACTIVE" in statuses else statuses
    user_statuses = sorted(listings["user_status"].fillna("NONE").unique().tolist())
    rooms_opts = sorted(listings["rooms"].dropna().unique().tolist())
    furn_opts = sorted(listings["furnishing_label"].dropna().unique().tolist())
    nh_opts = sorted(listings["neighborhood"].fillna("").unique().tolist())
    min_sc, max_sc = int(listings["score"].min()), int(listings["score"].max())
    min_cost, max_cost = int(listings["effective_cost"].min()), int(listings["effective_cost"].max())

    hdr_l, hdr_r = st.columns([4, 1])
    hdr_l.subheader("🎯 Search & Filter Criteria")
    hdr_r.button("🗑️ Clear All Choices", on_click=_clear_explorer_criteria, use_container_width=True)

    tab_basics, tab_comfort, tab_location, tab_deals = st.tabs([
        "🏠 Basics & Space",
        "❄️ Comfort & Building",
        "📍 Location & Nearby",
        "🔥 Deals & Status",
    ])

    with tab_basics:
        b1, b2, b3, b4 = st.columns([2, 2, 2, 1])
        living_mode = b1.selectbox(
            "Living Mode",
            ["Any", "Alone (1+0 / 1+1)", "With Roommate (2+1+ / Shared)"],
            key="crit_living_mode",
        )
        sel_rooms = b2.multiselect("Rooms", rooms_opts, default=[], placeholder="Any (choose rooms...)", key="crit_rooms")
        sel_furn = b3.multiselect("Furnishing", furn_opts, default=[], placeholder="Any (choose furnishing...)", key="crit_furn")
        split_people = int(b4.number_input(
            "Split (people)", min_value=2, max_value=4, value=2, step=1,
            disabled=(living_mode != "With Roommate (2+1+ / Shared)"),
            key="crit_split",
        ))

        b5, b6, b7, b8 = st.columns([2, 2, 2, 1])
        floor_pref = b5.selectbox(
            "Floor / Level",
            [
                "Any",
                "Exclude Ground / Underground",
                "Underground (Bodrum / Kot)",
                "Ground / Basement",
                "Low (1–2)",
                "Mid (3–5)",
                "High (6+)",
            ],
            key="crit_floor",
        )
        kitchen_pref = b6.selectbox(
            "Kitchen Type",
            ["Any", "Separate", "Kitchenette / Open"],
            key="crit_kitchen",
        )
        if min_cost < max_cost:
            cost_range = b7.slider("Monthly Cost (TL)", min_cost, max_cost, (min_cost, max_cost), key="crit_cost")
        else:
            cost_range = (min_cost, max_cost)
        min_area = int(b8.number_input("Min m²", min_value=0, max_value=300, value=0, step=5, key="crit_min_area"))

    with tab_comfort:
        cols_c = st.columns(5)
        selected_amenities = []
        for idx, (wkey, tag, label) in enumerate(_AMENITY_CHECKS):
            if cols_c[idx % 5].checkbox(label, key=wkey):
                selected_amenities.append(tag)
        new_building_only = cols_c[4].checkbox("🏗️ New Building (≤10y)", key="crit_new_bldg")

    with tab_location:
        l1, l2, l3 = st.columns([2, 3, 2])
        sel_source = l1.multiselect("Source Website", source_opts, default=[], placeholder="Any (choose source...)", key="crit_source")
        sel_nh = l2.multiselect("Neighbourhood", nh_opts, default=[], placeholder="Any (choose neighbourhood...)", key="crit_nh")
        max_walk = l3.slider("Max Walk to Target (min)", 5, 180, 180, step=5, key="crit_max_walk")
        n_cols = st.columns(4)
        selected_nearby = []
        for idx, (wkey, tag, label) in enumerate(_NEARBY_CHECKS):
            if n_cols[idx].checkbox(label, key=wkey):
                selected_nearby.append(tag)

    with tab_deals:
        d1, d2, d3, d4 = st.columns([2, 2, 2, 2])
        sel_status = d1.multiselect("Listing Status", statuses, default=[], placeholder="All (or pick ACTIVE / REMOVED)", key="crit_status")
        sel_user_status = d2.multiselect("Your Status", user_statuses, default=[], placeholder="Any (FAVOURITE / HIDDEN...)", key="crit_user_status")
        score_range = d3.slider("Score Range", 0, 100, (min_sc, max_sc), key="crit_score")
        sort_by = d4.selectbox(
            "Sort By",
            ["Score (highest)", "Cost (lowest)", "Newest First", "Shortest Walk to Target", "Largest Area (m²)"],
            key="crit_sort",
        )
        d5, d6, d7, _ = st.columns(4)
        only_deals = d5.checkbox("🔥 Only BELOW_MARKET Deals", key="crit_deals")
        fresh_only = d6.checkbox("🆕 Fresh (≤7 days)", key="crit_fresh")
        has_photos = d7.checkbox("📷 Has Photos", key="crit_photos")

    df = listings.copy()
    if sel_source:
        df = df[df["source"].isin(sel_source)]
    if sel_status:
        df = df[df["status"].isin(sel_status)]
    if sel_user_status:
        df = df[df["user_status"].fillna("NONE").isin(sel_user_status)]
    df = df[(df["score"] >= score_range[0]) & (df["score"] <= score_range[1])]
    df = df[(df["effective_cost"] >= cost_range[0]) & (df["effective_cost"] <= cost_range[1])]
    if min_area > 0:
        df = df[df["area_m2"].fillna(0) >= min_area]
    if sel_rooms:
        df = df[df["rooms"].isin(sel_rooms)]
    if living_mode == "Alone (1+0 / 1+1)":
        folded_text = (df["title"].fillna("") + " " + df["description"].fillna("")).map(fold)
        not_shared = ~folded_text.str.contains("oda arkadasi|ev arkadasi|paylasimli", regex=True)
        df = df[(df["rooms"].isin(["1+0", "1+1"]) | df["rooms"].isna()) & not_shared]
    elif living_mode == "With Roommate (2+1+ / Shared)":
        folded_text = (df["title"].fillna("") + " " + df["description"].fillna("")).map(fold)
        shared = folded_text.str.contains("oda arkadasi|ev arkadasi|roommate|paylasimli", regex=True)
        df = df[df["rooms"].isin(["2+1", "3+1", "3+2", "4+1"]) | shared]

    if floor_pref == "Exclude Ground / Underground":
        df = df[(df["floor_bucket"] != "Ground / Basement") & (~df["amenity_tags"].map(lambda t: "underground" in t))]
    elif floor_pref == "Underground (Bodrum / Kot)":
        df = df[df["amenity_tags"].map(lambda t: "underground" in t)]
    elif floor_pref != "Any":
        df = df[df["floor_bucket"] == floor_pref]

    if kitchen_pref != "Any":
        df = df[df["kitchen_type"] == kitchen_pref]

    for tag in selected_amenities + selected_nearby:
        df = df[df["amenity_tags"].map(lambda t, tg=tag: tg in t)]
    if new_building_only:
        df = df[df["building_age"].notna() & (df["building_age"] <= 10)]

    if sel_furn:
        df = df[df["furnishing_label"].isin(sel_furn)]
    if sel_nh:
        df = df[df["neighborhood"].fillna("").isin(sel_nh)]
    if max_walk < 180:
        df = df[df["target_walk_min"].isna() | (df["target_walk_min"] <= max_walk)]
    if only_deals:
        df = df[df["below_market_flag"]]
    if fresh_only:
        df = df[df["days_on_market"].notna() & (df["days_on_market"] <= 7)]
    if has_photos:
        df = df[df["photos"].fillna("[]").str.len() > 4]

    if sort_by == "Score (highest)":
        df = df.sort_values(["score", "effective_cost"], ascending=[False, True])
    elif sort_by == "Cost (lowest)":
        df = df.sort_values(["effective_cost", "score"], ascending=[True, False])
    elif sort_by == "Shortest Walk to Target":
        df = df.sort_values(["target_walk_min", "score"], ascending=[True, False], na_position="last")
    elif sort_by == "Largest Area (m²)":
        df = df.sort_values(["area_m2", "score"], ascending=[False, False], na_position="last")
    else:
        df = df.sort_values("first_seen", ascending=False)

    st.caption(
        f"Showing **{len(df)}** of {len(listings)} listings — **View (EN)** opens English details + photos; "
        "**Open** opens the original listing."
    )
    if sel_source:
        missing_sources = [s for s in sel_source if df[df["source"] == s].empty]
        if missing_sources:
            st.info(
                f"No listings found for **{', '.join(missing_sources)}** with the current filters. "
                "Note: **Emlakjet** and **Airbnb** are fetched automatically; **Sahibinden / Hepsiemlak / Zingat** "
                "block automated scraping (Cloudflare) — add listings from them using **➕ Add Listing from Other Websites** above."
            )
    df = df.copy()
    df["deal"] = df["below_market_flag"].map(lambda v: "🔥 Deal" if v else "")
    df["user_status_badge"] = df["user_status"].fillna("NONE")
    df["detail_url"] = df["id"].map(lambda i: f"?listing_id={int(i)}")
    df["translate_url"] = df["url"].map(translate_url)
    cols = [
        "source", "score", "classification", "deal", "user_status_badge", "rooms", "floor_display",
        "area_m2", "effective_cost",
    ]
    col_cfg = {
        "source": st.column_config.TextColumn("Source"),
        "deal": st.column_config.TextColumn("Deal"),
        "user_status_badge": st.column_config.TextColumn("Your Status"),
        "floor_display": st.column_config.TextColumn("Floor"),
        "area_m2": st.column_config.NumberColumn("m²", format="%.0f"),
        "highlights": st.column_config.TextColumn("Highlights"),
        "target_walk_min": st.column_config.NumberColumn("Walk Target (m)", format="%d"),
        "detail_url": st.column_config.LinkColumn("View (EN)", display_text="View"),
        "url": st.column_config.LinkColumn("Listing", display_text="Open"),
        "translate_url": st.column_config.LinkColumn("Translate (Text)", display_text="EN"),
        "effective_cost": st.column_config.NumberColumn("Cost (TL)", format="%,.0f"),
    }
    if living_mode == "With Roommate (2+1+ / Shared)":
        df["per_person_cost"] = (df["effective_cost"] / split_people).round(0)
        cols.append("per_person_cost")
        col_cfg["per_person_cost"] = st.column_config.NumberColumn(f"Per Person (÷{split_people})", format="%,.0f")
    cols.extend([
        "furnishing_label", "highlights", "target_walk_min", "metrobus_walk_min", "days_on_market",
        "status", "detail_url", "url", "translate_url", "neighborhood",
    ])
    st.dataframe(
        df[cols],
        width="stretch",
        hide_index=True,
        column_config=col_cfg,
    )
    if not df.empty:
        csv_bytes = df[[
            "id", "source", "score", "classification", "rooms", "floor_display", "area_m2",
            "effective_cost", "furnishing_label", "neighborhood", "target_walk_min", "url",
        ]].to_csv(index=False).encode("utf-8-sig")
        st.download_button(
            "⬇️ Download Filtered Results (CSV)",
            data=csv_bytes,
            file_name="hermes_filtered_listings.csv",
            mime="text/csv",
        )
    _send_results_panel(settings, db_path, [int(i) for i in df["id"].tolist()], "explorer")


def _page_detail(settings: Settings, db_path: Path, listings: pd.DataFrame,
                 price_hist: pd.DataFrame, alerts: pd.DataFrame,
                 preselect_id: Optional[int] = None, target_label: str = "Target"):
    st.header("Listing Detail")
    if listings.empty:
        st.info("No listings in database yet.")
        return

    ordered = listings.sort_values(["score", "id"], ascending=[False, False])
    options = [int(i) for i in ordered["id"].tolist()]
    labels = {
        int(r["id"]): f"[{int(r['id'])}] {r['score']}/100 — {r['neighborhood']} ({r['effective_cost']:,.0f} TL) — {str(r['title'])[:50]}"
        for _, r in ordered.iterrows()
    }
    default_idx = options.index(preselect_id) if preselect_id in options else 0
    selected_id = st.selectbox("Select Listing", options, index=default_idx, format_func=lambda i: labels[int(i)])
    row = ordered[ordered["id"] == selected_id].iloc[0]

    title_en = _translate_tr_to_en(str(row["title"]))
    st.subheader(title_en)
    if title_en != row["title"]:
        st.caption(f"Original (TR): {row['title']}")

    top_l, top_r = st.columns([2, 1])
    with top_l:
        deal_badge = " | 🔥 **BELOW_MARKET**" if row["below_market_flag"] else ""
        dom = row["days_on_market"]
        dom_str = f"{dom} days on market" if dom is not None else "unknown age"
        st.markdown(
            f"**Score:** `{row['score']}/100` ({row['classification']}){deal_badge}  \n"
            f"**Cost:** `{row['effective_cost']:,.0f} TL` (Rent `{row['price']:,.0f}` + Aidat `{row['aidat'] or 0:,.0f}`)  \n"
            f"**Layout:** `{row['rooms'] or '?'}` · `{row['area_m2'] or '?'} m²` · `{row['furnishing_label']}`  \n"
            f"**Location:** {row['neighborhood']}, {row['district']} · Walk {target_label} `{row['target_walk_min'] if pd.notna(row['target_walk_min']) else '?'} min` · Metrobüs `{row['metrobus_walk_min'] if pd.notna(row['metrobus_walk_min']) else '?'} min`  \n"
            f"**Status:** `{row['status']}` · `{dom_str}`  \n"
            f"[Open on Emlakjet (Full Gallery — right-click to Translate)]({row['url']}) · "
            f"[Google Translate (Text Only)]({translate_url(row['url'])})"
        )
        desc = str(row["description"] or "").strip()
        if desc:
            st.markdown(f"**Description (EN):** {_translate_tr_to_en(desc)}")
            with st.expander("Original Turkish Description"):
                st.write(desc)
        if pd.notna(row["duplicate_of"]):
            st.warning(f"Detected as possible repost of listing ID `{int(row['duplicate_of'])}`.")

    with top_r:
        photos = json.loads(row["photos"]) if row["photos"] else []
        fetched = _fetch_photos_concurrent(tuple(photos), settings.user_agent)
        if fetched:
            st.image(fetched[0], width="stretch")
        elif photos:
            st.info("Could not load photos from CDN.")
            for idx, purl in enumerate(photos, 1):
                st.markdown(f"[Open Photo #{idx}]({purl})")

    if fetched:
        st.subheader(f"📸 Photo Gallery ({len(fetched)} photos — Full Size)")
        idx_key = f"photo_idx_{selected_id}"
        if idx_key not in st.session_state or st.session_state[idx_key] >= len(fetched):
            st.session_state[idx_key] = 0

        nav_prev, nav_info, nav_next = st.columns([1, 4, 1])
        if nav_prev.button("⬅️ Previous", key=f"prev_ph_{selected_id}", use_container_width=True):
            st.session_state[idx_key] = (st.session_state[idx_key] - 1) % len(fetched)
        cur_idx = st.session_state[idx_key]
        nav_info.markdown(f"<div style='text-align:center;padding-top:6px'><b>Photo {cur_idx + 1} of {len(fetched)}</b></div>",
                          unsafe_allow_html=True)
        if nav_next.button("Next ➡️", key=f"next_ph_{selected_id}", use_container_width=True):
            st.session_state[idx_key] = (st.session_state[idx_key] + 1) % len(fetched)

        st.image(fetched[cur_idx], width="stretch")
        if cur_idx < len(photos):
            st.caption(f"[Open original high-res photo in new tab]({photos[cur_idx]})")

        if len(fetched) > 1:
            thumb_cols = st.columns(min(5, len(fetched)))
            for idx, img_bytes in enumerate(fetched):
                with thumb_cols[idx % len(thumb_cols)]:
                    st.image(img_bytes, width="stretch")
                    if st.button(f"🔍 #{idx + 1}", key=f"zoom_{selected_id}_{idx}", use_container_width=True):
                        st.session_state[idx_key] = idx
                        st.rerun()

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Score Breakdown")
        breakdown = json.loads(row["score_breakdown"]) if row["score_breakdown"] else {}
        if breakdown:
            bdf = pd.DataFrame({"Category": list(breakdown.keys()), "Points": list(breakdown.values())})
            st.bar_chart(bdf.set_index("Category"))
        else:
            st.info("No breakdown stored.")

    with c2:
        st.subheader("Price History")
        hist = price_hist[price_hist["listing_id"] == selected_id]
        if not hist.empty:
            points = [{"When": row["first_seen"], "Price": float(hist.iloc[0]["old_price"])}]
            for _, h in hist.iterrows():
                points.append({"When": h["changed_at"], "Price": float(h["new_price"])})
            st.line_chart(pd.DataFrame(points).set_index("When"))
        else:
            st.info(f"No price changes recorded (current rent: {row['price']:,.0f} TL).")

    st.subheader("Your Status & Notes")
    with st.form(f"user_meta_{selected_id}"):
        cur_status = row["user_status"] if row["user_status"] in USER_STATUSES else "NONE"
        new_status = st.selectbox("Status (`HIDDEN` suppresses alerts)", list(USER_STATUSES),
                                  index=list(USER_STATUSES).index(cur_status))
        new_notes = st.text_area("Notes", value=row["notes"] or "")
        if st.form_submit_button("Save"):
            Database(db_path).set_user_status(int(selected_id), new_status, new_notes)
            st.success("Saved! Refreshing...")
            st.rerun()

    st.subheader("Alert History")
    listing_alerts = alerts[alerts["listing_id"] == selected_id]
    if not listing_alerts.empty:
        st.dataframe(listing_alerts[["sent_at", "alert_type", "channel", "status", "price", "error"]],
                     width="stretch", hide_index=True)
    else:
        st.info("No alerts logged for this listing.")

    _send_results_panel(settings, db_path, [int(selected_id)], f"detail_{int(selected_id)}")


def _page_map(listings: pd.DataFrame, target_name: str = "Target",
              target_coords: Tuple[float, float] = DEFAULT_CAMPUS):
    st.header(f"Map — Near {target_name}")
    st.caption("Approximate location: Emlakjet does not publish coordinates, so listings are placed at "
               "neighbourhood centroids with slight deterministic jitter so markers do not stack.")

    points: List[Dict] = [
        {"name": f"Target: {target_name}", "lat": target_coords[0], "lon": target_coords[1],
         "color": "#1a73e8", "size": 120, "kind": "Target"},
    ]
    for station, (lat, lon) in METROBUS_STATIONS.items():
        points.append({"name": f"Metrobüs: {station}", "lat": lat, "lon": lon,
                       "color": "#0f9d58", "size": 90, "kind": "Metrobüs"})

    if not listings.empty:
        active = listings[listings["status"] == "ACTIVE"]
        for _, r in active.iterrows():
            has_exact = pd.notna(r.get("lat")) and pd.notna(r.get("lon"))
            if has_exact:
                lat, lon = float(r["lat"]), float(r["lon"])
            else:
                coords = geo.locate(r["neighborhood"], r["district"])
                if not coords:
                    continue
                dlat, dlon = _jitter(str(r["source_id"]))
                lat, lon = coords[0] + dlat, coords[1] + dlon
            points.append({
                "name": f"[{int(r['id'])}] {r['score']}/100 — {r['effective_cost']:,.0f} TL ({r['neighborhood']})",
                "lat": lat,
                "lon": lon,
                "color": "#d93025" if r["below_market_flag"] else "#fbbc04",
                "size": 65,
                "kind": "Below Market" if r["below_market_flag"] else "Listing",
            })

    mdf = pd.DataFrame(points)
    st.map(mdf, latitude="lat", longitude="lon", color="color", size="size")
    st.markdown(f"**Legend:** 🔵 {target_name} · 🟢 Metrobüs · 🔴 Below-market listing · 🟡 Active listing")


def _page_health(alerts: pd.DataFrame, runs: pd.DataFrame):
    st.header("System Health")
    st.subheader("Recent Monitoring Cycles")
    if not runs.empty:
        parsed = []
        for _, r in runs.head(50).iterrows():
            rep = json.loads(r["report"])
            duration = None
            try:
                t0 = datetime.fromisoformat(r["started_at"])
                t1 = datetime.fromisoformat(r["finished_at"])
                duration = round((t1 - t0).total_seconds(), 1)
            except (TypeError, ValueError):
                pass
            parsed.append({
                "started_at": r["started_at"],
                "duration_sec": duration,
                "feeds_ok": rep.get("feeds_checked", 0) - rep.get("feeds_failed", 0),
                "feeds_failed": rep.get("feeds_failed", 0),
                "verified": rep.get("verified", 0),
                "new": rep.get("new", 0),
                "price_drops": rep.get("price_drops", 0),
                "removed": rep.get("removed", 0),
                "alerts_sent": rep.get("alerts_sent", 0),
                "errors": rep.get("errors", 0),
            })
        rdf = pd.DataFrame(parsed)
        st.dataframe(rdf, width="stretch", hide_index=True)
    else:
        st.info("No monitoring cycles recorded yet.")

    st.subheader("Alert Delivery by Channel")
    if not alerts.empty:
        summary = alerts.groupby(["channel", "status"]).size().unstack(fill_value=0)
        st.dataframe(summary, width="stretch")
    else:
        st.info("No alerts logged yet.")


def main():
    st.set_page_config(page_title="Istanbul Rental Monitor", layout="wide")
    st.title("🏠 Istanbul Rental Monitor")

    from dotenv import load_dotenv
    env_file = Path(__file__).resolve().parent.parent / ".env"
    if env_file.exists():
        load_dotenv(env_file, override=True)

    settings = load_settings()
    db_path = settings.db_path

    pages = ["Overview", "Listings Explorer", "Listing Detail", "Map", "System Health"]
    raw_lid = st.query_params.get("listing_id")
    preselect_id = int(raw_lid) if raw_lid and str(raw_lid).isdigit() else None
    default_page = pages.index("Listing Detail") if preselect_id is not None else 0
    page = st.sidebar.radio("Navigation", pages, index=default_page)

    st.sidebar.subheader("📍 Target Location (Near What)")
    anchor_opts = ["✏️ Type Any Location"] + list(TARGET_ANCHORS.keys()) + ["Custom Coordinates"]
    chosen_anchor = st.sidebar.selectbox("Near", anchor_opts, index=1, key="target_anchor")
    if chosen_anchor == "✏️ Type Any Location":
        typed_loc = st.sidebar.text_input(
            "Type place, neighbourhood, or address",
            placeholder="e.g. Mall of Istanbul, Taksim, Beylikdüzü...",
            key="target_typed",
        )
        resolved = _geocode_location(typed_loc) if typed_loc.strip() else None
        if resolved:
            target_name, target_coords = resolved
            st.sidebar.caption(f"Resolved: **{target_name}** ({target_coords[0]:.4f}, {target_coords[1]:.4f})")
        else:
            if typed_loc.strip():
                st.sidebar.warning("Location not found — using default (Beşyol / Florya).")
            target_name, target_coords = "Beşyol / Florya", DEFAULT_CAMPUS
    elif chosen_anchor == "Custom Coordinates":
        nh_names = sorted(geo.NEIGHBORHOOD_COORDS.keys())
        custom_nh = st.sidebar.selectbox("Neighbourhood", nh_names, index=0, key="target_custom_nh")
        def_lat, def_lon = geo.NEIGHBORHOOD_COORDS[custom_nh]
        c_lat = st.sidebar.number_input("Custom Latitude", value=float(def_lat), format="%.4f", key="target_custom_lat")
        c_lon = st.sidebar.number_input("Custom Longitude", value=float(def_lon), format="%.4f", key="target_custom_lon")
        target_name = custom_nh.title()
        target_coords = (float(c_lat), float(c_lon))
    else:
        target_name = chosen_anchor
        target_coords = TARGET_ANCHORS[chosen_anchor]

    if st.sidebar.button("Refresh Search (Live)", key="refresh_search", type="primary"):
        with st.spinner("Running live search cycle..."):
            db = Database(db_path)
            with EmlakjetClient(settings) as client:
                report = Monitor(settings, db, client, TelegramNotifier(settings), EmailNotifier(settings)).run_cycle()
        st.session_state["last_search_summary"] = report.summary()
        st.rerun()
    if st.sidebar.button("Refresh View", key="refresh_view"):
        st.rerun()
    if "last_search_summary" in st.session_state:
        st.sidebar.success(st.session_state["last_search_summary"])

    if not db_path.exists():
        Database(db_path)

    listings, price_hist, alerts, runs = _load_tables(db_path)
    if listings.empty:
        st.info("👋 **Welcome to Istanbul Rental Monitor!** No listings loaded yet.")
        if st.button("⚡ Quick Load (Top Feeds — ~10s)", type="primary"):
            with st.spinner("Fetching initial live listings..."):
                quick_settings = replace(settings, feeds=settings.feeds[:3], airbnb_feeds=settings.airbnb_feeds[:1])
                db = Database(db_path)
                with EmlakjetClient(quick_settings) as client:
                    report = Monitor(quick_settings, db, client, TelegramNotifier(quick_settings), EmailNotifier(quick_settings)).run_cycle()
            st.session_state["last_search_summary"] = report.summary()
            st.rerun()
    if not listings.empty:
        walk_vals = []
        for _, r in listings.iterrows():
            if pd.notna(r.get("lat")) and pd.notna(r.get("lon")):
                coords = (float(r["lat"]), float(r["lon"]))
            else:
                coords = geo.locate(r["neighborhood"], r["district"])
            walk_vals.append(geo.campus_walk_minutes(*coords, target_coords) if coords else None)
        listings["target_walk_min"] = walk_vals

    if page == "Overview":
        _page_overview(listings, price_hist)
    elif page == "Listings Explorer":
        _page_explorer(settings, db_path, listings)
    elif page == "Listing Detail":
        _page_detail(settings, db_path, listings, price_hist, alerts,
                     preselect_id=preselect_id, target_label=target_name)
    elif page == "Map":
        _page_map(listings, target_name=target_name, target_coords=target_coords)
    elif page == "System Health":
        _page_health(alerts, runs)


if __name__ == "__main__":
    main()
