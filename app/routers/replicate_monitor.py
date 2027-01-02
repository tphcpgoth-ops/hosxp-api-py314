from fastapi import APIRouter
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy import text
from datetime import datetime
import asyncio
import hashlib
import time
from typing import Dict, Any, List, Optional

from app.core.config import Settings

router = APIRouter(prefix="/replicate-monitor", tags=["Replicate Server Monitor"])

# Dynamic Connection Pool Cache ตามค่าตั้งค่าที่ส่งมาจากหน้า Admin ของ hosinfo_v2 (ไม่อ่านจาก .env)
_DYNAMIC_POOLS: Dict[str, Dict[str, Any]] = {}
_SNAPSHOT_CACHE: Dict[str, Dict[str, Any]] = {}
_EST_ROWS_CACHE: Dict[str, Dict[str, Any]] = {}


class DbNodeConfig(BaseModel):
    db_type: str = Field(default="mysql", description="mysql | postgresql")
    host: str
    port: int = Field(default=3306, ge=1, le=65535)
    database: str = Field(default="hos")
    username: str
    password: str = Field(default="")


class ReplicateCompareRequest(BaseModel):
    main_db: DbNodeConfig
    replicate_db: DbNodeConfig
    mode: str = Field(default="today", description="today | full")
    force: bool = False
    warn_threshold: int = Field(default=3, ge=1)
    critical_threshold: int = Field(default=10, ge=1)


class ReplicateTestConnectionRequest(BaseModel):
    main_db: Optional[DbNodeConfig] = None
    replicate_db: Optional[DbNodeConfig] = None


def _config_hash(cfg: DbNodeConfig) -> str:
    raw = f"{cfg.db_type.lower()}|{cfg.host.strip()}|{cfg.port}|{cfg.database.strip()}|{cfg.username.strip()}|{cfg.password}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


async def _get_dynamic_session_factory(cfg: DbNodeConfig):
    key = _config_hash(cfg)
    now_ts = time.time()
    if key in _DYNAMIC_POOLS:
        _DYNAMIC_POOLS[key]["last_used"] = now_ts
        return _DYNAMIC_POOLS[key]["factory"]

    # ล้าง Pool เก่าที่ไม่ได้ใช้งานแล้วหากมีการเปลี่ยนค่าตั้งค่าเกิน 8 ชุด
    if len(_DYNAMIC_POOLS) >= 8:
        oldest_key = min(_DYNAMIC_POOLS.keys(), key=lambda k: _DYNAMIC_POOLS[k]["last_used"])
        old_entry = _DYNAMIC_POOLS.pop(oldest_key, None)
        if old_entry and old_entry.get("engine"):
            try:
                await old_entry["engine"].dispose()
            except Exception:
                pass

    db_url = Settings.build_db_url(
        cfg.db_type,
        cfg.host.strip(),
        cfg.port,
        cfg.database.strip(),
        cfg.username.strip(),
        cfg.password,
    )
    is_mysql = cfg.db_type.lower() != "postgresql"
    dyn_engine = create_async_engine(
        db_url,
        echo=False,
        pool_pre_ping=True,
        pool_size=2,
        max_overflow=3,
        pool_recycle=1800,
        connect_args={"connect_timeout": 10} if is_mysql else {},
    )
    factory = async_sessionmaker(
        bind=dyn_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autocommit=False,
        autoflush=False,
    )
    _DYNAMIC_POOLS[key] = {
        "engine": dyn_engine,
        "factory": factory,
        "last_used": now_ts,
    }
    return factory


