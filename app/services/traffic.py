"""
Server-side, privacy-friendly traffic source & referrer attribution service.
Records non-sensitive visit metadata (no IP addresses, no cookies) so site owners can see
exactly which platforms (Google Search, Google Discover/News, X, Bing, Flipboard, Direct, etc.)
bring visitors—even when ad-blockers hide visitors from Google Analytics.
"""
import logging
import re
import time
import urllib.parse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import TrafficVisit

logger = logging.getLogger(__name__)

KEEP_DAYS = 14
_last_prune_ts = 0.0

_SKIP_PREFIXES = (
    "/static/",
    "/img/",
    "/social-img/",
    "/api/",
    "/admin/",
    "/favicon",
    "/robots.txt",
    "/feed.xml",
    "/sitemap",
    "/BingSiteAuth.xml",
)

_OWN_HOSTS = ("theuschronicle.com", "www.theuschronicle.com", "localhost", "127.0.0.1")

_BOT_PATTERNS = [
    ("Googlebot", re.compile(r"googlebot|google-inspectiontool|adsbot-google|mediapartners-google", re.I)),
    ("Google-Other", re.compile(r"googleother|google-extended|feedfetcher-google", re.I)),
    ("Bingbot", re.compile(r"bingbot|msnbot|adidxbot", re.I)),
    ("Applebot", re.compile(r"applebot", re.I)),
    ("YandexBot", re.compile(r"yandex", re.I)),
    ("DuckDuckBot", re.compile(r"duckduckbot", re.I)),
    ("Meta/Facebook", re.compile(r"facebookexternalhit|meta-externalagent|facebot", re.I)),
    ("X/Twitterbot", re.compile(r"twitterbot", re.I)),
    ("dlvr.it", re.compile(r"dlvr\.it", re.I)),
    ("Flipboard", re.compile(r"flipboard", re.I)),
    ("Ahrefs/SEO", re.compile(r"ahrefsbot|semrushbot|mj12bot|dotbot|petalbot|bytespider|gptbot|claudebot|oai-searchbot|perplexitybot", re.I)),
    ("Health/Script", re.compile(r"render/|uptimerobot|pingdom|curl/|python-httpx|python-requests|go-http-client|wget/|headlesschrome", re.I)),
    ("Other Bot", re.compile(r"bot\b|crawler|spider|slurp|scraper|archiver|lighthouse", re.I)),
]

_MOBILE_RE = re.compile(r"mobile|android|iphone|ipad|ipod|blackberry|opera mini|iemobile", re.I)


def should_track_path(path: str) -> bool:
    """Only track real content HTML routes, never static assets, feeds, or admin/API endpoints."""
    if not path:
        return False
    if path.endswith(".txt") or path.endswith(".xml") or path.endswith(".ico") or path.endswith(".jpg") or path.endswith(".png") or path.endswith(".css") or path.endswith(".js"):
        return False
    for prefix in _SKIP_PREFIXES:
        if path.startswith(prefix):
            return False
    return True


def detect_bot(user_agent: str) -> tuple[bool, Optional[str]]:
    ua = (user_agent or "").strip()
    if not ua:
        return True, "Empty UA"
    for name, pattern in _BOT_PATTERNS:
        if pattern.search(ua):
            return True, name
    return False, None


def detect_device(user_agent: str, is_bot: bool) -> str:
    if is_bot:
        return "Bot"
    return "Mobile" if _MOBILE_RE.search(user_agent or "") else "Desktop"


def extract_country(headers) -> str:
    """Reads country code from CDN/proxy headers if present, else infers region hint from Accept-Language."""
    for h in ("cf-ipcountry", "x-country-code", "x-vercel-ip-country", "cloudfront-viewer-country", "fly-client-country"):
        val = (headers.get(h) or "").strip().upper()
        if val and val not in ("XX", "T1", "UNKNOWN"):
            return val[:12]
    accept_lang = (headers.get("accept-language") or "").strip()
    if accept_lang:
        primary = accept_lang.split(",")[0].split(";")[0].strip()
        m = re.match(r"^[a-z]{2,3}[-_]([A-Za-z]{2})$", primary)
        if m:
            return f"{m.group(1).upper()} (Dil)"
        if len(primary) >= 2:
            return f"{primary[:2].upper()} (Dil)"
    return "Bilinmiyor"


