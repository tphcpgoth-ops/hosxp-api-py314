from fastapi import APIRouter, Depends, Query, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from datetime import date, datetime
from typing import Optional, List, Dict, Any

from app.core.database import get_db

router = APIRouter(prefix="/finance-debt", tags=["Finance & Debt Collection"])

# Cache โครงสร้างคอลัมน์ของตารางใน HOSxP เพื่อรองรับทุกเวอร์ชันของ HOSxP โดยไม่เกิด Unknown Column
_SCHEMA_CACHE: Dict[str, set] = {}


async def get_table_columns(db: AsyncSession, table_name: str) -> set:
    if table_name in _SCHEMA_CACHE:
        return _SCHEMA_CACHE[table_name]
    try:
        res = await db.execute(text(f"SHOW COLUMNS FROM `{table_name}`"))
        cols = {str(r[0]).lower() for r in res.fetchall()}
        _SCHEMA_CACHE[table_name] = cols
        return cols
    except Exception:
        return set()


def normalize_hn(hn: str, length: int = 9) -> str:
    cleaned = str(hn or "").strip()
    if cleaned.isdigit() and len(cleaned) < length:
        return cleaned.zfill(length)
    return cleaned


def calc_age(bday: Any) -> Optional[int]:
    if not bday:
        return None
    if isinstance(bday, str):
        try:
            bday = datetime.strptime(bday[:10], "%Y-%m-%d").date()
        except Exception:
            return None
    if hasattr(bday, "year"):
        today = date.today()
        age = today.year - bday.year - ((today.month, today.day) < (bday.month, bday.day))
        return max(0, age)
    return None


def classify_aging_bucket(days: int) -> str:
    if days <= 30:
        return "0_30"
    if days <= 60:
        return "31_60"
    if days <= 90:
        return "61_90"
    if days <= 180:
        return "91_180"
    if days <= 365:
        return "181_365"
    return "over_365"


def format_postal_address(p: Dict[str, Any]) -> Dict[str, str]:
    addr = str(p.get("addrpart") or "").strip()
    moo = str(p.get("moopart") or "").strip()
    road = str(p.get("road") or "").strip()
    tmb_name = str(p.get("tmb_name") or "").strip()
    amp_name = str(p.get("amp_name") or "").strip()
    chw_name = str(p.get("chw_name") or "").strip()
    full_ta = str(p.get("address_full") or "").strip()
    po_code = str(p.get("po_code") or p.get("ta_pocode") or "").strip()

    line1_parts = []
    if addr:
        line1_parts.append(f"บ้านเลขที่ {addr}" if not addr.startswith("บ้าน") else addr)
    if moo and moo not in ("0", "-"):
        line1_parts.append(f"หมู่ที่ {moo}")
    if road and road != "-":
        line1_parts.append(f"ถ.{road}" if not road.startswith("ถ") else road)

    line2_parts = []
    if tmb_name and amp_name and chw_name:
        is_bkk = "กรุงเทพ" in chw_name
        line2_parts.append(f"{'แขวง' if is_bkk else 'ต.'}{tmb_name}")
        line2_parts.append(f"{'เขต' if is_bkk else 'อ.'}{amp_name}")
        line2_parts.append(f"{'' if is_bkk else 'จ.'}{chw_name}")
    elif full_ta:
        line2_parts.append(full_ta)

    if po_code:
        line2_parts.append(po_code)

    line1 = " ".join(line1_parts).strip()
    line2 = " ".join(line2_parts).strip()
    full_address = " ".join([x for x in (line1, line2) if x]).strip()

    return {
        "line1": line1,
        "line2": line2,
        "postal_code": po_code,
        "full_address": full_address,
    }


