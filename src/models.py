"""Data structures passed between pipeline stages."""
from dataclasses import dataclass, field
from typing import Dict, List, Optional

# Furnishing codes
UNFURNISHED, FURNISHED, PARTIAL = 0, 1, 2


@dataclass
class FeedItem:
    """A listing as summarised on a portal search page."""
    source: str
    source_id: str
    url: str
    title: str = ""
    price: Optional[float] = None
    rooms: Optional[str] = None
    area_m2: Optional[float] = None
    location: str = ""
    date_posted: Optional[str] = None
    feed_label: str = ""


@dataclass
class ListingDetail:
    """Data extracted from an individual listing page."""
    title: str
    price: float
    currency: str = "TRY"
    description: str = ""
    rooms: Optional[str] = None
    area_m2: Optional[float] = None
    furnished: Optional[int] = None
    elevator: Optional[bool] = None
    balcony: Optional[bool] = None
    heating: str = ""
    aidat: Optional[float] = None
    deposit: Optional[float] = None
    building_age: Optional[int] = None
    floor: str = ""
    neighborhood: str = ""
    district: str = ""
    lat: Optional[float] = None
    lon: Optional[float] = None
    updated_date: Optional[str] = None
    photos: List[str] = field(default_factory=list)


@dataclass
class Listing:
    """A normalised, scored listing ready to persist."""
    source: str
    source_id: str
    url: str
    title: str
    price: float
    effective_cost: float
    rooms: Optional[str] = None
    area_m2: Optional[float] = None
    furnished: Optional[int] = None
    elevator: Optional[bool] = None
    balcony: Optional[bool] = None
    heating: str = ""
    aidat: Optional[float] = None
    deposit: Optional[float] = None
    building_age: Optional[int] = None
    bills_included: bool = False
    floor: str = ""
    neighborhood: str = ""
    district: str = ""
    lat: Optional[float] = None
    lon: Optional[float] = None
    description: str = ""
    photos: List[str] = field(default_factory=list)
    listing_date: Optional[str] = None
    updated_date: Optional[str] = None
    univ_walk_min: Optional[int] = None
    metrobus_station: Optional[str] = None
    metrobus_walk_min: Optional[int] = None
    score: int = 0
    score_breakdown: Dict[str, int] = field(default_factory=dict)
    classification: str = ""
    below_market: bool = False
    duplicate_of: Optional[int] = None
    user_status: str = "NONE"
    notes: Optional[str] = None
    first_seen: Optional[str] = None
    removed_at: Optional[str] = None
    id: Optional[int] = None

    @property
    def location(self) -> str:
        return ", ".join(p for p in (self.neighborhood, self.district) if p)

    def days_on_market(self, now=None) -> Optional[int]:
        """Days elapsed from listing_date (fallback first_seen/updated_date) to removed_at or `now`."""
        return days_between(self.listing_date or self.first_seen or self.updated_date, self.removed_at, now)


def days_between(first_seen: Optional[str], removed_at: Optional[str] = None, now=None) -> Optional[int]:
    """Days elapsed from ISO timestamp `first_seen` to `removed_at` (or `now`)."""
    if not isinstance(first_seen, str) or not first_seen.strip():
        return None
    from datetime import datetime, timezone
    try:
        start = datetime.fromisoformat(first_seen)
        has_removed = isinstance(removed_at, str) and bool(removed_at.strip())
        end = datetime.fromisoformat(removed_at) if has_removed else (now or datetime.now(timezone.utc))
        if start.tzinfo is None and end.tzinfo is not None:
            start = start.replace(tzinfo=end.tzinfo)
        elif start.tzinfo is not None and end.tzinfo is None:
            end = end.replace(tzinfo=start.tzinfo)
        return max(0, (end - start).days)
    except ValueError:
        return None


@dataclass
class CycleReport:
    started_at: str
    finished_at: str = ""
    feeds_checked: int = 0
    feeds_failed: int = 0
    candidates: int = 0
    rejected: int = 0
    verified: int = 0
    new: int = 0
    price_drops: int = 0
    price_increases: int = 0
    reactivated: int = 0
    removed: int = 0
    alerts_sent: int = 0
    errors: int = 0

    def summary(self) -> str:
        return (
            f"feeds {self.feeds_checked - self.feeds_failed}/{self.feeds_checked} ok, "
            f"candidates {self.candidates}, rejected {self.rejected}, verified {self.verified}, "
            f"new {self.new}, price drops {self.price_drops}, removed {self.removed}, "
            f"alerts {self.alerts_sent}, errors {self.errors}"
        )
