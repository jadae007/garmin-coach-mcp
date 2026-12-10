"""Build a synthetic but realistic running .FIT (zipped like Garmin's download).

Scenario (timer time):
  0–10 min   warm-up  @ ~6:30/km, HR 120→155 (target 115–160 bpm)
  10–40 min  main     target 5:30–5:50/km, HR drifts up in the 2nd half,
             GCT rises / cadence falls slowly (fatigue)
  ~22 min    water stop: standing 30 s (timer running)
  ~35 min    walk 40 s (cadence 120)
  40–45 min  cool-down @ ~7:00/km, HR 150→135 (target 140–167 bpm)
  timer pause of 60 s at 30:00
"""

from __future__ import annotations

import io
import math
import random
import zipfile
from pathlib import Path

from fit_tool.fit_file_builder import FitFileBuilder
from fit_tool.profile.messages.event_message import EventMessage
from fit_tool.profile.messages.file_id_message import FileIdMessage
from fit_tool.profile.messages.lap_message import LapMessage
from fit_tool.profile.messages.record_message import RecordMessage
from fit_tool.profile.messages.session_message import SessionMessage
from fit_tool.profile.messages.workout_message import WorkoutMessage
from fit_tool.profile.messages.workout_step_message import WorkoutStepMessage
from fit_tool.profile.profile_type import (
    Event, EventType, FileType, Intensity, Manufacturer, Sport, WorkoutStepDuration,
    WorkoutStepTarget,
)

START_MS = 1_765_350_000_000  # 2025-12-10 ~07:00 UTC, unix ms


def pace_to_speed(min_per_km: float) -> float:
    return 1000.0 / (min_per_km * 60)


