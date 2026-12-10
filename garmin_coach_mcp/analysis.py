"""Numeric analysis of one parsed run.

Everything is computed from the per-second streams; nothing is eyeballed.
Times reported to the user are *timer* times (pauses removed), formatted as
mm:ss, because that is what the watch and Garmin Connect charts show.
"""

from __future__ import annotations

import math
import statistics
from typing import Any, Callable, Iterable, Sequence

from .fit_parse import ParsedActivity

STOP_SPEED_MPS = 0.5        # slower than this = standing (e.g. drink stop)
STOP_MIN_S = 5
WALK_CADENCE_SPM = 140      # below this while moving = walking
WALK_MIN_S = 10
HR_OFFSET_MIN_RAW = 240     # workout HR target ≥ this is spec "bpm + 100", else plain bpm

# Per-metric config: display unit, rounding, and the smallest deviation of a
# 30 s rolling mean that is worth reporting as an anomaly.
METRICS: dict[str, dict[str, Any]] = {
    "pace": {"unit": "sec/km", "nd": 0, "min_dev": 30},
    "heart_rate": {"unit": "bpm", "nd": 0, "min_dev": 8},
    "step_length_m": {"unit": "m", "nd": 2, "min_dev": 0.08},
    "cadence_spm": {"unit": "spm", "nd": 0, "min_dev": 8},
    "vertical_ratio_pct": {"unit": "%", "nd": 1, "min_dev": 0.8},
    "vertical_oscillation_cm": {"unit": "cm", "nd": 1, "min_dev": 0.8},
    "gct_ms": {"unit": "ms", "nd": 0, "min_dev": 20},
    "gct_balance_pct": {"unit": "% L", "nd": 1, "min_dev": 1.5},
    "respiration_brpm": {"unit": "brpm", "nd": 0, "min_dev": 6},
}

FIELD_LABELS = {
    "pace": "Pace",
    "heart_rate": "Heart Rate",
    "step_length_m": "Stride Length",
    "cadence_spm": "Run Cadence",
    "vertical_ratio_pct": "Vertical Ratio",
    "vertical_oscillation_cm": "Vertical Oscillation",
    "gct_ms": "Ground Contact Time",
    "gct_balance_pct": "GCT Balance",
    "respiration_brpm": "Respiration Rate",
}


# --------------------------------------------------------------------------- helpers

def mmss(seconds: float | None) -> str | None:
    if seconds is None or not math.isfinite(seconds):
        return None
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def pace_str(speed_mps: float | None) -> str | None:
    if not speed_mps or speed_mps <= 0:
        return None
    return mmss(1000.0 / speed_mps)


def _r(v: float | None, nd: int) -> float | int | None:
    if v is None or not math.isfinite(v):
        return None
    return int(round(v)) if nd == 0 else round(v, nd)


def _vals(xs: Iterable[float | None]) -> list[float]:
    return [x for x in xs if x is not None and math.isfinite(x)]


def _mean(xs: Sequence[float]) -> float | None:
    return statistics.fmean(xs) if xs else None


def _sd(xs: Sequence[float]) -> float | None:
    return statistics.pstdev(xs) if len(xs) > 1 else None


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    if len(xs) < 30:
        return None
    try:
        return statistics.correlation(xs, ys)
    except statistics.StatisticsError:
        return None