def classify_source(referer: str, utm_source: str, utm_medium: str) -> tuple[str, str]:
    """
    Classifies incoming visit into a clear Turkish channel label + normalized referer_host.
    Returns (channel, referer_host).
    """
    ref = (referer or "").strip()
    us = (utm_source or "").strip().lower()
    um = (utm_medium or "").strip().lower()

    ref_host = ""
    if ref:
        low_ref = ref.lower()
        if low_ref.startswith("android-app://"):
            pkg = low_ref[len("android-app://"):].split("/")[0]
            ref_host = pkg
            if "googlequicksearchbox" in pkg or "googlenews" in pkg or "magazines" in pkg:
                return "Google Discover / News", pkg
            if "twitter" in pkg:
                return "X (Twitter)", pkg
            if "facebook" in pkg or "instagram" in pkg:
                return "Facebook / Instagram", pkg
            if "reddit" in pkg:
                return "Reddit", pkg
            if "flipboard" in pkg:
                return "Flipboard", pkg
        else:
            try:
                parsed = urllib.parse.urlparse(ref)
                ref_host = (parsed.hostname or "").lower()
            except Exception:
                ref_host = ""

    # 1. Explicit UTM tags take priority (so X/RSS/Flipboard clicks never fall into Direct)
    if us:
        if us in ("x", "twitter"):
            return "X (Twitter)", ref_host or "x.com"
        if us in ("social_rss", "dlvrit", "dlvr.it", "rss") or um == "rss":
            return "X / Sosyal RSS", ref_host or "feed.xml"
        if "flipboard" in us:
            return "Flipboard", ref_host or "flipboard.com"
        if "google_news" in us or "discover" in us:
            return "Google Discover / News", ref_host or "news.google.com"
        if us in ("google", "google_search"):
            return "Google Arama", ref_host or "google.com"
        if us in ("bing", "yahoo", "duckduckgo"):
            return "Bing / Yahoo / DuckDuckGo", ref_host or f"{us}.com"
        if us in ("facebook", "fb", "instagram", "ig", "threads", "linkedin"):
            return "Facebook / Instagram", ref_host or f"{us}.com"
        if "reddit" in us:
            return "Reddit", ref_host or "reddit.com"
        return f"Kampanya ({us[:24]})", ref_host or us

    # 2. HTTP Referer classification
    if ref_host:
        if any(ref_host == own or ref_host.endswith("." + own) for own in _OWN_HOSTS):
            return "Site İçi Geçiş", ref_host
        if ref_host in ("news.google.com", "discover.google.com") or "googleapis.com" in ref_host:
            return "Google Discover / News", ref_host
        if "google." in ref_host:
            return "Google Arama", ref_host
        if ref_host == "t.co" or ref_host.endswith(".t.co") or "twitter.com" in ref_host or ref_host == "x.com" or ref_host.endswith(".x.com"):
            return "X (Twitter)", ref_host
        if any(k in ref_host for k in ("bing.com", "yahoo.com", "duckduckgo.com", "ecosia.org", "yandex.", "search.brave.com", "startpage.com")):
            return "Bing / Yahoo / DuckDuckGo", ref_host
        if "flipboard.com" in ref_host:
            return "Flipboard", ref_host
        if any(k in ref_host for k in ("facebook.com", "fb.com", "instagram.com", "threads.net", "linkedin.com", "lnkd.in")):
            return "Facebook / Instagram", ref_host
        if "reddit.com" in ref_host or "redd.it" in ref_host:
            return "Reddit", ref_host
        if "dlvr.it" in ref_host:
            return "X / Sosyal RSS", ref_host
        return "Diğer Yönlendirme", ref_host

    return "Doğrudan (Direct)", ""


def _prune_if_needed(db: Session):
    global _last_prune_ts
    now = time.time()
    if now - _last_prune_ts < 6 * 3600:
        return
    _last_prune_ts = now
    try:
        cutoff = datetime.now(timezone.utc) - timedelta(days=KEEP_DAYS)
        deleted = db.query(TrafficVisit).filter(TrafficVisit.visited_at < cutoff).delete(synchronize_session=False)
        if deleted:
            db.commit()
            logger.info(f"Pruned {deleted} traffic_visits older than {KEEP_DAYS} days.")
    except Exception as e:
        db.rollback()
        logger.warning(f"Traffic pruning failed: {e}")


