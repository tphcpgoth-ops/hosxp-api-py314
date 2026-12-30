"""
config.py — อ่านค่าจาก .env โดยใช้ python-dotenv โดยตรง
(ไม่ใช้ pydantic-settings เพราะต้องการ pydantic v2 ซึ่งมี Rust)
"""
import os
from urllib.parse import quote_plus
from dotenv import load_dotenv

load_dotenv()


class Settings:
    DB_TYPE: str = os.getenv("DB_TYPE", "mysql")          # mysql | postgresql

    # ฐานข้อมูลสำรอง / Replicate Server (ค่าเริ่มต้นสำหรับงานรายงานและ Dashboard เพื่อไม่ให้กระทบเครื่องหลัก)
    DB_HOST: str = os.getenv("DB_HOST", "10.10.10.20")
    DB_PORT: int = int(os.getenv("DB_PORT", "3306"))
    DB_NAME: str = os.getenv("DB_NAME", "hos")
    DB_USER: str = os.getenv("DB_USER", "root")
    DB_PASS: str = os.getenv("DB_PASS", "")

    # ฐานข้อมูลหลัก / Main Production Server (ใช้เปรียบเทียบสถานะการสำรองข้อมูล Replicate Monitor)
    # หากไม่ได้ระบุแยก จะใช้ DB_PORT, DB_NAME, DB_USER, DB_PASS เดียวกันกับฐานสำรอง
    MAIN_DB_HOST: str = os.getenv("MAIN_DB_HOST", "10.10.10.10")
    MAIN_DB_PORT: int = int(os.getenv("MAIN_DB_PORT", os.getenv("DB_PORT", "3306")))
    MAIN_DB_NAME: str = os.getenv("MAIN_DB_NAME", os.getenv("DB_NAME", "hos"))
    MAIN_DB_USER: str = os.getenv("MAIN_DB_USER", os.getenv("DB_USER", "root"))
    MAIN_DB_PASS: str = os.getenv("MAIN_DB_PASS", os.getenv("DB_PASS", ""))

    APP_NAME: str = os.getenv("APP_NAME", "HOSxP API")
    APP_ENV: str = os.getenv("APP_ENV", "development")
    APP_PORT: int = int(os.getenv("APP_PORT", "8000"))
    API_KEY: str = os.getenv("API_KEY", "hosinfo_secret_token_2026")
    JWT_SECRET: str = os.getenv("JWT_SECRET", "fallback_secret")
    JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")

    # CORS Origins
    BACKEND_CORS_ORIGINS: list[str] = [
        i.strip() for i in os.getenv("BACKEND_CORS_ORIGINS", "http://localhost:8000").split(",") if i.strip()
    ]

    def _build_db_url(self, host: str, port: int, name: str, user: str, password: str) -> str:
        enc_user = quote_plus(user)
        enc_pass = quote_plus(password)
        if self.DB_TYPE == "mysql":
            return (
                f"mysql+aiomysql://{enc_user}:{enc_pass}"
                f"@{host}:{port}/{name}"
                f"?charset=utf8mb4"
            )
        return (
            f"postgresql+psycopg://{enc_user}:{enc_pass}"
            f"@{host}:{port}/{name}"
        )

    @property
    def DATABASE_URL(self) -> str:
        return self._build_db_url(
            self.DB_HOST, self.DB_PORT, self.DB_NAME, self.DB_USER, self.DB_PASS
        )

    @property
    def MAIN_DATABASE_URL(self) -> str:
        return self._build_db_url(
            self.MAIN_DB_HOST,
            self.MAIN_DB_PORT,
            self.MAIN_DB_NAME,
            self.MAIN_DB_USER,
            self.MAIN_DB_PASS,
        )

    @property
    def is_dev(self) -> bool:
        return self.APP_ENV == "development"


settings = Settings()
