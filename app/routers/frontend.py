from fastapi import APIRouter, Depends, Request, Response, HTTPException
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from app.database import get_db
from app.models import NewsArticle


import re
import time
import logging
import httpx
import xml.etree.ElementTree as ET

logger = logging.getLogger(__name__)

_cached_trends = None
_cached_trends_time = 0
_cached_trend_links = None
_cached_trend_links_time = 0

# Fallback = real Google Trends US searches (Dec 3, 2026), used if the live feed is unreachable
BASELINE_TRENDS = [
    "ford escape bronco sport 704000 carbon monoxide recall",
    "jeep grand cherokee 261000 brake booster nhtsa probe",
    "us tech stocks bear market ai correction fed rates",
    "uncrustables shortage smuckers frozen snacks",
    "youtube tv price increase 7 dollar hike",
    "california winter storm el nino rain totals",
    "desean jackson bethune cookman football coach",
    "nidal hasan supreme court appeal army execution",
]
TRENDS_RSS_URL = "https://trends.google.com/trending/rss?geo=US"
MAX_TRENDS = 10

_JUNK_TREND_TOKENS = (
    "friendlies", "boxeo", "tahiti", "cook islands", "ban vs", "weather ", "live stream"
)


def _is_junk_trend(term: str) -> bool:
    t = (term or "").strip().lower()
    if not t:
        return True
    if " " not in t and len(t) < 4:
        return True
    return any(tok in t for tok in _JUNK_TREND_TOKENS)


def _traffic_value(text: str) -> int:
    """'200K+' -> 200000, '1M+' -> 1000000"""
    if not text:
        return 0
    t = text.replace("+", "").replace(",", "").strip().upper()
    mult = 1
    if t.endswith("K"):
        mult, t = 1_000, t[:-1]
    elif t.endswith("M"):
        mult, t = 1_000_000, t[:-1]
    try:
        return int(float(t) * mult)
    except ValueError:
        return 0


def get_live_trends():
    """Real-time US search trends from Google Trends (what people are actually searching), cached 1 hour."""
    global _cached_trends, _cached_trends_time
    if _cached_trends and (time.time() - _cached_trends_time < 3600):
        return _cached_trends

    # 1) Past-24-hours trends ranked by search volume (same data as trends.google.com/trending)
    try:
        import json
        inner = json.dumps([None, None, "US", 0, "en-US", 24, 1])
        payload = {"f.req": json.dumps([[["i0OFE", inner, None, "generic"]]])}
        with httpx.Client(timeout=5.0, follow_redirects=True) as client:
            resp = client.post("https://trends.google.com/_/TrendsUi/data/batchexecute", data=payload, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
                "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
            })
        if resp.status_code == 200:
            rows = None
            for line in resp.text.splitlines():
                if "wrb.fr" not in line:
                    continue
                try:
                    outer = json.loads(line)
                    if isinstance(outer, list) and outer and isinstance(outer[0], list) and len(outer[0]) > 2 and isinstance(outer[0][2], str):
                        parsed_inner = json.loads(outer[0][2])
                        if isinstance(parsed_inner, list) and len(parsed_inner) > 1 and isinstance(parsed_inner[1], list):
                            rows = parsed_inner[1]
                            break
                except Exception:
                    continue
            if rows:
                ranked = sorted(((r[0], r[6] or 0) for r in rows if r and r[0]), key=lambda x: x[1], reverse=True)
                trends = []
                for term, _ in ranked:
                    if not _is_junk_trend(term) and term.lower() not in [t.lower() for t in trends]:
                        trends.append(term)
                if trends:
                    _cached_trends = trends[:MAX_TRENDS]
                    _cached_trends_time = time.time()
                    return _cached_trends
    except Exception as e:
        logger.warning(f"Google Trends 24h fetch failed, trying RSS: {e}")

    # 2) Fallback: Google Trends RSS (recent trends)
    try:
        with httpx.Client(timeout=4.0, follow_redirects=True) as client:
            resp = client.get(TRENDS_RSS_URL, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
            })
        if resp.status_code == 200:
            root = ET.fromstring(resp.content)
            items = []
            for item in root.findall(".//item"):
                title = (item.findtext("title") or "").strip()
                traffic = ""
                for child in item:
                    if child.tag.endswith("approx_traffic"):
                        traffic = child.text or ""
                vol = _traffic_value(traffic)
                if title and vol >= 200 and not _is_junk_trend(title):
                    items.append((title, vol))
            items.sort(key=lambda x: x[1], reverse=True)
            trends = []
            for title, _ in items:
                if title.lower() not in [t.lower() for t in trends]:
                    trends.append(title)
            if trends:
                _cached_trends = trends[:MAX_TRENDS]
                _cached_trends_time = time.time()
                return _cached_trends
        else:
            logger.warning(f"Google Trends RSS returned {resp.status_code}")
    except Exception as e:
        logger.error(f"Error fetching Google Trends RSS: {e}")

    # Retry the live feed in 10 minutes instead of an hour
    _cached_trends = BASELINE_TRENDS
    _cached_trends_time = time.time() - 3000
    return _cached_trends


