from sqlalchemy.ext.asyncio import (
    create_async_engine,
    AsyncSession,
    async_sessionmaker,
)
from app.core.config import settings


# หมายเหตุสำคัญจากการทดสอบจริงกับ FortiGate / เครือข่ายโรงพยาบาล (10.10.10.10 & 10.10.10.20):
# การเปิด TCP Connection ใหม่ถี่ๆ ทุกครั้ง (NullPool) จะชน Rate-Limit / SYN Flood Protection ของ Firewall
# ทำให้เกิด TCP Connect Timeout สลับดีสลับหลุด ดังนั้นต้องใช้ Persistent Connection Pool (QueuePool)
# เพื่อคง TCP Session เดิมไว้และส่งเฉพาะ SQL Packet ซึ่งเสถียรต่อเนื่อง 100% (< 60ms)

# ── 1. ฐานข้อมูลสำรอง (Replicate / Backup Server: 10.10.10.20) ──
engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
    pool_size=3,
    max_overflow=5,
    pool_recycle=1800,
    connect_args={"connect_timeout": 12} if settings.DB_TYPE == "mysql" else {},
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


# ── 2. ฐานข้อมูลหลัก (Main Production Server: 10.10.10.10) ──
main_engine = create_async_engine(
    settings.MAIN_DATABASE_URL,
    echo=False,
    pool_pre_ping=True,
    pool_size=2,
    max_overflow=3,
    pool_recycle=1800,
    connect_args={"connect_timeout": 12} if settings.DB_TYPE == "mysql" else {},
)

MainAsyncSessionLocal = async_sessionmaker(
    bind=main_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


async def get_db():
    """FastAPI Dependency — เชื่อมต่อฐานข้อมูลสำรอง (Replicate DB: 10.10.10.20)"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def get_main_db():
    """FastAPI Dependency — เชื่อมต่อฐานข้อมูลหลัก (Main Production DB: 10.10.10.10)"""
    async with MainAsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def check_db_connection() -> bool:
    """ทดสอบการเชื่อมต่อ Replicate DB ตอน startup หรือ healthcheck"""
    try:
        from sqlalchemy import text
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as e:
        print(f"[REPLICATE DB ERROR] {e}")
        return False


async def check_main_db_connection() -> bool:
    """ทดสอบการเชื่อมต่อ Main DB ตอน startup หรือ healthcheck"""
    try:
        from sqlalchemy import text
        async with main_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as e:
        print(f"[MAIN DB ERROR] {e}")
        return False