def record_visit_sync(
    path: str,
    referer: str,
    user_agent: str,
    utm_source: str,
    utm_medium: str,
    country: str,
):
    """Persists one visit row safely in the background; never raises to callers."""
    db = SessionLocal()
    try:
        is_bot, bot_name = detect_bot(user_agent)
        device = detect_device(user_agent, is_bot)
        channel, ref_host = classify_source(referer, utm_source, utm_medium)
        visit = TrafficVisit(
            visited_at=datetime.now(timezone.utc),
            path=(path or "/")[:300],
            channel=channel[:64],
            referer_host=(ref_host or None)[:200] if ref_host else None,
            referer_url=(referer[:300] if referer else None),
            utm_source=(utm_source[:100] if utm_source else None),
            utm_medium=(utm_medium[:100] if utm_medium else None),
            country=(country[:32] if country else None),
            device=device,
            is_bot=is_bot,
            bot_name=(bot_name[:64] if bot_name else None),
        )
        db.add(visit)
        db.commit()
        _prune_if_needed(db)
    except Exception as e:
        db.rollback()
        logger.warning(f"Traffic visit log skipped: {e}")
    finally:
        db.close()


def get_traffic_summary(db: Session, hours: int = 24) -> dict:
    """Aggregates traffic sources, top referrers, top articles, devices, regions, and bot crawls."""
    hours = max(1, min(hours, KEEP_DAYS * 24))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    rows = (
        db.query(TrafficVisit)
        .filter(TrafficVisit.visited_at >= cutoff)
        .order_by(TrafficVisit.visited_at.desc())
        .limit(10000)
        .all()
    )

    human_rows = [r for r in rows if not r.is_bot]
    bot_rows = [r for r in rows if r.is_bot]
    external_rows = [r for r in human_rows if r.channel != "Site İçi Geçiş"]

    ext_channel_counts = Counter(r.channel for r in external_rows)
    total_ext = len(external_rows) or 1
    channels = [
        {"channel": ch, "count": cnt, "pct": round(cnt * 100.0 / total_ext, 1)}
        for ch, cnt in ext_channel_counts.most_common()
    ]

    ref_counts = Counter(
        (r.referer_host, r.channel)
        for r in external_rows
        if r.referer_host
    )
    top_referers = [
        {"host": host, "channel": ch, "count": cnt}
        for (host, ch), cnt in ref_counts.most_common(15)
    ]

    utm_counts = Counter(
        (r.utm_source or "-", r.utm_medium or "-")
        for r in human_rows
        if r.utm_source or r.utm_medium
    )
    top_utms = [
        {"utm_source": us, "utm_medium": um, "count": cnt}
        for (us, um), cnt in utm_counts.most_common(10)
    ]

    page_counts = Counter(r.path for r in human_rows)
    page_channels = defaultdict(Counter)
    for r in human_rows:
        page_channels[r.path][r.channel] += 1
    top_pages = []
    for path, cnt in page_counts.most_common(15):
        top_ch = page_channels[path].most_common(1)[0][0] if page_channels[path] else "Doğrudan (Direct)"
        top_pages.append({"path": path, "views": cnt, "top_channel": top_ch})

    device_counts = Counter(r.device for r in human_rows)
    country_counts = Counter(r.country or "Bilinmiyor" for r in human_rows)
    bot_counts = Counter(r.bot_name or "Other Bot" for r in bot_rows)

    recent_visits = []
    for r in human_rows[:40]:
        dt = r.visited_at
        if dt and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        # Display in Turkey time (UTC+3) for the user's convenience
        tr_time = (dt + timedelta(hours=3)).strftime("%d.%m %H:%M:%S") if dt else "-"
        detail = r.referer_host or (f"utm:{r.utm_source}" if r.utm_source else "Doğrudan giriş")
        recent_visits.append({
            "time_tr": tr_time,
            "channel": r.channel,
            "source_detail": detail,
            "path": r.path,
            "device": r.device,
            "country": r.country or "Bilinmiyor",
        })

    top_channel_name = channels[0]["channel"] if channels else "Henüz veri yok"
    return {
        "hours": hours,
        "total_human_views": len(human_rows),
        "external_landings": len(external_rows),
        "internal_views": len(human_rows) - len(external_rows),
        "total_bot_hits": len(bot_rows),
        "top_channel": top_channel_name,
        "channels": channels,
        "top_referers": top_referers,
        "top_utms": top_utms,
        "top_pages": top_pages,
        "devices": {"Mobile": device_counts.get("Mobile", 0), "Desktop": device_counts.get("Desktop", 0)},
        "countries": [{"country": c, "count": n} for c, n in country_counts.most_common(10)],
        "bots": [{"bot_name": b, "count": n} for b, n in bot_counts.most_common(10)],
        "recent_visits": recent_visits,
    }
