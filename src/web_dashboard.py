"""Local Streamlit dashboard for Hermes Rental Monitor (read-only SQLite + WAL)."""
import hashlib
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# Ensure project root is importable when invoked via `streamlit run src/web_dashboard.py`
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
import pandas as pd
import streamlit as st

from src import geo
from src.config import DEFAULT_CAMPUS, METROBUS_STATIONS, Settings, load_settings
from src.database import USER_STATUSES, Database, ro_connect
from src.models import FURNISHED, PARTIAL, Listing, days_between
from src.notifier import (NEW_MATCH, EmailNotifier, TelegramNotifier, format_alert,
                          format_digest, format_email, translate_url)
from src.pipeline import Monitor
from src.scraper import EmlakjetClient
from src.textutil import fold


def _furnishing_label(code) -> str:
    return {FURNISHED: "Furnished", PARTIAL: "Partial"}.get(code, "Unfurnished / Unknown")


@st.cache_data(ttl=3600, show_spinner=False)
def _fetch_photo_bytes(url: str, user_agent: str) -> Optional[bytes]:
    """Fetch an Emlakjet photo server-side with the required Referer header."""
    try:
        resp = httpx.get(
            url,
            headers={"User-Agent": user_agent, "Referer": "https://www.emlakjet.com/"},
            timeout=10.0,
            follow_redirects=True,
        )
        if resp.status_code == 200 and resp.headers.get("content-type", "").startswith("image/"):
            return resp.content
    except httpx.HTTPError:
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
        recipient = st.text_input(
            "Recipient Email",
            value=settings.alert_recipient_email,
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


def _page_explorer(settings: Settings, db_path: Path, listings: pd.DataFrame):
    st.header("Listings Explorer")
    if listings.empty:
        st.info("No listings in database yet.")
        return

    with st.sidebar:
        st.subheader("Explorer Filters")
        statuses = sorted(listings["status"].dropna().unique().tolist())
        sel_status = st.multiselect("Status", statuses, default=["ACTIVE"] if "ACTIVE" in statuses else statuses)

        user_statuses = sorted(listings["user_status"].fillna("NONE").unique().tolist())
        sel_user_status = st.multiselect("Your Status", user_statuses, default=user_statuses)

        min_sc, max_sc = int(listings["score"].min()), int(listings["score"].max())
        score_range = st.slider("Score Range", 0, 100, (min_sc, max_sc))

        min_cost, max_cost = int(listings["effective_cost"].min()), int(listings["effective_cost"].max())
        if min_cost < max_cost:
            cost_range = st.slider("Effective Cost (TL)", min_cost, max_cost, (min_cost, max_cost))
        else:
            cost_range = (min_cost, max_cost)

        rooms_opts = sorted(listings["rooms"].dropna().unique().tolist())
        sel_rooms = st.multiselect("Rooms", rooms_opts, default=rooms_opts)

        furn_opts = sorted(listings["furnishing_label"].dropna().unique().tolist())
        sel_furn = st.multiselect("Furnishing", furn_opts, default=furn_opts)

        nh_opts = sorted(listings["neighborhood"].fillna("").unique().tolist())
        sel_nh = st.multiselect("Neighbourhood", nh_opts, default=nh_opts)

        only_deals = st.checkbox("Only BELOW_MARKET deals (≥15% below median)", value=False)
        sort_by = st.selectbox("Sort by", ["score (desc)", "effective_cost (asc)", "first_seen (newest)"])

    df = listings.copy()
    if sel_status:
        df = df[df["status"].isin(sel_status)]
    if sel_user_status:
        df = df[df["user_status"].fillna("NONE").isin(sel_user_status)]
    df = df[(df["score"] >= score_range[0]) & (df["score"] <= score_range[1])]
    df = df[(df["effective_cost"] >= cost_range[0]) & (df["effective_cost"] <= cost_range[1])]
    if sel_rooms:
        df = df[df["rooms"].isin(sel_rooms)]
    if sel_furn:
        df = df[df["furnishing_label"].isin(sel_furn)]
    if sel_nh:
        df = df[df["neighborhood"].fillna("").isin(sel_nh)]
    if only_deals:
        df = df[df["below_market_flag"]]

    if sort_by == "score (desc)":
        df = df.sort_values(["score", "effective_cost"], ascending=[False, True])
    elif sort_by == "effective_cost (asc)":
        df = df.sort_values(["effective_cost", "score"], ascending=[True, False])
    else:
        df = df.sort_values("first_seen", ascending=False)

    st.caption(f"Showing {len(df)} of {len(listings)} listings — **View (EN)** opens English details + working photos inside this app; **Emlakjet** opens the full Turkish gallery (Google Translate breaks Emlakjet's image CDN).")
    df = df.copy()
    df["detail_url"] = df["id"].map(lambda i: f"?listing_id={int(i)}")
    df["translate_url"] = df["url"].map(translate_url)
    cols = [
        "score", "classification", "rooms", "effective_cost", "furnishing_label",
        "univ_walk_min", "metrobus_walk_min", "days_on_market", "status",
        "detail_url", "url", "translate_url", "neighborhood",
    ]
    st.dataframe(
        df[cols],
        width="stretch",
        hide_index=True,
        column_config={
            "detail_url": st.column_config.LinkColumn("View (EN)", display_text="View"),
            "url": st.column_config.LinkColumn("Emlakjet (Photos)", display_text="Open"),
            "translate_url": st.column_config.LinkColumn("Translate (Text)", display_text="EN"),
            "effective_cost": st.column_config.NumberColumn("Cost (TL)", format="%,.0f"),
        },
    )
    _send_results_panel(settings, db_path, [int(i) for i in df["id"].tolist()], "explorer")


def _page_detail(settings: Settings, db_path: Path, listings: pd.DataFrame,
                 price_hist: pd.DataFrame, alerts: pd.DataFrame,
                 preselect_id: Optional[int] = None):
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
            f"**Location:** {row['neighborhood']}, {row['district']} · Walk IAU `{row['univ_walk_min'] or '?'} min` · Metrobüs `{row['metrobus_walk_min'] or '?'} min`  \n"
            f"**Status:** `{row['status']}` · `{dom_str}`  \n"
            f"[Open on Emlakjet (Full Gallery — right-click to Translate)]({row['url']}) · "
            f"[Google Translate (Text Only)]({translate_url(row['url'])})"
        )
        desc = str(row["description"] or "").strip()
        if desc:
            st.markdown(f"**Description (EN):** {_translate_tr_to_en(desc)}")
            with st.expander("Original Turkish Description"):
                st.write(desc)
        if row["duplicate_of"]:
            st.warning(f"Detected as possible repost of listing ID `{int(row['duplicate_of'])}`.")

    with top_r:
        photos = json.loads(row["photos"]) if row["photos"] else []
        fetched = [b for b in (_fetch_photo_bytes(u, settings.user_agent) for u in photos) if b]
        if fetched:
            st.image(fetched[0], width="stretch")
        elif photos:
            st.info("Could not load photos from Emlakjet CDN.")

    if len(fetched if "fetched" in locals() else []) > 1:
        st.subheader("Photos")
        gallery_cols = st.columns(min(4, len(fetched) - 1))
        for idx, img_bytes in enumerate(fetched[1:]):
            gallery_cols[idx % len(gallery_cols)].image(img_bytes, width="stretch")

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


