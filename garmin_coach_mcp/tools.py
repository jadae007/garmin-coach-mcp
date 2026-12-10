"""MCP tool definitions and handlers. All tools are read-only."""

from __future__ import annotations

import datetime as dt
import os
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import analysis
from .fit_parse import STREAM_FIELDS
from .garmin import GarminService

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}
USER_TZ = ZoneInfo(os.environ.get("USER_TZ", "Asia/Bangkok"))
MAX_STREAM_POINTS = 4000
MAX_LIST = 60


class ToolInputError(ValueError):
    """Bad tool arguments; reported back to the model as a tool error."""


# --------------------------------------------------------------------------- utils

def _today() -> dt.date:
    return dt.datetime.now(USER_TZ).date()


def _date(value: Any, default: dt.date) -> dt.date:
    if value in (None, ""):
        return default
    if isinstance(value, str):
        v = value.strip().lower()
        if v == "today":
            return _today()
        if v == "yesterday":
            return _today() - dt.timedelta(days=1)
        try:
            return dt.date.fromisoformat(v)
        except ValueError as exc:
            raise ToolInputError(f"date must be YYYY-MM-DD, 'today' or 'yesterday', got {value!r}") from exc
    raise ToolInputError(f"date must be a string, got {type(value).__name__}")


def _activity_id(args: dict[str, Any], key: str = "activity_id") -> int:
    v = args.get(key)
    try:
        n = int(str(v))
    except (TypeError, ValueError) as exc:
        raise ToolInputError(f"{key} must be a positive integer") from exc
    if n <= 0:
        raise ToolInputError(f"{key} must be a positive integer")
    return n


def _trim(obj: Any, max_list: int = 24, depth: int = 0) -> Any:
    """Drop large sample arrays so responses stay model-sized."""
    if depth > 6:
        return "…"
    if isinstance(obj, list):
        if len(obj) > max_list:
            return f"[{len(obj)} items omitted]"
        return [_trim(x, max_list, depth + 1) for x in obj]
    if isinstance(obj, dict):
        return {k: _trim(v, max_list, depth + 1) for k, v in obj.items() if v is not None}
    return obj