MONITOR_TABLES = [
    {
        "no": 1,
        "table": "ovst",
        "label_th": "ผู้รับบริการผู้ป่วยนอก (OPD Visit)",
        "full_sql": "SELECT COUNT(*) AS r_count, CONCAT('vn: ', COALESCE(MAX(vn), '-')) AS last_data FROM ovst",
    },
    {
        "no": 2,
        "table": "vn_stat",
        "label_th": "สถิติและค่าใช้จ่ายราย Visit (OPD)",
        "full_sql": "SELECT COUNT(*) AS r_count, CONCAT('vn: ', COALESCE(MAX(vn), '-')) AS last_data FROM vn_stat",
    },
    {
        "no": 3,
        "table": "opitemrece",
        "label_th": "รายการยา เวชภัณฑ์ และค่าใช้จ่าย",
        "full_sql": """
            SELECT
                (SELECT COUNT(*) FROM opitemrece) AS r_count,
                (SELECT COALESCE(MAX(CONCAT(rxdate, ' ', rxtime)), '-') FROM opitemrece WHERE rxdate >= DATE_SUB(CURDATE(), INTERVAL 7 DAY)) AS last_data
        """,
    },
    {
        "no": 4,
        "table": "ipt",
        "label_th": "ทะเบียนรับผู้ป่วยใน (IPD Admit)",
        "full_sql": "SELECT COUNT(*) AS r_count, CONCAT('an: ', COALESCE(MAX(an), '-')) AS last_data FROM ipt",
    },
    {
        "no": 5,
        "table": "an_stat",
        "label_th": "สถิติและค่าใช้จ่ายผู้ป่วยใน (IPD)",
        "full_sql": "SELECT COUNT(*) AS r_count, CONCAT('an: ', COALESCE(MAX(an), '-')) AS last_data FROM an_stat",
    },
    {
        "no": 6,
        "table": "lab_head",
        "label_th": "ใบสั่งตรวจทางห้องปฏิบัติการ (Lab)",
        "full_sql": "SELECT COUNT(*) AS r_count, CONCAT('OrderNo: ', COALESCE(MAX(lab_order_number), '-')) AS last_data FROM lab_head",
    },
    {
        "no": 7,
        "table": "patient",
        "label_th": "ทะเบียนผู้ป่วยทั้งหมดของ รพ.",
        "full_sql": "SELECT COUNT(*) AS r_count, CAST(MAX(last_update) AS CHAR) AS last_data FROM patient",
    },
    {
        "no": 8,
        "table": "person",
        "label_th": "บัญชีประชากรเขตพื้นที่รับผิดชอบ",
        "full_sql": "SELECT COUNT(*) AS r_count, CAST(MAX(last_update) AS CHAR) AS last_data FROM person",
    },
    {
        "no": 9,
        "table": "er_regist",
        "label_th": "ทะเบียนอุบัติเหตุและฉุกเฉิน (ER)",
        "full_sql": """
            SELECT
                (SELECT COUNT(*) FROM er_regist) AS r_count,
                (SELECT COALESCE(CAST(MAX(enter_er_time) AS CHAR), '-') FROM er_regist WHERE vstdate >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)) AS last_data
        """,
    },
]

COMBINED_TODAY_SQL = text("""
    SELECT
        VERSION() AS ver,
        DATE_FORMAT(NOW(), '%Y-%m-%d %H:%i:%s') AS srv_time,
        (SELECT COUNT(*) FROM ovst WHERE vstdate = CURDATE()) AS ovst_cnt,
        (SELECT CONCAT('vn: ', COALESCE(MAX(vn), '-')) FROM ovst) AS ovst_last,
        (SELECT COUNT(*) FROM vn_stat WHERE vstdate = CURDATE()) AS vn_stat_cnt,
        (SELECT CONCAT('vn: ', COALESCE(MAX(vn), '-')) FROM vn_stat) AS vn_stat_last,
        (SELECT COUNT(*) FROM opitemrece WHERE rxdate = CURDATE()) AS opitemrece_cnt,
        (SELECT COALESCE(MAX(CONCAT(rxdate, ' ', rxtime)), '-') FROM opitemrece WHERE rxdate = CURDATE()) AS opitemrece_last,
        (SELECT COUNT(*) FROM ipt WHERE regdate = CURDATE()) AS ipt_cnt,
        (SELECT CONCAT('an: ', COALESCE(MAX(an), '-')) FROM ipt) AS ipt_last,
        (SELECT COUNT(*) FROM an_stat WHERE regdate = CURDATE()) AS an_stat_cnt,
        (SELECT CONCAT('an: ', COALESCE(MAX(an), '-')) FROM an_stat) AS an_stat_last,
        (SELECT COUNT(*) FROM lab_head WHERE order_date = CURDATE()) AS lab_head_cnt,
        (SELECT CONCAT('OrderNo: ', COALESCE(MAX(lab_order_number), '-')) FROM lab_head) AS lab_head_last,
        (SELECT COUNT(*) FROM patient WHERE last_update >= CURDATE()) AS patient_cnt,
        (SELECT COALESCE(CAST(MAX(last_update) AS CHAR), '-') FROM patient) AS patient_last,
        (SELECT COUNT(*) FROM person WHERE last_update >= CURDATE()) AS person_cnt,
        (SELECT COALESCE(CAST(MAX(last_update) AS CHAR), '-') FROM person) AS person_last,
        (SELECT COUNT(*) FROM er_regist WHERE vstdate = CURDATE()) AS er_regist_cnt,
        (SELECT COALESCE(CAST(MAX(enter_er_time) AS CHAR), '-') FROM er_regist WHERE vstdate = CURDATE()) AS er_regist_last
""")


