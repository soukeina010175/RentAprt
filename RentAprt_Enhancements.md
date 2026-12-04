# Hermes — Enhancement Plan & Results Dashboard

Enhancements for the Hermes rental-monitoring system, ranked by value for the effort.
Everything below builds on the existing SQLite tables (`listings`, `listing_price_history`,
`alert_log`, `cycle_runs`), so most items need no new scraping.

---

## 1. Results Dashboard (≈ 1 day)

### 1.1 Approach

A **local Streamlit app**: `src/web_dashboard.py`.

- Started with `python main.py web` or a new `start_dashboard.bat`.
- Plain Python, no frontend code; re-reads the database on every refresh.
- Bound to localhost only: `--server.address 127.0.0.1` (stays private on your machine).

```bat
:: start_dashboard.bat
@echo off
streamlit run src\web_dashboard.py --server.address 127.0.0.1 --server.port 8501
```

### 1.2 Pages

1. **Overview**
   - KPI tiles: active listings, new in the last 24 h, price drops this week, average score, median rent.
   - Bar chart: listings by classification.
   - Line chart: new listings per day.
2. **Listings Explorer**
   - Filterable table: score range, rent range, rooms, furnishing, neighbourhood, status.
   - Sortable by score, effective cost, or date.
   - Each row links to the Emlakjet listing.
3. **Listing Detail**
   - Score breakdown chart (Location / Price / Furnishing / Quality / Reliability).
   - Price history line from `listing_price_history`.
   - All alerts sent for the listing, from `alert_log`.
4. **Map**
   - Listings plotted at neighbourhood centroids with a small random offset (jitter) so they don't stack.
   - IAU campus and the 5 Metrobüs stations as fixed markers.
   - Clearly labelled **"approximate location"**.
5. **System Health**
   - From `cycle_runs`: cycle duration, feeds OK vs failed, listings verified / removed.
   - Alert success / failure rate per channel (Telegram, email).

### 1.3 Concurrency: avoid `database is locked`

The monitor writes to SQLite every 20 minutes. The dashboard must open the database
**read-only**, and the monitor should use **WAL mode**.

```python
# src/web_dashboard.py
import sqlite3

def ro_conn(path: str = "data/rentals.db") -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
```

```python
# src/database.py — once on connect (monitor side)
conn.execute("PRAGMA journal_mode=WAL;")
```

### 1.4 Indexes (keep filters fast)

```sql
CREATE INDEX IF NOT EXISTS idx_listings_status_score ON listings(status, score);
CREATE INDEX IF NOT EXISTS idx_price_hist_listing    ON listing_price_history(listing_id);
CREATE INDEX IF NOT EXISTS idx_alert_log_listing     ON alert_log(listing_id);
```

---

## 2. Quick Wins (an hour or two each)

### 2.1 Your own status per listing ⭐ highest value
- New columns: `user_status` (`NONE / FAVOURITE / CONTACTED / VISITED / HIDDEN`) and `notes` (TEXT).
- Editable from the dashboard.
- `HIDDEN` listings no longer trigger alerts.

```sql
ALTER TABLE listings ADD COLUMN user_status TEXT NOT NULL DEFAULT 'NONE';
ALTER TABLE listings ADD COLUMN notes TEXT;
```

### 2.2 "Good deal" flag
- Compute the median `effective_cost` per (neighbourhood, room layout) over `ACTIVE` listings.
- Tag listings ≥ 15% below the median as `BELOW_MARKET`.
- Show the tag in alerts and/or add a small score bonus. Uses data already in the DB.

### 2.3 Photo in Telegram alerts
- Use `sendPhoto` with the listing's first image; put the Arabic text in the caption.
- Fall back to `sendMessage` if no image or the caption exceeds 1024 characters.

### 2.4 "Why this score" line in alerts
Example appended to each alert (the breakdown is already stored):

```
الموقع 37 · السعر 20 · الأثاث 15 · الجودة 8 · الموثوقية 7
```

### 2.5 Quiet hours
- New setting: `QUIET_HOURS=00-08`.
- Alerts arriving inside the window are logged in `alert_log` as `DEFERRED` and sent when it ends.

### 2.6 Repost / duplicate detection
- Agents often delete and re-list under a new `source_id`.
- Fingerprint: neighbourhood + rooms + area (±3 m²) + price (±5%) + normalized title.
- Link the new row to the old one (`duplicate_of` column): no second `NEW_MATCH`, and price history carries over.

### 2.7 Days on market
- `first_seen → removed_at` (or now, for active listings).
- Shown in the dashboard and in alerts ("listed 3 days ago").
- Listings sitting 30+ days are good candidates for negotiating.

### 2.8 Config-driven keyword boosts / penalties
A `keywords.yaml` so scoring can be tuned without code changes:

```yaml
boosts:
  "ogrenciye uygun": 3
  "metrobuse yurume": 2
penalties:
  "4 depozito": -3
```

(Keys are matched after Turkish normalization from `src/textutil.py`.)

### 2.9 Max deposit filter
- New setting: `MAX_DEPOSIT_MONTHS=2`; reject when `deposit / price > MAX_DEPOSIT_MONTHS`.

### 2.10 Export
```
python main.py export --format csv|xlsx --min-score 65
```

### 2.11 Maintenance job
- Daily DB backup with `sqlite3` `.backup` (or `conn.backup()`) to `data/backups/`, keep the last 7.
- Weekly `VACUUM`.
- Log rotation via `logging.handlers.RotatingFileHandler`.

---

## 3. Medium Effort — Later

- **Telegram bot commands:** `/top`, `/stats`, `/hide <id>`, inline ❤️ / 🙈 buttons.
  Needs a polling thread alongside APScheduler.
- **Real walking times:** self-hosted OSRM or OpenRouteService instead of neighbourhood centroids.
  Only worthwhile if Emlakjet listing pages ever expose a street address or map pin.

---

## 4. Suggested Build Order

| # | Item | Effort |
|---|------|--------|
| 1 | WAL mode + indexes + read-only connection | 15 min |
| 2 | Streamlit dashboard (5 pages) | ~1 day |
| 3 | `user_status` / `notes` columns + dashboard editing | 1–2 h |
| 4 | "Why this score" + photo in Telegram alerts | 1–2 h |
| 5 | Good-deal flag + days on market | 1–2 h |
| 6 | Quiet hours, max deposit, keyword YAML | 1–2 h |
| 7 | Repost detection | 2 h |
| 8 | Export + maintenance job | 1 h |
| 9 | Telegram bot commands / real routing | later |

### New files & changes summary

- **New:** `src/web_dashboard.py`, `start_dashboard.bat`, `keywords.yaml`, `src/maintenance.py`, DB migration script.
- **Changed:** `src/database.py` (WAL, columns, indexes), `src/notifier.py` (photo, score line, quiet hours),
  `src/scoring.py` (keyword boosts, good-deal flag, deposit filter), `main.py` (`web`, `export` commands),
  `src/config.py` (new settings), `requirements.txt` (`streamlit`, `pandas`, `pyyaml`, `openpyxl`).
