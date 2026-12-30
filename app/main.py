from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager

from app.core.config import settings
from app.core.database import check_db_connection, check_main_db_connection
from app.routers import opd, ipd, drug, dashboard, dent, ppt, er, cd, ncd, pts, xray, lab, pcc, ward, psy, appointment, report, refer, enrichment, finance_debt, replicate_monitor
import importlib
or_router = importlib.import_module("app.routers.or")
from app.core.security import validate_api_key
from fastapi import Depends


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup ──────────────────────────────────
    print(f"\n🏥  {settings.APP_NAME}")
    print(f"    DB Type        : {settings.DB_TYPE.upper()}")
    print(f"    Main DB Host   : {settings.MAIN_DB_HOST}:{settings.MAIN_DB_PORT}/{settings.MAIN_DB_NAME}")
    main_ok = await check_main_db_connection()
    print(f"    Main DB Conn   : {'✅ เชื่อมต่อสำเร็จ' if main_ok else '❌ เชื่อมต่อไม่ได้ — ตรวจสอบ MAIN_DB_HOST / สิทธิ์ User'}")
    print(f"    Backup DB Host : {settings.DB_HOST}:{settings.DB_PORT}/{settings.DB_NAME}")
    ok = await check_db_connection()
    print(f"    Backup DB Conn : {'✅ เชื่อมต่อสำเร็จ' if ok else '❌ เชื่อมต่อไม่ได้ — ตรวจสอบ .env'}\n")
    yield
    # ── Shutdown ─────────────────────────────────
    print("🛑  HOSxP API ปิดแล้ว")


app = FastAPI(
    title=settings.APP_NAME,
    description=(
        "REST API สำหรับดึงข้อมูลจากฐานข้อมูล HOSxP\n\n"
        "รองรับ **MySQL** และ **PostgreSQL** — Python 3.14 compatible"
    ),
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.BACKEND_CORS_ORIGINS,
    allow_credentials=True if "*" not in settings.BACKEND_CORS_ORIGINS else False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routers ──────────────────────────────────────
app.include_router(
    opd.router, 
    prefix="/api/v1"
)
app.include_router(
    ipd.router, 
    prefix="/api/v1"
)
app.include_router(
    ward.router, 
    prefix="/api/v1"
)
app.include_router(
    drug.router, 
    prefix="/api/v1"
)
app.include_router(
    psy.router, 
    prefix="/api/v1"
)
app.include_router(
    dent.router, 
    prefix="/api/v1"
)
app.include_router(
    ppt.router, 
    prefix="/api/v1"
)
app.include_router(
    er.router, 
    prefix="/api/v1"
)
app.include_router(
    or_router.router, 
    prefix="/api/v1"
)
app.include_router(
    cd.router, 
    prefix="/api/v1"
)
app.include_router(
    ncd.router, 
    prefix="/api/v1"
)
app.include_router(
    pts.router, 
    prefix="/api/v1"
)
app.include_router(
    xray.router, 
    prefix="/api/v1"
)
app.include_router(
    lab.router, 
    prefix="/api/v1"
)
app.include_router(
    pcc.router, 
    prefix="/api/v1"
)
app.include_router(
    dashboard.router, 
    prefix="/api/v1"
)
app.include_router(
    appointment.router, 
    prefix="/api/v1"
)
app.include_router(
    report.router, 
    prefix="/api/v1"
)
app.include_router(
    refer.router, 
    prefix="/api/v1"
)
app.include_router(
    enrichment.router, 
    prefix="/api/v1"
)
app.include_router(
    finance_debt.router,
    prefix="/api/v1"
)
app.include_router(
    replicate_monitor.router,
    prefix="/api/v1"
)


@app.get("/", tags=["Health"])
async def root():
    return {
        "app": settings.APP_NAME,
        "version": "1.0.0",
        "db_type": settings.DB_TYPE,
        "docs": "/docs",
    }


@app.get("/health", tags=["Health"])
async def health_check():
    replica_ok = await check_db_connection()
    main_ok = await check_main_db_connection()
    return {
        "status": "ok" if (replica_ok and main_ok) else ("degraded" if (replica_ok or main_ok) else "error"),
        "database": settings.DB_TYPE,
        "main_db": {
            "host": settings.MAIN_DB_HOST,
            "database": settings.MAIN_DB_NAME,
            "connected": main_ok,
        },
        "backup_db": {
            "host": settings.DB_HOST,
            "database": settings.DB_NAME,
            "connected": replica_ok,
        },
        "db_connected": replica_ok,
    }