async def _get_estimated_rows_cached(db: AsyncSession, cache_key: str) -> Dict[str, int]:
    now_ts = time.time()
    cached = _EST_ROWS_CACHE.get(cache_key)
    if cached and (now_ts - cached["ts"] < 300.0):
        return cached["map"]

    est_rows_res = await db.execute(
        text("""
            SELECT table_name, COALESCE(table_rows, 0) AS est_rows
            FROM information_schema.tables
            WHERE table_schema = DATABASE()
              AND table_name IN ('ovst','vn_stat','opitemrece','ipt','an_stat','lab_head','patient','person','er_regist','replicate_log')
        """)
    )
    est_map = {str(r["table_name"]): int(r["est_rows"] or 0) for r in est_rows_res.mappings().all()}
    _EST_ROWS_CACHE[cache_key] = {"ts": now_ts, "map": est_map}
    return est_map


async def _test_single_node(cfg: DbNodeConfig) -> Dict[str, Any]:
    t0 = time.perf_counter()
    try:
        factory = await _get_dynamic_session_factory(cfg)
        async with factory() as db:
            row = (
                await asyncio.wait_for(
                    db.execute(
                        text("SELECT VERSION() AS ver, DATE_FORMAT(NOW(), '%Y-%m-%d %H:%i:%s') AS srv_time")
                    ),
                    timeout=10.0,
                )
            ).mappings().first()
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "online": True,
                "host": cfg.host.strip(),
                "port": cfg.port,
                "database": cfg.database.strip(),
                "version": str(row["ver"] or "") if row else "",
                "server_time": str(row["srv_time"] or "") if row else "",
                "latency_ms": ms,
                "error": None,
            }
    except Exception as e:
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return {
            "online": False,
            "host": cfg.host.strip(),
            "port": cfg.port,
            "database": cfg.database.strip(),
            "version": "",
            "server_time": "",
            "latency_ms": ms,
            "error": str(e),
        }


async def _collect_node_once(cfg: DbNodeConfig, mode: str) -> Dict[str, Any]:
    t_start = time.perf_counter()
    factory = await _get_dynamic_session_factory(cfg)
    cache_key = _config_hash(cfg)
    host_label = f"{cfg.host.strip()}:{cfg.port}" if cfg.port != 3306 else cfg.host.strip()

    async with factory() as db:
        table_data: Dict[str, Dict[str, Any]] = {}

        if mode == "today":
            row = (await db.execute(COMBINED_TODAY_SQL)).mappings().first()
            est_map = await _get_estimated_rows_cached(db, cache_key)
            ver = str(row["ver"] or "") if row else ""
            srv_time = str(row["srv_time"] or "") if row else ""

            for item in MONITOR_TABLES:
                tbl = item["table"]
                cnt = int((row.get(f"{tbl}_cnt") if row else 0) or 0)
                last_val = str((row.get(f"{tbl}_last") if row else "-") or "-")
                table_data[tbl] = {
                    "count": cnt,
                    "estimated_total": est_map.get(tbl, 0),
                    "last_data": last_val,
                }
        else:
            meta_row = (
                await db.execute(
                    text("SELECT VERSION() AS ver, DATE_FORMAT(NOW(), '%Y-%m-%d %H:%i:%s') AS srv_time")
                )
            ).mappings().first()
            est_map = await _get_estimated_rows_cached(db, cache_key)
            ver = str(meta_row["ver"] or "") if meta_row else ""
            srv_time = str(meta_row["srv_time"] or "") if meta_row else ""

            for item in MONITOR_TABLES:
                tbl = item["table"]
                r = (await db.execute(text(item["full_sql"]))).mappings().first()
                cnt = int(r["r_count"] or 0) if r else 0
                last_val = str(r["last_data"] or "-") if r and r["last_data"] is not None else "-"
                table_data[tbl] = {
                    "count": cnt,
                    "estimated_total": est_map.get(tbl, 0),
                    "last_data": last_val,
                }

        latency_ms = round((time.perf_counter() - t_start) * 1000, 1)
        return {
            "host": host_label,
            "database": cfg.database.strip(),
            "online": True,
            "error": None,
            "version": ver,
            "server_time": srv_time,
            "latency_ms": latency_ms,
            "replicate_log_queue": est_map.get("replicate_log") if "replicate_log" in est_map else None,
            "tables": table_data,
        }