async def enrich_patients(db: AsyncSession, hn_list: List[str]) -> Dict[str, Dict[str, Any]]:
    if not hn_list:
        return {}

    pt_cols = await get_table_columns(db, "patient")
    ta_cols = await get_table_columns(db, "thaiaddress")

    road_expr = "p.road" if "road" in pt_cols else "'' AS road"
    po_expr = "p.po_code" if "po_code" in pt_cols else "'' AS po_code"
    death_expr = "p.death" if "death" in pt_cols else "'N' AS death"
    inf_name_expr = "p.informname" if "informname" in pt_cols else "'' AS informname"
    inf_addr_expr = "p.informaddr" if "informaddr" in pt_cols else "'' AS informaddr"
    inf_tel_expr = "p.informtel" if "informtel" in pt_cols else "'' AS informtel"
    ta_po_expr = "ta_amp.pocode AS ta_pocode" if "pocode" in ta_cols else "'' AS ta_pocode"

    sql = text(f"""
        SELECT
            p.hn,
            p.cid,
            p.pname,
            p.fname,
            p.lname,
            p.birthday,
            {death_expr},
            p.addrpart,
            p.moopart,
            {road_expr},
            p.tmbpart,
            p.amppart,
            p.chwpart,
            {po_expr},
            p.hometel,
            {inf_name_expr},
            {inf_tel_expr},
            {inf_addr_expr},
            ta.full_name AS address_full,
            ta_tmb.name AS tmb_name,
            ta_amp.name AS amp_name,
            ta_chw.name AS chw_name,
            {ta_po_expr}
        FROM patient p
        LEFT JOIN thaiaddress ta
            ON ta.addressid = CONCAT(p.chwpart, p.amppart, p.tmbpart)
        LEFT JOIN thaiaddress ta_tmb
            ON ta_tmb.chwpart = p.chwpart AND ta_tmb.amppart = p.amppart AND ta_tmb.tmbpart = p.tmbpart AND ta_tmb.codetype = '3'
        LEFT JOIN thaiaddress ta_amp
            ON ta_amp.chwpart = p.chwpart AND ta_amp.amppart = p.amppart AND ta_amp.tmbpart = '00' AND ta_amp.codetype = '2'
        LEFT JOIN thaiaddress ta_chw
            ON ta_chw.chwpart = p.chwpart AND ta_chw.amppart = '00' AND ta_chw.tmbpart = '00' AND ta_chw.codetype = '1'
        WHERE p.hn IN :hns
    """)

    res = await db.execute(sql, {"hns": list(set(hn_list))})
    out: Dict[str, Dict[str, Any]] = {}
    for row in res.mappings().all():
        r = dict(row)
        addr_info = format_postal_address(r)
        fullname = f"{r.get('pname') or ''}{r.get('fname') or ''} {r.get('lname') or ''}".strip()
        phone = str(r.get("hometel") or "").strip()
        inform_phone = str(r.get("informtel") or "").strip()
        out[r["hn"]] = {
            "hn": r["hn"],
            "cid": str(r.get("cid") or "").strip(),
            "pname": str(r.get("pname") or "").strip(),
            "fname": str(r.get("fname") or "").strip(),
            "lname": str(r.get("lname") or "").strip(),
            "patient_name": fullname or r["hn"],
            "age": calc_age(r.get("birthday")),
            "is_deceased": str(r.get("death") or "N").upper() == "Y",
            "phone": phone or inform_phone,
            "hometel": phone,
            "inform_name": str(r.get("informname") or "").strip(),
            "inform_phone": inform_phone,
            "inform_addr": str(r.get("informaddr") or "").strip(),
            "address_line1": addr_info["line1"],
            "address_line2": addr_info["line2"],
            "postal_code": addr_info["postal_code"],
            "full_address": addr_info["full_address"],
        }
    return out


