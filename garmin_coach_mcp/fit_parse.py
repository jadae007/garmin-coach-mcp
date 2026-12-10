"""Decode a Garmin activity file (ZIP or raw .FIT) into plain Python structures.

All units are normalised here so the analysis layer never has to think about
FIT scaling:

    speed_mps            m/s           (enhanced_speed, else speed)
    distance_m           m
    heart_rate           bpm
    cadence_spm          steps/min     ((cadence + fractional_cadence) * 2)
    step_length_m        m             (FIT: mm)
    vertical_oscillation_cm  cm        (FIT: mm)
    vertical_ratio_pct   %
    gct_ms               ms            (stance_time)
    gct_balance_pct      % left foot   (stance_time_balance)
    respiration_brpm     breaths/min   (enhanced_respiration_rate, else respiration_rate)
    power_w              W
    altitude_m           m

Time axes:
    t_s      seconds since the first record (wall clock, includes pauses)
    timer_s  seconds of running time (pauses removed) — matches the watch timer
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass, field
from typing import Any

from garmin_fit_sdk import Decoder, Stream

# FIT epoch (1989-12-31T00:00:00Z) to Unix epoch.
FIT_EPOCH_OFFSET = 631065600

STREAM_FIELDS = (
    "distance_m",
    "speed_mps",
    "heart_rate",
    "cadence_spm",
    "step_length_m",
    "vertical_oscillation_cm",
    "vertical_ratio_pct",
    "gct_ms",
    "gct_balance_pct",
    "respiration_brpm",
    "power_w",
    "altitude_m",
)


class FitParseError(Exception):
    """The activity file could not be read as FIT."""


@dataclass
class ParsedActivity:
    start_unix: int
    t_s: list[int] = field(default_factory=list)
    timer_s: list[int] = field(default_factory=list)
    streams: dict[str, list[float | None]] = field(default_factory=dict)
    laps: list[dict[str, Any]] = field(default_factory=list)
    workout_steps: list[dict[str, Any]] = field(default_factory=list)
    workout_name: str | None = None
    session: dict[str, Any] = field(default_factory=dict)
    pauses: list[dict[str, int]] = field(default_factory=list)
    device: dict[str, Any] = field(default_factory=dict)

    def available_fields(self) -> list[str]:
        return [k for k, v in self.streams.items() if any(x is not None for x in v)]


def extract_fit_bytes(content: bytes) -> bytes:
    """Garmin's download endpoint returns a ZIP that usually holds one .fit file."""
    if content[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith(".fit")]
                if not names:
                    raise FitParseError(
                        f"ZIP has no .fit file (contains: {zf.namelist()[:5]})"
                    )
                # A multi-file ZIP is unusual; take the largest .fit (the activity).
                names.sort(key=lambda n: zf.getinfo(n).file_size, reverse=True)
                return zf.read(names[0])
        except zipfile.BadZipFile as exc:
            raise FitParseError(f"Bad ZIP file: {exc}") from exc
    return content


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _first(rec: dict[str, Any], *names: str) -> float | None:
    for name in names:
        v = _num(rec.get(name))
        if v is not None:
            return v
    return None


def _record_values(rec: dict[str, Any]) -> dict[str, float | None]:
    cad = _num(rec.get("cadence"))
    frac = _num(rec.get("fractional_cadence")) or 0.0
    cadence_spm = (cad + frac) * 2 if cad is not None else None
    step_mm = _num(rec.get("step_length"))
    vo_mm = _num(rec.get("vertical_oscillation"))
    hr = _num(rec.get("heart_rate"))
    return {
        "distance_m": _num(rec.get("distance")),
        "speed_mps": _first(rec, "enhanced_speed", "speed"),
        # 0 or 255 bpm are sensor sentinels, not heart rates.
        "heart_rate": hr if hr is not None and 0 < hr < 255 else None,
        "cadence_spm": cadence_spm,
        "step_length_m": step_mm / 1000.0 if step_mm else None,
        "vertical_oscillation_cm": vo_mm / 10.0 if vo_mm else None,
        "vertical_ratio_pct": _num(rec.get("vertical_ratio")) or None,
        "gct_ms": _num(rec.get("stance_time")) or None,
        "gct_balance_pct": _num(rec.get("stance_time_balance")) or None,
        "respiration_brpm": _first(rec, "enhanced_respiration_rate", "respiration_rate"),
        "power_w": _num(rec.get("power")),
        "altitude_m": _first(rec, "enhanced_altitude", "altitude"),
    }


def _ts(value: Any) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)
    return None


