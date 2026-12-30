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

# In-memory cache เพื่อป้องกันการยิงซ้ำเมื่อเปิดจอ TV/Monitor พร้อมกันหลายเครื่อง
_SNAPSHOT_CACHE: Dict[str, Dict[str, Any]] = {}

MONITOR_TABLES = [
    {
        "no": 1,
        "table": "ovst",
        "label_th": "ผู้รับบริการผู้ป่วยนอก (OPD Visit)",
        # ใช้ Index ix_vstdate และ ix_vn_unique (< 2ms)
        "today_sql": """
            SELECT
                (SELECT COUNT(*) FROM ovst WHERE vstdate = CURDATE()) AS r_count,
                (SELECT CONCAT('vn: ', COALESCE(MAX(vn), '-')) FROM ovst) AS last_data
        """,
        "full_sql": """
            SELECT
                COUNT(*) AS r_count,
                CONCAT('vn: ', COALESCE(MAX(vn), '-')) AS last_data
            FROM ovst
        """,
    },
    {
        "no": 2,
        "table": "vn_stat",
        "label_th": "สถิติและค่าใช้จ่ายราย Visit (OPD)",
        # ใช้ Index vstdate และ PRIMARY(vn)
        "today_sql": """
            SELECT
                (SELECT COUNT(*) FROM vn_stat WHERE vstdate = CURDATE()) AS r_count,
                (SELECT CONCAT('vn: ', COALESCE(MAX(vn), '-')) FROM vn_stat) AS last_data
        """,
        "full_sql": """
            SELECT
                COUNT(*) AS r_count,
                CONCAT('vn: ', COALESCE(MAX(vn), '-')) AS last_data
            FROM vn_stat
        """,
    },
    {
        "no": 3,
        "table": "opitemrece",
        "label_th": "รายการยา เวชภัณฑ์ และค่าใช้จ่าย",
        # ใช้ Index ix_rxdate (หลีกเลี่ยง Full Scan 7.9 ล้านแถวในโหมด Live)
        "today_sql": """
            SELECT
                COUNT(*) AS r_count,
                COALESCE(MAX(CONCAT(rxdate, ' ', rxtime)), '-') AS last_data
            FROM opitemrece
            WHERE rxdate = CURDATE()
        """,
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
        # ใช้ Index regdate และ PRIMARY(an)
        "today_sql": """
            SELECT
                (SELECT COUNT(*) FROM ipt WHERE regdate = CURDATE()) AS r_count,
                (SELECT CONCAT('an: ', COALESCE(MAX(an), '-')) FROM ipt) AS last_data
        """,
        "full_sql": """
            SELECT
                COUNT(*) AS r_count,
                CONCAT('an: ', COALESCE(MAX(an), '-')) AS last_data
            FROM ipt
        """,
    },
    {
        "no": 5,
        "table": "an_stat",
        "label_th": "สถิติและค่าใช้จ่ายผู้ป่วยใน (IPD)",
        # ใช้ Index regdate และ PRIMARY(an)
        "today_sql": """
            SELECT
                (SELECT COUNT(*) FROM an_stat WHERE regdate = CURDATE()) AS r_count,
                (SELECT CONCAT('an: ', COALESCE(MAX(an), '-')) FROM an_stat) AS last_data
        """,
        "full_sql": """
            SELECT
                COUNT(*) AS r_count,
                CONCAT('an: ', COALESCE(MAX(an), '-')) AS last_data
            FROM an_stat
        """,
    },
    {
        "no": 6,
        "table": "lab_head",
        "label_th": "ใบสั่งตรวจทางห้องปฏิบัติการ (Lab)",
        # ใช้ Index ix_order_date และ PRIMARY(lab_order_number)
        "today_sql": """
            SELECT
                (SELECT COUNT(*) FROM lab_head WHERE order_date = CURDATE()) AS r_count,
                (SELECT CONCAT('OrderNo: ', COALESCE(MAX(lab_order_number), '-')) FROM lab_head) AS last_data
        """,
        "full_sql": """
            SELECT
                COUNT(*) AS r_count,
                CONCAT('OrderNo: ', COALESCE(MAX(lab_order_number), '-')) AS last_data
            FROM lab_head
        """,
    },
    {
        "no": 7,
        "table": "patient",
        "label_th": "ทะเบียนผู้ป่วยทั้งหมดของ รพ.",
        # ใช้ Index ix_last_update โดยไม่ครอบฟังก์ชัน DATE()
        "today_sql": """
            SELECT
                (SELECT COUNT(*) FROM patient WHERE last_update >= CURDATE()) AS r_count,
                (SELECT CAST(MAX(last_update) AS CHAR) FROM patient) AS last_data
        """,
        "full_sql": """
            SELECT
                COUNT(*) AS r_count,
                CAST(MAX(last_update) AS CHAR) AS last_data
            FROM patient
        """,
    },
    {
        "no": 8,
        "table": "person",
        "label_th": "บัญชีประชากรเขตพื้นที่รับผิดชอบ",
        # ใช้ Index ix_last_update
        "today_sql": """
            SELECT
                (SELECT COUNT(*) FROM person WHERE last_update >= CURDATE()) AS r_count,
                (SELECT CAST(MAX(last_update) AS CHAR) FROM person) AS last_data
        """,
        "full_sql": """
            SELECT
                COUNT(*) AS r_count,
                CAST(MAX(last_update) AS CHAR) AS last_data
            FROM person
        """,
    },
    {
        "no": 9,
        "table": "er_regist",
        "label_th": "ทะเบียนอุบัติเหตุและฉุกเฉิน (ER)",
        # ใช้ Index ix_vstdate
        "today_sql": """
            SELECT
                COUNT(*) AS r_count,
                COALESCE(CAST(MAX(enter_er_time) AS CHAR), '-') AS last_data
            FROM er_regist
            WHERE vstdate = CURDATE()
        """,
        "full_sql": """
            SELECT
                (SELECT COUNT(*) FROM er_regist) AS r_count,
                (SELECT COALESCE(CAST(MAX(enter_er_time) AS CHAR), '-') FROM er_regist WHERE vstdate >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)) AS last_data
        """,
    },
]