def _page_map(listings: pd.DataFrame):
    st.header("Map — Approximate Locations")
    st.caption("Approximate location: Emlakjet does not publish coordinates, so listings are placed at "
               "neighbourhood centroids with slight deterministic jitter so markers do not stack.")

    points: List[Dict] = [
        {"name": "Istanbul Aydın University (Campus)", "lat": DEFAULT_CAMPUS[0], "lon": DEFAULT_CAMPUS[1],
         "color": "#1a73e8", "size": 120, "kind": "Campus"},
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
    st.markdown("**Legend:** 🔵 Campus · 🟢 Metrobüs · 🔴 Below-market listing · 🟡 Active listing")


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
    st.set_page_config(page_title="Rental Monitor for Aydin Students", layout="wide")
    st.title("🏠 Rental Monitor for Aydin Students")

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
    if st.sidebar.button("Refresh Search (Live)", key="refresh_search", type="primary"):
        with st.spinner("Running live Emlakjet search cycle..."):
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
        st.warning(f"Database not found at `{db_path}`. Click **Refresh Search (Live)** in the sidebar or run `python main.py run-once`.")
        return

    listings, price_hist, alerts, runs = _load_tables(db_path)

    if page == "Overview":
        _page_overview(listings, price_hist)
    elif page == "Listings Explorer":
        _page_explorer(settings, db_path, listings)
    elif page == "Listing Detail":
        _page_detail(settings, db_path, listings, price_hist, alerts, preselect_id=preselect_id)
    elif page == "Map":
        _page_map(listings)
    elif page == "System Health":
        _page_health(alerts, runs)


if __name__ == "__main__":
    main()