def build_trend_links(db: Session, trends=None):
    """Each trend links to our newest matching article (internal linking for SEO), else to site search."""
    global _cached_trend_links, _cached_trend_links_time
    if trends is None and _cached_trend_links and (time.time() - _cached_trend_links_time < 600):
        return _cached_trend_links
    from sqlalchemy import or_
    from sqlalchemy.orm import defer
    import urllib.parse
    links = []
    for term in (trends if trends is not None else get_live_trends()):
        article = None
        try:
            from sqlalchemy import and_
            # Every meaningful word of the search must appear in the title or keywords
            # ("barcelona - real madrid" matches "Barcelona vs Real Madrid")
            words = [w for w in re.findall(r"[\w']+", term.lower()) if len(w) > 2 and w not in ("vs", "the", "and")]
            if words:
                conds = [or_(NewsArticle.title.ilike(f"%{w}%"), NewsArticle.keywords.ilike(f"%{w}%")) for w in words]
                article = (db.query(NewsArticle).options(defer(NewsArticle.content)).filter(and_(*conds))
                           .order_by(NewsArticle.published_at.desc()).first())
        except Exception as e:
            logger.warning(f"Trend link lookup failed for '{term}': {e}")
        url = f"/article/{article.slug}" if article else f"/search?q={urllib.parse.quote(term)}"
        links.append({"term": term, "url": url, "has_article": bool(article),
                      "title": article.title if article else None})
    if trends is None:
        _cached_trend_links = links
        _cached_trend_links_time = time.time()
    return links



# ---------------------------------------------------------------------------------------------
# Article page helpers: server-side Markdown rendering and internal links (related / latest)
# ---------------------------------------------------------------------------------------------
_STOP = set("""the a an and or of to in on at for with from by as is are was were be been it its this that
these those after over into amid says said new news vs his her their they he she will can could would
about how why what who when where up out off more than not no just what's here""".split())