async def _collect_node_resilient(cfg: DbNodeConfig, mode: str) -> Dict[str, Any]:
    max_attempts = 1 if mode == "full" else 2
    per_attempt_timeout = 45.0 if mode == "full" else 8.0
    last_err = ""
    t_overall = time.perf_counter()
    host_label = f"{cfg.host.strip()}:{cfg.port}" if cfg.port != 3306 else cfg.host.strip()

    for attempt in range(1, max_attempts + 1):
        try:
            return await asyncio.wait_for(
                _collect_node_once(cfg, mode),
                timeout=per_attempt_timeout,
            )
        except asyncio.TimeoutError:
            last_err = f"Query Timeout (> {int(per_attempt_timeout)}s)"
        except Exception as e:
            last_err = str(e)

        if attempt < max_attempts:
            await asyncio.sleep(1.5)

    latency_ms = round((time.perf_counter() - t_overall) * 1000, 1)
    return {
        "host": host_label,
        "database": cfg.database.strip(),
        "online": False,
        "error": last_err,
        "version": "",
        "server_time": "",
        "latency_ms": latency_ms,
        "replicate_log_queue": None,
        "tables": {},
    }


@router.post("/test-connection", summary="ทดสอบการเชื่อมต่อเครื่องหลักและเครื่องสำรองตามค่าจากหน้า Admin")
async def test_dynamic_connections(payload: ReplicateTestConnectionRequest):
    tasks = {}
    if payload.main_db and payload.main_db.host.strip():
        tasks["main_server"] = _test_single_node(payload.main_db)
    if payload.replicate_db and payload.replicate_db.host.strip():
        tasks["replicate_server"] = _test_single_node(payload.replicate_db)

    if not tasks:
        return {"main_server": None, "replicate_server": None}

    keys = list(tasks.keys())
    results = await asyncio.gather(*[tasks[k] for k in keys])
    return dict(zip(keys, results))