def rolling_mean(values: Sequence[float | None], window: int) -> list[float | None]:
    """Centered-ish trailing rolling mean that skips None values."""
    out: list[float | None] = []
    total = 0.0
    count = 0
    q: list[float | None] = []
    for v in values:
        q.append(v)
        if v is not None:
            total += v
            count += 1
        if len(q) > window:
            old = q.pop(0)
            if old is not None:
                total -= old
                count -= 1
        out.append(total / count if count >= max(1, window // 2) else None)
    return out


def _segments(mask: Sequence[bool], min_len: int) -> list[tuple[int, int]]:
    """Index ranges [start, end) where mask is True for at least min_len samples."""
    segs = []
    start = None
    for i, m in enumerate(list(mask) + [False]):
        if m and start is None:
            start = i
        elif not m and start is not None:
            if i - start >= min_len:
                segs.append((start, i))
            start = None
    return segs


# --------------------------------------------------------------------------- core

class RunAnalysis:
    def __init__(self, act: ParsedActivity) -> None:
        self.act = act
        self.n = len(act.t_s)
        s = act.streams
        self.timer = act.timer_s
        self.raw_speed = s["speed_mps"]

        moving = [(v or 0.0) >= STOP_SPEED_MPS for v in self.raw_speed]
        stopped = [not m for m in moving]
        self.stop_segs = _segments(stopped, STOP_MIN_S)
        stop_idx = {i for a, b in self.stop_segs for i in range(a, b)}


        cad = s["cadence_spm"]
        has_cadence = any(c for c in cad)
        walking = [
            (i not in stop_idx) and has_cadence and cad[i] is not None and 0 < cad[i] < WALK_CADENCE_SPM
            for i in range(self.n)
        ]
        self.walk_segs = _segments(walking, WALK_MIN_S)
        walk_idx = {i for a, b in self.walk_segs for i in range(a, b)}
        self.running = [i not in stop_idx and i not in walk_idx for i in range(self.n)]
        self.moving = [i not in stop_idx for i in range(self.n)]

        # GPS speed is noisy second to second; 10 s smoothing for pace work,
        # over running samples only so drink stops and walk breaks do not
        # smear into the running pace.
        self.speed = rolling_mean(
            [v if self.running[i] else None for i, v in enumerate(self.raw_speed)], 10
        )
        self.pace = [1000.0 / v if v and v > STOP_SPEED_MPS else None for v in self.speed]

        run_idx = [i for i in range(self.n) if self.running[i]]
        self.mid_timer = (
            (self.timer[run_idx[0]] + self.timer[run_idx[-1]]) / 2 if run_idx else 0
        )

        # Main set = laps marked active/interval when the workout also has
        # warm-up/cool-down laps. Halves and decoupling over the whole file
        # would otherwise compare warm-up against cool-down.
        self.main_mask: list[bool] | None = None
        intensities = {lap.get("intensity") for lap in act.laps}
        if intensities & {"warmup", "cooldown", "recovery", "rest"} and intensities & {"active", "interval"}:
            mask = [False] * self.n
            for lap in act.laps:
                if lap.get("intensity") not in ("active", "interval"):
                    continue
                start, dur = lap.get("start_t_s"), lap.get("total_elapsed_time")
                if start is None or not dur:
                    continue
                for i in range(self.n):
                    if start <= act.t_s[i] < start + dur:
                        mask[i] = True
            if sum(mask) >= 300:
                self.main_mask = mask

    def core_indices(self) -> list[int]:
        """Running samples of the main set (or of the whole run if no structure)."""
        if self.main_mask is not None:
            return [i for i in range(self.n) if self.running[i] and self.main_mask[i]]
        return [i for i in range(self.n) if self.running[i]]

    # -- series -----------------------------------------------------------------
    def series(self, metric: str) -> list[float | None]:
        if metric == "pace":
            return self.pace
        return self.act.streams[metric]

    def _mask_for(self, metric: str) -> list[bool]:
        # HR and respiration are meaningful during walk breaks too; the
        # running-form metrics are only meaningful while running.
        if metric in ("heart_rate", "respiration_brpm"):
            return self.moving
        return self.running

    # -- per-metric -------------------------------------------------------------
    def metric_summary(self, metric: str) -> dict[str, Any]:
        cfg = METRICS[metric]
        nd = cfg["nd"]
        series = self.series(metric)
        mask = self._mask_for(metric)
        idx = [i for i in range(self.n) if mask[i] and series[i] is not None]
        if len(idx) < 30:
            return {
                "available": False,
                "reason": "ไม่มีข้อมูลในไฟล์ FIT (นาฬิกา/เซ็นเซอร์ไม่ได้บันทึก หรือ API ไม่ส่งมา)"
                if not idx else f"ข้อมูลน้อยเกินไป ({len(idx)} วินาที)",
            }
        vals = [series[i] for i in idx]
        first = [series[i] for i in idx if self.timer[i] < self.mid_timer]
        second = [series[i] for i in idx if self.timer[i] >= self.mid_timer]
        i_min = min(idx, key=lambda i: series[i])
        i_max = max(idx, key=lambda i: series[i])
        m1, m2 = _mean(first), _mean(second)
        out: dict[str, Any] = {
            "available": True,
            "unit": cfg["unit"],
            "samples_s": len(idx),
            "mean": _r(_mean(vals), nd),
            "median": _r(statistics.median(vals), nd),
            "sd": _r(_sd(vals), max(nd, 1)),
            "cv_pct": _r(100 * _sd(vals) / _mean(vals), 1) if _mean(vals) else None,
            "min": {"value": _r(series[i_min], nd), "at": mmss(self.timer[i_min])},
            "max": {"value": _r(series[i_max], nd), "at": mmss(self.timer[i_max])},
            "first_half_mean": _r(m1, nd),
            "second_half_mean": _r(m2, nd),
            "half_delta": _r(m2 - m1, max(nd, 1)) if m1 is not None and m2 is not None else None,
            "half_delta_pct": _r(100 * (m2 - m1) / m1, 1) if m1 and m2 is not None else None,
            "trend_corr_vs_time": _r(
                _pearson([self.timer[i] for i in idx], vals), 2
            ),
            "anomalies": self.anomalies(metric),
        }
        if self.main_mask is not None:
            core = [i for i in idx if self.main_mask[i]]
            if len(core) >= 60:
                cmid = (self.timer[core[0]] + self.timer[core[-1]]) / 2
                c1 = _mean([series[i] for i in core if self.timer[i] < cmid])
                c2 = _mean([series[i] for i in core if self.timer[i] >= cmid])
                cv = [series[i] for i in core]
                out["main_set"] = {
                    "window": f"{mmss(self.timer[core[0]])}–{mmss(self.timer[core[-1]])}",
                    "mean": _r(_mean(cv), nd),
                    "sd": _r(_sd(cv), max(nd, 1)),
                    "first_half_mean": _r(c1, nd),
                    "second_half_mean": _r(c2, nd),
                    "half_delta": _r(c2 - c1, max(nd, 1)) if c1 is not None and c2 is not None else None,
                }
                if metric == "pace":
                    for key in ("mean", "first_half_mean", "second_half_mean"):
                        out["main_set"][key + "_str"] = mmss(out["main_set"][key])
        if metric == "pace":
            for key in ("mean", "median", "first_half_mean", "second_half_mean"):
                out[key + "_str"] = mmss(out[key])
            out["min"]["str"] = mmss(out["min"]["value"])
            out["max"]["str"] = mmss(out["max"]["value"])
            out["note"] = "pace ต่ำ = เร็ว; min = ช่วงเร็วสุด (rolling 10s)"
        if metric == "gct_balance_pct":
            dev = abs((out["mean"] or 50) - 50)
            out["imbalance_from_50"] = _r(dev, 1)
        return out

    def anomalies(self, metric: str, limit: int = 5) -> list[dict[str, Any]]:
        cfg = METRICS[metric]
        series = self.series(metric)
        mask = self._mask_for(metric)
        masked = [series[i] if mask[i] else None for i in range(self.n)]
        vals = _vals(masked)
        if len(vals) < 120:
            return []
        med = statistics.median(vals)
        mad = statistics.median([abs(v - med) for v in vals]) * 1.4826
        thresh = max(3 * mad, cfg["min_dev"])
        roll = rolling_mean(masked, 30)
        flags = [r is not None and abs(r - med) > thresh for r in roll]
        segs = _segments(flags, 15)
        items = []
        for a, b in segs:
            window = _vals(roll[a:b])
            peak = max(window, key=lambda r: abs(r - med))
            items.append(
                {
                    "from": mmss(self.timer[a]),
                    "to": mmss(self.timer[b - 1]),
                    "km": _r((self.act.streams["distance_m"][a] or 0) / 1000, 2),
                    "value": _r(peak, cfg["nd"]),
                    "typical": _r(med, cfg["nd"]),
                    "direction": "สูงกว่าปกติ" if peak > med else "ต่ำกว่าปกติ",
                }
            )
        items.sort(key=lambda x: -abs((x["value"] or 0) - (x["typical"] or 0)))
        return items[:limit]

    # -- per-km -----------------------------------------------------------------
    def per_km(self) -> list[dict[str, Any]]:
        dist = self.act.streams["distance_m"]
        if not any(dist):
            return []
        buckets: dict[int, list[int]] = {}
        for i, d in enumerate(dist):
            if d is None:
                continue
            buckets.setdefault(int(d // 1000), []).append(i)
        rows = []
        for km, idx in sorted(buckets.items()):
            i0, i1 = idx[0], idx[-1]
            d0 = dist[i0] or 0
            d1 = dist[i1] or 0
            dt = self.timer[i1] - self.timer[i0]
            dd = d1 - d0
            row: dict[str, Any] = {
                "km": km + 1,
                "distance_m": _r(dd, 0),
                "pace": mmss(dt / dd * 1000) if dd > 50 else None,
                "partial": dd < 950,
            }
            for metric in METRICS:
                if metric == "pace":
                    continue
                series = self.series(metric)
                mask = self._mask_for(metric)
                v = _mean(_vals(series[i] for i in idx if mask[i]))
                if v is not None:
                    row[metric] = _r(v, METRICS[metric]["nd"])
            walk_s = sum(1 for i in idx if self.moving[i] and not self.running[i])
            stop_s = sum(1 for i in idx if not self.moving[i])
            if walk_s:
                row["walk_s"] = walk_s
            if stop_s:
                row["stop_s"] = stop_s
            rows.append(row)
        return rows

    # -- run / walk / stops -------------------------------------------------------
    def _context_before(self, start: int, seconds: int = 60) -> dict[str, Any]:
        lo = max(0, start - seconds)
        idx = [i for i in range(lo, start) if self.running[i]]
        hr = _mean(_vals(self.act.streams["heart_rate"][i] for i in idx))
        sp = _mean(_vals(self.speed[i] for i in idx))
        return {"hr_before": _r(hr, 0), "pace_before": pace_str(sp)}

    def run_walk(self) -> dict[str, Any]:
        hr_all = _vals(self.act.streams["heart_rate"][i] for i in range(self.n) if self.running[i])
        hr_p90 = sorted(hr_all)[int(0.9 * (len(hr_all) - 1))] if hr_all else None
        walks = []
        for a, b in self.walk_segs:
            ctx = self._context_before(a)
            reason = []
            if hr_p90 and ctx["hr_before"] and ctx["hr_before"] >= hr_p90:
                reason.append(f"HR ก่อนเดินสูง (≥ P90 = {int(hr_p90)} bpm)")
            if any(abs(sa - b) <= 20 or abs(a - sb) <= 20 for sa, sb in self.stop_segs):
                reason.append("ติดกับช่วงหยุด (น่าจะเป็นช่วงกินน้ำ)")
            alt = self.act.streams["altitude_m"]
            if alt[a] is not None and alt[min(b, self.n - 1)] is not None:
                gain = (alt[min(b, self.n - 1)] or 0) - (alt[max(0, a - 60)] or 0)
                if gain > 5:
                    reason.append(f"ทางขึ้นเนิน (+{gain:.0f} m)")
            walks.append(
                {
                    "at": mmss(self.timer[a]),
                    "duration_s": self.timer[b - 1] - self.timer[a] + 1,
                    "km": _r((self.act.streams["distance_m"][a] or 0) / 1000, 2),
                    **ctx,
                    "possible_cause": reason or ["ไม่พบสาเหตุชัดจากข้อมูล"],
                }
            )
        stops = [
            {
                "at": mmss(self.timer[a]),
                "duration_s": self.act.t_s[b - 1] - self.act.t_s[a] + 1,
                "km": _r((self.act.streams["distance_m"][a] or 0) / 1000, 2),
                **self._context_before(a),
            }
            for a, b in self.stop_segs
        ]
        paused = [
            {"at_wall": mmss(p["at_s"]), "duration_s": p["duration_s"]}
            for p in self.act.pauses
        ]
        return {
            "method": f"walk = เคลื่อนที่แต่ cadence < {WALK_CADENCE_SPM} spm ≥ {WALK_MIN_S}s; "
            f"stop = speed < {STOP_SPEED_MPS} m/s ≥ {STOP_MIN_S}s (timer ยังเดิน); "
            "timer_pauses = กดหยุด/auto-pause",
            "walk_segments": walks,
            "walk_total_s": sum(w["duration_s"] for w in walks),
            "stops_timer_running": stops,
            "timer_pauses": paused,
        }

    # -- cross-metric -------------------------------------------------------------
    def cross_metric(self) -> dict[str, Any]:
        s = self.act.streams
        base = self.core_indices()
        idx = [i for i in base if self.speed[i] and s["heart_rate"][i]]
        out: dict[str, Any] = {
            "scope": "main set (laps active/interval)" if self.main_mask is not None else "ทั้งกิจกรรม (ช่วงวิ่ง)"
        }
        if len(idx) >= 600:
            # Unstructured run: skip the first 10 min (HR still rising) if long enough.
            t0 = self.timer[idx[0]]
            core = (
                [i for i in idx if self.timer[i] - t0 >= 600]
                if self.main_mask is None and len(idx) > 2400 else idx
            )
            mid = (self.timer[core[0]] + self.timer[core[-1]]) / 2
            h1 = [i for i in core if self.timer[i] < mid]
            h2 = [i for i in core if self.timer[i] >= mid]
            ef1 = _mean([self.speed[i] / s["heart_rate"][i] for i in h1])
            ef2 = _mean([self.speed[i] / s["heart_rate"][i] for i in h2])
            if ef1 and ef2:
                out["aerobic_decoupling_pct"] = _r((ef1 - ef2) / ef1 * 100, 1)
                out["decoupling_window"] = f"{mmss(self.timer[core[0]])}–{mmss(self.timer[core[-1]])}"
                out["decoupling_note"] = (
                    "Pa:HR = (EF ครึ่งแรก − EF ครึ่งหลัง)/EF ครึ่งแรก; "
                    "<5% ทนดี, 5–10% เริ่ม drift, >10% ล้า/ร้อน/ขาดน้ำ. "
                    "ใช้ได้ดีกับวิ่ง pace คงที่ ไม่เหมาะกับ interval"
                )
            hr1 = _mean([s["heart_rate"][i] for i in h1])
            hr2 = _mean([s["heart_rate"][i] for i in h2])
            p1 = _mean([self.speed[i] for i in h1])
            p2 = _mean([self.speed[i] for i in h2])
            out["halves"] = {
                "first": {"hr": _r(hr1, 0), "pace": pace_str(p1)},
                "second": {"hr": _r(hr2, 0), "pace": pace_str(p2)},
            }

        # Form vs fatigue: compare the first and last quarter of running time.
        run_idx = base
        if len(run_idx) >= 600:
            q = len(run_idx) // 4
            first_q, last_q = run_idx[:q], run_idx[-q:]
            form = {}
            for metric in ("cadence_spm", "gct_ms", "vertical_oscillation_cm",
                           "step_length_m", "vertical_ratio_pct", "gct_balance_pct"):
                a = _mean(_vals(s[metric][i] for i in first_q))
                b = _mean(_vals(s[metric][i] for i in last_q))
                if a is not None and b is not None:
                    form[metric] = {
                        "first_quarter": _r(a, METRICS[metric]["nd"]),
                        "last_quarter": _r(b, METRICS[metric]["nd"]),
                        "delta_pct": _r((b - a) / a * 100, 1) if a else None,
                    }
            sp_a = _mean(_vals(self.speed[i] for i in first_q))
            sp_b = _mean(_vals(self.speed[i] for i in last_q))
            form["pace"] = {"first_quarter": pace_str(sp_a), "last_quarter": pace_str(sp_b)}
            out["form_first_vs_last_quarter"] = form

        # Cadence ↔ pace and GCT ↔ pace coupling (should be strongly negative for GCT).
        for metric in ("cadence_spm", "gct_ms", "step_length_m"):
            pairs = [(self.speed[i], s[metric][i]) for i in run_idx
                     if self.speed[i] and s[metric][i] is not None]
            if len(pairs) >= 120:
                out[f"corr_speed_vs_{metric}"] = _r(
                    _pearson([p[0] for p in pairs], [p[1] for p in pairs]), 2
                )
        return out

    # -- laps vs workout targets ------------------------------------------------
    def laps_vs_targets(self) -> list[dict[str, Any]]:
        steps = {st.get("message_index"): st for st in self.act.workout_steps}
        s = self.act.streams
        rows = []
        for lap in self.act.laps:
            start = lap.get("start_t_s")
            dur = lap.get("total_elapsed_time")
            row: dict[str, Any] = {
                "lap": (lap.get("message_index") or 0) + 1,
                "intensity": lap.get("intensity"),
                "distance_m": _r(lap.get("total_distance"), 0),
                "time": mmss(lap.get("total_timer_time")),
                "avg_pace": pace_str(lap.get("enhanced_avg_speed") or lap.get("avg_speed")),
                "avg_hr": lap.get("avg_heart_rate"),
                "max_hr": lap.get("max_heart_rate"),
            }
            step = steps.get(lap.get("wkt_step_index"))
            if step:
                row["step_name"] = step.get("wkt_step_name")
                target = _step_target(step)
                if target:
                    row["target"] = target["label"]
                    if start is not None and dur:
                        idx = [
                            i for i in range(self.n)
                            if start <= self.act.t_s[i] < start + dur and self.running[i]
                        ]
                        check: Callable[[int], bool | None] = target["check"](self, s)
                        res = [check(i) for i in idx]
                        res = [r for r in res if r is not None]
                        if res:
                            row["pct_time_in_target"] = _r(100 * sum(res) / len(res), 0)
                            fast = target.get("fast_check")
                            if fast:
                                fast_res = [fast(self, s)(i) for i in idx]
                                fast_res = [r for r in fast_res if r is not None]
                                row["pct_time_faster_than_target"] = _r(
                                    100 * sum(fast_res) / len(fast_res), 0
                                ) if fast_res else None
            rows.append(row)
        return rows

    def summary(self) -> dict[str, Any]:
        sess = self.act.session
        dist = _vals(self.act.streams["distance_m"])
        return {
            "workout_name": self.act.workout_name,
            "sport": sess.get("sport"),
            "sub_sport": sess.get("sub_sport"),
            "distance_km": _r((dist[-1] if dist else 0) / 1000, 2),
            "timer_time": mmss(self.timer[-1] if self.timer else 0),
            "elapsed_time": mmss(self.act.t_s[-1] if self.act.t_s else 0),
            "avg_pace": pace_str(sess.get("enhanced_avg_speed") or sess.get("avg_speed")),
            "avg_hr": sess.get("avg_heart_rate"),
            "max_hr": sess.get("max_heart_rate"),
            "training_effect": sess.get("total_training_effect"),
            "anaerobic_training_effect": sess.get("total_anaerobic_training_effect"),
            "avg_temperature_c": sess.get("avg_temperature"),
            "total_ascent_m": sess.get("total_ascent"),
            "fields_in_file": self.act.available_fields(),
            "fields_missing": [
                f for f in ("heart_rate", "cadence_spm", "step_length_m", "vertical_ratio_pct",
                            "vertical_oscillation_cm", "gct_ms", "gct_balance_pct",
                            "respiration_brpm")
                if f not in self.act.available_fields()
            ],
        }


def _step_target(step: dict[str, Any]) -> dict[str, Any] | None:
    ttype = step.get("target_type")
    lo_sp = step.get("custom_target_speed_low")
    hi_sp = step.get("custom_target_speed_high")
    if ttype == "speed" and (lo_sp or hi_sp):
        lo_sp = lo_sp or 0.0
        hi_sp = hi_sp or 99.0
        return {
            "label": f"pace {pace_str(hi_sp)}–{pace_str(lo_sp)} /km",
            "check": lambda a, s: (lambda i: lo_sp <= a.speed[i] <= hi_sp if a.speed[i] else None),
            "fast_check": lambda a, s: (lambda i: a.speed[i] > hi_sp if a.speed[i] else None),
        }
    lo_hr = step.get("custom_target_heart_rate_low")
    hi_hr = step.get("custom_target_heart_rate_high")
    if ttype == "heart_rate" and lo_hr and hi_hr:
        # values ≤ 100 are % of max HR. The FIT spec says values > 100 are
        # bpm + 100, but Garmin Connect workouts (e.g. Garmin Coach) store plain
        # bpm here: a real file had 177/187 for a plan of 177–187 bpm. Only
        # undo the +100 offset when the value cannot be a heart rate as-is.
        if lo_hr > 100 and hi_hr > 100:
            lo_b, hi_b = (
                (lo_hr - 100, hi_hr - 100) if hi_hr >= HR_OFFSET_MIN_RAW else (lo_hr, hi_hr)
            )
            return {
                "label": f"HR {lo_b}–{hi_b} bpm",
                "check": lambda a, s: (
                    lambda i: lo_b <= s["heart_rate"][i] <= hi_b if s["heart_rate"][i] else None
                ),
            }
        return {"label": f"HR {lo_hr}–{hi_hr}% max", "check": lambda a, s: (lambda i: None)}
    if ttype == "heart_rate" and step.get("target_hr_zone"):
        return {"label": f"HR zone {step['target_hr_zone']}", "check": lambda a, s: (lambda i: None)}
    return None


def analyze(act: ParsedActivity, sections: Sequence[str] | None = None) -> dict[str, Any]:
    a = RunAnalysis(act)
    wanted = set(sections or ("summary", "metrics", "per_km", "run_walk", "cross", "laps"))
    out: dict[str, Any] = {}
    if "summary" in wanted:
        out["summary"] = a.summary()
    if "metrics" in wanted:
        out["metrics"] = {
            FIELD_LABELS[m]: a.metric_summary(m) for m in METRICS
        }
    if "run_walk" in wanted:
        out["run_walk"] = a.run_walk()
    if "cross" in wanted:
        out["cross_metric"] = a.cross_metric()
    if "laps" in wanted:
        out["laps_vs_targets"] = a.laps_vs_targets()
    if "per_km" in wanted:
        out["per_km"] = a.per_km()
    out["time_axis"] = "เวลาทั้งหมดเป็น timer time (ไม่รวมช่วงกด pause) รูปแบบ mm:ss"
    return out


def compact_summary(act: ParsedActivity) -> dict[str, Any]:
    """Small per-run fingerprint used by compare_runs."""
    a = RunAnalysis(act)
    out = a.summary()
    for m in ("pace", "heart_rate", "cadence_spm", "gct_ms", "vertical_oscillation_cm",
              "step_length_m", "respiration_brpm"):
        ms = a.metric_summary(m)
        if ms.get("available"):
            src = ms.get("main_set") or ms
            row = {k: src.get(k) for k in ("mean", "sd", "first_half_mean", "second_half_mean")}
            if m == "pace":
                row.update({k: src.get(k + "_str") for k in ("mean", "first_half_mean", "second_half_mean")})
            row["scope"] = f"main set {src['window']}" if "window" in src else "ทั้งกิจกรรม"
            out[FIELD_LABELS[m]] = row
    cross = a.cross_metric()
    out["aerobic_decoupling_pct"] = cross.get("aerobic_decoupling_pct")
    km = a.per_km()
    full = [r for r in km if not r["partial"] and r.get("pace")]
    if full:
        out["first_km_pace"] = full[0]["pace"]
        out["last_full_km_pace"] = full[-1]["pace"]
    rw = a.run_walk()
    out["walk_total_s"] = rw["walk_total_s"]
    out["stops"] = len(rw["stops_timer_running"])
    laps = a.laps_vs_targets()
    targeted = [l for l in laps if "pct_time_in_target" in l]
    if targeted:
        out["laps_in_target"] = [
            {k: l.get(k) for k in ("lap", "step_name", "target", "avg_pace",
                                   "pct_time_in_target", "pct_time_faster_than_target")}
            for l in targeted
        ]
    return out


def streams_table(
    act: ParsedActivity,
    fields: Sequence[str],
    every_n: int,
    start_s: int | None,
    end_s: int | None,
    max_points: int,
) -> dict[str, Any]:
    idx = [
        i for i in range(len(act.timer_s))
        if (start_s is None or act.timer_s[i] >= start_s)
        and (end_s is None or act.timer_s[i] <= end_s)
    ][:: max(1, every_n)]
    truncated = len(idx) > max_points
    idx = idx[:max_points]
    cols: dict[str, list[Any]] = {"timer_s": [act.timer_s[i] for i in idx]}
    for f in fields:
        if f == "pace_sec_km":
            sp = act.streams["speed_mps"]
            cols[f] = [round(1000 / sp[i]) if sp[i] and sp[i] > 0.5 else None for i in idx]
        elif f in act.streams:
            nd = 3 if f in ("speed_mps", "step_length_m") else 1
            cols[f] = [None if act.streams[f][i] is None else round(act.streams[f][i], nd) for i in idx]
    return {
        "points": len(idx),
        "truncated": truncated,
        "next_start_s": act.timer_s[idx[-1]] + 1 if truncated and idx else None,
        "columns": cols,
    }