def render_markdown(md_text: str) -> str:
    """Article Markdown -> HTML on the server, so search engines see the full text without JavaScript."""
    try:
        import markdown as _md
    except Exception:
        return ""
    html_out = _md.markdown(md_text or "", extensions=["extra", "sane_lists", "nl2br"])
    # Defensive cleanup of anything executable that an AI-written article could contain
    html_out = re.sub(r"(?is)<(script|iframe|style|object|embed)[^>]*>.*?</\1>", "", html_out)
    html_out = re.sub(r"(?is)<(script|iframe|style|object|embed)[^>]*/?>", "", html_out)
    html_out = re.sub(r"""(?i)\son\w+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", "", html_out)
    html_out = re.sub(r'(?i)href\s*=\s*"\s*javascript:[^"]*"', 'href="#"', html_out)
    return html_out


def _words(text_value: str) -> set:
    return {w for w in re.findall(r"[a-z0-9']+", (text_value or "").lower()) if len(w) > 2 and w not in _STOP}


def related_and_latest(db: Session, article, n_related: int = 4, n_latest: int = 5):
    from sqlalchemy.orm import defer
    recent = (db.query(NewsArticle).options(defer(NewsArticle.content))
              .filter(NewsArticle.id != article.id)
              .order_by(NewsArticle.published_at.desc()).limit(45).all())
    me = _words(f"{article.title} {article.keywords or ''}")
    scored = []
    for a in recent:
        score = len(me & _words(f"{a.title} {a.keywords or ''}"))
        if score >= 2:
            scored.append((score, a))
    scored.sort(key=lambda x: x[0], reverse=True)
    related = [a for _, a in scored[:n_related]]
    taken = {a.id for a in related}
    latest = [a for a in recent if a.id not in taken][:n_latest]
    return related, latest

router = APIRouter(tags=["frontend"])

templates = Jinja2Templates(directory="app/templates")

def _get_adsense_client() -> str | None:
    import os
    from app.config import settings as _settings
    val = (os.getenv("ADSENSE_CLIENT") or getattr(_settings, "ADSENSE_CLIENT", "") or "").strip()
    return val or None

templates.env.globals["ADSENSE_CLIENT"] = _get_adsense_client()


@router.get("/ads.txt")
def ads_txt():
    """Authorized Digital Sellers file required by Google AdSense."""
    client = _get_adsense_client()
    if not client:
        raise HTTPException(status_code=404)
    pub = client.removeprefix("ca-")
    return Response(content=f"google.com, {pub}, DIRECT, f08c47fec0942fa0\n", media_type="text/plain",
                    headers={"Cache-Control": "public, max-age=86400"})

def _get_or_fetch_article_image(slug: str, db: Session):
    """Returns (image_bytes, media_type, fallback_url) from DB or on-demand upstream fetch."""
    from app.models import ArticleImage
    from app.services.images import _compress
    img = db.get(ArticleImage, slug)
    if img:
        return img.data, img.content_type, None
    article = db.query(NewsArticle).filter(NewsArticle.slug == slug).first()
    target_url = (article.image_url if article and article.image_url else None) or f"https://picsum.photos/seed/{slug}/1200/675"
    try:
        with httpx.Client(timeout=8.0, follow_redirects=True) as client:
            resp = client.get(target_url)
            if resp.status_code != 200 or not resp.headers.get("content-type", "").startswith("image/") or len(resp.content) < 2000:
                resp = client.get(f"https://picsum.photos/seed/{slug}/1200/675")
            if resp.status_code == 200 and len(resp.content) >= 2000:
                data = _compress(resp.content)
                try:
                    db.add(ArticleImage(slug=slug, data=data, content_type="image/jpeg"))
                    db.commit()
                except Exception:
                    db.rollback()
                return data, "image/jpeg", None
    except Exception as e:
        logger.warning(f"On-demand image fetch failed for {slug}: {e}")
    return None, None, target_url


@router.get("/img/{slug}.jpg")
def article_image(slug: str, db: Session = Depends(get_db)):
    """Serves the stored cover image; if not yet cached, fetches & caches a unique 1200x675 image on-demand."""
    from fastapi.responses import RedirectResponse
    data, media_type, fallback_url = _get_or_fetch_article_image(slug, db)
    if data:
        return Response(content=data, media_type=media_type,
                        headers={"Cache-Control": "public, max-age=2592000, immutable"})
    return RedirectResponse(fallback_url, status_code=302,
                            headers={"Cache-Control": "public, max-age=300"})


@router.get("/social-img/{slug}.jpg")
def social_article_image(slug: str, db: Session = Depends(get_db)):
    """Serves the branded 'BREAKING | THEUSCHRONICLE.COM' image for X/RSS social sharing."""
    from fastapi.responses import RedirectResponse
    from app.services.images import add_social_banner
    data, _, fallback_url = _get_or_fetch_article_image(slug, db)
    if data:
        branded = add_social_banner(data)
        return Response(content=branded, media_type="image/jpeg",
                        headers={"Cache-Control": "public, max-age=86400"})
    return RedirectResponse(fallback_url, status_code=302,
                            headers={"Cache-Control": "public, max-age=300"})


@router.get("/")
def read_index(request: Request, db: Session = Depends(get_db)):
    """
    Renders the beautiful high-CTR frontend homepage.
    Fetches the latest AI-generated news articles from the database.
    """
    # Fetch latest standard articles
    latest_articles = db.query(NewsArticle).filter(NewsArticle.is_bizarre == False).order_by(NewsArticle.published_at.desc()).limit(12).all()
    
    # Fetch breaking news
    breaking_articles = db.query(NewsArticle).filter(NewsArticle.is_breaking == True).order_by(NewsArticle.published_at.desc()).limit(3).all()
    
    # Fetch bizarre / ultra-interesting news
    bizarre_articles = db.query(NewsArticle).order_by(NewsArticle.published_at.desc()).limit(8).all()
    # Get sidebar specific world articles
    world_conditions = [NewsArticle.content.ilike(f"%{kw}%") for kw in ["world", "global", "international", "nation", "europe", "asia", "middle east", "un", "war", "earthquake", "tsunami", "summit", "crisis"]]
    world_conditions.extend([NewsArticle.title.ilike(f"%{kw}%") for kw in ["world", "global", "international", "nation", "europe", "asia", "middle east", "un", "war", "earthquake", "tsunami", "summit", "crisis"]])
    from sqlalchemy import or_
    world_articles = db.query(NewsArticle).filter(or_(*world_conditions)).order_by(NewsArticle.published_at.desc()).limit(5).all()
    
    return templates.TemplateResponse(
        request,
        "index.html", 
        {
            "articles": latest_articles,
            "breaking": breaking_articles,
            "bizarre": bizarre_articles,
            "world_articles": world_articles,
            "category": None,
            "live_trends": get_live_trends(), "trend_links": build_trend_links(db)
        }
    )

@router.get("/category/{slug}")
def read_category(request: Request, slug: str, db: Session = Depends(get_db)):
    """
    Renders category-specific news by doing simple keyword matching.
    """
    slug_lower = slug.lower()
    
    keyword_map = {
        "ai": ["artificial intelligence", "chatgpt", "openai", "machine learning"],
        "politics": ["politic", "election", "president", "biden", "trump", "senate", "congress", "white house"],
        "tabloids": ["scandal", "hollywood", "celebrity", "gossip", "kardashian", "taylor swift"],
        "tech": ["tech", "apple", "google", "cyber", "elon musk", "software", "startup"],
        "astrology": ["astrology", "zodiac", "horoscope", "retrograde", "tarot", "horoscopes", "zodiac sign", "aries", "taurus", "leo", "virgo", "libra", "scorpio", "sagittarius", "capricorn", "aquarius", "pisces"],
        "sports": ["sport", "nba", "nfl", "basketball", "football", "baseball", "soccer", "lakers", "lebron", "messi", "ronaldo", "athlete", "championship", "coach"],
        "world": ["world", "global", "international", "nation", "europe", "asia", "middle east", "un", "war", "earthquake", "tsunami", "summit", "crisis"]
    }
    
    keywords = keyword_map.get(slug_lower, [slug_lower])
    
    # Create an OR condition for all keywords in the list
    from sqlalchemy import or_
    conditions = []
    for kw in keywords:
        conditions.append(NewsArticle.content.ilike(f"%{kw}%"))
        conditions.append(NewsArticle.title.ilike(f"%{kw}%"))
        
    query = db.query(NewsArticle).filter(or_(*conditions))
    
    latest_articles = query.filter(NewsArticle.is_bizarre == False).order_by(NewsArticle.published_at.desc()).limit(12).all()
    breaking_articles = query.filter(NewsArticle.is_breaking == True).order_by(NewsArticle.published_at.desc()).limit(3).all()
    bizarre_articles = query.filter(NewsArticle.is_bizarre == True).order_by(NewsArticle.published_at.desc()).limit(4).all()
    
    # Get sidebar specific world articles
    world_conditions = [NewsArticle.content.ilike(f"%{kw}%") for kw in ["world", "global", "international", "nation", "europe", "asia", "middle east", "un", "war", "earthquake", "tsunami", "summit", "crisis"]]
    world_conditions.extend([NewsArticle.title.ilike(f"%{kw}%") for kw in ["world", "global", "international", "nation", "europe", "asia", "middle east", "un", "war", "earthquake", "tsunami", "summit", "crisis"]])
    from sqlalchemy import or_
    world_articles = db.query(NewsArticle).filter(or_(*world_conditions)).order_by(NewsArticle.published_at.desc()).limit(5).all()
    
    return templates.TemplateResponse(
        request,
        "index.html", 
        {
            "articles": latest_articles,
            "breaking": breaking_articles,
            "bizarre": bizarre_articles,
            "world_articles": world_articles,
            "category": slug_lower,
            "live_trends": get_live_trends(), "trend_links": build_trend_links(db)
        }
    )

@router.get("/search")
def search_articles(request: Request, q: str = "", db: Session = Depends(get_db)):
    """
    Renders search results across all articles matching the query with smart fuzzy tag matching.
    """
    query = db.query(NewsArticle)
    
    if q.strip():
        search_term = q.strip()
        import re
        from sqlalchemy import or_
        
        # Split camelCase or hashtags (e.g. Trump2026 -> Trump, DOJInvestigation -> DOJ, Investigation)
        sub_terms = [w for w in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\W|$)", search_term) if len(w) > 2 and not w.isdigit()]
        
        filters = [
            NewsArticle.content.ilike(f"%{search_term}%"),
            NewsArticle.title.ilike(f"%{search_term}%")
        ]
        for st in sub_terms:
            filters.append(NewsArticle.title.ilike(f"%{st}%"))
            filters.append(NewsArticle.content.ilike(f"%{st}%"))
            
        query = query.filter(or_(*filters))
    
    latest_articles = query.filter(NewsArticle.is_bizarre == False).order_by(NewsArticle.published_at.desc()).limit(20).all()
    breaking_articles = query.filter(NewsArticle.is_breaking == True).order_by(NewsArticle.published_at.desc()).limit(3).all()
    bizarre_articles = query.filter(NewsArticle.is_bizarre == True).order_by(NewsArticle.published_at.desc()).limit(10).all()
    
    # Get sidebar specific world articles
    world_conditions = [NewsArticle.content.ilike(f"%{kw}%") for kw in ["world", "global", "international", "nation", "europe", "asia", "middle east", "un", "war", "earthquake", "tsunami", "summit", "crisis"]]
    world_conditions.extend([NewsArticle.title.ilike(f"%{kw}%") for kw in ["world", "global", "international", "nation", "europe", "asia", "middle east", "un", "war", "earthquake", "tsunami", "summit", "crisis"]])
    from sqlalchemy import or_
    world_articles = db.query(NewsArticle).filter(or_(*world_conditions)).order_by(NewsArticle.published_at.desc()).limit(5).all()
    
    return templates.TemplateResponse(
        request,
        "index.html", 
        {
            "articles": latest_articles,
            "breaking": breaking_articles,
            "bizarre": bizarre_articles,
            "world_articles": world_articles,
            "category": None,
            "live_trends": get_live_trends(), "trend_links": build_trend_links(db),
            "search_query": q
        }
    )

@router.get("/article/{slug}")
def read_article(request: Request, slug: str, db: Session = Depends(get_db)):
    """
    Renders the SEO-optimized article detail view.
    """
    from app.removed import REMOVED_SLUGS
    if slug in REMOVED_SLUGS:
        return Response(content="<h1>410 Gone</h1><p>This article has been permanently removed.</p>"
                                "<p><a href='/'>Back to The American Chronicle</a></p>",
                        status_code=410, media_type="text/html")
    article = db.query(NewsArticle).filter(NewsArticle.slug == slug).first()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")

    faq_items = []
    parts = re.split(r"##\s+Frequently Asked Questions", article.content or "", flags=re.I)
    if len(parts) > 1:
        pattern = r"(?:^|\n)(?:###\s+|\*\*)([^\n*?]+\?)(?:\*\*)?[ \t]*\n+([^\n#]+)"
        source_text = parts[-1]
    else:
        pattern = r"###\s+([^\n?]+\?)\s*\n+([^\n#]+)"
        source_text = article.content or ""
    for m in re.finditer(pattern, source_text):
        q_text = m.group(1).strip()
        a_text = re.sub(r"[*_`]", "", m.group(2).strip())
        if q_text and a_text:
            faq_items.append({"q": q_text, "a": a_text})

    related, latest = related_and_latest(db, article)
    return templates.TemplateResponse(
        request,
        "article.html", 
        {
            "article": article,
            "content_html": render_markdown(article.content),
            "faq_items": faq_items[:5],
            "related": related,
            "latest": latest,
            "live_trends": get_live_trends(), "trend_links": build_trend_links(db)
        }
    )

@router.get("/play")
def play_game(request: Request):
    """
    Renders the custom HTML5 Canvas Agar.io style game.
    """
    return templates.TemplateResponse(request, "game_agar.html")

@router.get("/about")
def read_about(request: Request):
    return templates.TemplateResponse(request, "about.html")


@router.get("/contact")
def read_contact(request: Request):
    return templates.TemplateResponse(request, "contact.html")


from app.services.indexnow import INDEXNOW_KEY as _INDEXNOW_KEY


@router.get(f"/{_INDEXNOW_KEY}.txt")
def indexnow_key():
    return Response(content=_INDEXNOW_KEY, media_type="text/plain")


@router.get("/legal")
def read_legal(request: Request):
    """
    Renders the dedicated legal disclaimer and takedown policy page.
    """
    return templates.TemplateResponse(request, "legal.html")

@router.post("/api/reactions/{article_id}/{reaction_type}")
def add_reaction(article_id: int, reaction_type: str, db: Session = Depends(get_db)):
    article = db.query(NewsArticle).filter(NewsArticle.id == article_id).first()
    if not article:
        raise HTTPException(status_code=404, detail="Article not found")
        
    if reaction_type == "shock":
        article.reaction_shock = (article.reaction_shock or 0) + 1
        new_count = article.reaction_shock
    elif reaction_type == "fire":
        article.reaction_fire = (article.reaction_fire or 0) + 1
        new_count = article.reaction_fire
    elif reaction_type == "clown":
        article.reaction_clown = (article.reaction_clown or 0) + 1
        new_count = article.reaction_clown
    else:
        raise HTTPException(status_code=400, detail="Invalid reaction type")
        
    db.commit()
    return {"success": True, "new_count": new_count, "reaction_type": reaction_type}

@router.get("/api/latest-breaking")
def get_latest_breaking(db: Session = Depends(get_db)):
    """
    Returns the most recent breaking news article for browser push notifications.
    """
    latest = db.query(NewsArticle).filter(NewsArticle.is_breaking == True).order_by(NewsArticle.id.desc()).first()
    if latest:
        return {"id": latest.id, "title": latest.title, "slug": latest.slug}
    return {"id": 0}


@router.get("/feed.xml")
def generate_rss_feed(request: Request, db: Session = Depends(get_db)):
    """
    Generates a standard RSS 2.0 feed required for Google News Publisher Center approval.
    """
    is_google = "google" in (request.headers.get("user-agent") or "").lower()
    articles = db.query(NewsArticle).order_by(NewsArticle.published_at.desc()).limit(50).all()
    
    base_url = "https://theuschronicle.com"
    
    from email.utils import format_datetime
    from datetime import datetime, timezone
    
    xml_content = '<?xml version="1.0" encoding="UTF-8" ?>\n'
    xml_content += '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">\n'
    xml_content += '  <channel>\n'
    xml_content += '    <title>The American Chronicle</title>\n'
    xml_content += f'    <link>{base_url}</link>\n'
    xml_content += '    <description>The premier digital destination for uncensored, high-impact journalism in the United States.</description>\n'
    xml_content += '    <language>en-us</language>\n'
    xml_content += f'    <atom:link href="{base_url}/feed.xml" rel="self" type="application/rss+xml" />\n'
    xml_content += '    <atom:link href="https://pubsubhubbub.appspot.com/" rel="hub" />\n'
    
    for article in articles:
        pub_date = article.published_at if article.published_at else datetime.now(timezone.utc)
        rfc2822_date = format_datetime(pub_date)
        
        raw_title = article.title or ""
        if not is_google and "theuschronicle" not in raw_title.lower():
            raw_title = f"{raw_title} — TheUSChronicle .com"
        safe_title = raw_title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        safe_desc = (article.seo_description or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        article_link = f"{base_url}/article/{article.slug}"
        if not is_google:
            article_link += "?utm_source=social_rss&amp;utm_medium=social&amp;utm_campaign=auto_feed"

        xml_content += '    <item>\n'
        xml_content += f'      <title>{safe_title}</title>\n'
        xml_content += f'      <link>{article_link}</link>\n'
        xml_content += f'      <guid isPermaLink="true">{base_url}/article/{article.slug}</guid>\n'
        xml_content += f'      <pubDate>{rfc2822_date}</pubDate>\n'
        xml_content += f'      <description>{safe_desc}</description>\n'
        
        image = f"{base_url}/img/{article.slug}.jpg" if is_google else f"{base_url}/social-img/{article.slug}.jpg"
        xml_content += f'      <media:content url="{image}" medium="image" />\n'
        
        # Add RSS categories for dlvr.it auto-hashtagging and Google News / Bing categorization
        if article.keywords:
            raw_kws = [k.strip() for k in article.keywords.split(",") if k.strip()]
            for kw in raw_kws[:3]:
                safe_kw = kw.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                xml_content += f'      <category>{safe_kw}</category>\n'
        else:
            xml_content += '      <category>Breaking News</category>\n'
            xml_content += '      <category>US News</category>\n'
        xml_content += '    </item>\n'
        
    xml_content += '  </channel>\n'
    xml_content += '</rss>'
    
    return Response(content=xml_content, media_type="application/rss+xml")

@router.get("/sitemap.xml")
def generate_sitemap(db: Session = Depends(get_db)):
    """
    Generates a dynamic XML sitemap for SEO / Google News discovery.
    """
    # Fetch all articles, ordered by newest first
    articles = db.query(NewsArticle).order_by(NewsArticle.published_at.desc()).all()
    
    # Base URL of the application
    base_url = "https://theuschronicle.com"
    
    # Start XML
    xml_content = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml_content += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">\n'
    
    # Add Homepage
    xml_content += '  <url>\n'
    xml_content += f'    <loc>{base_url}/</loc>\n'
    xml_content += '    <changefreq>always</changefreq>\n'
    xml_content += '    <priority>1.0</priority>\n'
    xml_content += '  </url>\n'
    
    # Add static pages
    for page in ("about", "contact", "legal"):
        xml_content += f'  <url>\n    <loc>{base_url}/{page}</loc>\n    <changefreq>monthly</changefreq>\n    <priority>0.3</priority>\n  </url>\n'

    # Add Categories
    categories = ["ai", "politics", "tabloids", "tech", "astrology", "sports", "world"]
    for cat in categories:
        xml_content += '  <url>\n'
        xml_content += f'    <loc>{base_url}/category/{cat}</loc>\n'
        xml_content += '    <changefreq>hourly</changefreq>\n'
        xml_content += '    <priority>0.8</priority>\n'
        xml_content += '  </url>\n'
    
    # Add Articles
    for article in articles:
        pub_date = article.published_at.strftime("%Y-%m-%dT%H:%M:%S+00:00") if article.published_at else "2026-01-01T00:00:00+00:00"
        safe_title = (article.title or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        xml_content += '  <url>\n'
        xml_content += f'    <loc>{base_url}/article/{article.slug}</loc>\n'
        xml_content += f'    <lastmod>{pub_date}</lastmod>\n'
        xml_content += '    <changefreq>daily</changefreq>\n'
        xml_content += '    <priority>0.9</priority>\n'
        xml_content += '    <image:image>\n'
        xml_content += f'      <image:loc>{base_url}/img/{article.slug}.jpg</image:loc>\n'
        xml_content += f'      <image:title>{safe_title}</image:title>\n'
        xml_content += '    </image:image>\n'
        xml_content += '  </url>\n'
        
    xml_content += '</urlset>'
    
    return Response(content=xml_content, media_type="application/xml")


@router.get("/news-sitemap.xml")
def generate_news_sitemap(db: Session = Depends(get_db)):
    """
    Google News-specific XML sitemap (<news:news>) for rapid Google News & Top Stories indexing.
    """
    articles = db.query(NewsArticle).order_by(NewsArticle.published_at.desc()).limit(100).all()
    base_url = "https://theuschronicle.com"
    xml_content = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml_content += (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9" '
        'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">\n'
    )
    for article in articles:
        pub_date = article.published_at.strftime("%Y-%m-%dT%H:%M:%S+00:00") if article.published_at else "2026-11-11T00:00:00+00:00"
        safe_title = (article.title or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        safe_kw = (article.keywords or "US news, breaking news").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        xml_content += '  <url>\n'
        xml_content += f'    <loc>{base_url}/article/{article.slug}</loc>\n'
        xml_content += '    <news:news>\n'
        xml_content += '      <news:publication>\n'
        xml_content += '        <news:name>The American Chronicle</news:name>\n'
        xml_content += '        <news:language>en</news:language>\n'
        xml_content += '      </news:publication>\n'
        xml_content += f'      <news:publication_date>{pub_date}</news:publication_date>\n'
        xml_content += f'      <news:title>{safe_title}</news:title>\n'
        xml_content += f'      <news:keywords>{safe_kw}</news:keywords>\n'
        xml_content += '    </news:news>\n'
        xml_content += '    <image:image>\n'
        xml_content += f'      <image:loc>{base_url}/img/{article.slug}.jpg</image:loc>\n'
        xml_content += '    </image:image>\n'
        xml_content += '  </url>\n'
    xml_content += '</urlset>'
    return Response(content=xml_content, media_type="application/xml")


@router.get("/sitemap_index.xml")
def generate_sitemap_index():
    """
    Sitemap Index pointing to both sitemap.xml and news-sitemap.xml for Google Search Console.
    """
    from datetime import datetime, timezone
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    xml_content = f"""<?xml version="1.0" encoding="UTF-8"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap>
    <loc>https://theuschronicle.com/sitemap.xml</loc>
    <lastmod>{now_iso}</lastmod>
  </sitemap>
  <sitemap>
    <loc>https://theuschronicle.com/news-sitemap.xml</loc>
    <lastmod>{now_iso}</lastmod>
  </sitemap>
</sitemapindex>"""
    return Response(content=xml_content, media_type="application/xml")


@router.get("/admin/traffic")
def traffic_dashboard(request: Request, key: str = "", hours: int = 24, db: Session = Depends(get_db)):
    """Private live traffic source & referrer dashboard protected by AUTOMATION_API_KEY."""
    import hmac
    from app.config import settings
    from app.services.traffic import get_traffic_summary

    expected = settings.AUTOMATION_API_KEY or ""
    if not expected or not hmac.compare_digest(key or "", expected):
        raise HTTPException(status_code=401, detail="Yetkisiz erişim. Geçerli bir ?key= parametresi gerekir.")

    stats = get_traffic_summary(db, hours=hours)
    resp = templates.TemplateResponse(
        request,
        "traffic_dashboard.html",
        {"stats": stats, "api_key": key, "hours": stats["hours"]},
    )
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@router.get("/api/traffic/stats")
def traffic_stats_api(request: Request, key: str = "", hours: int = 24, db: Session = Depends(get_db)):
    """Private JSON summary of incoming traffic sources."""
    import hmac
    from app.config import settings
    from app.services.traffic import get_traffic_summary

    provided = key or request.headers.get("x-api-key") or ""
    expected = settings.AUTOMATION_API_KEY or ""
    if not expected or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Yetkisiz erişim.")

    return get_traffic_summary(db, hours=hours)


@router.get("/robots.txt")
def get_robots_txt():
    """
    Returns standard robots.txt directing search engines to sitemap.xml and news-sitemap.xml
    """
    robots_content = """User-agent: *
Allow: /
Disallow: /admin/

Sitemap: https://theuschronicle.com/sitemap.xml
Sitemap: https://theuschronicle.com/news-sitemap.xml
"""
    return Response(content=robots_content, media_type="text/plain")


@router.get("/BingSiteAuth.xml")
def get_bing_site_auth():
    """
    Bing Webmaster Tools XML verification endpoint.
    """
    xml_content = """<?xml version="1.0"?>
<users>
	<user>E3FF624E8656F98CFABD1F92D1AD5FF5</user>
</users>"""
    return Response(content=xml_content, media_type="application/xml")
