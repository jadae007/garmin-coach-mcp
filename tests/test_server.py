from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from garmin_coach_mcp import analysis, mcp_server
from garmin_coach_mcp.fit_parse import FitParseError, parse_activity
from garmin_coach_mcp.garmin import GarminService, HttpError
from garmin_coach_mcp.http_app import app

FIXTURE = Path(__file__).parent / "fixtures" / "tempo.zip"
TOKEN = "t" * 40


@pytest.fixture(scope="session", autouse=True)
def fixture_file() -> None:
    if not FIXTURE.exists():
        from tests.make_fixture import build

        FIXTURE.parent.mkdir(exist_ok=True)
        build(FIXTURE)


class FakeService(GarminService):
    """GarminService with the network replaced by canned data."""

    def __init__(self, fail_status: int | None = None) -> None:
        super().__init__()
        self.fail_status = fail_status
        self.calls: list[str] = []

    def call(self, fn_name, *args, **kwargs):
        self.calls.append(fn_name)
        if self.fail_status:
            raise HttpError(status_code=self.fail_status, method="GET", url="x", response_text="")
        if fn_name == "search_activities":
            return [{
                "activityId": 111, "activityName": "Bangkok - Tempo", "startTimeLocal": "2026-12-10 06:00:00",
                "activityType": {"typeKey": "running"}, "distance": 7400.0, "duration": 2760.0,
                "movingDuration": 2700.0, "averageSpeed": 2.74, "averageHR": 150, "maxHR": 168,
            }]
        if fn_name == "get_activity_workouts":
            return {"workouts": [{"workoutName": "Tempo 30 min"}]}
        return {"fn": fn_name, "samples": list(range(100))}

    def activity_file(self, activity_id: int) -> bytes:
        return FIXTURE.read_bytes()


# --------------------------------------------------------------------------- parsing / analysis

def test_parse_units_and_pause():
    act = parse_activity(FIXTURE.read_bytes())
    assert act.workout_name == "Tempo 30 min"
    assert act.timer_s[-1] == 2699 and act.t_s[-1] == 2759  # 60 s timer pause removed
    assert act.pauses == [{"at_s": 1800, "duration_s": 60}]
    gct = [v for v in act.streams["gct_ms"] if v]
    vo = [v for v in act.streams["vertical_oscillation_cm"] if v]
    assert 230 < sum(gct) / len(gct) < 275          # ms
    assert 7.5 < sum(vo) / len(vo) < 9.5            # cm, converted from mm
    cad = [v for v in act.streams["cadence_spm"] if v]
    assert 160 <= sum(cad) / len(cad) <= 176        # steps/min, not rpm


def test_bad_file():
    with pytest.raises(FitParseError):
        parse_activity(b"not a fit file at all")


def test_analysis_detects_known_events():
    r = analysis.analyze(parse_activity(FIXTURE.read_bytes()))
    rw = r["run_walk"]
    assert [w["at"] for w in rw["walk_segments"]] == ["35:00"]
    assert rw["walk_segments"][0]["duration_s"] == 40
    assert [s["at"] for s in rw["stops_timer_running"]] == ["22:00"]
    assert rw["timer_pauses"][0]["duration_s"] == 60
    hr = r["metrics"]["Heart Rate"]["main_set"]
    assert hr["second_half_mean"] > hr["first_half_mean"]       # built-in HR drift
    assert r["cross_metric"]["scope"].startswith("main set")
    assert 2 < r["cross_metric"]["aerobic_decoupling_pct"] < 10
    lap2 = r["laps_vs_targets"][1]
    assert lap2["target"] == "pace 5:30–5:50 /km"
    assert lap2["pct_time_in_target"] >= 80
    # HR targets stored as plain bpm (like real Garmin Coach files) must not
    # lose 100 bpm: warm-up HR 120→155 sits inside 115–160 the whole lap;
    # cool-down HR 150→135 is inside 140–167 for roughly its first 3.3 of 5 min.
    lap1, lap3 = r["laps_vs_targets"][0], r["laps_vs_targets"][2]
    assert lap1["target"] == "HR 115–160 bpm"
    assert lap1["pct_time_in_target"] >= 95
    assert lap3["target"] == "HR 140–167 bpm"
    assert 55 <= lap3["pct_time_in_target"] <= 80
    assert all(r["metrics"][k]["available"] for k in r["metrics"])
    # Pace must not be polluted by the drink stop / walk break.
    assert r["metrics"]["Pace"]["max"]["value"] < 8 * 60


@pytest.mark.parametrize(
    ("lo", "hi", "label"),
    [
        (177, 187, "HR 177–187 bpm"),   # plain bpm, as in a real Garmin Coach Threshold file
        (277, 287, "HR 177–187 bpm"),   # FIT-spec "bpm + 100" encoding
        (80, 90, "HR 80–90% max"),      # percent of max HR
    ],
)
def test_hr_target_encoding(lo, hi, label):
    step = {
        "target_type": "heart_rate",
        "custom_target_heart_rate_low": lo,
        "custom_target_heart_rate_high": hi,
    }
    assert analysis._step_target(step)["label"] == label


def test_missing_metric_reported():
    act = parse_activity(FIXTURE.read_bytes())
    act.streams["respiration_brpm"] = [None] * len(act.t_s)
    r = analysis.analyze(act, ["metrics", "summary"])
    assert r["metrics"]["Respiration Rate"]["available"] is False
    assert "respiration_brpm" in r["summary"]["fields_missing"]


