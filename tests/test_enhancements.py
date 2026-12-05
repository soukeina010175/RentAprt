import json
from datetime import datetime, timedelta, timezone

import httpx
import pandas as pd

from src.config import load_settings
from src.database import ACTIVE, REMOVED, Database, ro_connect
from src.maintenance import backup_database, configure_rotating_file_logging, export_listings, vacuum_database
from src.migrate import migrate
from src.models import FURNISHED, Listing
from src.notifier import NEW_MATCH, EmailNotifier, TelegramNotifier, format_alert, is_quiet_hour
from src.pipeline import Monitor
from src.scoring import check_eligibility, load_keywords, score_listing
from src.scraper import EmlakjetClient
from tests.conftest import FakeSite, feed_html, listing_html
from tests.test_scoring import TODAY, make

T0 = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)


def test_wal_mode_indexes_and_readonly_connection(tmp_path):
    db_path = tmp_path / "rentals.db"
    db = Database(db_path)
    with db.connect() as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        indexes = {r["name"] for r in conn.execute("PRAGMA index_list(listings);").fetchall()}
        assert mode.lower() == "wal"
        assert "idx_listings_status_score" in indexes

    ro = ro_connect(db_path)
    try:
        assert ro.execute("SELECT COUNT(*) FROM listings").fetchone()[0] == 0
    finally:
        ro.close()


def test_migration_adds_v2_columns_to_existing_db(tmp_path):
    import sqlite3

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE listings (id INTEGER PRIMARY KEY, source TEXT NOT NULL, source_id TEXT NOT NULL, "
        "url TEXT NOT NULL, title TEXT NOT NULL, price REAL NOT NULL, effective_cost REAL NOT NULL, "
        "score INTEGER DEFAULT 0, status TEXT NOT NULL DEFAULT 'ACTIVE', "
        "first_seen TEXT NOT NULL, last_seen TEXT NOT NULL, "
        "last_verified TEXT NOT NULL, UNIQUE(source, source_id))"
    )
    conn.execute("CREATE TABLE listing_price_history (id INTEGER PRIMARY KEY, listing_id INTEGER NOT NULL)")
    conn.execute("CREATE TABLE alert_log (id INTEGER PRIMARY KEY, listing_id INTEGER, alert_type TEXT, channel TEXT)")
    conn.commit()
    conn.close()

    db = migrate(db_path)
    with db.connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(listings)").fetchall()}
    for col in ("user_status", "notes", "below_market", "duplicate_of", "removed_at"):
        assert col in cols


