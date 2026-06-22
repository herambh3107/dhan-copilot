"""
config.py — Central configuration loaded from .env
All other modules import from here; never read os.environ directly elsewhere.
"""
import os
from dotenv import load_dotenv

load_dotenv()


class Settings:
    DHAN_CLIENT_ID: str = os.getenv("DHAN_CLIENT_ID", "")
    DHAN_ACCESS_TOKEN: str = os.getenv("DHAN_ACCESS_TOKEN", "")
    HOST: str = os.getenv("HOST", "127.0.0.1")
    PORT: int = int(os.getenv("PORT", "8000"))
    MARKET_CACHE_TTL: int = int(os.getenv("MARKET_CACHE_TTL", "5"))
    CANDLE_CACHE_TTL: int = int(os.getenv("CANDLE_CACHE_TTL", "300"))

    def validate(self) -> None:
        if not self.DHAN_CLIENT_ID or not self.DHAN_ACCESS_TOKEN:
            raise EnvironmentError(
                "DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN must be set in your .env file.\n"
                "Copy .env.example → .env and fill in your credentials."
            )


settings = Settings()