@router.get("/outstanding", summary="ดึงรายการลูกหนี้ค่ารักษาพยาบาลค้างชำระจาก HOSxP")
async def get_outstanding_debts(
    source_mode: str = Query(default="arrear", description="arrear | remain_money | both"),
    patient_type: str = Query(default="ALL", description="ALL | OPD | IPD"),
    start_date: Optional[str] = Query(default=None, description="YYYY-MM-DD"),
    end_date: Optional[str] = Query(default=None, description="YYYY-MM-DD"),
    min_amount: float = Query(default=1.0, ge=0),
    min_aging_days: int = Query(default=0, ge=0),
    search: Optional[str] = Query(default=None, description="ค้นหาด้วย HN, CID, VN, AN หรือชื่อ-สกุล"),
    exclude_claim_pttype: bool = Query(
        default=True,
        description="ในโหมด remain_money ให้กรองเฉพาะสิทธิชำระเงินเองหรือยอดที่ไม่มีใบตั้งหนี้กองทุน rcpt_debt",
    ),
    limit: int = Query(default=500, ge=1, le=2000),
    db: AsyncSession = Depends(get_db),
):
    today = date.today()
    if not end_date:
        end_date = today.strftime("%Y-%m-%d")
    if not start_date:
        start_date = date(today.year - 1, today.month, 1).strftime("%Y-%m-%d")

    search_clean = (search or "").strip()
    matched_hns: Optional[List[str]] = None

    # หากมีการระบุคำค้นหา (HN / CID / ชื่อ-สกุล) ให้ค้นหา HN จากตาราง patient ก่อนด้วย Index
    if search_clean:
        if search_clean.isdigit() and len(search_clean) <= 9:
            padded_hn = normalize_hn(search_clean)
            pt_q = await db.execute(
                text("SELECT hn FROM patient WHERE hn = :padded OR hn = :raw LIMIT 50"),
                {"padded": padded_hn, "raw": search_clean},
            )
            matched_hns = [r[0] for r in pt_q.fetchall()]
        elif search_clean.isdigit() and len(search_clean) == 13:
            pt_q = await db.execute(
                text("SELECT hn FROM patient WHERE cid = :cid LIMIT 50"),
                {"cid": search_clean},
            )
            matched_hns = [r[0] for r in pt_q.fetchall()]
        else:
            parts = search_clean.split()
            if len(parts) >= 2:
                pt_q = await db.execute(
                    text("SELECT hn FROM patient WHERE fname LIKE :fn AND lname LIKE :ln LIMIT 100"),
                    {"fn": f"%{parts[0]}%", "ln": f"%{parts[-1]}%"},
                )
            else:
                pt_q = await db.execute(
                    text("SELECT hn FROM patient WHERE fname LIKE :kw OR lname LIKE :kw OR hn = :exact LIMIT 100"),
                    {"kw": f"%{search_clean}%", "exact": search_clean},
                )
            matched_hns = [r[0] for r in pt_q.fetchall()]

    raw_items: List[Dict[str, Any]] = []
    seen_vn_an = set()

    # ─────────────────────────────────────────────────────────────────
    # 1) โหมดทะเบียนลงค้างชำระห้องการเงิน (rcpt_arrear)
    # ─────────────────────────────────────────────────────────────────
    if source_mode in ("arrear", "both"):
        arr_cols = await get_table_columns(db, "rcpt_arrear")
        if arr_cols:
            id_col = "arrear_id" if "arrear_id" in arr_cols else ("rcpt_arrear_id" if "rcpt_arrear_id" in arr_cols else "vn")
            date_col = "arrear_date" if "arrear_date" in arr_cols else "vstdate"
            amt_col = "amount" if "amount" in arr_cols else "total_amount"
            pt_type_expr = "UPPER(COALESCE(a.pt_type, ''))" if "pt_type" in arr_cols else "''"
            # ใน HOSxP ตาราง rcpt_arrear เมื่อ pt_type = 'IPD' ค่า AN มักถูกเก็บไว้ในคอลัมน์ vn (9 หลัก) และ a.an เป็น NULL
            eff_an_expr = (
                "CASE WHEN UPPER(COALESCE(a.pt_type, '')) = 'IPD' THEN COALESCE(NULLIF(a.an, ''), a.vn) ELSE NULLIF(a.an, '') END"
                if ("pt_type" in arr_cols and "an" in arr_cols)
                else ("a.vn" if "pt_type" in arr_cols else ("a.an" if "an" in arr_cols else "ov.an"))
            )
            eff_vn_expr = (
                "CASE WHEN UPPER(COALESCE(a.pt_type, '')) = 'IPD' THEN '' ELSE COALESCE(a.vn, '') END"
                if "pt_type" in arr_cols
                else ("COALESCE(a.vn, '')" if "vn" in arr_cols else "''")
            )
            pttype_join_col = "a.pttype" if "pttype" in arr_cols else "COALESCE(i.pttype, ov.pttype)"
            rcpno_expr = "COALESCE(a.rcpno, '')" if "rcpno" in arr_cols else "''"
            fin_no_expr = "COALESCE(a.finance_number, '')" if "finance_number" in arr_cols else "''"
            staff_expr = "COALESCE(a.staff, '')" if "staff" in arr_cols else "''"

            where_clauses = [
                f"a.{date_col} BETWEEN :start_date AND :end_date",
                f"COALESCE(a.{amt_col}, 0) >= :min_amount",
            ]
            if "paid" in arr_cols:
                # HOSxP เก็บ paid เป็น char(1) ('N' = ยังไม่ชำระ, 'Y' = ชำระแล้ว)
                where_clauses.append("UPPER(COALESCE(a.paid, 'N')) <> 'Y'")
            if "clear_arrear" in arr_cols:
                where_clauses.append("UPPER(COALESCE(a.clear_arrear, 'N')) <> 'Y'")
            if "pt_type" in arr_cols and patient_type in ("OPD", "IPD"):
                if patient_type == "IPD":
                    where_clauses.append("UPPER(COALESCE(a.pt_type, '')) = 'IPD'")
                else:
                    where_clauses.append("UPPER(COALESCE(a.pt_type, 'OPD')) <> 'IPD'")

            params: Dict[str, Any] = {
                "start_date": start_date,
                "end_date": end_date,
                "min_amount": min_amount,
                "lim": limit,
            }

            if search_clean:
                if matched_hns:
                    where_clauses.append("(a.hn IN :hns OR a.vn = :raw_kw" + (" OR a.an = :raw_kw)" if "an" in arr_cols else ")"))
                    params["hns"] = matched_hns
                    params["raw_kw"] = search_clean
                else:
                    where_clauses.append("(a.vn = :raw_kw" + (" OR a.an = :raw_kw)" if "an" in arr_cols else ")"))
                    params["raw_kw"] = search_clean

            where_sql = " AND ".join(where_clauses)
            arr_sql = text(f"""
                SELECT
                    a.{id_col} AS arrear_id,
                    a.hn,
                    {pt_type_expr} AS raw_pt_type,
                    {eff_vn_expr} AS eff_vn,
                    {eff_an_expr} AS eff_an,
                    a.{date_col} AS arrear_date,
                    COALESCE(a.{amt_col}, 0) AS arrear_amount,
                    {rcpno_expr} AS rcpno,
                    {fin_no_expr} AS finance_number,
                    {staff_expr} AS staff,
                    ov.vstdate,
                    vs.income AS opd_income,
                    GREATEST(0, COALESCE(vs.paid_money, 0) - COALESCE(vs.remain_money, 0)) AS opd_paid,
                    i.regdate,
                    i.dchdate,
                    ans.income AS ipd_income,
                    GREATEST(0, COALESCE(ans.paid_money, 0) - COALESCE(ans.remain_money, 0)) AS ipd_paid,
                    pt_t.pttype AS pttype_code,
                    pt_t.name AS pttype_name,
                    pt_t.paidst
                FROM rcpt_arrear a
                LEFT JOIN ovst ov ON ov.vn = ({eff_vn_expr})
                LEFT JOIN vn_stat vs ON vs.vn = ({eff_vn_expr})
                LEFT JOIN ipt i ON i.an = ({eff_an_expr})
                LEFT JOIN an_stat ans ON ans.an = ({eff_an_expr})
                LEFT JOIN pttype pt_t ON pt_t.pttype = {pttype_join_col}
                WHERE {where_sql}
                ORDER BY a.{date_col} DESC, a.{id_col} DESC
                LIMIT :lim
            """)

            arr_res = await db.execute(arr_sql, params)
            for row in arr_res.mappings().all():
                r = dict(row)
                an_val = str(r.get("eff_an") or "").strip()
                vn_val = str(r.get("eff_vn") or "").strip()
                is_ipd = r.get("raw_pt_type") == "IPD" or bool(an_val)
                ptype = "IPD" if is_ipd else "OPD"

                if patient_type in ("OPD", "IPD") and ptype != patient_type:
                    continue

                svc_dt = r.get("regdate") if is_ipd else (r.get("vstdate") or r.get("arrear_date"))
                if is_ipd and not svc_dt:
                    svc_dt = r.get("arrear_date")
                dch_dt = r.get("dchdate") if is_ipd else None
                ref_dt = dch_dt or svc_dt or r.get("arrear_date")

                if isinstance(ref_dt, str):
                    try:
                        ref_date_obj = datetime.strptime(ref_dt[:10], "%Y-%m-%d").date()
                    except Exception:
                        ref_date_obj = today
                elif hasattr(ref_dt, "year"):
                    ref_date_obj = ref_dt
                else:
                    ref_date_obj = today

                aging_days = max(0, (today - ref_date_obj).days)
                if aging_days < min_aging_days:
                    continue

                debt_amt = round(float(r.get("arrear_amount") or 0), 2)
                visit_inc = float((r.get("ipd_income") if is_ipd else r.get("opd_income")) or 0)
                total_inc = max(debt_amt, visit_inc) if visit_inc > 0 else debt_amt
                paid_amt = round(float((r.get("ipd_paid") if is_ipd else r.get("opd_paid")) or 0), 2)

                if vn_val:
                    seen_vn_an.add(f"vn:{vn_val}")
                if an_val:
                    seen_vn_an.add(f"an:{an_val}")

                fin_note = f"เลขการเงิน {r['finance_number']}" if r.get("finance_number") and r["finance_number"] != "0000000" else ""

                raw_items.append({
                    "item_key": f"arrear:{r['arrear_id']}",
                    "source_type": "rcpt_arrear",
                    "arrear_id": str(r["arrear_id"]),
                    "hn": str(r.get("hn") or "").strip(),
                    "vn": vn_val,
                    "an": an_val,
                    "patient_type": ptype,
                    "service_date": svc_dt.isoformat() if hasattr(svc_dt, "isoformat") else (str(svc_dt)[:10] if svc_dt else ""),
                    "discharge_date": dch_dt.isoformat() if hasattr(dch_dt, "isoformat") else (str(dch_dt)[:10] if dch_dt else ""),
                    "arrear_date": r["arrear_date"].isoformat() if hasattr(r.get("arrear_date"), "isoformat") else str(r.get("arrear_date") or "")[:10],
                    "aging_days": aging_days,
                    "aging_bucket": classify_aging_bucket(aging_days),
                    "pttype_code": str(r.get("pttype_code") or "").strip(),
                    "pttype_name": str(r.get("pttype_name") or "").strip(),
                    "paidst": str(r.get("paidst") or "").strip(),
                    "total_income": round(total_inc, 2),
                    "paid_amount": paid_amt,
                    "debt_amount": debt_amt,
                    "note": fin_note,
                    "staff": str(r.get("staff") or "").strip(),
                })

    # ─────────────────────────────────────────────────────────────────
    # 2) โหมดยอดคงค้างระดับ Visit/AN (vn_stat / an_stat remain_money > 0)
    # ─────────────────────────────────────────────────────────────────
    if source_mode in ("remain_money", "both"):
        debt_cols = await get_table_columns(db, "rcpt_debt")
        has_rcpt_debt = bool(debt_cols)

        # 2.1 OPD (vn_stat)
        if patient_type in ("ALL", "OPD") and len(raw_items) < limit:
            opd_where = [
                "v.vstdate BETWEEN :start_date AND :end_date",
                "COALESCE(v.remain_money, 0) >= :min_amount",
                "(ov.an IS NULL OR ov.an = '')",
            ]
            opd_params: Dict[str, Any] = {
                "start_date": start_date,
                "end_date": end_date,
                "min_amount": min_amount,
                "lim": max(1, limit - len(raw_items)),
            }
            if exclude_claim_pttype:
                if has_rcpt_debt and "vn" in debt_cols:
                    opd_where.append("rd.vn IS NULL")
                opd_where.append("COALESCE(pt_t.paidst, '01') IN ('01', '03', '')")

            if search_clean:
                if matched_hns:
                    opd_where.append("(v.hn IN :hns OR v.vn = :raw_kw)")
                    opd_params["hns"] = matched_hns
                    opd_params["raw_kw"] = search_clean
                else:
                    opd_where.append("v.vn = :raw_kw")
                    opd_params["raw_kw"] = search_clean

            rd_join = "LEFT JOIN rcpt_debt rd ON rd.vn = v.vn" if (has_rcpt_debt and "vn" in debt_cols) else ""
            opd_sql = text(f"""
                SELECT
                    v.vn,
                    v.hn,
                    v.vstdate,
                    v.pttype AS pttype_code,
                    pt_t.name AS pttype_name,
                    pt_t.paidst,
                    COALESCE(v.income, 0) AS total_income,
                    GREATEST(0, COALESCE(v.paid_money, 0) - COALESCE(v.remain_money, 0)) AS paid_money,
                    COALESCE(v.remain_money, 0) AS remain_money
                FROM vn_stat v
                INNER JOIN ovst ov ON ov.vn = v.vn
                LEFT JOIN pttype pt_t ON pt_t.pttype = v.pttype
                {rd_join}
                WHERE {' AND '.join(opd_where)}
                ORDER BY v.vstdate DESC
                LIMIT :lim
            """)
            opd_res = await db.execute(opd_sql, opd_params)
            for row in opd_res.mappings().all():
                r = dict(row)
                vn_val = str(r["vn"]).strip()
                if f"vn:{vn_val}" in seen_vn_an:
                    continue
                svc_dt = r.get("vstdate")
                ref_date_obj = svc_dt if hasattr(svc_dt, "year") else today
                aging_days = max(0, (today - ref_date_obj).days)
                if aging_days < min_aging_days:
                    continue

                raw_items.append({
                    "item_key": f"vn:{vn_val}",
                    "source_type": "vn_stat",
                    "arrear_id": None,
                    "hn": str(r.get("hn") or "").strip(),
                    "vn": vn_val,
                    "an": "",
                    "patient_type": "OPD",
                    "service_date": svc_dt.isoformat() if hasattr(svc_dt, "isoformat") else str(svc_dt or "")[:10],
                    "discharge_date": "",
                    "arrear_date": svc_dt.isoformat() if hasattr(svc_dt, "isoformat") else str(svc_dt or "")[:10],
                    "aging_days": aging_days,
                    "aging_bucket": classify_aging_bucket(aging_days),
                    "pttype_code": str(r.get("pttype_code") or "").strip(),
                    "pttype_name": str(r.get("pttype_name") or "").strip(),
                    "paidst": str(r.get("paidst") or "").strip(),
                    "total_income": round(float(r.get("total_income") or 0), 2),
                    "paid_amount": round(float(r.get("paid_money") or 0), 2),
                    "debt_amount": round(float(r.get("remain_money") or 0), 2),
                    "note": "",
                    "staff": "",
                })

        # 2.2 IPD (an_stat + ipt)
        if patient_type in ("ALL", "IPD") and len(raw_items) < limit:
            ipd_where = [
                "i.dchdate IS NOT NULL",
                "i.dchdate BETWEEN :start_date AND :end_date",
                "COALESCE(ans.remain_money, 0) >= :min_amount",
            ]
            ipd_params: Dict[str, Any] = {
                "start_date": start_date,
                "end_date": end_date,
                "min_amount": min_amount,
                "lim": max(1, limit - len(raw_items)),
            }
            if exclude_claim_pttype:
                if has_rcpt_debt and "an" in debt_cols:
                    ipd_where.append("rd.an IS NULL")
                ipd_where.append("COALESCE(pt_t.paidst, '01') IN ('01', '03', '')")

            if search_clean:
                if matched_hns:
                    ipd_where.append("(ans.hn IN :hns OR ans.an = :raw_kw)")
                    ipd_params["hns"] = matched_hns
                    ipd_params["raw_kw"] = search_clean
                else:
                    ipd_where.append("ans.an = :raw_kw")
                    ipd_params["raw_kw"] = search_clean

            rd_ipd_join = "LEFT JOIN rcpt_debt rd ON rd.an = ans.an" if (has_rcpt_debt and "an" in debt_cols) else ""
            ipd_sql = text(f"""
                SELECT
                    ans.an,
                    i.vn,
                    ans.hn,
                    i.regdate,
                    i.dchdate,
                    ans.pttype AS pttype_code,
                    pt_t.name AS pttype_name,
                    pt_t.paidst,
                    COALESCE(ans.income, 0) AS total_income,
                    GREATEST(0, COALESCE(ans.paid_money, 0) - COALESCE(ans.remain_money, 0)) AS paid_money,
                    COALESCE(ans.remain_money, 0) AS remain_money
                FROM an_stat ans
                INNER JOIN ipt i ON i.an = ans.an
                LEFT JOIN pttype pt_t ON pt_t.pttype = ans.pttype
                {rd_ipd_join}
                WHERE {' AND '.join(ipd_where)}
                ORDER BY i.dchdate DESC
                LIMIT :lim
            """)
            ipd_res = await db.execute(ipd_sql, ipd_params)
            for row in ipd_res.mappings().all():
                r = dict(row)
                an_val = str(r["an"]).strip()
                if f"an:{an_val}" in seen_vn_an:
                    continue
                reg_dt = r.get("regdate")
                dch_dt = r.get("dchdate")
                ref_date_obj = dch_dt if hasattr(dch_dt, "year") else today
                aging_days = max(0, (today - ref_date_obj).days)
                if aging_days < min_aging_days:
                    continue

                raw_items.append({
                    "item_key": f"an:{an_val}",
                    "source_type": "an_stat",
                    "arrear_id": None,
                    "hn": str(r.get("hn") or "").strip(),
                    "vn": str(r.get("vn") or "").strip(),
                    "an": an_val,
                    "patient_type": "IPD",
                    "service_date": reg_dt.isoformat() if hasattr(reg_dt, "isoformat") else str(reg_dt or "")[:10],
                    "discharge_date": dch_dt.isoformat() if hasattr(dch_dt, "isoformat") else str(dch_dt or "")[:10],
                    "arrear_date": dch_dt.isoformat() if hasattr(dch_dt, "isoformat") else str(dch_dt or "")[:10],
                    "aging_days": aging_days,
                    "aging_bucket": classify_aging_bucket(aging_days),
                    "pttype_code": str(r.get("pttype_code") or "").strip(),
                    "pttype_name": str(r.get("pttype_name") or "").strip(),
                    "paidst": str(r.get("paidst") or "").strip(),
                    "total_income": round(float(r.get("total_income") or 0), 2),
                    "paid_amount": round(float(r.get("paid_money") or 0), 2),
                    "debt_amount": round(float(r.get("remain_money") or 0), 2),
                    "note": "",
                    "staff": "",
                })

    # เติมข้อมูลชื่อ ที่อยู่ไปรษณีย์ และเบอร์โทรของผู้ป่วยแบบ Batch Indexed Query
    all_hns = [item["hn"] for item in raw_items if item.get("hn")]
    patient_map = await enrich_patients(db, all_hns)

    aging_summary = {
        "0_30": {"count": 0, "amount": 0.0},
        "31_60": {"count": 0, "amount": 0.0},
        "61_90": {"count": 0, "amount": 0.0},
        "91_180": {"count": 0, "amount": 0.0},
        "181_365": {"count": 0, "amount": 0.0},
        "over_365": {"count": 0, "amount": 0.0},
    }

    total_debt = 0.0
    opd_debt = 0.0
    ipd_debt = 0.0
    unique_hns = set()

    enriched_items = []
    for item in raw_items:
        p = patient_map.get(item["hn"], {})
        merged = {
            **item,
            "cid": p.get("cid", ""),
            "patient_name": p.get("patient_name", item["hn"]),
            "age": p.get("age"),
            "is_deceased": p.get("is_deceased", False),
            "phone": p.get("phone", ""),
            "inform_name": p.get("inform_name", ""),
            "inform_phone": p.get("inform_phone", ""),
            "address_line1": p.get("address_line1", ""),
            "address_line2": p.get("address_line2", ""),
            "postal_code": p.get("postal_code", ""),
            "full_address": p.get("full_address", ""),
        }
        enriched_items.append(merged)

        amt = float(item["debt_amount"])
        total_debt += amt
        if item["patient_type"] == "IPD":
            ipd_debt += amt
        else:
            opd_debt += amt
        unique_hns.add(item["hn"])

        b = item["aging_bucket"]
        if b in aging_summary:
            aging_summary[b]["count"] += 1
            aging_summary[b]["amount"] = round(aging_summary[b]["amount"] + amt, 2)

    return {
        "source_mode": source_mode,
        "start_date": start_date,
        "end_date": end_date,
        "summary": {
            "total_items": len(enriched_items),
            "total_patients": len(unique_hns),
            "total_debt_amount": round(total_debt, 2),
            "opd_debt_amount": round(opd_debt, 2),
            "ipd_debt_amount": round(ipd_debt, 2),
            "aging": aging_summary,
        },
        "data": enriched_items,
    }


