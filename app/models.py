from sqlalchemy import Column, Integer, String, Text, DateTime, Boolean, LargeBinary
from sqlalchemy.sql import func
from app.database import Base

class NewsArticle(Base):
    __tablename__ = "news_articles"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String, nullable=False)
    slug = Column(String, unique=True, index=True, nullable=False)
    content = Column(Text, nullable=False)
    original_url = Column(String, unique=True, index=True, nullable=False)
    seo_description = Column(String, nullable=True)
    is_bizarre = Column(Boolean, default=False)
    is_breaking = Column(Boolean, default=False)
    published_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    
    reaction_shock = Column(Integer, default=0)
    reaction_fire = Column(Integer, default=0)
    reaction_clown = Column(Integer, default=0)
    
    image_url = Column(String, nullable=True)
    keywords = Column(String, nullable=True)


class AppState(Base):
    """Small key/value store so timers survive restarts (e.g. Gemini pacing and quota cooldown)."""
    __tablename__ = "app_state"

    key = Column(String, primary_key=True)
    value = Column(String, nullable=True)


class ArticleImage(Base):
    """Cover images generated once on the server and served from our own domain (/img/<slug>.jpg)."""
    __tablename__ = "article_images"

    slug = Column(String, primary_key=True)
    data = Column(LargeBinary, nullable=False)
    content_type = Column(String, nullable=False, default="image/jpeg")
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class TrafficVisit(Base):
    """Lightweight privacy-friendly traffic source & crawler log (pruned after 14 days)."""
    __tablename__ = "traffic_visits"

    id = Column(Integer, primary_key=True, index=True)
    visited_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    path = Column(String(300), nullable=False, index=True)
    channel = Column(String(64), nullable=False, index=True)
    referer_host = Column(String(200), nullable=True, index=True)
    referer_url = Column(String(300), nullable=True)
    utm_source = Column(String(100), nullable=True)
    utm_medium = Column(String(100), nullable=True)
    country = Column(String(32), nullable=True)
    device = Column(String(20), nullable=False, default="Desktop")
    is_bot = Column(Boolean, nullable=False, default=False, index=True)
    bot_name = Column(String(64), nullable=True)