def _pick(d: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def _activity_row(a: dict[str, Any]) -> dict[str, Any]:
    dist = _pick(a, "distance") or 0
    dur = _pick(a, "movingDuration", "duration") or 0
    speed = _pick(a, "averageSpeed")
    atype = a.get("activityType") or {}
    return {
        "activity_id": a.get("activityId"),
        "name": a.get("activityName"),
        "start_local": a.get("startTimeLocal"),
        "type": atype.get("typeKey") if isinstance(atype, dict) else atype,
        "distance_km": round(dist / 1000, 2) if dist else None,
        "duration": analysis.mmss(dur),
        "avg_pace": analysis.pace_str(speed),
        "avg_hr": _pick(a, "averageHR", "averageHeartRate"),
        "max_hr": _pick(a, "maxHR", "maxHeartRate"),
        "avg_cadence": _pick(a, "averageRunningCadenceInStepsPerMinute"),
        "training_effect": _pick(a, "aerobicTrainingEffect"),
        "workout_id": _pick(a, "workoutId"),
    }


# --------------------------------------------------------------------------- handlers

def list_runs(svc: GarminService, args: dict[str, Any]) -> Any:
    end = _date(args.get("end_date"), _today())
    start = _date(args.get("start_date"), end - dt.timedelta(days=42))
    if start > end:
        raise ToolInputError("start_date must be on or before end_date")
    limit = min(max(int(args.get("limit", 30)), 1), MAX_LIST)
    kwargs: dict[str, Any] = {
        "start_date": start, "end_date": end, "limit": limit,
        "activity_type": args.get("activity_type") or "running",
    }
    if args.get("activity_subtype"):
        kwargs["activity_sub_type"] = args["activity_subtype"]
    raw = svc.call("search_activities", **kwargs)
    items = raw if isinstance(raw, list) else (raw or {}).get("activityList") or (raw or {}).get("activities") or []
    rows = [_activity_row(a) for a in items if isinstance(a, dict)]
    q = (args.get("name_contains") or "").strip().lower()
    if q:
        rows = [r for r in rows if q in (r.get("name") or "").lower()]
    return {"range": f"{start}..{end}", "count": len(rows), "activities": rows}


def get_run_plan(svc: GarminService, args: dict[str, Any]) -> Any:
    aid = _activity_id(args)
    out: dict[str, Any] = {"activity_id": aid}
    try:
        out["garmin_workouts"] = _trim(svc.call("get_activity_workouts", aid), 60)
    except Exception as exc:  # noqa: BLE001 — report, then still try the FIT file
        out["garmin_workouts_error"] = str(exc)[:300]
    act = svc.parsed_activity(aid)
    steps = []
    for st in act.workout_steps:
        row = {k: v for k, v in st.items()}
        lo, hi = st.get("custom_target_speed_low"), st.get("custom_target_speed_high")
        if lo or hi:
            row["target_pace"] = f"{analysis.pace_str(hi)}–{analysis.pace_str(lo)} /km"
        steps.append(row)
    out["fit_workout_name"] = act.workout_name
    out["fit_workout_steps"] = steps
    if not steps and "garmin_workouts" not in out:
        out["note"] = "กิจกรรมนี้ไม่มี structured workout (วิ่งอิสระ)"
    return out


def analyze_run(svc: GarminService, args: dict[str, Any]) -> Any:
    aid = _activity_id(args)
    act = svc.parsed_activity(aid)
    result = analysis.analyze(act, args.get("sections"))
    result["activity_id"] = aid
    result["start_local"] = (
        dt.datetime.fromtimestamp(act.start_unix, USER_TZ).isoformat(timespec="minutes")
    )
    return result


def get_run_streams(svc: GarminService, args: dict[str, Any]) -> Any:
    aid = _activity_id(args)
    allowed = set(STREAM_FIELDS) | {"pace_sec_km"}
    fields = args.get("fields") or ["pace_sec_km", "heart_rate", "cadence_spm"]
    bad = [f for f in fields if f not in allowed]
    if bad:
        raise ToolInputError(f"unknown fields {bad}; allowed: {sorted(allowed)}")
    every_n = min(max(int(args.get("every_n_seconds", 5)), 1), 60)
    start_min = args.get("start_minute")
    end_min = args.get("end_minute")
    act = svc.parsed_activity(aid)
    out = analysis.streams_table(
        act, fields, every_n,
        int(float(start_min) * 60) if start_min is not None else None,
        int(float(end_min) * 60) if end_min is not None else None,
        MAX_STREAM_POINTS,
    )
    out["activity_id"] = aid
    out["units"] = {
        "timer_s": "s (pause removed)", "pace_sec_km": "sec/km (raw GPS, unsmoothed)",
        "speed_mps": "m/s", "distance_m": "m", "heart_rate": "bpm", "cadence_spm": "steps/min",
        "step_length_m": "m", "vertical_oscillation_cm": "cm", "vertical_ratio_pct": "%",
        "gct_ms": "ms", "gct_balance_pct": "% left", "respiration_brpm": "breaths/min",
        "power_w": "W", "altitude_m": "m",
    }
    return out


def compare_runs(svc: GarminService, args: dict[str, Any]) -> Any:
    ids = args.get("activity_ids") or []
    if not isinstance(ids, list) or not 1 <= len(ids) <= 6:
        raise ToolInputError("activity_ids must be a list of 1–6 ids")
    runs = []
    for v in ids:
        aid = _activity_id({"id": v}, "id")
        try:
            act = svc.parsed_activity(aid)
            row = analysis.compact_summary(act)
            row["activity_id"] = aid
            row["start_local"] = dt.datetime.fromtimestamp(act.start_unix, USER_TZ).isoformat(
                timespec="minutes"
            )
        except Exception as exc:  # noqa: BLE001 — keep comparing the others
            row = {"activity_id": aid, "error": str(exc)[:300]}
        runs.append(row)
    return {"runs": runs}


def get_readiness(svc: GarminService, args: dict[str, Any]) -> Any:
    day = _date(args.get("date"), _today())
    out: dict[str, Any] = {"date": str(day)}
    calls: dict[str, Callable[[], Any]] = {
        "sleep": lambda: svc.call("get_daily_sleep", day),
        "hrv": lambda: svc.call("get_daily_hrv", day),
        "body_battery": lambda: svc.call("get_daily_body_battery", day, day),
        "daily_summary": lambda: svc.call("get_daily_summaries", day, day),
        "hrv_last_7_days": lambda: svc.call(
            "get_daily_hrv_summaries", day - dt.timedelta(days=6), day
        ),
    }
    for name, fn in calls.items():
        try:
            out[name] = _trim(fn())
        except Exception as exc:  # noqa: BLE001 — one missing source should not hide the rest
            out[name] = {"error": str(exc)[:300]}
    return out


def get_hr_zones(svc: GarminService, args: dict[str, Any]) -> Any:
    return _trim(svc.call("get_heart_rate_zones"), 60)


# --------------------------------------------------------------------------- registry

_DATE = {"type": "string", "description": "YYYY-MM-DD, 'today' or 'yesterday' (timezone: USER_TZ)"}
_AID = {"type": ["integer", "string"], "description": "activity_id จาก list_runs"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_runs",
        "title": "List runs",
        "description": (
            "รายการกิจกรรมวิ่งในช่วงวันที่ (ค่าเริ่มต้น: 6 สัปดาห์ล่าสุดถึงวันนี้). "
            "คืน activity_id, ชื่อ, เวลาเริ่ม, ระยะ, pace, HR. ใช้หา activity_id ก่อนเรียก tool อื่น"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "start_date": _DATE,
                "end_date": _DATE,
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST, "default": 30},
                "activity_type": {"type": "string", "default": "running"},
                "activity_subtype": {"type": "string", "description": "เช่น treadmill_running, trail_running"},
                "name_contains": {"type": "string", "description": "กรองตามชื่อกิจกรรม เช่น 'Tempo', 'Interval'"},
            },
            "additionalProperties": False,
        },
        "handler": list_runs,
    },
    {
        "name": "analyze_run",
        "title": "Analyze run (per-second)",
        "description": (
            "ดาวน์โหลด .FIT ต้นฉบับของกิจกรรมแล้ววิเคราะห์ข้อมูลรายวินาทีด้วยโค้ด: "
            "Pace, Heart Rate, Stride Length, Run Cadence, Vertical Ratio, Vertical Oscillation, "
            "Ground Contact Time (+balance), Respiration Rate, Run/Walk. "
            "แต่ละหัวข้อมี mean/median/min/max(+เวลา)/SD/CV, ครึ่งแรกเทียบครึ่งหลัง, แนวโน้ม, "
            "ช่วงผิดปกติพร้อมนาที. มี per_km, aerobic decoupling, ฟอร์มช่วงแรกเทียบช่วงท้าย, "
            "ช่วงเดิน/หยุดพร้อมสาเหตุที่เป็นไปได้ และ lap เทียบ target ของ workout. "
            "ถ้าหัวข้อไหนไม่มีในไฟล์จะบอก available=false"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "activity_id": _AID,
                "sections": {
                    "type": "array",
                    "items": {"enum": ["summary", "metrics", "per_km", "run_walk", "cross", "laps"]},
                    "description": "เลือกเฉพาะบางส่วน (ค่าเริ่มต้น: ทั้งหมด)",
                },
            },
            "required": ["activity_id"],
            "additionalProperties": False,
        },
        "handler": analyze_run,
    },
    {
        "name": "get_run_plan",
        "title": "Get run workout plan",
        "description": (
            "Structured workout ที่ใช้ในกิจกรรมนั้น (เช่นจาก Garmin Coach): ช่วง warm-up/main/"
            "interval/cool-down พร้อม target pace หรือ HR ของแต่ละ step"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"activity_id": _AID},
            "required": ["activity_id"],
            "additionalProperties": False,
        },
        "handler": get_run_plan,
    },
    {
        "name": "compare_runs",
        "title": "Compare runs",
        "description": (
            "เทียบกิจกรรม 1–6 ครั้งแบบย่อ: ระยะ เวลา pace เฉลี่ย/ครึ่งแรก/ครึ่งหลัง, km แรกเทียบ km สุดท้าย, "
            "HR, decoupling, cadence, GCT, VO, stride, เวลาเดิน, จำนวนครั้งที่หยุด, % เวลาที่อยู่ใน target"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "activity_ids": {"type": "array", "items": _AID, "minItems": 1, "maxItems": 6},
            },
            "required": ["activity_ids"],
            "additionalProperties": False,
        },
        "handler": compare_runs,
    },
    {
        "name": "get_run_streams",
        "title": "Get raw per-second streams",
        "description": (
            "ค่าดิบจาก .FIT เป็นคอลัมน์ ใช้เมื่อต้องเจาะดูช่วงเวลาที่เจาะจง. "
            f"สุ่มทุก every_n_seconds (ค่าเริ่มต้น 5), สูงสุด {MAX_STREAM_POINTS} จุดต่อครั้ง; "
            "ถ้า truncated ให้เรียกต่อด้วย start_minute = next_start_s/60"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "activity_id": _AID,
                "fields": {
                    "type": "array",
                    "items": {"enum": sorted(set(STREAM_FIELDS) | {"pace_sec_km"})},
                },
                "every_n_seconds": {"type": "integer", "minimum": 1, "maximum": 60, "default": 5},
                "start_minute": {"type": "number", "minimum": 0},
                "end_minute": {"type": "number", "minimum": 0},
            },
            "required": ["activity_id"],
            "additionalProperties": False,
        },
        "handler": get_run_streams,
    },
    {
        "name": "get_readiness",
        "title": "Get readiness (sleep, HRV, body battery)",
        "description": (
            "ความพร้อมของวันนั้น: การนอน, HRV คืนก่อน + 7 วันล่าสุด, body battery, daily summary "
            "(resting HR, stress). ใช้ก่อนวิ่งเพื่อตัดสินความหนัก"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"date": _DATE},
            "additionalProperties": False,
        },
        "handler": get_readiness,
    },
    {
        "name": "get_hr_zones",
        "title": "Get heart rate zones",
        "description": "โซนหัวใจที่ตั้งไว้ใน Garmin Connect ใช้แปลง target เป็นช่วง bpm",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": get_hr_zones,
    },
]

for _t in TOOLS:
    _t["annotations"] = {"title": _t["title"], **READ_ONLY}

TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}


def public_tool_list() -> list[dict[str, Any]]:
    return [{k: v for k, v in t.items() if k != "handler"} for t in TOOLS]
