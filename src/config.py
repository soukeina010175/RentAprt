"""Runtime configuration, loaded from environment variables and the project's .env file."""
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Default target anchor (approximate) — configurable in .env or dashboard sidebar
DEFAULT_CAMPUS = (40.9936, 28.7972)

# Selectable target locations ("Near What") in the dashboard
TARGET_ANCHORS: Dict[str, Tuple[float, float]] = {
    # --- West Side & Metrobüs / Marmaray Hubs ---
    "Beşyol / Florya": (40.9936, 28.7972),
    "Sefaköy Metrobüs": (41.0005, 28.8030),
    "Cennet Mahallesi Metrobüs": (40.9895, 28.7812),
    "Küçükçekmece Marmaray / Metrobüs": (40.9902, 28.7715),
    "Florya (Aqua Florya / Sahil)": (40.9742, 28.7885),
    "Yeşilköy (Sahil / Marmaray)": (40.9620, 28.8250),
    "Bakırköy (Özgürlük Meydanı / Marmaray)": (40.9800, 28.8720),
    "Şirinevler / Ataköy Metro & Metrobüs": (40.9922, 28.8465),
    "Yenibosna Metro & Metrobüs": (40.9990, 28.8315),
    "Avcılar Merkez Metrobüs": (40.9795, 28.7215),
    "Güzelyurt / Haramidere (Esenyurt)": (41.0055, 28.6650),
    "Esenyurt Meydan": (41.0285, 28.6760),
    "Beylikdüzü (Marmara Park)": (41.0068, 28.6558),
    "Beylikdüzü Sondurak (TÜYAP)": (41.0238, 28.6275),
    "Büyükçekmece Sahil": (41.0196, 28.5833),
    "Halkalı / Atakent": (41.0280, 28.7780),
    "Halkalı Marmaray": (41.0175, 28.7655),
    "Bahçeşehir (Gölet)": (41.0695, 28.6865),
    "Başakşehir / Mall of İstanbul": (41.0632, 28.8075),
    # --- Central & Bosphorus / Asian Side ---
    "Cevizlibağ Metrobüs / Tram": (41.0155, 28.9185),
    "Zeytinburnu": (40.9944, 28.9042),
    "Merter / Güngören": (41.0065, 28.8930),
    "Fatih / Aksaray": (41.0115, 28.9525),
    "Yenikapı Transfer Hub": (41.0050, 28.9518),
    "Karaköy / Eminönü": (41.0225, 28.9745),
    "Taksim / Beyoğlu": (41.0370, 28.9850),
    "Nişantaşı / Osmanbey": (41.0525, 28.9890),
    "Mecidiyeköy / Şişli": (41.0665, 28.9920),
    "Zincirlikuyu Metrobüs / Metro": (41.0672, 29.0125),
    "Beşiktaş": (41.0422, 29.0077),
    "Levent / 4. Levent": (41.0825, 29.0115),
    "Maslak": (41.1085, 29.0205),
    "Kadıköy": (40.9904, 29.0290),
    "Üsküdar": (41.0255, 29.0155),
    "Ataşehir (Finans Merkezi)": (40.9945, 29.1085),
    "Maltepe / Bostancı": (40.9535, 29.0955),
    # --- Universities ---
    "İstanbul Üniversitesi (Avcılar)": (40.9862, 28.7248),
    "İstanbul Üniversitesi (Beyazıt)": (41.0122, 28.9638),
    "İstanbul Gelişim Üniversitesi (Avcılar)": (40.9963, 28.7042),
    "İstanbul Kültür Üniversitesi (Yenibosna)": (40.9912, 28.8315),
    "İstanbul Aydın Üniversitesi (Florya)": (40.9936, 28.7972),
    "Sabahattin Zaim Üniversitesi (Halkalı)": (41.0338, 28.7865),
    "Esenyurt Üniversitesi": (41.0332, 28.6785),
    "Beykent Üniversitesi (Beylikdüzü)": (41.0085, 28.6378),
    "Biruni Üniversitesi (Zeytinburnu)": (41.0038, 28.9185),
    "İstinye Üniversitesi (Topkapı)": (41.0168, 28.9145),
    "Medipol Üniversitesi (Bağcılar)": (41.0460, 28.8440),
    "Yıldız Teknik Üniversitesi (Davutpaşa)": (41.0255, 28.8895),
    "Yıldız Teknik Üniversitesi (Beşiktaş)": (41.0518, 29.0108),
    "İTÜ (Maslak)": (41.1055, 29.0235),
    "Boğaziçi Üniversitesi (Hisarüstü)": (41.0845, 29.0510),
    "Bahçeşehir Üniversitesi (Beşiktaş)": (41.0422, 29.0092),
    "Bilgi Üniversitesi (Santralistanbul)": (41.0665, 28.9465),
    "Marmara Üniversitesi (Göztepe)": (40.9865, 29.0535),
    "Koç Üniversitesi (Sarıyer)": (41.2055, 29.0735),
}