def test_user_status_preserved_on_upsert_and_hidden_suppresses_alerts(tmp_path, site):
    from tests.test_pipeline import TelegramRecorder, build, publish

    s = load_settings(env={"REQUEST_DELAY_SECONDS": "0", "TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "1"},
                      base_dir=tmp_path)
    tg = TelegramRecorder()
    monitor = build(s, site, tg)
    good = dict(id="100", price=21000, rooms="1+1", konum="Beşyol Mahallesi, Küçükçekmece")
    publish(site, good)
    monitor.run_cycle(T0)
    assert len(tg.messages) == 1

    monitor.db.set_user_status(1, "HIDDEN", "Too noisy street")
    # Price drop arrives; because user marked it HIDDEN, no alert should fire and user_status stays HIDDEN
    publish(site, dict(good, price=18000))
    r2 = monitor.run_cycle(T0 + timedelta(minutes=20))
    assert r2.price_drops == 1
    assert len(tg.messages) == 1
    stored = monitor.db.get_listing(1)
    assert stored.user_status == "HIDDEN" and stored.notes == "Too noisy street"


def test_below_market_flag_and_alert_rendering(db):
    for i, cost in enumerate((25000, 26000, 27000, 19000), start=1):
        db.upsert(Listing(
            source="Emlakjet", source_id=str(i), url=f"https://x/ilan/a-{i}",
            title=f"Daire {i}", price=cost, effective_cost=cost, rooms="1+1",
            neighborhood="Beşyol Mahallesi", score=80,
            score_breakdown={"location_transit": 40, "price_budget": 20, "furnishing": 15,
                             "quality_amenities": 3, "reliability_freshness": 2},
            classification="VERY_GOOD",
        ), T0)
    flagged = db.recompute_below_market(discount_ratio=0.15, min_samples=3)
    assert flagged == 1
    deal = db.get_listing(4)
    assert deal.below_market is True
    msg = format_alert(deal, NEW_MATCH, now=T0 + timedelta(days=3))
    assert "BELOW_MARKET" in msg
    assert "الموقع 40 · السعر 20 · الأثاث 15 · الجودة 3 · الموثوقية 2" in msg
    assert "منذ 3 يوم" in msg

    posted_earlier = Listing(
        source="Emlakjet", source_id="99", url="https://x/99", title="Older",
        price=20000, effective_cost=20000, listing_date="2026-10-10",
        first_seen=T0.isoformat(timespec="seconds"),
    )
    assert posted_earlier.days_on_market(T0) == 20


def test_repost_duplicate_detection_suppresses_new_match_and_carries_history(db):
    orig = Listing(
        source="Emlakjet", source_id="100", url="https://x/ilan/besyol-esyalı-100",
        title="Beşyol Eşyalı 1+1 Kiralık Daire", price=25000, effective_cost=25000,
        rooms="1+1", area_m2=50, neighborhood="Beşyol Mahallesi", score=82,
    )
    db.upsert(orig, T0)
    db.upsert(Listing(**{**orig.__dict__, "id": None, "price": 24000, "effective_cost": 24000}), T0 + timedelta(days=1))
    db.set_status(1, REMOVED, "gone", T0 + timedelta(days=2))

    repost = Listing(
        source="Emlakjet", source_id="999", url="https://x/ilan/besyol-esyalı-999",
        title="Beşyol Eşyalı 1+1 Kiralık Daire!", price=23500, effective_cost=23500,
        rooms="1+1", area_m2=51, neighborhood="Beşyol Mahallesi", score=84,
    )
    change, _ = db.upsert(repost, T0 + timedelta(days=3))
    assert change == "NEW"
    assert repost.duplicate_of == 1
    hist = db.price_history(repost.id)
    assert len(hist) == 2
    assert hist[-1]["old_price"] == 24000 and hist[-1]["new_price"] == 23500


def test_max_deposit_filter_and_keywords_yaml(tmp_path):
    kw_file = tmp_path / "keywords.yaml"
    kw_file.write_text('boosts:\n  "ogrenciye uygun": 3\npenalties:\n  "4 depozito": -3\n', encoding="utf-8")
    s = load_settings(env={"MAX_DEPOSIT_MONTHS": "2", "KEYWORDS_PATH": str(kw_file)}, base_dir=tmp_path)

    bad = make(s, price=20000, deposit="60000 TL")
    ok, reason = check_eligibility(bad, s)
    assert not ok and "deposit" in reason

    good = make(s, price=20000, deposit="40000 TL", description="Öğrenciye uygun temiz daire.")
    assert check_eligibility(good, s) == (True, "eligible")
    rules = load_keywords(kw_file)
    assert rules["ogrenciye uygun"] == 3
    score_listing(good, s, TODAY, keywords=rules)
    assert good.score_breakdown["keywords"] == 3

    neutral = make(s, price=20000, deposit="40000 TL", description="Öğrenciye uygun temiz daire. 4 depozito yok.")
    score_listing(neutral, s, TODAY, keywords=rules)
    assert neutral.score_breakdown.get("keywords", 0) == 0  # +3 and -3 cancel out


def test_telegram_send_photo_and_caption_fallback(tmp_path):
    settings = load_settings(env={"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "42"}, base_dir=tmp_path)
    calls = []

    def handler(request):
        calls.append((request.url.path.rsplit("/", 1)[-1], json.loads(request.content)))
        return httpx.Response(200, text="{}")

    tg = TelegramNotifier(settings, http=httpx.Client(transport=httpx.MockTransport(handler)))
    listing_with_photo = Listing(
        source="Emlakjet", source_id="1", url="https://x/1", title="Daire",
        price=20000, effective_cost=20000, photos=["https://img/1.jpg"],
    )
    assert tg.send_listing(listing_with_photo, "<b>Short</b>") == (True, "")
    assert calls[0][0] == "sendPhoto" and calls[0][1]["photo"] == "https://img/1.jpg"

    assert tg.send_listing(listing_with_photo, "x" * 1100) == (True, "")
    assert calls[1][0] == "sendMessage"


def test_quiet_hours_defers_and_flushes_alerts(tmp_path, site):
    from tests.test_pipeline import TelegramRecorder, build, publish

    s = load_settings(env={
        "REQUEST_DELAY_SECONDS": "0", "TELEGRAM_BOT_TOKEN": "tok",
        "TELEGRAM_CHAT_ID": "1", "QUIET_HOURS": "00-08",
    }, base_dir=tmp_path)
    assert is_quiet_hour("00-08", datetime(2026, 10, 30, 3, 0))
    assert not is_quiet_hour("00-08", datetime(2026, 10, 30, 9, 0))

    tg = TelegramRecorder()
    monitor = build(s, site, tg)
    publish(site, dict(id="100", price=21000, rooms="1+1", konum="Beşyol Mahallesi, Küçükçekmece"))

    # Inside quiet hours (03:00): deferred, not sent
    r1 = monitor.run_cycle(datetime(2026, 10, 30, 3, 0, tzinfo=timezone.utc))
    assert r1.alerts_sent == 0 and len(tg.messages) == 0
    assert len(monitor.db.deferred_alerts("telegram")) == 1

    # After quiet hours (09:00): flushed and sent once
    r2 = monitor.run_cycle(datetime(2026, 10, 30, 9, 0, tzinfo=timezone.utc))
    assert r2.alerts_sent == 1 and len(tg.messages) == 1
    assert len(monitor.db.deferred_alerts("telegram")) == 0


def test_export_and_maintenance_backup_vacuum_logging(tmp_path):
    db_path = tmp_path / "data" / "rentals.db"
    db = Database(db_path)
    db.upsert(Listing(
        source="Emlakjet", source_id="1", url="https://x/1", title="Top Flat",
        price=20000, effective_cost=20500, aidat=500, rooms="1+1",
        neighborhood="Beşyol Mahallesi", score=88, classification="EXCELLENT",
    ), T0)

    csv_out = export_listings(db_path, fmt="csv", min_score=65)
    xlsx_out = export_listings(db_path, fmt="xlsx", min_score=65)
    assert csv_out.exists() and xlsx_out.exists()
    assert len(pd.read_csv(csv_out)) == 1
    assert len(pd.read_excel(xlsx_out)) == 1

    b1 = backup_database(db_path, keep=2)
    assert b1 and b1.exists()
    vacuum_database(db_path)
    configure_rotating_file_logging(tmp_path / "data" / "hermes.log")


def test_geo_pin_extraction_and_osrm_ors_routing_with_fallback():
    from src import geo
    from src.scraper import parse_listing

    html_with_geo = listing_html("777", 25000).replace(
        '"address": {"@type": "PostalAddress"',
        '"geo": {"@type": "GeoCoordinates", "latitude": 40.994, "longitude": 28.798}, '
        '"address": {"@type": "PostalAddress"',
    )
    status, detail, _ = parse_listing(html_with_geo, "https://www.emlakjet.com/ilan/a-777")
    assert status == "ACTIVE" and detail.lat == 40.994 and detail.lon == 28.798

    def osrm_handler(request):
        if "/route/v1/foot/" in str(request.url):
            return httpx.Response(200, json={"routes": [{"duration": 420.0}]})  # 7 min
        return httpx.Response(500)

    osrm_client = httpx.Client(transport=httpx.MockTransport(osrm_handler))
    assert geo.walking_route_minutes(40.994, 28.798, 40.9936, 28.7972,
                                     osrm_url="http://localhost:5000", http=osrm_client) == 7

    def ors_handler(request):
        if "openrouteservice" in str(request.url):
            return httpx.Response(200, json={"features": [{"properties": {"summary": {"duration": 540.0}}}]})
        return httpx.Response(500)

    ors_client = httpx.Client(transport=httpx.MockTransport(ors_handler))
    assert geo.walking_route_minutes(40.994, 28.798, 40.9936, 28.7972,
                                     ors_api_key="key", http=ors_client) == 9

    # Falls back to haversine if routing server returns 500
    fail_client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(500)))
    fallback = geo.walking_route_minutes(40.994, 28.798, 40.9936, 28.7972,
                                         osrm_url="http://localhost:5000", http=fail_client)
    assert fallback >= 1


def test_telegram_bot_commands_inline_callbacks_and_auth(tmp_path):
    from src.telegram_bot import TelegramBot

    s = load_settings(env={"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "42"}, base_dir=tmp_path)
    db = Database(s.db_path)
    db.upsert(Listing(
        source="Emlakjet", source_id="1", url="https://x/1", title="Prime Studio",
        price=20000, effective_cost=20000, neighborhood="Beşyol Mahallesi",
        score=90, classification="EXCEPTIONAL", below_market=True,
    ), T0)

    sent_calls = []

    def tg_handler(request):
        method = request.url.path.rsplit("/", 1)[-1]
        if method == "getUpdates":
            return httpx.Response(200, json={
                "ok": True,
                "result": [
                    {"update_id": 1, "message": {"chat": {"id": 999}, "text": "/hide 1"}},  # unauthorized
                    {"update_id": 2, "message": {"chat": {"id": 42}, "text": "/top"}},
                    {"update_id": 3, "message": {"chat": {"id": 42}, "text": "/stats"}},
                    {"update_id": 4, "callback_query": {"id": "cb1", "from": {"id": 42}, "data": "fav:1"}},
                    {"update_id": 5, "message": {"chat": {"id": 42}, "text": "/hide 1"}},
                ],
            })
        sent_calls.append((method, json.loads(request.content)))
        return httpx.Response(200, text="{}")

    http = httpx.Client(transport=httpx.MockTransport(tg_handler))
    tg = TelegramNotifier(s, http=http)
    bot = TelegramBot(s, db, telegram=tg, http=http)

    # Inline keyboard attached when listing.id is set
    listing = db.get_listing(1)
    tg.send_listing(listing, "<b>Alert</b>")
    assert sent_calls[0][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "fav:1"
    sent_calls.clear()

    handled = bot.poll_once(timeout=0)
    assert handled == 4  # unauthorized chat 999 ignored!
    assert bot.offset == 6
    assert any("Prime Studio" in c[1].get("text", "") for c in sent_calls if c[0] == "sendMessage")
    assert any(c[0] == "answerCallbackQuery" and "Favourite" in c[1]["text"] for c in sent_calls)
    assert db.get_listing(1).user_status == "HIDDEN"


def test_streamlit_dashboard_renders_all_five_pages(tmp_path, monkeypatch):
    from pathlib import Path
    from streamlit.testing.v1 import AppTest

    db_path = tmp_path / "dash.db"
    db = Database(db_path)
    db.upsert(Listing(
        source="Emlakjet", source_id="10", url="https://x/10", title="Dash Flat",
        price=22000, effective_cost=22500, aidat=500, rooms="1+1", area_m2=50,
        furnished=FURNISHED, neighborhood="Beşyol Mahallesi", district="Küçükçekmece",
        univ_walk_min=4, metrobus_station="Beşyol", metrobus_walk_min=3,
        score=86, score_breakdown={"location_transit": 40, "price_budget": 20, "furnishing": 15,
                                   "quality_amenities": 6, "reliability_freshness": 5},
        classification="EXCELLENT", below_market=True,
    ), T0)
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("STREAMLIT_BROWSER_GATHER_USAGE_STATS", "false")
    monkeypatch.setattr(
        httpx, "get",
        lambda *args, **kwargs: (_ for _ in ()).throw(httpx.ConnectError("offline test")),
    )

    app_file = Path(__file__).resolve().parent.parent / "src" / "web_dashboard.py"
    at = AppTest.from_file(str(app_file), default_timeout=30).run()
    assert not at.exception
    for page in ("Listings Explorer", "Listing Detail", "Map", "System Health", "Overview"):
        at.sidebar.radio[0].set_value(page).run(timeout=30)
        assert not at.exception, f"{page}: {at.exception}"

    # Verify Google Translate link, Refresh Search, and Send Email / Telegram buttons
    assert any(b.label == "Refresh Search (Live)" for b in at.sidebar.button)
    at.sidebar.radio[0].set_value("Listings Explorer").run(timeout=30)
    assert any(b.label == "Send Email" for b in at.button)
    assert any(b.label == "Send to Telegram" for b in at.button)
    at.text_input(key="explorer_email").input("bad-email").run(timeout=30)
    at.button(key="explorer_send_email").click().run(timeout=30)
    assert any("valid email" in e.value for e in at.error)

    # Clicking Refresh Search (Live) invokes Monitor.run_cycle and shows summary
    from src.models import CycleReport
    monkeypatch.setattr(Monitor, "run_cycle", lambda self: CycleReport(started_at="2026-10-30T12:00:00",
                                                                     feeds_checked=6, verified=1, new=0))
    at.sidebar.button(key="refresh_search").click().run(timeout=30)
    assert not at.exception
    assert any("feeds 6/6 ok" in s.value for s in at.sidebar.success)


def test_translate_url_and_custom_email_recipient(tmp_path):
    from src.notifier import translate_url
    from tests.test_notifier import FakeSMTP

    t = translate_url("https://www.emlakjet.com/ilan/test-123")
    assert t.startswith("https://translate.google.com/translate?sl=tr&tl=en&u=https%3A%2F%2Fwww.emlakjet.com")

    FakeSMTP.instances.clear()
    s = load_settings(env={"SMTP_USERNAME": "me@example.com", "SMTP_PASSWORD": "pw"}, base_dir=tmp_path)
    assert not EmailNotifier(s).enabled
    ok, _ = EmailNotifier(s, smtp_factory=FakeSMTP).send("Subj", "<p>Body</p>", to_email="custom@example.com")
    assert ok and FakeSMTP.instances[-1].sent[0][1] == ["custom@example.com"]


def test_dashboard_photo_fetch_uses_emlakjet_referer_and_translate_fallback(monkeypatch):
    from src import web_dashboard

    seen_headers = {}

    def fake_get(url, headers=None, params=None, timeout=10.0, follow_redirects=True):
        seen_headers.update(headers or {})
        if "translate.googleapis.com" in url:
            raise httpx.ConnectError("offline")
        return httpx.Response(200, content=b"JPEGDATA", headers={"content-type": "image/jpeg"})

    monkeypatch.setattr(web_dashboard.httpx, "get", fake_get)
    web_dashboard._fetch_photo_bytes.clear()
    web_dashboard._translate_tr_to_en.clear()

    data = web_dashboard._fetch_photo_bytes("https://imaj.emlakjet.com/listing/1/0.jpg", "UA")
    assert data == b"JPEGDATA"
    assert seen_headers.get("Referer") == "https://www.emlakjet.com/"
    assert web_dashboard._translate_tr_to_en("Kiralık Daire") == "Kiralık Daire"

    web_dashboard._fetch_photos_concurrent.clear()
    batch = web_dashboard._fetch_photos_concurrent(
        ("https://imaj.emlakjet.com/listing/1/0.jpg", "https://imaj.emlakjet.com/listing/1/1.jpg"), "UA"
    )
    assert batch == [b"JPEGDATA", b"JPEGDATA"]


def test_format_alert_uses_passed_now_and_scraper_parses_image_objects():
    from src.scraper import parse_listing

    fixed = datetime(2026, 11, 5, 9, 30, tzinfo=timezone.utc)
    listing = Listing(
        source="Emlakjet", source_id="99", url="https://x/ilan/a-99",
        title="Test Flat", price=22000, effective_cost=22000,
        score=80, classification="VERY_GOOD",
    )
    msg = format_alert(listing, NEW_MATCH, now=fixed)
    assert "2026-11-05 09:30" in msg

    ld = json.dumps({
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "Product",
                "name": "Test 1+1",
                "image": [
                    {"@type": "ImageObject", "url": "https://img/1.jpg"},
                    {"@type": "ImageObject", "contentUrl": "https://img/2.jpg"},
                    "https://img/3.jpg",
                ],
                "offers": {"@type": "Offer", "price": 22000, "availability": "https://schema.org/InStock"},
            }
        ],
    })
    html = f'<html><head><title>1+1 Kiralık</title><script type="application/ld+json">{ld}</script></head></html>'
    status, detail, _ = parse_listing(html, "https://www.emlakjet.com/ilan/test-99")
    assert status == "ACTIVE" and detail is not None
    assert detail.photos == ["https://img/1.jpg", "https://img/2.jpg", "https://img/3.jpg"]


def test_reactivated_duplicate_suppresses_alert(tmp_path, site):
    from tests.test_pipeline import TelegramRecorder, build, publish

    s = load_settings(env={"REQUEST_DELAY_SECONDS": "0", "TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "1"},
                      base_dir=tmp_path)
    tg = TelegramRecorder()
    monitor = build(s, site, tg)

    orig = dict(id="100", price=21000, rooms="1+1", name="Beşyol Eşyalı 1+1 Kiralık Daire")
    dup = dict(id="101", price=21000, rooms="1+1", name="Beşyol Eşyalı 1+1 Kiralık Daire")
    publish(site, orig, dup)
    monitor.run_cycle(T0)
    assert len(tg.messages) == 1  # dup suppressed on NEW

    # Remove dup, then reactivate it
    site.set_listing("101", status=404)
    site.feeds.clear()
    monitor.run_cycle(T0 + timedelta(hours=7))
    assert monitor.db.get_listing(2) is not None

    publish(site, dup)
    r3 = monitor.run_cycle(T0 + timedelta(hours=14))
    assert r3.reactivated == 1
    assert len(tg.messages) == 1  # REACTIVATED also suppressed for duplicate_of


def test_telegram_bot_deals_visited_note_and_top_details(tmp_path):
    from src.telegram_bot import TelegramBot

    s = load_settings(env={"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "42"}, base_dir=tmp_path)
    db = Database(s.db_path)
    db.upsert(Listing(
        source="Emlakjet", source_id="1", url="https://x/1", title="Deal Studio",
        price=19000, effective_cost=19000, rooms="1+0", univ_walk_min=6,
        neighborhood="Beşyol Mahallesi", score=88, classification="EXCELLENT", below_market=True,
    ), T0)
    db.upsert(Listing(
        source="Emlakjet", source_id="2", url="https://x/2", title="Regular Flat",
        price=26000, effective_cost=26000, rooms="1+1", univ_walk_min=12,
        neighborhood="Kartaltepe", score=80, classification="VERY_GOOD", below_market=False,
    ), T0)

    bot = TelegramBot(s, db, telegram=TelegramNotifier(s))
    top_msg = bot.handle_command("/top")
    assert "1+0" in top_msg and "🎓 6m" in top_msg

    deals_msg = bot.handle_command("/deals")
    assert "Deal Studio" in deals_msg
    assert "Regular Flat" not in deals_msg

    visited_msg = bot.handle_command("/visited 1")
    assert "1" in visited_msg and db.get_listing(1).user_status == "VISITED"

    note_msg = bot.handle_command("/note 1 Quiet top floor")
    assert "1" in note_msg
    stored = db.get_listing(1)
    assert stored.user_status == "VISITED" and stored.notes == "Quiet top floor"


def test_airbnb_listing_parse_save_and_stale_sweep_exclusion(tmp_path):
    from src import web_dashboard
    from src.scraper import AIRBNB_SOURCE, airbnb_id_from_url, parse_airbnb_meta

    assert airbnb_id_from_url("https://www.airbnb.com/rooms/98765432?adults=1") == "98765432"
    assert airbnb_id_from_url("https://www.emlakjet.com/ilan/foo-123") is None

    html = (
        '<html><head>'
        '<meta property="og:title" content="Sunny Studio near Florya"/>'
        '<meta property="og:description" content="Great for students"/>'
        '<meta property="og:image" content="https://a0.muscache.com/im/1.jpg"/>'
        '</head></html>'
    )
    meta = parse_airbnb_meta(html)
    assert meta["title"] == "Sunny Studio near Florya"
    assert meta["image"] == "https://a0.muscache.com/im/1.jpg"

    s = load_settings(base_dir=tmp_path)
    saved = web_dashboard._save_airbnb_listing(
        s, s.db_path,
        url="https://www.airbnb.com/rooms/98765432",
        title="Sunny Studio near Florya",
        monthly_cost=24000,
        rooms="1+0",
        area_m2=40,
        neighborhood="Beşyol",
        furnished_code=FURNISHED,
        bills_included=True,
        photo_url="https://a0.muscache.com/im/1.jpg",
        notes="Ask host for monthly discount",
    )
    assert saved.source == AIRBNB_SOURCE
    assert saved.source_id == "98765432"
    assert saved.score > 0
    assert saved.univ_walk_min is not None

    db = Database(s.db_path)
    # Airbnb listing should NOT be picked up by Emlakjet stale_active sweep
    stale = db.stale_active(set(), older_than_hours=0, limit=10, now=T0 + timedelta(days=30))
    assert stale == []


def test_multi_source_detection_external_meta_and_expanded_locations(tmp_path):
    from src import geo, web_dashboard
    from src.config import EMLAKJET_FEEDS, METROBUS_STATIONS
    from src.scraper import detect_source_and_id, parse_external_meta

    assert len(EMLAKJET_FEEDS) >= 12
    assert "Yenibosna" in METROBUS_STATIONS and "Avcılar Merkez" in METROBUS_STATIONS
    for name in ("Ataköy", "Yeşilyurt", "Bahçelievler", "Gümüşpala", "Ambarlı", "Esenyurt", "Güzelyurt"):
        assert geo.locate(name) is not None

    assert detect_source_and_id("https://www.sahibinden.com/ilan/emlak-konut-kiralik-1198765432/detay") == (
        "Sahibinden", "1198765432"
    )
    assert detect_source_and_id("https://www.hepsiemlak.com/istanbul-kucukcekmece-kiralik/daire/12345-678") == (
        "Hepsiemlak", "12345-678"
    )
    assert detect_source_and_id("https://www.zingat.com/kiralik-daire-554433i") == ("Zingat", "554433")

    html = (
        '<html><head><meta property="og:title" content="Ataköy 1+1 Kiralık"/>'
        '<script type="application/ld+json">'
        '{"@type":"Apartment","name":"Ataköy 1+1","floorSize":{"value":60},"offers":{"price":"28000"}}'
        '</script></head></html>'
    )
    meta = parse_external_meta(html)
    assert meta["price"] == 28000.0 and meta["area_m2"] == 60.0 and meta["rooms"] == "1+1"

    s = load_settings(base_dir=tmp_path)
    saved = web_dashboard._save_external_listing(
        s, s.db_path,
        url="https://www.sahibinden.com/ilan/emlak-konut-kiralik-1198765432/detay",
        title="Ataköy Metro Yakını 1+1",
        monthly_cost=28000,
        rooms="1+1",
        area_m2=60,
        neighborhood="Ataköy",
        furnished_code=FURNISHED,
        bills_included=False,
    )
    assert saved.source == "Sahibinden"
    assert saved.source_id == "1198765432"
    assert saved.univ_walk_min is not None and saved.metrobus_station is not None


def test_airbnb_feed_parsing_and_pipeline_ingestion(tmp_path, site):
    import base64
    from src.scraper import AIRBNB_SOURCE, parse_airbnb_feed
    from tests.test_pipeline import TelegramRecorder, build

    encoded_id = base64.b64encode(b"DemandStayListing:1557996432698677805").decode("ascii")
    payload = {
        "niobeClientData": [[
            "StaysSearch",
            {"data": {"presentation": {"staysSearch": {"results": {"searchResults": [
                {
                    "__typename": "StaySearchResult",
                    "title": "Apartment in Florya",
                    "subtitle": "1+1 Balcony Apartment near IAU",
                    "demandStayListing": {
                        "id": encoded_id,
                        "location": {"coordinate": {"latitude": 40.985, "longitude": 28.792}},
                    },
                    "structuredContent": {"primaryLine": [{"body": "1 bedroom"}]},
                    "structuredDisplayPrice": {
                        "primaryLine": {"price": "₺4,500", "qualifier": "for 5 nights"}
                    },
                    "contextualPictures": [
                        {"picture": "https://a0.muscache.com/im/pictures/1.jpg"},
                    ],
                }
            ]}}}}}
        ]]
    }
    html = f'<html><body><script id="data-deferred-state-0" type="application/json">{json.dumps(payload)}</script></body></html>'

    parsed = parse_airbnb_feed(html, "Airbnb Florya")
    assert len(parsed) == 1
    item, detail = parsed[0]
    assert item.source == AIRBNB_SOURCE
    assert item.source_id == "1557996432698677805"
    assert item.price == 27000.0  # 4500 / 5 * 30
    assert item.rooms == "1+1"
    assert detail.lat == 40.985 and detail.lon == 28.792

    # Feed into Monitor.run_cycle via FakeSite
    orig_handler = site.handler
    def airbnb_handler(request):
        if "airbnb.com" in str(request.url) and "Florya" in str(request.url):
            return httpx.Response(200, text=html)
        return orig_handler(request)

    site.handler = airbnb_handler
    s = load_settings(env={"REQUEST_DELAY_SECONDS": "0"}, base_dir=tmp_path)
    tg = TelegramRecorder()
    monitor = build(s, site, tg)
    report = monitor.run_cycle(T0)
    assert report.new >= 1
    row = monitor.db.get_row(AIRBNB_SOURCE, "1557996432698677805")
    assert row is not None and row["price"] == 27000.0 and row["lat"] == 40.985


def test_floor_extraction_and_classification():
    from src.textutil import classify_floor, extract_floor_from_text

    assert extract_floor_from_text("Beşyol 3. Kat 1+1 Daire") == "3. Kat"
    assert extract_floor_from_text("Kiralık Bodrum Kat Daire") == "Bodrum Kat"
    assert classify_floor("", "Kiralık Bodrum Kat Daire") == "Ground / Basement"
    assert classify_floor("2. Kat") == "Low (1–2)"
    assert classify_floor("4. Kat") == "Mid (3–5)"
    assert classify_floor("8. Kat") == "High (6+)"
    assert classify_floor("") == "Unknown"


def test_kitchen_and_amenity_detection():
    from src.textutil import detect_amenities, detect_kitchen_type

    assert detect_kitchen_type("Ayrı mutfaklı geniş 2+1 daire") == "Separate"
    assert detect_kitchen_type("Amerikan mutfaklı stüdyo") == "Kitchenette / Open"
    assert detect_kitchen_type("Kiralık daire") == "Unknown"

    tags = detect_amenities(
        title="Klimalı otoparklı lüks 1+1",
        description="Site içi güvenlik, fiber internet, beyaz eşya, Aqua Florya AVM yanı, sahile yakın",
        elevator=True,
        balcony=True,
        bills_included=True,
        metrobus_walk_min=5,
    )
    for expected in ("ac", "parking", "security", "internet", "appliances", "near_mall", "near_coast",
                     "elevator", "balcony", "bills", "near_metrobus"):
        assert expected in tags


def test_days_between_handles_nan_and_mixed_removed_at(tmp_path):
    from src import web_dashboard
    from src.models import days_between

    assert days_between(float("nan"), float("nan")) is None
    assert days_between("2026-10-01", float("nan"), now=T0) == 29

    db_path = tmp_path / "mixed.db"
    db = Database(db_path)
    db.upsert(Listing(source="Emlakjet", source_id="1", url="https://x/1", title="Active", price=20000, effective_cost=20000), T0)
    db.upsert(Listing(source="Emlakjet", source_id="2", url="https://x/2", title="Removed", price=20000, effective_cost=20000), T0)
    db.set_status(2, REMOVED, "HTTP 410", T0 + timedelta(days=2))

    listings, _, _, _ = web_dashboard._load_tables(db_path)
    assert len(listings) == 2
    assert listings["days_on_market"].notna().all()


def test_geocode_location_local_and_nominatim_fallback(monkeypatch):
    from src import web_dashboard

    web_dashboard._geocode_location.clear()
    res_local = web_dashboard._geocode_location("Taksim")
    assert res_local is not None and "Taksim" in res_local[0]

    def fake_get(url, params=None, headers=None, timeout=5.0):
        return httpx.Response(200, json=[{"lat": "41.055", "lon": "28.999", "display_name": "Nişantaşı, Şişli, Istanbul"}])

    monkeypatch.setattr(web_dashboard.httpx, "get", fake_get)
    web_dashboard._geocode_location.clear()
    res_nom = web_dashboard._geocode_location("Some Custom Landmark")
    assert res_nom == ("Nişantaşı", (41.055, 28.999))


def test_streamlit_entrypoint_imports():
    import streamlit_app
    assert callable(streamlit_app.main)