def build(path: Path) -> Path:
    rnd = random.Random(42)
    b = FitFileBuilder(auto_define=True, min_string_size=50)

    fid = FileIdMessage()
    fid.type = FileType.ACTIVITY
    fid.manufacturer = Manufacturer.GARMIN.value
    fid.product = 4315
    fid.time_created = START_MS
    fid.serial_number = 123456
    b.add(fid)

    w = WorkoutMessage()
    w.workout_name = "Tempo 30 min"
    w.sport = Sport.RUNNING
    w.num_valid_steps = 3
    b.add(w)
    # Warm-up / cool-down carry HR targets as plain bpm, the way Garmin Coach
    # workouts store them in real files (not the FIT-spec "bpm + 100").
    steps = [
        ("Warm up", Intensity.WARMUP, "hr", 115, 160),
        ("Tempo", Intensity.ACTIVE, "speed", pace_to_speed(5 + 50 / 60), pace_to_speed(5.5)),
        ("Cool down", Intensity.COOLDOWN, "hr", 140, 167),
    ]
    for i, (name, inten, kind, lo, hi) in enumerate(steps):
        s = WorkoutStepMessage()
        s.message_index = i
        s.workout_step_name = name
        s.intensity = inten
        s.duration_type = WorkoutStepDuration.TIME
        s.duration_time = 600.0 if i == 0 else (1800.0 if i == 1 else 300.0)
        s.target_value = 0
        if kind == "speed":
            s.target_type = WorkoutStepTarget.SPEED
            s.custom_target_speed_low = lo
            s.custom_target_speed_high = hi
        else:
            s.target_type = WorkoutStepTarget.HEART_RATE
            s.custom_target_heart_rate_low = lo
            s.custom_target_heart_rate_high = hi
        b.add(s)

    ev = EventMessage()
    ev.event = Event.TIMER
    ev.event_type = EventType.START
    ev.timestamp = START_MS
    b.add(ev)

    t_wall = 0
    timer = 0
    dist = 0.0
    lap_bounds = [(0, 600, 0), (600, 2400, 1), (2400, 2700, 2)]
    lap_records: dict[int, list[tuple[int, float, float, int]]] = {0: [], 1: [], 2: []}
    paused = False
    pause_at, pause_len = 1800, 60

    while timer < 2700:
        if timer == pause_at and not paused:
            e = EventMessage(); e.event = Event.TIMER; e.event_type = EventType.STOP_ALL
            e.timestamp = START_MS + t_wall * 1000; b.add(e)
            t_wall += pause_len
            e = EventMessage(); e.event = Event.TIMER; e.event_type = EventType.START
            e.timestamp = START_MS + t_wall * 1000; b.add(e)
            paused = True

        minute = timer / 60
        lap = 0 if timer < 600 else (1 if timer < 2400 else 2)
        if lap == 0:
            pace, hr, cad = 6.5, 120 + minute * 3.5, 162
        elif lap == 1:
            prog = (timer - 600) / 1800
            pace = 5.62 + 0.10 * prog
            hr = 152 + 12 * prog
            cad = 176 - 4 * prog
        else:
            pace, hr, cad = 7.0, 150 - (minute - 40) * 3, 160

        standing = 1320 <= timer < 1350
        walking = 2100 <= timer < 2140
        speed = pace_to_speed(pace) * (1 + rnd.gauss(0, 0.03))
        if standing:
            speed, cad = 0.0, 0
        elif walking:
            speed, cad = 1.5, 120
            hr -= 8
        dist += speed

        r = RecordMessage()
        r.timestamp = START_MS + t_wall * 1000
        r.distance = dist
        r.enhanced_speed = speed
        r.heart_rate = int(hr + rnd.gauss(0, 1.5))
        whole = int(cad / 2)
        r.cadence = whole
        r.fractional_cadence = (cad / 2 - whole)
        if not standing and not walking:
            gct = 245 + 15 * max(0, (timer - 600) / 1800) + rnd.gauss(0, 4)
            r.stance_time = gct
            r.vertical_oscillation = 85 + rnd.gauss(0, 2)        # mm
            r.step_length = speed / (cad / 60) * 1000            # mm
            r.vertical_ratio = 8.0 + rnd.gauss(0, 0.2)
            r.stance_time_balance = 50.6 + rnd.gauss(0, 0.3)
        r.enhanced_respiration_rate = 30 + 10 * min(1, timer / 2400) + rnd.gauss(0, 1)
        b.add(r)
        lap_records[lap].append((t_wall, dist, speed, int(hr)))
        t_wall += 1
        timer += 1

    for i, (a, z, step) in enumerate(lap_bounds):
        recs = lap_records[i]
        lm = LapMessage()
        lm.message_index = i
        lm.start_time = START_MS + recs[0][0] * 1000
        lm.timestamp = START_MS + recs[-1][0] * 1000
        lm.total_elapsed_time = float(recs[-1][0] - recs[0][0] + 1)
        lm.total_timer_time = float(len(recs))
        lm.total_distance = recs[-1][1] - recs[0][1]
        lm.enhanced_avg_speed = lm.total_distance / len(recs)
        lm.avg_heart_rate = int(sum(x[3] for x in recs) / len(recs))
        lm.max_heart_rate = max(x[3] for x in recs)
        lm.intensity = [Intensity.WARMUP, Intensity.ACTIVE, Intensity.COOLDOWN][i]
        lm.workout_step_index = step
        b.add(lm)

    e = EventMessage(); e.event = Event.TIMER; e.event_type = EventType.STOP_ALL
    e.timestamp = START_MS + (t_wall - 1) * 1000; b.add(e)

    sm = SessionMessage()
    sm.timestamp = START_MS + (t_wall - 1) * 1000
    sm.start_time = START_MS
    sm.sport = Sport.RUNNING
    sm.total_elapsed_time = float(t_wall)
    sm.total_timer_time = 2700.0
    sm.total_distance = dist
    sm.enhanced_avg_speed = dist / 2700
    sm.avg_heart_rate = 150
    sm.max_heart_rate = 168
    b.add(sm)

    fit_bytes = b.build().to_bytes()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("123_ACTIVITY.fit", fit_bytes)
    path.write_bytes(buf.getvalue())
    return path


if __name__ == "__main__":
    out = Path(__file__).parent / "fixtures" / "tempo.zip"
    out.parent.mkdir(exist_ok=True)
    print(build(out), out.stat().st_size)