# Metrobüs stations closest to the campus (approximate coordinates)
METROBUS_STATIONS: Dict[str, Tuple[float, float]] = {
    "Sefaköy": (41.0005, 28.8030),
    "Beşyol": (40.9928, 28.7958),
    "Florya": (40.9880, 28.7885),
    "İBB Sosyal Tesisler": (40.9852, 28.7860),
    "Cennet Mahallesi": (40.9895, 28.7812),
    "Küçükçekmece": (40.9902, 28.7715),
    "Avcılar Merkez": (40.9795, 28.7215),
    "Saadetdere": (40.9960, 28.6980),
    "Haramidere": (41.0028, 28.6788),
    "Güzelyurt": (41.0055, 28.6650),
    "Yenibosna": (40.9990, 28.8315),
    "Şirinevler": (40.9922, 28.8465),
}

# Emlakjet neighbourhood feeds (slug, label), ordered by proximity to the campus
EMLAKJET_FEEDS: List[Tuple[str, str]] = [
    ("istanbul-kucukcekmece-besyol-mahallesi", "Beşyol"),
    ("istanbul-kucukcekmece-kartaltepe-mahallesi", "Sefaköy / Kartaltepe"),
    ("istanbul-bakirkoy-senlikkoy-mahallesi", "Florya / Şenlikköy"),
    ("istanbul-kucukcekmece-cennet-mahallesi", "Cennet"),
    ("istanbul-kucukcekmece-inonu-mahallesi", "Sefaköy / İnönü"),
    ("istanbul-kucukcekmece-kemalpasa-mahallesi", "Kemalpaşa"),
    ("istanbul-kucukcekmece-tevfikbey-mahallesi", "Tevfikbey"),
    ("istanbul-kucukcekmece-halkali-merkez-mahallesi", "Halkalı Merkez"),
    ("istanbul-bakirkoy-yesilkoy-mahallesi", "Yeşilköy"),
    ("istanbul-bahcelievler-yenibosna-merkez-mahallesi", "Yenibosna"),
    ("istanbul-bahcelievler-sirinevler-mahallesi", "Şirinevler"),
    ("istanbul-avcilar-merkez-mahallesi", "Avcılar Merkez"),
    ("istanbul-esenyurt-saadetdere-mahallesi", "Esenyurt / Saadetdere"),
    ("istanbul-esenyurt-guzelyurt-mahallesi", "Esenyurt / Güzelyurt"),
    ("istanbul-esenyurt-cumhuriyet-mahallesi", "Esenyurt / Cumhuriyet"),
    ("istanbul-esenyurt", "Esenyurt"),
    ("istanbul-kucukcekmece", "Küçükçekmece"),
    ("istanbul-bakirkoy", "Bakırköy"),
]

# Airbnb search feeds around the campus (slug, label)
AIRBNB_FEEDS: List[Tuple[str, str]] = [
    ("Florya--Istanbul--Turkey", "Airbnb Florya"),
    ("Kucukcekmece--Istanbul--Turkey", "Airbnb Küçükçekmece"),
    ("Bakirkoy--Istanbul--Turkey", "Airbnb Bakırköy"),
    ("Esenyurt--Istanbul--Turkey", "Airbnb Esenyurt"),
]


def _first(env: Mapping[str, str], *names: str, default: str = "") -> str:
    """Return the first non-empty variable among `names` (later names are legacy aliases)."""
    for name in names:
        value = env.get(name)
        if value not in (None, ""):
            return value.strip()
    return default


def _bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    db_path: Path
    cycle_interval_minutes: int = 20
    log_level: str = "INFO"

    campus: Tuple[float, float] = DEFAULT_CAMPUS
    max_budget_tl: float = 36000.0
    exceptional_budget_limit_tl: float = 42000.0
    allowed_rooms: Tuple[str, ...] = ("1+0", "1+1", "2+1")

    score_instant_alert: int = 75
    score_multi_channel_alert: int = 85
    score_daily_digest: int = 65
    max_alerts_per_cycle: int = 10
    daily_digest_hour: int = 20
    quiet_hours: str = ""
    max_deposit_months: float = 2.0
    keywords_path: Optional[Path] = None
    osrm_url: str = ""
    ors_api_key: str = ""

    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    smtp_server: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    email_from: str = ""
    alert_recipient_email: str = ""
    email_enabled: bool = False

    request_timeout_seconds: float = 20.0
    request_delay_seconds: float = 1.0
    reverify_hours: float = 6.0
    max_reverify_per_cycle: int = 10
    watchlist_path: Optional[Path] = None
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
    feeds: List[Tuple[str, str]] = field(default_factory=lambda: list(EMLAKJET_FEEDS))
    airbnb_enabled: bool = True
    airbnb_feeds: List[Tuple[str, str]] = field(default_factory=lambda: list(AIRBNB_FEEDS))

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    def feed_urls(self) -> List[Tuple[str, str]]:
        """(label, url) for every feed, with the portal-side price cap applied."""
        cap = int(self.exceptional_budget_limit_tl)
        return [
            (label, f"https://www.emlakjet.com/kiralik-daire/{slug}/?fiyat=0-{cap}")
            for slug, label in self.feeds
        ]

    def airbnb_feed_urls(self) -> List[Tuple[str, str]]:
        """(label, url) for every Airbnb search feed (30-night stay, TRY, capped at budget limit)."""
        if not self.airbnb_enabled:
            return []
        from datetime import date, timedelta
        d1 = (date.today() + timedelta(days=7)).isoformat()
        d2 = (date.today() + timedelta(days=37)).isoformat()
        cap = int(self.exceptional_budget_limit_tl)
        return [
            (
                label,
                f"https://www.airbnb.com/s/{slug}/homes?checkin={d1}&checkout={d2}&currency=TRY&price_max={cap}",
            )
            for slug, label in self.airbnb_feeds
        ]


