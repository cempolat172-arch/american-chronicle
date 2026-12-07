from typing import Optional
from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    DATABASE_URL: str = "sqlite:///./news.db"
    GEMINI_API_KEY: Optional[str] = None
    ANTHROPIC_API_KEY: Optional[str] = None
    AUTOMATION_API_KEY: Optional[str] = "kronik-admin-123"
    # Automated publishing pace: 1 article every 30 minutes (keeps quality up and Render bandwidth within the free tier)
    ARTICLE_INTERVAL_MINUTES: int = 30
    ARTICLES_PER_RUN: int = 1
    # Google AdSense publisher id, e.g. "ca-pub-1234567890123456". Empty = no ads code on the site.
    ADSENSE_CLIENT: Optional[str] = "ca-pub-6075691826342865"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

settings = Settings()
