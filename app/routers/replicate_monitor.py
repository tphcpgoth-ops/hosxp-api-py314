from fastapi import APIRouter, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from datetime import datetime
import asyncio
import time
from typing import Dict, Any, List, Optional

from app.core.config import settings
from app.core.database import AsyncSessionLocal, MainAsyncSessionLocal

router = APIRouter(prefix="/replicate-monitor", tags=["Replicate Server Monitor"])

# Cache ผลลัพธ์ healthy snapshot เพื่อลดการยิงซ้ำเมื่อเปิดหลายจอพร้อมกัน
_SNAPSHOT_CACHE: Dict[str, Dict[str, Any]] = {}
# Cache จำนวนแถวประมาณการจาก information_schema (TTL 5 นาที เพื่อลดการเปิด metadata ของ MariaDB ทุก 10 วินาที)
_EST_ROWS_CACHE: Dict[str, Dict[str, Any]] = {}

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

# รวมทุกตารางในโหมด today เป็น 1 SQL Round-Trip เดียว (ใช้ B-Tree Index ทุกตาราง ลด Packet ข้าม Firewall 11 เท่า)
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


async def _get_estimated_rows_cached(db: AsyncSession, host_label: str) -> Dict[str, int]:
    now_ts = time.time()
    cached = _EST_ROWS_CACHE.get(host_label)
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
    _EST_ROWS_CACHE[host_label] = {"ts": now_ts, "map": est_map}
    return est_map


async def _collect_node_once(
    session_factory,
    host_label: str,
    mode: str,
) -> Dict[str, Any]:
    t_start = time.perf_counter()
    async with session_factory() as db:  # type: AsyncSession
        table_data: Dict[str, Dict[str, Any]] = {}

        if mode == "today":
            row = (await db.execute(COMBINED_TODAY_SQL)).mappings().first()
            est_map = await _get_estimated_rows_cached(db, host_label)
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
            est_map = await _get_estimated_rows_cached(db, host_label)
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
            "online": True,
            "error": None,
            "version": ver,
            "server_time": srv_time,
            "latency_ms": latency_ms,
            "replicate_log_queue": est_map.get("replicate_log") if "replicate_log" in est_map else None,
            "tables": table_data,
        }


async def _collect_node_snapshot_resilient(
    session_factory,
    host_label: str,
    mode: str,
) -> Dict[str, Any]:
    """
    ดึงข้อมูลพร้อมระบบ Auto-Retry (2 ครั้ง) และ Timeout ป้องกันอาการแกว่ง Offline <-> Online
    เมื่อเกิด Packet Drop ชั่วขณะข้าม Docker NAT / Firewall
    """
    max_attempts = 1 if mode == "full" else 2
    per_attempt_timeout = 45.0 if mode == "full" else 8.0
    last_err = ""
    t_overall = time.perf_counter()

    for attempt in range(1, max_attempts + 1):
        try:
            return await asyncio.wait_for(
                _collect_node_once(session_factory, host_label, mode),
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
        "online": False,
        "error": last_err,
        "version": "",
        "server_time": "",
        "latency_ms": latency_ms,
        "replicate_log_queue": None,
        "tables": {},
    }


@router.get("/status", summary="เปรียบเทียบสถานะข้อมูลระหว่างเครื่องหลัก (10.10.10.10) และเครื่องสำรอง (10.10.10.20)")
async def get_replicate_monitor_status(
    mode: str = Query(default="today", description="today (Indexed Live <80ms) | full (Exact Full Table COUNT)"),
    force: bool = Query(default=False, description="บังคับดึงข้อมูลใหม่โดยไม่ผ่าน Cache"),
    warn_threshold: int = Query(default=3, ge=1),
    critical_threshold: int = Query(default=10, ge=1),
):
    clean_mode = "full" if mode == "full" else "today"
    ttl_seconds = 15.0 if clean_mode == "full" else 3.0
    now_ts = time.time()

    cached = _SNAPSHOT_CACHE.get(clean_mode)
    if not force and cached and (now_ts - cached["ts"] < ttl_seconds):
        payload = dict(cached["data"])
        payload["cached"] = True
        return payload

    # ยิง Query เครื่องหลัก (10.10.10.10) และเครื่องสำรอง (10.10.10.20) พร้อมกันแบบ Parallel Async
    main_snap, rep_snap = await asyncio.gather(
        _collect_node_snapshot_resilient(MainAsyncSessionLocal, settings.MAIN_DB_HOST, clean_mode),
        _collect_node_snapshot_resilient(AsyncSessionLocal, settings.DB_HOST, clean_mode),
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
                status_code = "CRITICAL" if diff > critical_threshold else ("WARN" if diff >= warn_threshold else "SYNCING")
                status_text = f"น้อยกว่า {diff:,}"
            else:
                over = abs(diff)
                lagging_tables.append(f"{tbl} (+{over})")
                status_code = "WARN" if over >= warn_threshold else "SYNCING"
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
            overall_message = "ไม่สามารถเชื่อมต่อทั้งเครื่องแม่ข่ายหลัก (10.10.10.10) และเครื่องสำรอง (10.10.10.20)"
        elif not main_snap["online"]:
            overall_message = f"ไม่สามารถเชื่อมต่อเครื่องแม่ข่ายหลัก ({settings.MAIN_DB_HOST}): {main_snap.get('error') or ''}".strip()
        else:
            overall_message = f"ไม่สามารถเชื่อมต่อเครื่องแม่ข่ายสำรอง ({settings.DB_HOST}): {rep_snap.get('error') or ''}".strip()
    elif ovst_diff > critical_threshold or max_abs_diff > (critical_threshold * 5):
        overall_status = "CRITICAL"
        overall_message = f"แจ้งเตือนวิกฤต! ข้อมูลเครื่องสำรองตามหลังเครื่องหลักเกินเกณฑ์ ({', '.join(lagging_tables[:4])})"
    elif max_abs_diff >= warn_threshold:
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
            "database": settings.MAIN_DB_NAME,
            "online": main_snap["online"],
            "version": main_snap["version"],
            "server_time": main_snap["server_time"],
            "latency_ms": main_snap["latency_ms"],
            "replicate_log_queue": main_snap["replicate_log_queue"],
            "error": main_snap["error"],
        },
        "replicate_server": {
            "host": rep_snap["host"],
            "database": settings.DB_NAME,
            "online": rep_snap["online"],
            "version": rep_snap["version"],
            "server_time": rep_snap["server_time"],
            "latency_ms": rep_snap["latency_ms"],
            "replicate_log_queue": rep_snap["replicate_log_queue"],
            "error": rep_snap["error"],
        },
        "tables": rows_comparison,
    }

    # Cache เฉพาะผลลัพธ์ที่เชื่อมต่อทั้ง 2 เครื่องสำเร็จเท่านั้น ไม่ Cache สถานะ OFFLINE ค้างไว้
    if main_snap["online"] and rep_snap["online"]:
        _SNAPSHOT_CACHE[clean_mode] = {"ts": now_ts, "data": result}

    return result