# --------------------------------------------------------------------------- MCP tools

def _call(svc, name, args):
    return mcp_server.call_tool(name, args, svc)


def test_tools_end_to_end():
    svc = FakeService()
    runs = json.loads(_call(svc, "list_runs", {"start_date": "2026-11-01", "end_date": "today"})["content"][0]["text"])
    assert runs["activities"][0]["activity_id"] == 111
    assert runs["activities"][0]["avg_pace"] == "6:05"

    res = _call(svc, "analyze_run", {"activity_id": "111"})
    assert not res["isError"]
    body = json.loads(res["content"][0]["text"])
    assert set(body["metrics"]) == set(analysis.FIELD_LABELS.values())

    plan = json.loads(_call(svc, "get_run_plan", {"activity_id": 111})["content"][0]["text"])
    assert plan["fit_workout_steps"][1]["target_pace"] == "5:30–5:50 /km"

    cmp_ = json.loads(_call(svc, "compare_runs", {"activity_ids": [111, 111]})["content"][0]["text"])
    assert len(cmp_["runs"]) == 2 and cmp_["runs"][0]["walk_total_s"] == 40

    st = json.loads(_call(svc, "get_run_streams", {
        "activity_id": 111, "fields": ["heart_rate", "gct_ms"], "every_n_seconds": 10,
        "start_minute": 20, "end_minute": 21,
    })["content"][0]["text"])
    assert st["columns"]["timer_s"][0] == 1200 and st["points"] == 7

    ready = json.loads(_call(svc, "get_readiness", {"date": "2026-12-10"})["content"][0]["text"])
    assert ready["sleep"]["samples"] == "[100 items omitted]"


def test_tool_errors_are_reported_not_raised():
    svc = FakeService()
    assert _call(svc, "analyze_run", {"activity_id": "abc"})["isError"]
    assert _call(svc, "get_run_streams", {"activity_id": 1, "fields": ["nope"]})["isError"]
    res = _call(FakeService(fail_status=401), "list_runs", {})
    assert res["isError"] and "401" in res["content"][0]["text"]


def test_jsonrpc_protocol():
    status, init = mcp_server.handle_body(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }).encode())
    assert status == 200 and init["result"]["protocolVersion"] == "2025-06-18"
    status, none = mcp_server.handle_body(b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
    assert status == 202 and none is None
    _, tl = mcp_server.handle_body(b'{"jsonrpc":"2.0","id":2,"method":"tools/list"}')
    names = {t["name"] for t in tl["result"]["tools"]}
    assert {"list_runs", "analyze_run", "get_run_plan", "compare_runs", "get_run_streams",
            "get_readiness", "get_hr_zones"} == names
    assert all(t["annotations"]["readOnlyHint"] for t in tl["result"]["tools"])
    assert all("handler" not in t for t in tl["result"]["tools"])
    _, err = mcp_server.handle_body(b'{"jsonrpc":"2.0","id":3,"method":"nope"}')
    assert err["error"]["code"] == -32601
    status, _ = mcp_server.handle_body(b"{bad json")
    assert status == 400


# --------------------------------------------------------------------------- HTTP / auth

def _http(method: str, path: str, body: bytes = b"", headers: dict[str, str] | None = None):
    scope = {
        "type": "http", "method": method, "path": path,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
    }
    sent: list[dict] = []
    msgs = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return msgs.pop(0) if msgs else {"type": "http.disconnect"}

    async def send(m):
        sent.append(m)

    asyncio.run(app(scope, receive, send))
    status = sent[0]["status"]
    raw = sent[1]["body"]
    return status, (json.loads(raw) if raw else None)


PING = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'


def test_http_fails_closed_without_token(monkeypatch):
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    assert _http("POST", "/mcp", PING)[0] == 503
    monkeypatch.setenv("MCP_AUTH_TOKEN", "short")
    assert _http("POST", "/mcp", PING)[0] == 503


def test_http_auth_variants(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    assert _http("POST", "/mcp", PING)[0] == 401
    assert _http("POST", "/mcp", PING, {"Authorization": "Bearer wrong"})[0] == 401
    assert _http("POST", "/mcp", PING, {"Authorization": f"Bearer {TOKEN}"}) == (200, {"jsonrpc": "2.0", "id": 1, "result": {}})
    assert _http("POST", "/mcp", PING, {"X-API-Key": TOKEN})[0] == 200
    assert _http("POST", "/api/index/mcp", PING, {"X-API-Key": TOKEN})[0] == 200
    assert _http("GET", "/mcp", headers={"X-API-Key": TOKEN})[0] == 405
    # Token in the URL path is not accepted (would leak into access logs).
    assert _http("POST", f"/mcp/{TOKEN}", PING)[0] == 404
    assert _http("POST", "/other", PING)[0] == 404


def test_health_has_no_secrets(monkeypatch):
    monkeypatch.setenv("MCP_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("GARMIN_PERSONAL_API_KEY", "secret-key-value")
    status, body = _http("GET", "/health")
    assert status == 200 and body["auth_configured"] and body["garmin_key_configured"]
    assert "secret-key-value" not in json.dumps(body) and TOKEN not in json.dumps(body)