def _pauses_from_events(events: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """Return (stop_ts, start_ts) pairs of timer pauses, in FIT timestamps."""
    pauses: list[tuple[int, int]] = []
    stopped_at: int | None = None
    for ev in sorted(events, key=lambda e: _ts(e.get("timestamp")) or 0):
        if ev.get("event") != "timer":
            continue
        ts = _ts(ev.get("timestamp"))
        if ts is None:
            continue
        et = ev.get("event_type")
        if et in ("stop", "stop_all", "stop_disable", "stop_disable_all"):
            if stopped_at is None:
                stopped_at = ts
        elif et == "start" and stopped_at is not None:
            if ts > stopped_at:
                pauses.append((stopped_at, ts))
            stopped_at = None
    return pauses


def _clean(d: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    out = {}
    for k in keys:
        v = d.get(k)
        if v is None:
            continue
        if isinstance(v, float):
            v = round(v, 3)
        out[k] = v
    return out


LAP_KEYS = (
    "message_index", "start_time", "total_elapsed_time", "total_timer_time",
    "total_distance", "avg_speed", "enhanced_avg_speed", "max_speed",
    "enhanced_max_speed", "avg_heart_rate", "max_heart_rate", "avg_cadence",
    "avg_fractional_cadence", "intensity", "lap_trigger", "wkt_step_index",
    "avg_vertical_oscillation", "avg_stance_time", "avg_step_length",
    "avg_vertical_ratio", "avg_stance_time_balance", "total_ascent",
    "total_descent",
)

STEP_KEYS = (
    "message_index", "wkt_step_name", "duration_type", "duration_value",
    "duration_time", "duration_distance", "target_type", "target_value",
    "custom_target_value_low", "custom_target_value_high",
    "custom_target_speed_low", "custom_target_speed_high",
    "custom_target_heart_rate_low", "custom_target_heart_rate_high",
    "target_hr_zone", "target_speed_zone", "intensity", "notes",
    "repeat_steps", "repetition_number",
)

SESSION_KEYS = (
    "sport", "sub_sport", "start_time", "total_elapsed_time", "total_timer_time",
    "total_distance", "avg_speed", "enhanced_avg_speed", "avg_heart_rate",
    "max_heart_rate", "avg_cadence", "avg_fractional_cadence",
    "total_training_effect", "total_anaerobic_training_effect",
    "total_ascent", "total_descent", "avg_temperature",
)


def parse_activity(content: bytes) -> ParsedActivity:
    fit = extract_fit_bytes(content)
    try:
        decoder = Decoder(Stream.from_byte_array(bytearray(fit)))
        if not decoder.is_fit():
            raise FitParseError("File is not a FIT file")
        messages, errors = decoder.read(
            convert_datetimes_to_dates=False,
            merge_heart_rates=True,
            expand_components=True,
            expand_sub_fields=True,
        )
    except FitParseError:
        raise
    except Exception as exc:  # the SDK raises bare exceptions on corrupt input
        raise FitParseError(f"Could not decode FIT file: {exc}") from exc
    if errors and not messages.get("record_mesgs"):
        raise FitParseError(f"FIT decode errors: {[str(e) for e in errors[:3]]}")

    records = [r for r in messages.get("record_mesgs", []) if _ts(r.get("timestamp")) is not None]
    records.sort(key=lambda r: r["timestamp"])
    if not records:
        raise FitParseError("FIT file has no record messages")

    first_ts = records[0]["timestamp"]
    pauses = _pauses_from_events(messages.get("event_mesgs", []))

    activity = ParsedActivity(start_unix=first_ts + FIT_EPOCH_OFFSET)
    activity.streams = {name: [] for name in STREAM_FIELDS}

    last_ts: int | None = None
    paused_total = 0
    pause_iter = iter(sorted(pauses))
    next_pause = next(pause_iter, None)
    for rec in records:
        ts = rec["timestamp"]
        if ts == last_ts:
            continue  # duplicate timestamp; keep the first
        while next_pause is not None and next_pause[1] <= ts:
            if next_pause[0] >= first_ts:
                paused_total += next_pause[1] - next_pause[0]
            next_pause = next(pause_iter, None)
        last_ts = ts
        activity.t_s.append(ts - first_ts)
        activity.timer_s.append(ts - first_ts - paused_total)
        values = _record_values(rec)
        for name in STREAM_FIELDS:
            activity.streams[name].append(values[name])

    for stop_ts, start_ts in pauses:
        if stop_ts >= first_ts:
            activity.pauses.append(
                {"at_s": stop_ts - first_ts, "duration_s": start_ts - stop_ts}
            )

    for lap in messages.get("lap_mesgs", []):
        item = _clean(lap, LAP_KEYS)
        if isinstance(item.get("start_time"), int):
            item["start_t_s"] = item.pop("start_time") - first_ts
        activity.laps.append(item)

    for step in messages.get("workout_step_mesgs", []):
        activity.workout_steps.append(_clean(step, STEP_KEYS))
    workouts = messages.get("workout_mesgs", [])
    if workouts:
        activity.workout_name = workouts[0].get("wkt_name")

    sessions = messages.get("session_mesgs", [])
    if sessions:
        activity.session = _clean(sessions[0], SESSION_KEYS)
        if isinstance(activity.session.get("start_time"), int):
            activity.session["start_unix"] = activity.session.pop("start_time") + FIT_EPOCH_OFFSET

    creators = messages.get("file_id_mesgs", [])
    if creators:
        activity.device = _clean(creators[0], ("manufacturer", "product", "garmin_product"))

    return activity
