"""
config.py — อ่านค่าจาก .env โดยใช้ python-dotenv โดยตรง
"""
import os
from urllib.parse import quote_plus
from dotenv import load_dotenv

load_dotenv()


class Settings:
    DB_TYPE: str = os.getenv("DB_TYPE", "mysql")          # mysql | postgresql
    DB_HOST: str = os.getenv("DB_HOST", "localhost")
    DB_PORT: int = int(os.getenv("DB_PORT", "3306"))
    DB_NAME: str = os.getenv("DB_NAME", "hos")
    DB_USER: str = os.getenv("DB_USER", "root")
    DB_PASS: str = os.getenv("DB_PASS", "")

    APP_NAME: str = os.getenv("APP_NAME", "HOSxP API")
    APP_ENV: str = os.getenv("APP_ENV", "development")
    APP_PORT: int = int(os.getenv("APP_PORT", "8000"))
    API_KEY: str = os.getenv("API_KEY", "hosinfo_secret_token_2026")
    JWT_SECRET: str = os.getenv("JWT_SECRET", "fallback_secret")
    JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")

    BACKEND_CORS_ORIGINS: list[str] = [
        i.strip() for i in os.getenv("BACKEND_CORS_ORIGINS", "http://localhost:8000").split(",") if i.strip()
    ]

    @staticmethod
    def build_db_url(db_type: str, host: str, port: int, name: str, user: str, password: str) -> str:
        enc_user = quote_plus(user)
        enc_pass = quote_plus(password)
        if db_type.lower() == "postgresql":
            return f"postgresql+psycopg://{enc_user}:{enc_pass}@{host}:{port}/{name}"
        return f"mysql+aiomysql://{enc_user}:{enc_pass}@{host}:{port}/{name}?charset=utf8mb4"

    @property
    def DATABASE_URL(self) -> str:
        return self.build_db_url(
            self.DB_TYPE, self.DB_HOST, self.DB_PORT, self.DB_NAME, self.DB_USER, self.DB_PASS
        )

    @property
    def is_dev(self) -> bool:
        return self.APP_ENV == "development"


settings = Settings()
