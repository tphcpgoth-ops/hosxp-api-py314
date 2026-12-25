import base64
import datetime
import re
from typing import Any, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import bindparam, text
from app.core.database import get_db
from app.core.security import validate_api_key

router = APIRouter(
    prefix="/ward",
    tags=["Ward"],
    responses={404: {"description": "Not found"}},
)


def _to_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if f > 0 else None
    s = str(val).strip().replace(",", "")
    if not s:
        return None
    m = re.search(r"[-+]?\d*\.?\d+", s)
    if not m:
        return None
    try:
        f = float(m.group(0))
        return f
    except ValueError:
        return None


def _combine_dt(d: Any, t: Any) -> Optional[datetime.datetime]:
    if d is None:
        return None
    if isinstance(d, datetime.datetime):
        return d
    if not isinstance(d, datetime.date):
        try:
            d = datetime.date.fromisoformat(str(d)[:10])
        except Exception:
            return None

    tm = datetime.time(0, 0, 0)
    if isinstance(t, datetime.time):
        tm = t
    elif isinstance(t, datetime.timedelta):
        total_sec = int(t.total_seconds()) % 86400
        tm = datetime.time(total_sec // 3600, (total_sec % 3600) // 60, total_sec % 60)
    elif t is not None:
        ts = str(t).strip()
        parts = ts.split(":")
        if len(parts) >= 2:
            try:
                hh = max(0, min(23, int(parts[0])))
                mm = max(0, min(59, int(parts[1])))
                ss = max(0, min(59, int(float(parts[2])))) if len(parts) > 2 else 0
                tm = datetime.time(hh, mm, ss)
            except Exception:
                pass
    return datetime.datetime.combine(d, tm)


def _compute_mews(
    temp: Optional[float],
    pulse: Optional[float],
    rr: Optional[float],
    bps: Optional[float],
    spo2: Optional[float],
) -> Optional[int]:
    """คำนวณคะแนนสัญญาณเตือนภัยล่วงหน้า (SOS / Modified Early Warning Score)"""
    has_any = any(v is not None and v > 0 for v in (temp, pulse, rr, bps, spo2))
    if not has_any:
        return None

    score = 0
    if temp is not None and temp > 0:
        if temp <= 35.0:
            score += 2
        elif temp <= 36.0:
            score += 1
        elif temp >= 39.0:
            score += 2
        elif temp >= 38.1:
            score += 1

    if bps is not None and bps > 0:
        if bps <= 70:
            score += 3
        elif bps <= 80:
            score += 2
        elif bps <= 100:
            score += 1
        elif bps >= 200:
            score += 2

    if pulse is not None and pulse > 0:
        if pulse <= 40:
            score += 2
        elif pulse <= 50:
            score += 1
        elif pulse >= 130:
            score += 3
        elif pulse >= 111:
            score += 2
        elif pulse >= 101:
            score += 1

    if rr is not None and rr > 0:
        if rr <= 8:
            score += 2
        elif rr >= 30:
            score += 3
        elif rr >= 21:
            score += 2
        elif rr >= 15:
            score += 1

    if spo2 is not None and spo2 > 0:
        if spo2 <= 91:
            score += 3
        elif spo2 <= 93:
            score += 2
        elif spo2 <= 95:
            score += 1

    return score


@router.get("/active-wards", summary="รายชื่อตึกผู้ป่วยใน")
async def get_active_wards(
    db: AsyncSession = Depends(get_db)
):
    sql = "SELECT ward, name, COALESCE(bedcount, 0) AS bedcount FROM ward WHERE ward_active = 'Y' ORDER BY ward ASC"
    result = await db.execute(text(sql))
    rows = result.mappings().all()
    return {"data": [dict(r) for r in rows]}


@router.get("/lab-items/search", summary="ค้นหารายการตรวจ Lab สำหรับตั้งกฎแจ้งเตือน", dependencies=[Depends(validate_api_key)])
async def search_lab_items(
    q: str = Query(default="", description="คำค้นหาชื่อหรือรหัส Lab"),
    db: AsyncSession = Depends(get_db),
):
    kw = f"%{q.strip()}%"
    if q.strip():
        sql = """
            SELECT lab_items_code, lab_items_name, lab_items_unit, lab_items_normal_value
            FROM lab_items
            WHERE lab_items_name LIKE :kw OR lab_items_code LIKE :kw
            ORDER BY lab_items_name ASC
            LIMIT 40
        """
        res = await db.execute(text(sql), {"kw": kw})
    else:
        sql = """
            SELECT lab_items_code, lab_items_name, lab_items_unit, lab_items_normal_value
            FROM lab_items
            WHERE lab_items_name IS NOT NULL AND lab_items_name <> ''
            ORDER BY lab_items_code ASC
            LIMIT 40
        """
        res = await db.execute(text(sql))

    return {"data": [dict(r) for r in res.mappings().all()]}


@router.get("/{ward_id}/summary", summary="สรุปข้อมูลตึกผู้ป่วยใน", dependencies=[Depends(validate_api_key)])
async def get_ward_summary(
    ward_id: str,
    db: AsyncSession = Depends(get_db)
):
    sql1 = """
        SELECT COUNT(*) AS wtotal,
        (SELECT SUM(bedcount) FROM ward WHERE ward = :ward) AS bedcount,
        (SELECT SUM(bedcount) FROM ward WHERE ward = :ward)-COUNT(*) AS wblank,
        SUM(IF(ward = :ward,1,0)) AS wardn,
        (SELECT SUM(bedcount) FROM ward WHERE ward = :ward)-SUM(IF(ward = :ward,1,0)) AS wardnb
        FROM ipt WHERE dchdate IS NULL 
    """
    sql2 = "SELECT COUNT(*) AS admittoday FROM ipt WHERE regdate = CURRENT_DATE() AND ward = :ward"
    sql3 = "SELECT COUNT(*) AS dchtoday FROM ipt WHERE dchdate = CURRENT_DATE() AND ward = :ward"
    sql4 = "SELECT COUNT(*) AS movetoday FROM iptbedmove WHERE movedate = CURRENT_DATE() AND (nward = :ward OR oward = :ward)"
    sql5 = """
        SELECT SUM(inc05) AS inc05, SUM(inc09) AS inc09, SUM(inc12) AS inc12, SUM(income) AS sumincome
        FROM an_stat WHERE dchdate IS NULL AND ward = :ward
    """

    async def fetch_one(sql, params):
        res = await db.execute(text(sql), params)
        return dict(res.mappings().first() or {})

    params = {"ward": ward_id}
    res1 = await fetch_one(sql1, params)
    res2 = await fetch_one(sql2, params)
    res3 = await fetch_one(sql3, params)
    res4 = await fetch_one(sql4, params)
    res5 = await fetch_one(sql5, params)

    summary = {**res1, **res2, **res3, **res4, **res5}
    for k, v in summary.items():
        if v is None:
            summary[k] = 0

    return {"data": summary}


@router.get("/{ward_id}/patients", summary="รายชื่อผู้ป่วยในตึก", dependencies=[Depends(validate_api_key)])
async def get_ward_patients(
    ward_id: str,
    db: AsyncSession = Depends(get_db)
):
    sql = """
        SELECT i.an, i.hn, i.regdate, i.dchdate, i.pttype, i.ward, i.admdoctor,
               a.bedno, p.pname, p.fname, p.lname, p.sex, p.drugallergy,
               s.income, s.age_y, s.admdate,
               pt.name AS pttypename, pm.image, d.name AS doctorname
        FROM ipt i 
        LEFT OUTER JOIN an_stat s ON s.an = i.an
        LEFT OUTER JOIN iptadm a ON a.an = i.an
        LEFT OUTER JOIN patient p ON p.hn = i.hn
        LEFT OUTER JOIN pttype pt ON pt.pttype = i.pttype
        LEFT OUTER JOIN patient_image pm ON pm.hn = i.hn
        LEFT OUTER JOIN doctor d ON d.code = i.admdoctor
        WHERE i.dchdate IS NULL AND i.ward = :ward
        ORDER BY a.bedno ASC 
    """
    result = await db.execute(text(sql), {"ward": ward_id})
    rows = result.mappings().all()

    data = []
    for row in rows:
        d = dict(row)
        if d.get("image"):
            d["image"] = base64.b64encode(d["image"]).decode("utf-8")
        else:
            d["image"] = None
        data.append(d)

    return {"data": data}


@router.get("/{ward_id}/bed-monitor", summary="ข้อมูลผังเตียง สัญญาณชีพ สถานะคลินิก และผล Lab แบบ Live สำหรับจอมอนิเตอร์", dependencies=[Depends(validate_api_key)])
async def get_ward_bed_monitor(
    ward_id: str,
    include_images: bool = Query(default=True),
    db: AsyncSession = Depends(get_db),
):
    now = datetime.datetime.now()

    # 1. ข้อมูลตึก (Ward Info & Summary Today)
    w_res = await db.execute(
        text("SELECT ward, name, COALESCE(bedcount, 0) AS bedcount FROM ward WHERE ward = :ward LIMIT 1"),
        {"ward": ward_id},
    )
    ward_info = dict(w_res.mappings().first() or {"ward": ward_id, "name": f"ตึก {ward_id}", "bedcount": 0})

    stat_res = await db.execute(
        text("""
            SELECT
                (SELECT COUNT(*) FROM ipt WHERE regdate = CURDATE() AND ward = :ward) AS admit_today,
                (SELECT COUNT(*) FROM ipt WHERE dchdate = CURDATE() AND ward = :ward) AS dch_today,
                (SELECT COUNT(*) FROM iptbedmove WHERE movedate = CURDATE() AND (nward = :ward OR oward = :ward)) AS move_today
        """),
        {"ward": ward_id},
    )
    stat_row = dict(stat_res.mappings().first() or {})

    # 2. ดึงผังห้องและเตียงทั้งหมดของตึกจาก roomno + bedno
    rooms_res = await db.execute(
        text("SELECT roomno, name FROM roomno WHERE ward = :ward ORDER BY roomno ASC"),
        {"ward": ward_id},
    )
    rooms = [dict(r) for r in rooms_res.mappings().all()]
    room_map = {str(r["roomno"]).strip(): r["name"] for r in rooms}

    beds_res = await db.execute(
        text("""
            SELECT b.bedno, b.bedname, b.bedtype, b.roomno, r.name AS room_name,
                   b.bed_lock, b.is_spare, b.bed_order, b.bed_status_type_id
            FROM bedno b
            INNER JOIN roomno r ON r.roomno = b.roomno
            WHERE r.ward = :ward
            ORDER BY COALESCE(b.bed_order, 9999) ASC, b.bedno ASC
        """),
        {"ward": ward_id},
    )
    physical_beds = [dict(r) for r in beds_res.mappings().all()]

    # 3. ดึงผู้ป่วยที่กำลัง Admit อยู่ในตึกปัจจุบันพร้อมข้อมูลคลินิกและ opdscreen แรกรับ
    img_col = "pm.image AS raw_image," if include_images else "NULL AS raw_image,"
    img_join = "LEFT OUTER JOIN patient_image pm ON pm.hn = i.hn" if include_images else ""

    pts_sql = f"""
        SELECT
            i.an, i.hn, i.vn, i.regdate, i.regtime, i.ward, i.admdoctor, i.incharge_doctor,
            i.prediag, i.provision_dx, i.provision_dx_icd, i.ipt_severe_type_id,
            i.no_food, i.no_visit, i.confirm_discharge, i.estimate_discharge_date,
            i.home_leave_status, i.operation_status, i.ergent, i.cur_bedno, i.bw,
            COALESCE(NULLIF(TRIM(a.bedno), ''), NULLIF(TRIM(i.cur_bedno), '')) AS assigned_bedno,
            a.roomno AS assigned_roomno,
            p.pname, p.fname, p.lname, p.sex, p.birthday, p.drugallergy,
            COALESCE(s.age_y, TIMESTAMPDIFF(YEAR, p.birthday, CURDATE())) AS age_y,
            COALESCE(s.age_m, 0) AS age_m,
            COALESCE(s.admdate, DATEDIFF(CURDATE(), i.regdate)) AS admdate,
            COALESCE(s.income, 0) AS income,
            s.pdx,
            icd.name AS pdx_name,
            icd.tname AS pdx_tname,
            pt.name AS pttypename,
            COALESCE(d.name, d2.name) AS doctorname,
            sev.ipt_severe_type_name AS severe_name,
            {img_col}
            o.temperature AS opd_temp,
            o.pulse AS opd_pulse,
            o.rr AS opd_rr,
            o.bps AS opd_bps,
            o.bpd AS opd_bpd,
            COALESCE(o.o2sat, o.spo2) AS opd_spo2,
            o.sos_score AS opd_sos,
            o.fbs AS opd_fbs,
            o.vstdate AS opd_date,
            o.vsttime AS opd_time
        FROM ipt i
        LEFT OUTER JOIN an_stat s ON s.an = i.an
        LEFT OUTER JOIN icd101 icd ON icd.code = s.pdx
        LEFT OUTER JOIN iptadm a ON a.an = i.an
        LEFT OUTER JOIN patient p ON p.hn = i.hn
        LEFT OUTER JOIN pttype pt ON pt.pttype = i.pttype
        LEFT OUTER JOIN doctor d ON d.code = i.admdoctor
        LEFT OUTER JOIN doctor d2 ON d2.code = i.incharge_doctor
        LEFT OUTER JOIN ipt_severe_type sev ON sev.ipt_severe_type_id = i.ipt_severe_type_id
        LEFT OUTER JOIN opdscreen o ON o.vn = i.vn
        {img_join}
        WHERE i.dchdate IS NULL AND i.ward = :ward
        ORDER BY assigned_bedno ASC, i.regdate DESC
    """
    pts_res = await db.execute(text(pts_sql), {"ward": ward_id})
    raw_patients = [dict(r) for r in pts_res.mappings().all()]

    ans = [str(p["an"]) for p in raw_patients if p.get("an")]
    vns = [str(p["vn"]) for p in raw_patients if p.get("vn")]
    vn_to_an = {str(p["vn"]): str(p["an"]) for p in raw_patients if p.get("vn") and p.get("an")}
    all_keys = list(dict.fromkeys(ans + vns))

    # เตรียมโครงสร้างเก็บ snapshots ของสัญญาณชีพแยกตาม AN (เรียงตามเวลาเพื่อหาค่าล่าสุด + ค่าก่อนหน้า)
    # แต่ละรายการใน snapshots_by_an[an] = {"dt": datetime, "source": str, "temp": ..., "pulse": ..., "rr": ..., "bps": ..., "bpd": ..., "spo2": ..., "fbs": ..., "sos": ..., "urine": ..., "sedation": ..., "note": ...}
    snapshots_by_an: dict[str, list[dict[str, Any]]] = {an: [] for an in ans}

    for p in raw_patients:
        an = str(p["an"])
        opd_dt = _combine_dt(p.get("opd_date") or p.get("regdate"), p.get("opd_time") or p.get("regtime"))
        if any(_to_float(p.get(k)) for k in ("opd_temp", "opd_pulse", "opd_rr", "opd_bps", "opd_bpd", "opd_spo2", "opd_fbs")):
            snapshots_by_an[an].append({
                "dt": opd_dt or datetime.datetime(2000, 1, 1),
                "source": "แรกรับ (OPD Screen)",
                "temp": _to_float(p.get("opd_temp")),
                "pulse": _to_float(p.get("opd_pulse")),
                "rr": _to_float(p.get("opd_rr")),
                "bps": _to_float(p.get("opd_bps")),
                "bpd": _to_float(p.get("opd_bpd")),
                "spo2": _to_float(p.get("opd_spo2")),
                "fbs": _to_float(p.get("opd_fbs")),
                "sos": _to_float(p.get("opd_sos")),
                "urine": None,
                "sedation": None,
                "note": None,
            })

    # 4. ดึง Vital Signs เพิ่มเติมแบบ Indexed IN (...) เฉพาะเมื่อมีผู้ป่วย Admit อยู่
    labs_by_an: dict[str, list[dict[str, Any]]] = {an: [] for an in ans}
    notes_by_an: dict[str, list[str]] = {an: [] for an in ans}

    if ans:
        # 4.1 ipd_nurse_note
        try:
            nn_stmt = text("""
                SELECT an, note_date, note_time, note_datetime, note, temperature, pulse, heart_rate,
                       respiratory_rate, bp_systolic, bp_diastolic, fasting_blood_sugar,
                       fluid_output_urine, sedation_score
                FROM ipd_nurse_note
                WHERE an IN :ans
                ORDER BY COALESCE(note_datetime, TIMESTAMP(note_date, COALESCE(note_time, '00:00:00'))) ASC
            """).bindparams(bindparam("ans", expanding=True))
            nn_rows = (await db.execute(nn_stmt, {"ans": ans})).mappings().all()
            for r in nn_rows:
                an = str(r["an"])
                dt = r["note_datetime"] if isinstance(r.get("note_datetime"), datetime.datetime) else _combine_dt(r.get("note_date"), r.get("note_time"))
                if r.get("note"):
                    notes_by_an.setdefault(an, []).append(str(r["note"]).strip())
                snapshots_by_an.setdefault(an, []).append({
                    "dt": dt or now,
                    "source": "บันทึกทางการพยาบาล (IPD Nurse Note)",
                    "temp": _to_float(r.get("temperature")),
                    "pulse": _to_float(r.get("pulse")) or _to_float(r.get("heart_rate")),
                    "rr": _to_float(r.get("respiratory_rate")),
                    "bps": _to_float(r.get("bp_systolic")),
                    "bpd": _to_float(r.get("bp_diastolic")),
                    "spo2": None,
                    "fbs": _to_float(r.get("fasting_blood_sugar")),
                    "sos": None,
                    "urine": _to_float(r.get("fluid_output_urine")),
                    "sedation": _to_float(r.get("sedation_score")),
                    "note": r.get("note"),
                })
        except Exception:
            pass

        # 4.2 ipd_nurse_note_classify
        try:
            nc_stmt = text("""
                SELECT an, note_date, note_time, update_datetime, note1, note2, note3,
                       temp, spo2_o2, respiratory_rate, bp_systolic, bp_diastolic, pulse, sos_score
                FROM ipd_nurse_note_classify
                WHERE an IN :ans
                ORDER BY note_date ASC, note_time ASC
            """).bindparams(bindparam("ans", expanding=True))
            nc_rows = (await db.execute(nc_stmt, {"ans": ans})).mappings().all()
            for r in nc_rows:
                an = str(r["an"])
                dt = _combine_dt(r.get("note_date"), r.get("note_time")) or r.get("update_datetime")
                combined_note = " ".join([str(r[k]).strip() for k in ("note1", "note2", "note3") if r.get(k)]).strip()
                if combined_note:
                    notes_by_an.setdefault(an, []).append(combined_note)
                if any(_to_float(r.get(k)) for k in ("temp", "pulse", "respiratory_rate", "bp_systolic", "bp_diastolic", "spo2_o2", "sos_score")):
                    snapshots_by_an.setdefault(an, []).append({
                        "dt": dt or now,
                        "source": "จำแนกประเภทผู้ป่วย (Nurse Classify)",
                        "temp": _to_float(r.get("temp")),
                        "pulse": _to_float(r.get("pulse")),
                        "rr": _to_float(r.get("respiratory_rate")),
                        "bps": _to_float(r.get("bp_systolic")),
                        "bpd": _to_float(r.get("bp_diastolic")),
                        "spo2": _to_float(r.get("spo2_o2")),
                        "fbs": None,
                        "sos": _to_float(r.get("sos_score")),
                        "urine": None,
                        "sedation": None,
                        "note": combined_note or None,
                    })
        except Exception:
            pass

        # 4.3 ipt_vital_sign & vital_sign_data (ใช้ Index an และ vn แยก UNION เพื่อความเร็ว < 5ms)
        vs_grouped: dict[tuple[str, str], dict[str, Any]] = {}
        try:
            ivs_stmt = text("""
                SELECT an, NULL AS vn, vital_sign_id, vital_sign_value, vital_sign_datetime
                FROM ipt_vital_sign
                WHERE an IN :ans
            """).bindparams(bindparam("ans", expanding=True))
            ivs_rows = list((await db.execute(ivs_stmt, {"ans": ans})).mappings().all())
        except Exception:
            ivs_rows = []

        try:
            vsd_an_stmt = text("""
                SELECT an, vn, vital_sign_id, vital_sign_value, vital_sign_datetime
                FROM vital_sign_data
                WHERE an IN :ans
            """).bindparams(bindparam("ans", expanding=True))
            vsd_rows = list((await db.execute(vsd_an_stmt, {"ans": ans})).mappings().all())
            if vns:
                vsd_vn_stmt = text("""
                    SELECT an, vn, vital_sign_id, vital_sign_value, vital_sign_datetime
                    FROM vital_sign_data
                    WHERE vn IN :vns
                """).bindparams(bindparam("vns", expanding=True))
                vsd_rows.extend((await db.execute(vsd_vn_stmt, {"vns": vns})).mappings().all())
        except Exception:
            vsd_rows = []

        # vital_sign_id mapping: 1=Temp, 2=Pulse, 3=RR, 4=BPS, 5=BPD, 8=FBS, 10=HR
        vs_id_map = {1: "temp", 2: "pulse", 3: "rr", 4: "bps", 5: "bpd", 8: "fbs", 10: "pulse"}
        for r in ivs_rows + vsd_rows:
            vid = int(r["vital_sign_id"]) if r.get("vital_sign_id") is not None else 0
            field = vs_id_map.get(vid)
            if not field:
                continue
            val = _to_float(r.get("vital_sign_value"))
            if val is None or val <= 0:
                continue
            an = str(r["an"]) if r.get("an") else vn_to_an.get(str(r.get("vn") or ""), "")
            if not an or an not in snapshots_by_an:
                continue
            dt = r.get("vital_sign_datetime") if isinstance(r.get("vital_sign_datetime"), datetime.datetime) else now
            # จัดกลุ่มตามนาทีเดียวกัน
            bucket_key = (an, dt.strftime("%Y-%m-%d %H:%M"))
            if bucket_key not in vs_grouped:
                vs_grouped[bucket_key] = {
                    "dt": dt,
                    "source": "เครื่องวัดสัญญาณชีพ (Vital Sign Data)",
                    "temp": None, "pulse": None, "rr": None, "bps": None, "bpd": None,
                    "spo2": None, "fbs": None, "sos": None, "urine": None, "sedation": None, "note": None,
                }
            vs_grouped[bucket_key][field] = val

        for (an, _), snap in vs_grouped.items():
            snapshots_by_an[an].append(snap)

        # 4.4 ผลตรวจทางห้องปฏิบัติการ (Confirmed Labs ล่าสุดของแต่ละ AN/VN)
        if all_keys:
            try:
                lab_stmt = text("""
                    SELECT lh.vn, lh.order_date, lh.order_time, lh.report_date, lh.report_time,
                           lo.lab_items_code, lo.lab_items_name_ref, lo.lab_order_result,
                           lo.lab_items_normal_value_ref, lo.abnormal_result, lo.critical_result
                    FROM lab_head lh
                    INNER JOIN lab_order lo ON lo.lab_order_number = lh.lab_order_number
                    WHERE lh.vn IN :keys
                      AND lo.confirm = 'Y'
                      AND lo.lab_order_result IS NOT NULL
                      AND lo.lab_order_result <> ''
                    ORDER BY lh.order_date DESC, lh.order_time DESC
                """).bindparams(bindparam("keys", expanding=True))
                lab_rows = (await db.execute(lab_stmt, {"keys": all_keys})).mappings().all()

                seen_lab_per_an: dict[str, set[str]] = {an: set() for an in ans}
                for lr in lab_rows:
                    vkey = str(lr["vn"])
                    an = vkey if vkey in snapshots_by_an else vn_to_an.get(vkey, "")
                    if not an or an not in labs_by_an:
                        continue
                    lcode = str(lr.get("lab_items_code") or lr.get("lab_items_name_ref") or "")
                    # เก็บค่าล่าสุดของแต่ละรายการ Lab ต่อผู้ป่วย 1 คน
                    if lcode in seen_lab_per_an[an]:
                        continue
                    seen_lab_per_an[an].add(lcode)
                    if len(labs_by_an[an]) >= 35:
                        continue

                    ldt = _combine_dt(lr.get("report_date") or lr.get("order_date"), lr.get("report_time") or lr.get("order_time"))
                    raw_res = str(lr.get("lab_order_result") or "").strip()
                    num_val = _to_float(raw_res) if re.match(r"^\s*[-+]?\d*\.?\d+\s*$", raw_res) else None

                    labs_by_an[an].append({
                        "lab_code": str(lr.get("lab_items_code") or ""),
                        "lab_name": str(lr.get("lab_items_name_ref") or ""),
                        "result": raw_res,
                        "numeric_value": num_val,
                        "normal_ref": str(lr.get("lab_items_normal_value_ref") or ""),
                        "is_abnormal": str(lr.get("abnormal_result") or "").upper() == "Y",
                        "is_critical": str(lr.get("critical_result") or "").upper() == "Y",
                        "reported_at": ldt.isoformat() if ldt else None,
                    })
            except Exception:
                pass

    # 5. สร้างออบเจ็กต์ผู้ป่วยพร้อม Vital Signs ล่าสุด + แนวโน้ม (Trend)
    patient_by_bed: dict[str, dict[str, Any]] = {}
    unassigned_patients: list[dict[str, Any]] = []
    total_income = 0.0

    for p in raw_patients:
        an = str(p["an"])
        total_income += float(p.get("income") or 0.0)
        admit_dt = _combine_dt(p.get("regdate"), p.get("regtime"))
        admit_hours = round((now - admit_dt).total_seconds() / 3600.0, 1) if admit_dt else None

        # เรียง snapshots ตามเวลาเก่า -> ใหม่ เพื่อดึงค่าล่าสุดที่ไม่เป็น None และค่าก่อนหน้า
        snaps = sorted(snapshots_by_an.get(an, []), key=lambda x: x["dt"])
        latest_vals: dict[str, Any] = {
            "temp": None, "pulse": None, "rr": None, "bps": None, "bpd": None,
            "spo2": None, "fbs": None, "sos": None, "urine": None, "sedation": None,
        }
        prev_vals: dict[str, Any] = {
            "temp": None, "pulse": None, "rr": None, "bps": None, "bpd": None, "spo2": None,
        }
        latest_dt: Optional[datetime.datetime] = None
        latest_source: Optional[str] = None

        for s in snaps:
            for fk in latest_vals.keys():
                v = s.get(fk)
                if v is not None and v > 0:
                    if fk in prev_vals and latest_vals[fk] is not None and latest_vals[fk] != v:
                        prev_vals[fk] = latest_vals[fk]
                    latest_vals[fk] = v
                    if latest_dt is None or s["dt"] >= latest_dt:
                        latest_dt = s["dt"]
                        latest_source = s["source"]

        bps_v = latest_vals["bps"]
        bpd_v = latest_vals["bpd"]
        map_val = round((bps_v + 2.0 * bpd_v) / 3.0, 0) if (bps_v and bpd_v) else None
        calc_mews = _compute_mews(
            latest_vals["temp"],
            latest_vals["pulse"],
            latest_vals["rr"],
            bps_v,
            latest_vals["spo2"],
        )
        raw_sos = int(latest_vals["sos"]) if latest_vals["sos"] is not None else None
        effective_mews = max(raw_sos or 0, calc_mews or 0) if (raw_sos is not None or calc_mews is not None) else None

        hours_since_vs = round((now - latest_dt).total_seconds() / 3600.0, 1) if (latest_dt and latest_dt.year > 2001) else None

        img_b64 = base64.b64encode(p["raw_image"]).decode("utf-8") if p.get("raw_image") else None
        diag_parts = [
            str(p.get("prediag") or "").strip(),
            str(p.get("provision_dx") or "").strip(),
            f"[{p['pdx']}] {p.get('pdx_tname') or p.get('pdx_name') or ''}".strip() if p.get("pdx") else "",
        ]
        diag_text = " | ".join([x for x in diag_parts if x])
        all_clinical_text = " ".join([diag_text] + notes_by_an.get(an, [])).strip()

        bed_code = str(p.get("assigned_bedno") or "").strip()
        room_code = str(p.get("assigned_roomno") or "").strip()

        pt_payload = {
            "an": an,
            "hn": str(p.get("hn") or ""),
            "vn": str(p.get("vn") or ""),
            "pname": str(p.get("pname") or ""),
            "fname": str(p.get("fname") or ""),
            "lname": str(p.get("lname") or ""),
            "full_name": f"{p.get('pname') or ''}{p.get('fname') or ''} {p.get('lname') or ''}".strip(),
            "sex": str(p.get("sex") or ""),
            "age_y": int(p.get("age_y") or 0),
            "age_m": int(p.get("age_m") or 0),
            "regdate": str(p["regdate"]) if p.get("regdate") else None,
            "admit_datetime": admit_dt.isoformat() if admit_dt else None,
            "admit_hours": admit_hours,
            "is_new_admit_today": p.get("regdate") == now.date(),
            "admdate": int(p.get("admdate") or 0),
            "prediag": str(p.get("prediag") or "").strip(),
            "provision_dx": str(p.get("provision_dx") or "").strip(),
            "pdx": str(p.get("pdx") or "").strip(),
            "diag_text": diag_text,
            "clinical_search_text": all_clinical_text,
            "drugallergy": str(p.get("drugallergy") or "").strip() or None,
            "doctorname": str(p.get("doctorname") or "").strip() or None,
            "pttypename": str(p.get("pttypename") or "").strip() or None,
            "income": float(p.get("income") or 0.0),
            "weight_kg": _to_float(p.get("bw")),
            "image": img_b64,
            "status_flags": {
                "severe_type_id": int(p["ipt_severe_type_id"]) if p.get("ipt_severe_type_id") else None,
                "severe_name": str(p.get("severe_name") or "").strip() or None,
                "npo": str(p.get("no_food") or "").upper() == "Y",
                "no_visit": str(p.get("no_visit") or "").upper() == "Y",
                "confirm_discharge": str(p.get("confirm_discharge") or "").upper() == "Y"
                    or (p.get("estimate_discharge_date") == now.date()),
                "estimate_discharge_date": str(p["estimate_discharge_date"]) if p.get("estimate_discharge_date") else None,
                "home_leave": str(p.get("home_leave_status") or "").upper() == "Y",
                "operation_status": str(p.get("operation_status") or "").strip() or None,
                "emergency_admit": str(p.get("ergent") or "").upper() == "Y",
            },
            "vitals": {
                "temp": latest_vals["temp"],
                "pulse": latest_vals["pulse"],
                "rr": latest_vals["rr"],
                "bps": bps_v,
                "bpd": bpd_v,
                "map": map_val,
                "spo2": latest_vals["spo2"],
                "fbs": latest_vals["fbs"],
                "urine": latest_vals["urine"],
                "sedation": latest_vals["sedation"],
                "mews_score": effective_mews,
                "prev": prev_vals,
                "recorded_at": latest_dt.isoformat() if (latest_dt and latest_dt.year > 2001) else None,
                "hours_since_recorded": hours_since_vs,
                "source": latest_source,
            },
            "labs": labs_by_an.get(an, []),
        }

        if bed_code and bed_code not in patient_by_bed:
            patient_by_bed[bed_code] = pt_payload
        else:
            unassigned_patients.append({"bedno": bed_code or f"รอเตียง ({an[-4:]})", "roomno": room_code, "patient": pt_payload})

    # 6. รวมผังเตียง Physical Beds กับผู้ป่วยที่ครองเตียง
    bed_slots: list[dict[str, Any]] = []
    matched_bed_codes: set[str] = set()

    for b in physical_beds:
        bcode = str(b["bedno"]).strip()
        matched_bed_codes.add(bcode)
        pt = patient_by_bed.get(bcode)
        is_locked = str(b.get("bed_lock") or "").upper() == "Y"
        is_spare = str(b.get("is_spare") or "").upper() == "Y"

        # หากเป็นเตียงสำรอง (is_spare) หรือไม่ได้เปิดใช้งานจริงและไม่มีคนไข้นอนอยู่ ให้ทำเครื่องหมายไว้เพื่อกรองได้
        bed_slots.append({
            "bedno": bcode,
            "bedname": str(b.get("bedname") or bcode).strip(),
            "roomno": str(b.get("roomno") or "").strip(),
            "room_name": str(b.get("room_name") or "").strip(),
            "is_occupied": pt is not None,
            "is_locked": is_locked,
            "is_spare": is_spare,
            "bedtype": str(b.get("bedtype") or "").strip(),
            "patient": pt,
        })

    # กรณีมีผู้ป่วย Admit อยู่บนรหัสเตียงที่ไม่อยู่ในตาราง bedno (หรือยังไม่ระบุเลขเตียง) ต้องนำมาแสดงครบ 100%
    for bcode, pt in patient_by_bed.items():
        if bcode not in matched_bed_codes:
            prefix = bcode.split("-")[0] if "-" in bcode else ""
            bed_slots.append({
                "bedno": bcode,
                "bedname": bcode,
                "roomno": prefix,
                "room_name": room_map.get(prefix, "เตียงในหอผู้ป่วย"),
                "is_occupied": True,
                "is_locked": False,
                "is_spare": False,
                "bedtype": "01",
                "patient": pt,
            })

    for item in unassigned_patients:
        prefix = item["roomno"] or (item["bedno"].split("-")[0] if "-" in item["bedno"] else "")
        bed_slots.append({
            "bedno": item["bedno"],
            "bedname": item["bedno"],
            "roomno": prefix,
            "room_name": room_map.get(prefix, "รอจัดเตียง"),
            "is_occupied": True,
            "is_locked": False,
            "is_spare": False,
            "bedtype": "01",
            "patient": item["patient"],
        })

    # จำกัดจำนวนเตียงว่างที่แสดงตามศักยภาพเตียงจริงของตึก (ward.bedcount) หากตาราง bedno มีเตียงเก่าค้างเกินจำนวนจริง
    official_capacity = int(ward_info.get("bedcount") or 0)
    occupied_count = len(raw_patients)
    if official_capacity > 0 and len(bed_slots) > official_capacity:
        # เก็บเตียงที่มีผู้ป่วยทั้งหมด + เตียงว่างจากห้องหลักจนครบจำนวนเตียงจริง (หรือแสดงทั้งหมดถ้าผู้ใช้กดดูผังเต็ม)
        active_slots: list[dict[str, Any]] = []
        empty_needed = max(0, official_capacity - occupied_count)
        empty_added = 0
        for slot in bed_slots:
            if slot["is_occupied"]:
                active_slots.append(slot)
            elif not slot["is_spare"] and empty_added < empty_needed:
                active_slots.append(slot)
                empty_added += 1
            else:
                slot["is_extra_inactive"] = True
                active_slots.append(slot)
        bed_slots = active_slots

    effective_capacity = official_capacity if official_capacity > 0 else len([s for s in bed_slots if not s.get("is_extra_inactive")])

    return {
        "server_time": now.isoformat(),
        "ward": ward_info,
        "rooms": rooms,
        "summary": {
            "bed_capacity": effective_capacity,
            "occupied_beds": occupied_count,
            "empty_beds": max(0, effective_capacity - occupied_count),
            "occupancy_rate": round((occupied_count * 100.0) / effective_capacity, 1) if effective_capacity > 0 else 0.0,
            "admit_today": int(stat_row.get("admit_today") or 0),
            "dch_today": int(stat_row.get("dch_today") or 0),
            "move_today": int(stat_row.get("move_today") or 0),
            "total_income": round(total_income, 2),
        },
        "beds": bed_slots,
    }


@router.get("/patient/{an}/clinical-detail", summary="ประวัติสัญญาณชีพ ผลตรวจ Lab และบันทึกพยาบาลรายเตียง", dependencies=[Depends(validate_api_key)])
async def get_patient_clinical_detail(
    an: str,
    db: AsyncSession = Depends(get_db),
):
    pt_res = await db.execute(
        text("""
            SELECT i.an, i.hn, i.vn, i.ward, i.regdate, i.regtime, i.prediag, i.provision_dx,
                   a.bedno, p.pname, p.fname, p.lname, p.sex, p.drugallergy,
                   COALESCE(s.age_y, TIMESTAMPDIFF(YEAR, p.birthday, CURDATE())) AS age_y,
                   COALESCE(s.admdate, DATEDIFF(CURDATE(), i.regdate)) AS admdate,
                   d.name AS doctorname, pt.name AS pttypename
            FROM ipt i
            LEFT JOIN iptadm a ON a.an = i.an
            LEFT JOIN an_stat s ON s.an = i.an
            LEFT JOIN patient p ON p.hn = i.hn
            LEFT JOIN doctor d ON d.code = i.admdoctor
            LEFT JOIN pttype pt ON pt.pttype = i.pttype
            WHERE i.an = :an
            LIMIT 1
        """),
        {"an": an},
    )
    pt = pt_res.mappings().first()
    if not pt:
        raise HTTPException(status_code=404, detail="ไม่พบข้อมูลผู้ป่วยใน (AN)")

    pt_dict = dict(pt)
    vn = str(pt_dict.get("vn") or "")
    keys = [k for k in [an, vn] if k]

    # 1. ประวัติ Vital Signs ย้อนหลัง
    history: list[dict[str, Any]] = []

    if vn:
        opd_rows = (await db.execute(
            text("SELECT vstdate, vsttime, temperature, pulse, rr, bps, bpd, COALESCE(o2sat, spo2) AS spo2, fbs FROM opdscreen WHERE vn = :vn"),
            {"vn": vn},
        )).mappings().all()
        for r in opd_rows:
            dt = _combine_dt(r.get("vstdate") or pt_dict.get("regdate"), r.get("vsttime") or pt_dict.get("regtime"))
            if any(_to_float(r.get(k)) for k in ("temperature", "pulse", "rr", "bps", "bpd", "spo2")):
                history.append({
                    "recorded_at": dt.isoformat() if dt else None,
                    "source": "แรกรับ (OPD Screen)",
                    "temp": _to_float(r.get("temperature")),
                    "pulse": _to_float(r.get("pulse")),
                    "rr": _to_float(r.get("rr")),
                    "bps": _to_float(r.get("bps")),
                    "bpd": _to_float(r.get("bpd")),
                    "spo2": _to_float(r.get("spo2")),
                    "fbs": _to_float(r.get("fbs")),
                })

    try:
        nn_rows = (await db.execute(
            text("""
                SELECT note_date, note_time, note_datetime, note, temperature, pulse, heart_rate,
                       respiratory_rate, bp_systolic, bp_diastolic, fasting_blood_sugar
                FROM ipd_nurse_note
                WHERE an = :an
                ORDER BY COALESCE(note_datetime, TIMESTAMP(note_date, COALESCE(note_time, '00:00:00'))) ASC
            """),
            {"an": an},
        )).mappings().all()
        for r in nn_rows:
            dt = r["note_datetime"] if isinstance(r.get("note_datetime"), datetime.datetime) else _combine_dt(r.get("note_date"), r.get("note_time"))
            history.append({
                "recorded_at": dt.isoformat() if dt else None,
                "source": "IPD Nurse Note",
                "temp": _to_float(r.get("temperature")),
                "pulse": _to_float(r.get("pulse")) or _to_float(r.get("heart_rate")),
                "rr": _to_float(r.get("respiratory_rate")),
                "bps": _to_float(r.get("bp_systolic")),
                "bpd": _to_float(r.get("bp_diastolic")),
                "spo2": None,
                "fbs": _to_float(r.get("fasting_blood_sugar")),
                "note": r.get("note"),
            })
    except Exception:
        pass

    try:
        vs_stmt = text("""
            SELECT vital_sign_id, vital_sign_value, vital_sign_datetime
            FROM vital_sign_data
            WHERE an = :an OR vn = :vn
            ORDER BY vital_sign_datetime ASC
        """)
        vs_rows = (await db.execute(vs_stmt, {"an": an, "vn": vn})).mappings().all()
        buckets: dict[str, dict[str, Any]] = {}
        vs_id_map = {1: "temp", 2: "pulse", 3: "rr", 4: "bps", 5: "bpd", 8: "fbs", 10: "pulse"}
        for r in vs_rows:
            field = vs_id_map.get(int(r["vital_sign_id"] or 0))
            val = _to_float(r.get("vital_sign_value"))
            if not field or not val:
                continue
            dt = r.get("vital_sign_datetime")
            bkey = dt.strftime("%Y-%m-%d %H:%M") if isinstance(dt, datetime.datetime) else "unknown"
            if bkey not in buckets:
                buckets[bkey] = {
                    "recorded_at": dt.isoformat() if isinstance(dt, datetime.datetime) else None,
                    "source": "Vital Sign Data",
                    "temp": None, "pulse": None, "rr": None, "bps": None, "bpd": None, "spo2": None, "fbs": None,
                }
            buckets[bkey][field] = val
        history.extend(buckets.values())
    except Exception:
        pass

    history.sort(key=lambda x: x.get("recorded_at") or "")

    # 2. รายการผล Lab ทั้งหมดของรอบการรักษานี้
    labs = []
    if keys:
        lab_stmt = text("""
            SELECT lh.order_date, lh.order_time, lo.lab_items_code, lo.lab_items_name_ref,
                   lo.lab_order_result, lo.lab_items_normal_value_ref,
                   lo.abnormal_result, lo.critical_result
            FROM lab_head lh
            INNER JOIN lab_order lo ON lo.lab_order_number = lh.lab_order_number
            WHERE lh.vn IN :keys AND lo.confirm = 'Y' AND lo.lab_order_result IS NOT NULL AND lo.lab_order_result <> ''
            ORDER BY lh.order_date DESC, lh.order_time DESC
            LIMIT 60
        """).bindparams(bindparam("keys", expanding=True))
        for lr in (await db.execute(lab_stmt, {"keys": keys})).mappings().all():
            dt = _combine_dt(lr.get("order_date"), lr.get("order_time"))
            labs.append({
                "lab_code": str(lr.get("lab_items_code") or ""),
                "lab_name": str(lr.get("lab_items_name_ref") or ""),
                "result": str(lr.get("lab_order_result") or ""),
                "normal_ref": str(lr.get("lab_items_normal_value_ref") or ""),
                "is_abnormal": str(lr.get("abnormal_result") or "").upper() == "Y",
                "is_critical": str(lr.get("critical_result") or "").upper() == "Y",
                "ordered_at": dt.isoformat() if dt else None,
            })

    # 3. ประวัติการย้ายเตียง
    moves = []
    try:
        mv_rows = (await db.execute(
            text("SELECT movedate, movetime, oward, obno, nward, nbno, reason FROM iptbedmove WHERE an = :an ORDER BY movedate DESC, movetime DESC"),
            {"an": an},
        )).mappings().all()
        for mv in mv_rows:
            dt = _combine_dt(mv.get("movedate"), mv.get("movetime"))
            moves.append({
                "moved_at": dt.isoformat() if dt else None,
                "from_bed": f"{mv.get('oward') or ''}:{mv.get('obno') or ''}",
                "to_bed": f"{mv.get('nward') or ''}:{mv.get('nbno') or ''}",
                "reason": str(mv.get("reason") or ""),
            })
    except Exception:
        pass

    return {
        "patient": {
            "an": pt_dict["an"],
            "hn": pt_dict["hn"],
            "bedno": pt_dict.get("bedno"),
            "full_name": f"{pt_dict.get('pname') or ''}{pt_dict.get('fname') or ''} {pt_dict.get('lname') or ''}".strip(),
            "age_y": int(pt_dict.get("age_y") or 0),
            "admdate": int(pt_dict.get("admdate") or 0),
            "prediag": pt_dict.get("prediag"),
            "drugallergy": pt_dict.get("drugallergy"),
            "doctorname": pt_dict.get("doctorname"),
            "pttypename": pt_dict.get("pttypename"),
        },
        "vitals_history": history[-20:],
        "labs": labs,
        "bed_moves": moves,
    }