@router.post("/compare", summary="เปรียบเทียบสถานะข้อมูลระหว่างเครื่องหลักและเครื่องสำรองตามค่าตั้งค่าในหน้า Admin")
async def compare_dynamic_servers(payload: ReplicateCompareRequest):
    clean_mode = "full" if payload.mode == "full" else "today"
    ttl_seconds = 15.0 if clean_mode == "full" else 3.0
    now_ts = time.time()

    pair_cache_key = f"{_config_hash(payload.main_db)}:{_config_hash(payload.replicate_db)}:{clean_mode}"
    cached = _SNAPSHOT_CACHE.get(pair_cache_key)
    if not payload.force and cached and (now_ts - cached["ts"] < ttl_seconds):
        out = dict(cached["data"])
        out["cached"] = True
        return out

    main_snap, rep_snap = await asyncio.gather(
        _collect_node_resilient(payload.main_db, clean_mode),
        _collect_node_resilient(payload.replicate_db, clean_mode),
    )

    rows_comparison: List[Dict[str, Any]] = []
    max_abs_diff = 0
    lagging_tables: List[str] = []
    mismatched_last_data = 0

    for item in MONITOR_TABLES:
        tbl = item["table"]
        m_info = main_snap["tables"].get(tbl, {})
        r_info = rep_snap["tables"].get(tbl, {})

        m_cnt = m_info.get("count") if main_snap["online"] else None
        r_cnt = r_info.get("count") if rep_snap["online"] else None
        m_last = m_info.get("last_data", "-") if main_snap["online"] else "-"
        r_last = r_info.get("last_data", "-") if rep_snap["online"] else "-"

        diff: Optional[int] = None
        status_code = "OFFLINE"
        status_text = "เชื่อมต่อไม่ได้"

        if m_cnt is not None and r_cnt is not None:
            diff = m_cnt - r_cnt
            abs_diff = abs(diff)
            if abs_diff > max_abs_diff:
                max_abs_diff = abs_diff

            if diff == 0:
                status_code = "OK"
                status_text = "OK"
            elif diff > 0:
                lagging_tables.append(f"{tbl} (-{diff})")
                status_code = (
                    "CRITICAL"
                    if diff > payload.critical_threshold
                    else ("WARN" if diff >= payload.warn_threshold else "SYNCING")
                )
                status_text = f"น้อยกว่า {diff:,}"
            else:
                over = abs(diff)
                lagging_tables.append(f"{tbl} (+{over})")
                status_code = "WARN" if over >= payload.warn_threshold else "SYNCING"
                status_text = f"มากกว่า {over:,}"

            if m_last != r_last and m_last != "-" and r_last != "-":
                mismatched_last_data += 1

        rows_comparison.append({
            "no": item["no"],
            "table": tbl,
            "label_th": item["label_th"],
            "main_count": m_cnt,
            "main_estimated_total": m_info.get("estimated_total"),
            "main_last_data": m_last,
            "replicate_count": r_cnt,
            "replicate_estimated_total": r_info.get("estimated_total"),
            "replicate_last_data": r_last,
            "last_data_matched": (m_last == r_last) if (main_snap["online"] and rep_snap["online"]) else False,
            "diff": diff,
            "status_code": status_code,
            "status_text": status_text,
        })

    ovst_row = next((r for r in rows_comparison if r["table"] == "ovst"), None)
    ovst_diff = int(ovst_row["diff"]) if (ovst_row and ovst_row["diff"] is not None) else 0

    if not main_snap["online"] or not rep_snap["online"]:
        overall_status = "OFFLINE"
        if not main_snap["online"] and not rep_snap["online"]:
            overall_message = f"ไม่สามารถเชื่อมต่อทั้งเครื่องแม่ข่ายหลัก ({main_snap['host']}) และเครื่องสำรอง ({rep_snap['host']})"
        elif not main_snap["online"]:
            overall_message = f"ไม่สามารถเชื่อมต่อเครื่องแม่ข่ายหลัก ({main_snap['host']}): {main_snap.get('error') or ''}".strip()
        else:
            overall_message = f"ไม่สามารถเชื่อมต่อเครื่องแม่ข่ายสำรอง ({rep_snap['host']}): {rep_snap.get('error') or ''}".strip()
    elif ovst_diff > payload.critical_threshold or max_abs_diff > (payload.critical_threshold * 5):
        overall_status = "CRITICAL"
        overall_message = f"แจ้งเตือนวิกฤต! ข้อมูลเครื่องสำรองตามหลังเครื่องหลักเกินเกณฑ์ ({', '.join(lagging_tables[:4])})"
    elif max_abs_diff >= payload.warn_threshold:
        overall_status = "WARNING"
        overall_message = f"กำลังซิงค์ข้อมูล / มีผลต่างเล็กน้อย ({', '.join(lagging_tables[:4])})"
    else:
        overall_status = "OK"
        overall_message = "ระบบสำรองข้อมูล HOSxP ระหว่างเครื่องหลักและเครื่องสำรองทำงานปกติ (Online & In Sync)"

    result = {
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "mode": clean_mode,
        "cached": False,
        "overall_status": overall_status,
        "overall_message": overall_message,
        "ovst_diff": ovst_diff,
        "max_abs_diff": max_abs_diff,
        "mismatched_tables_count": len(lagging_tables),
        "mismatched_last_data_count": mismatched_last_data,
        "main_server": {
            "host": main_snap["host"],
            "database": main_snap["database"],
            "online": main_snap["online"],
            "version": main_snap["version"],
            "server_time": main_snap["server_time"],
            "latency_ms": main_snap["latency_ms"],
            "replicate_log_queue": main_snap["replicate_log_queue"],
            "error": main_snap["error"],
        },
        "replicate_server": {
            "host": rep_snap["host"],
            "database": rep_snap["database"],
            "online": rep_snap["online"],
            "version": rep_snap["version"],
            "server_time": rep_snap["server_time"],
            "latency_ms": rep_snap["latency_ms"],
            "replicate_log_queue": rep_snap["replicate_log_queue"],
            "error": rep_snap["error"],
        },
        "tables": rows_comparison,
    }

    if main_snap["online"] and rep_snap["online"]:
        _SNAPSHOT_CACHE[pair_cache_key] = {"ts": now_ts, "data": result}

    return result