async def _collect_node_snapshot(
    session_factory,
    host_label: str,
    mode: str,
) -> Dict[str, Any]:
    t_start = time.perf_counter()
    try:
        async with session_factory() as db:  # type: AsyncSession
            meta_row = (
                await db.execute(
                    text("SELECT VERSION() AS ver, DATE_FORMAT(NOW(), '%Y-%m-%d %H:%i:%s') AS srv_time")
                )
            ).mappings().first()

            est_rows_res = await db.execute(
                text("""
                    SELECT table_name, COALESCE(table_rows, 0) AS est_rows
                    FROM information_schema.tables
                    WHERE table_schema = DATABASE()
                      AND table_name IN ('ovst','vn_stat','opitemrece','ipt','an_stat','lab_head','patient','person','er_regist','replicate_log')
                """)
            )
            est_map = {str(r["table_name"]): int(r["est_rows"] or 0) for r in est_rows_res.mappings().all()}
            pending_queue: Optional[int] = est_map.get("replicate_log") if "replicate_log" in est_map else None

            table_data: Dict[str, Dict[str, Any]] = {}
            for item in MONITOR_TABLES:
                tbl = item["table"]
                sql_str = item["full_sql"] if mode == "full" else item["today_sql"]
                row = (await db.execute(text(sql_str))).mappings().first()
                cnt = int(row["r_count"] or 0) if row else 0
                last_val = str(row["last_data"] or "-") if row and row["last_data"] is not None else "-"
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
                "version": str(meta_row["ver"]) if meta_row else "",
                "server_time": str(meta_row["srv_time"]) if meta_row else "",
                "latency_ms": latency_ms,
                "replicate_log_queue": pending_queue,
                "tables": table_data,
            }
    except Exception as e:
        latency_ms = round((time.perf_counter() - t_start) * 1000, 1)
        return {
            "host": host_label,
            "online": False,
            "error": str(e),
            "version": "",
            "server_time": "",
            "latency_ms": latency_ms,
            "replicate_log_queue": None,
            "tables": {},
        }


async def _collect_node_snapshot_with_timeout(
    session_factory,
    host_label: str,
    mode: str,
) -> Dict[str, Any]:
    timeout_sec = 45.0 if mode == "full" else 12.0
    t_start = time.perf_counter()
    try:
        return await asyncio.wait_for(
            _collect_node_snapshot(session_factory, host_label, mode),
            timeout=timeout_sec,
        )
    except asyncio.TimeoutError:
        latency_ms = round((time.perf_counter() - t_start) * 1000, 1)
        return {
            "host": host_label,
            "online": False,
            "error": f"Connection / Query Timeout (> {int(timeout_sec)}s)",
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
        _collect_node_snapshot_with_timeout(MainAsyncSessionLocal, settings.MAIN_DB_HOST, clean_mode),
        _collect_node_snapshot_with_timeout(AsyncSessionLocal, settings.DB_HOST, clean_mode),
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
            diff = m_cnt - r_cnt  # ค่าบวก = เครื่องสำรองน้อยกว่าเครื่องหลัก (ตามหลัง)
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

    # ประเมินสถานะภาพรวมของระบบสำรองข้อมูล
    ovst_row = next((r for r in rows_comparison if r["table"] == "ovst"), None)
    ovst_diff = int(ovst_row["diff"]) if (ovst_row and ovst_row["diff"] is not None) else 0

    if not main_snap["online"] or not rep_snap["online"]:
        overall_status = "OFFLINE"
        if not main_snap["online"] and not rep_snap["online"]:
            overall_message = "ไม่สามารถเชื่อมต่อทั้งเครื่องแม่ข่ายหลัก (10.10.10.10) และเครื่องสำรอง (10.10.10.20)"
        elif not main_snap["online"]:
            overall_message = f"ไม่สามารถเชื่อมต่อเครื่องแม่ข่ายหลัก ({settings.MAIN_DB_HOST})"
        else:
            overall_message = f"ไม่สามารถเชื่อมต่อเครื่องแม่ข่ายสำรอง ({settings.DB_HOST}) — โปรดตรวจสอบเซิร์ฟเวอร์สำรองด่วน!"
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
        "overall_status": overall_status,  # OK | WARNING | CRITICAL | OFFLINE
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

    _SNAPSHOT_CACHE[clean_mode] = {"ts": now_ts, "data": result}
    return result