@router.get("/expense-breakdown", summary="แจกแจงรายละเอียดหมวดค่ารักษาพยาบาลราย VN หรือ AN")
async def get_expense_breakdown(
    vn: Optional[str] = Query(default=None),
    an: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    vn_clean = (vn or "").strip()
    an_clean = (an or "").strip()
    if not vn_clean and not an_clean:
        raise HTTPException(status_code=400, detail="กรุณาระบุ vn หรือ an อย่างน้อย 1 ค่า")

    cond = "o.an = :ref_id" if an_clean else "o.vn = :ref_id"
    ref_val = an_clean if an_clean else vn_clean

    sql = text(f"""
        SELECT
            o.income AS income_code,
            COALESCE(inc.name, CONCAT('หมวด ', o.income)) AS income_name,
            COUNT(*) AS item_count,
            ROUND(COALESCE(SUM(o.sum_price), 0), 2) AS total_price
        FROM opitemrece o
        LEFT JOIN income inc ON inc.income = o.income
        WHERE {cond}
          AND COALESCE(o.sum_price, 0) > 0
        GROUP BY o.income, inc.name
        ORDER BY o.income ASC
    """)
    res = await db.execute(sql, {"ref_id": ref_val})
    rows = [dict(r) for r in res.mappings().all()]
    grand_total = round(sum(float(r.get("total_price") or 0) for r in rows), 2)

    return {
        "vn": vn_clean,
        "an": an_clean,
        "grand_total": grand_total,
        "categories": rows,
    }


class ReconcileCheckItem(BaseModel):
    item_id: int
    source_type: str = "rcpt_arrear"
    arrear_id: Optional[str] = None
    vn: Optional[str] = None
    an: Optional[str] = None
    hn: Optional[str] = None


class ReconcileCheckRequest(BaseModel):
    items: List[ReconcileCheckItem] = Field(..., max_length=500)


@router.post("/reconcile-check", summary="ตรวจสอบสถานะการชำระเงินล่าสุดจาก HOSxP สำหรับทะเบียนหนังสือติดตามหนี้")
async def reconcile_payment_status(
    payload: ReconcileCheckRequest,
    db: AsyncSession = Depends(get_db),
):
    if not payload.items:
        return {"results": []}

    arr_cols = await get_table_columns(db, "rcpt_arrear")
    rcpt_cols = await get_table_columns(db, "rcpt_print")

    arrear_ids = [str(i.arrear_id).strip() for i in payload.items if i.arrear_id]
    vns = [str(i.vn).strip() for i in payload.items if i.vn]
    ans = [str(i.an).strip() for i in payload.items if i.an]

    arrear_map: Dict[str, Dict[str, Any]] = {}
    if arrear_ids and arr_cols:
        id_col = "arrear_id" if "arrear_id" in arr_cols else ("rcpt_arrear_id" if "rcpt_arrear_id" in arr_cols else "")
        if id_col:
            amt_col = "amount" if "amount" in arr_cols else "total_amount"
            paid_expr = "COALESCE(paid, 'N')" if "paid" in arr_cols else "'N'"
            rcpno_expr = "COALESCE(rcpno, '')" if "rcpno" in arr_cols else "''"
            q = await db.execute(
                text(f"""
                    SELECT
                        {id_col} AS arrear_id,
                        COALESCE({amt_col}, 0) AS amount,
                        {paid_expr} AS paid_flag,
                        {rcpno_expr} AS rcpno
                    FROM rcpt_arrear
                    WHERE {id_col} IN :ids
                """),
                {"ids": list(set(arrear_ids))},
            )
            for r in q.mappings().all():
                arrear_map[str(r["arrear_id"])] = dict(r)

    vn_map: Dict[str, Dict[str, Any]] = {}
    if vns:
        q = await db.execute(
            text("SELECT vn, COALESCE(paid_money, 0) AS paid_money, COALESCE(remain_money, 0) AS remain_money FROM vn_stat WHERE vn IN :vns"),
            {"vns": list(set(vns))},
        )
        for r in q.mappings().all():
            vn_map[str(r["vn"])] = dict(r)

    an_map: Dict[str, Dict[str, Any]] = {}
    if ans:
        q = await db.execute(
            text("SELECT an, COALESCE(paid_money, 0) AS paid_money, COALESCE(remain_money, 0) AS remain_money FROM an_stat WHERE an IN :ans"),
            {"ans": list(set(ans))},
        )
        for r in q.mappings().all():
            an_map[str(r["an"])] = dict(r)

    rcpt_by_vn: Dict[str, str] = {}
    if (vns or ans) and rcpt_cols and "vn" in rcpt_cols:
        keys = list(set(vns + ans))
        bill_col = "rcpno" if "rcpno" in rcpt_cols else ("bill_number" if "bill_number" in rcpt_cols else "finance_number")
        if bill_col in rcpt_cols:
            status_cond = "AND COALESCE(status, '') <> 'CANCEL'" if "status" in rcpt_cols else ""
            q = await db.execute(
                text(f"SELECT vn, {bill_col} AS rcpt_no FROM rcpt_print WHERE vn IN :keys {status_cond}"),
                {"keys": keys},
            )
            for r in q.mappings().all():
                if r.get("rcpt_no"):
                    rcpt_by_vn[str(r["vn"])] = str(r["rcpt_no"])

    results = []
    for item in payload.items:
        is_cleared = False
        remaining = None
        paid_now = None
        rcpt_no = rcpt_by_vn.get(str(item.an or "")) or rcpt_by_vn.get(str(item.vn or "")) or ""

        if item.arrear_id and str(item.arrear_id) in arrear_map:
            ar = arrear_map[str(item.arrear_id)]
            amt = float(ar.get("amount") or 0)
            is_cleared = str(ar.get("paid_flag") or "N").upper() == "Y"
            paid_now = amt if is_cleared else 0.0
            remaining = 0.0 if is_cleared else amt
            if ar.get("rcpno"):
                rcpt_no = str(ar["rcpno"])
        elif item.an and str(item.an) in an_map:
            an_r = an_map[str(item.an)]
            paid_now = float(an_r.get("paid_money") or 0)
            remaining = round(float(an_r.get("remain_money") or 0), 2)
            is_cleared = remaining <= 0.01
        elif item.vn and str(item.vn) in vn_map:
            vn_r = vn_map[str(item.vn)]
            paid_now = float(vn_r.get("paid_money") or 0)
            remaining = round(float(vn_r.get("remain_money") or 0), 2)
            is_cleared = remaining <= 0.01

        results.append({
            "item_id": item.item_id,
            "is_cleared": is_cleared,
            "remaining_amount": remaining,
            "paid_amount": paid_now,
            "hosxp_rcpt_no": rcpt_no,
        })

    return {"results": results}