def load_settings(env: Optional[Mapping[str, str]] = None, base_dir: Path = BASE_DIR) -> Settings:
    """Build Settings from `env` (defaults to os.environ after loading .env)."""
    if env is None:
        load_dotenv(base_dir / ".env")
        env = os.environ

    smtp_username = _first(env, "SMTP_USERNAME")
    smtp_password = _first(env, "SMTP_PASSWORD")
    recipient = _first(env, "ALERT_RECIPIENT_EMAIL", "EMAIL_TO")
    email_flag = _first(env, "EMAIL_ENABLED")
    email_enabled = (
        _bool(email_flag) if email_flag else bool(smtp_username and smtp_password and recipient)
    )

    rooms = _first(env, "ALLOWED_ROOMS", default="1+0,1+1,2+1")
    watchlist = _first(env, "WATCHLIST_PATH", default="watchlist.txt")
    keywords = _first(env, "KEYWORDS_PATH", default="keywords.yaml")

    return Settings(
        db_path=base_dir / _first(env, "DATABASE_PATH", default="data/rentals.db"),
        cycle_interval_minutes=int(_first(env, "CYCLE_INTERVAL_MINUTES", default="20")),
        log_level=_first(env, "LOG_LEVEL", default="INFO"),
        campus=(
            float(_first(env, "TARGET_CAMPUS_LAT", default=str(DEFAULT_CAMPUS[0]))),
            float(_first(env, "TARGET_CAMPUS_LON", default=str(DEFAULT_CAMPUS[1]))),
        ),
        max_budget_tl=float(_first(env, "TARGET_MAX_BUDGET_TL", "MAX_BUDGET_TL", default="36000")),
        exceptional_budget_limit_tl=float(_first(env, "EXCEPTIONAL_BUDGET_LIMIT_TL", default="42000")),
        allowed_rooms=tuple(r.strip() for r in rooms.split(",") if r.strip()),
        score_instant_alert=int(_first(env, "SCORE_INSTANT_ALERT", default="75")),
        score_multi_channel_alert=int(_first(env, "SCORE_MULTI_CHANNEL_ALERT", default="85")),
        score_daily_digest=int(_first(env, "SCORE_DAILY_DIGEST", default="65")),
        max_alerts_per_cycle=int(_first(env, "MAX_ALERTS_PER_CYCLE", default="10")),
        daily_digest_hour=int(_first(env, "DAILY_DIGEST_HOUR", default="20")),
        quiet_hours=_first(env, "QUIET_HOURS", default=""),
        max_deposit_months=float(_first(env, "MAX_DEPOSIT_MONTHS", default="2")),
        keywords_path=base_dir / keywords,
        osrm_url=_first(env, "OSRM_URL", default="").rstrip("/"),
        ors_api_key=_first(env, "ORS_API_KEY", default=""),
        telegram_bot_token=_first(env, "TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=_first(env, "TELEGRAM_CHAT_ID"),
        smtp_server=_first(env, "SMTP_SERVER", "SMTP_HOST", default="smtp.gmail.com"),
        smtp_port=int(_first(env, "SMTP_PORT", default="587")),
        smtp_username=smtp_username,
        smtp_password=smtp_password,
        email_from=_first(env, "EMAIL_FROM", default=smtp_username),
        alert_recipient_email=recipient,
        email_enabled=email_enabled,
        request_timeout_seconds=float(_first(env, "REQUEST_TIMEOUT_SECONDS", default="20")),
        request_delay_seconds=float(_first(env, "REQUEST_DELAY_SECONDS", default="1.0")),
        reverify_hours=float(_first(env, "REVERIFY_HOURS", default="6")),
        max_reverify_per_cycle=int(_first(env, "MAX_REVERIFY_PER_CYCLE", default="10")),
        watchlist_path=base_dir / watchlist,
        airbnb_enabled=_bool(_first(env, "AIRBNB_ENABLED", default="true")),
    )
