from __future__ import annotations

import asyncio
import ast
import re
from pathlib import Path

from .conftest import make_points

ROOT = Path(__file__).resolve().parent.parent


def test_core_handlers_only_reference_existing_members(app_client):
    """`main.py`（与 aoc-core 的分发逻辑）只能碰真实存在的成员。

    曾把 `_stand_callsign` 写成 `stand_callsign` → `/local/hoppie/test` 直接 500。
    """
    text = (ROOT / "apps" / "aoc-core" / "main.py").read_text(encoding="utf-8")
    service = app_client.app.state.service
    missing = sorted({name for name in re.findall(r"\bservice\.([A-Za-z_]\w*)", text)
                      if not hasattr(service, name)})
    assert missing == []
    # 同一个类里 `self.<method>(` 也必须真的定义过
    tree = ast.parse((ROOT / "packages" / "aoc_core" / "aoc_core" / "service.py")
                     .read_text(encoding="utf-8"))
    defined = {node.name for node in ast.walk(tree)
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    called = set(re.findall(r"\bself\.([a-z_]\w*)\(", text))
    assert called <= defined | {"state"}


def test_health_and_bootstrap_without_token(app_client):
    assert app_client.get("/local/health").status_code == 200
    boot = app_client.get("/local/bootstrap").json()
    assert boot["token"] == "test-token"
    assert boot["url"].startswith("http://127.0.0.1")


def test_token_required(app_client):
    res = app_client.get("/local/flights", headers={"X-AOC-Token": "wrong"})
    assert res.status_code == 401
    assert res.json()["code"] == "AUTH_INVALID"


def test_settings_and_navdata(app_client, navdata_path):
    settings = app_client.get("/local/settings").json()["settings"]
    assert settings["language"] == "zh"
    res = app_client.put("/local/settings", json={
        "navdata_path": str(navdata_path), "home_airport": "ZBAA", "onboarded": True,
    })
    assert res.status_code == 200
    assert res.json()["settings"]["navdata_path"] == str(navdata_path)
    status = app_client.get("/local/navdata/status").json()
    assert status["available"] is True
    assert status["airac"] == "2609"


def test_recommend_and_routes(app_client, navdata_path):
    app_client.put("/local/settings", json={"navdata_path": str(navdata_path), "home_airport": "ZBAA"})
    rec = app_client.post("/local/recommend", json={
        "available_minutes": 90, "base_icao": "ZBAA", "limit": 8,
    }).json()
    assert len(rec["candidates"]) >= 5

    aip = app_client.post("/local/routes/generate", json={
        "dep": "RJTT", "arr": "RJAA", "cruise_fl": 350,
    }).json()
    assert aip["route_source"] == "AIP"
    assert aip["simbrief_url"]

    # A-04：ZBAA→ZSSS 返回航路串、里程、SID/STAR、SimBrief 预填
    cn = app_client.post("/local/routes/generate", json={
        "dep": "ZBAA", "arr": "ZSSS", "cruise_fl": 350,
    }).json()
    assert cn["status"] == "OK"
    assert cn["route"].startswith("ZBAA ") and cn["route"].endswith(" ZSSS")
    assert cn["distance_nm"] == 562
    assert cn["sid_options"] and cn["star_options"]
    assert cn["altitude_valid"] is True
    assert "route=" in cn["simbrief_url"]

    pln = app_client.post("/local/routes/export?format=pln", json={
        "dep": "ZBAA", "arr": "ZSSS", "cruise_fl": 350,
    })
    assert pln.status_code == 200
    assert "<SimBase.Document" in pln.text
    assert "ZBAA" in pln.text and "ZSSS" in pln.text

    missing = app_client.post("/local/routes/generate", json={
        "dep": "LROP", "arr": "LFPG", "cruise_fl": 350,
    }).json()
    assert missing["status"] == "REQUIRES_SIMBRIEF"
    assert missing["simbrief_url"]

    simbrief = app_client.get("/local/routes/simbrief?dep=ZBAA&arr=ZSSS").json()
    assert "orig=ZBAA" in simbrief["simbrief_url"]

    coverage = app_client.post("/local/routes/coverage", json={
        "dep": "ZBAA", "arr": "ZSSS", "cruise_fl": 350,
    }).json()
    assert coverage["coverage"] == "HIGH_ALT_AIRWAY"

    # 航路引擎诊断：AIP 来源与图状态都能读到（单测里不联网、不建图）
    engine = app_client.get("/local/routes/engine").json()
    assert "graph_available" in engine and "aip_path" in engine
    assert engine["aip_rows"] >= 1


def test_flight_lifecycle(app_client, navdata_path):
    app_client.put("/local/settings", json={"navdata_path": str(navdata_path)})
    service = app_client.app.state.service
    service.flights.start(flight_id="test-flight", started_at="2026-10-20T00:00:00Z", manual=True)
    service.flights.ingest(make_points())
    flight = service.flights.stop()
    assert flight is not None
    assert flight["status"] == "COMPLETED"
    assert flight["dep_icao"] == "ZBAA"
    assert flight["arr_icao"] == "ZSSS"
    assert flight["runway_ident"] == "18"
    assert flight["track_points"] > 0
    assert flight["track_bytes"] > 0
    assert flight["landing_rating"] in ("GREAT", "GOOD")

    detail = app_client.get("/local/flights/test-flight").json()
    assert detail["status"] == "COMPLETED"
    track = app_client.get("/local/flights/test-flight/track").json()
    assert track["total_points"] > 0
    assert track["points"][0]["lat"]
    assert track["events"]

    gpx = app_client.get("/local/flights/test-flight/export?format=gpx")
    assert gpx.status_code == 200
    assert "<gpx" in gpx.text
    csv = app_client.get("/local/flights/test-flight/export?format=csv")
    assert "lat" in csv.text
    # 单文件 HTML 报告（§29）：内联 SVG、无脚本、无外链
    report = app_client.get("/local/flights/test-flight/export?format=html")
    assert report.status_code == 200
    assert report.headers["content-type"].startswith("text/html")
    for marker in ("LANDING REPORT", "<svg", "ALT PROFILE", "VERTICAL SPEED",
                   "G FORCE", "TD DEV", "接地区", "V/S"):
        assert marker in report.text, marker
    assert "<script" not in report.text
    assert "http" not in report.text

    stats = app_client.get("/local/stats").json()
    assert stats["flights"] == 1
    assert "ZSSS" in stats["distinct_airports"]

    legs = app_client.get("/local/flown-legs").json()["items"]
    assert any(leg["dep_icao"] == "ZBAA" and leg["arr_icao"] == "ZSSS" for leg in legs)

    listing = app_client.get("/local/flights?limit=10").json()
    assert listing["total"] == 1

    assert app_client.delete("/local/flights/test-flight").json()["ok"] is True


def test_record_requires_simlink(app_client):
    res = app_client.post("/local/recording/start")
    assert res.status_code == 503
    assert res.json()["detail"]["code"] == "SIMLINK_UNAVAILABLE"


def test_recorder_resets_on_teleport(app_client):
    """§33 第 3 道闸：录制中瞬移丢弃跳变前轨迹、时间轴重锚，并写 teleport 事件。"""
    service = app_client.app.state.service
    service.flights.start(flight_id="tp-flight", started_at="2026-10-20T00:00:00Z", manual=True)
    seq = 0
    ghost = []
    for i in range(3):
        ghost.append({"seq": seq, "t": float(i), "lat": 0.0, "lon": 90.0, "alt_ft": 233.0,
                      "agl_ft": 216.0, "gs_kt": 0.0, "on_ground": False})
        seq += 1
    service.flights.ingest(ghost)
    # 瞬移到 ZBAA 地面（dt≈148s、3,500 NM）
    service.flights.ingest([{"seq": seq, "t": 150.0, "lat": 40.0801, "lon": 116.5846,
                             "alt_ft": 116.0, "agl_ft": 0.0, "gs_kt": 0.0, "on_ground": True}])
    rec = service.flights.recorder
    assert rec.samples and rec.samples[0]["lat"] == 40.0801
    assert rec.samples[0]["t"] == 0.0            # 时间轴重锚到跳变后首帧
    assert rec.sample_count == 1
    assert rec.started_at == "2026-10-20T00:02:30Z"
    assert any(e["type"] == "teleport" for e in rec.events)
    service.flights.stop(abort=True)


def test_position_gate_blocks_outside_departure(app_client, navdata_path):
    """§33 第 1 道闸：不在出发机场地面（或已在空中）时不让开录。"""
    app_client.put("/local/settings", json={"navdata_path": str(navdata_path)})
    service = app_client.app.state.service
    service.ops.seed_demo()
    drawn = service.ops.draw({"max_legs": 1, "max_block_minutes": 480, "window_hours": 168,
                              "min_turnaround_min": 45})
    roster = service.ops.confirm_roster(drawn["candidates"][0]["candidate_token"], 0)
    task = service.ops.start_leg(roster["id"], 1)["task"]
    info = service.nav.airport(task["dep_icao"])
    gate = service.position_gate({"lat": 0.0, "lon": 90.0, "on_ground": False})
    assert gate["ok"] is False and gate["reason"] == "airborne"
    assert gate["dep_icao"] == task["dep_icao"]
    ok = service.position_gate({"lat": info["lat"], "lon": info["lon"], "on_ground": True})
    assert ok["ok"] is True and ok["dep_distance_nm"] is not None
    far = service.position_gate({"lat": info["lat"] + 5.0, "lon": info["lon"], "on_ground": True})
    assert far["ok"] is False and far["reason"] == "not_at_departure"
    # 无采样（demo/replay）时闸降级放行，不能因为查不到位置就不让录
    assert service.position_gate({"lat": None, "lon": None, "on_ground": None})["ok"] is True


def test_ops_finance_summary_and_task_abort(app_client):
    summary = app_client.get("/local/ops/finance/summary").json()
    assert summary["totals"]["flights"] == 0
    assert [p["key"] for p in summary["periods"]] == ["WEEK", "MONTH", "YEAR"]
    assert "balance" not in summary

    # 没有任务时取消是幂等的；缺参数时明确报错
    assert app_client.post("/local/ops/tasks/abort", json={}).json()["aborted"] is False
    assert app_client.get("/local/ops/legs/simbrief").status_code == 422


def test_ops_flight_status_and_free_airports(app_client):
    """执行页实时状态与出发机场下拉：无 SimLink 时字段齐全（值为 null），机场只列有机队的。"""
    status = app_client.get("/local/ops/flight-status").json()
    assert status["available"] is False
    for key in ("gs_kt", "ias_kt", "alt_ft", "agl_ft", "lat", "lon", "vs_fpm", "phase",
                "remaining_nm", "ete_min", "eta_utc", "actual_zfw_kg",
                # §40：差异由后端给，前端只显示
                "zfw_delta_kg", "zfw_state", "zfw_source"):
        assert key in status
    airports = app_client.get("/local/ops/free-flights/airports").json()["items"]
    assert isinstance(airports, list)


def test_cli_probe_survives_missing_streams(monkeypatch):
    """`--noconsole` 冻结版 sys.stdout/stderr 为 None：`--version`/`--help` 必须正常退出。

    否则 PyInstaller 会弹模态对话框，无桌面的 CI 上 aoc-core.exe --help 一直挂到超时。
    """
    import main

    monkeypatch.setattr(main.sys, "stdout", None)
    monkeypatch.setattr(main.sys, "__stdout__", None)
    for argv in (["aoc-core", "--version"], ["aoc-core", "--help"]):
        monkeypatch.setattr(main.sys, "argv", argv)
        assert main.main() == 0


def test_open_external_uses_default_browser(app_client, monkeypatch):
    """SimBrief 等外链交给系统默认浏览器打开，且只允许 http/https。"""
    import main

    opened: list[str] = []
    monkeypatch.setattr(main.webbrowser, "open", lambda url: opened.append(url) or True)

    url = "https://dispatch.simbrief.com/options/custom?orig=ZBAA&dest=ZSSS"
    res = app_client.post("/local/system/open-external", json={"url": url})
    assert res.status_code == 200
    assert res.json()["ok"] is True
    assert opened == [url]

    bad = app_client.post("/local/system/open-external", json={"url": "file:///C:/Windows"})
    assert bad.status_code == 400
    assert opened == [url]


# ---------------------------------------------------------------- SimLink 三态 / 轮询
def test_health_reports_simlink_disconnected(app_client):
    """SimLink 没起时 health/recording 都带三态字段，前端才能区分「没起」与「没连上模拟器」。"""
    health = app_client.get("/local/health").json()
    assert health["simlink_connected"] is False
    recording = health["recording"]
    assert recording["sim_connected"] is False
    assert "simlink_source" in recording and "last_connect_error" in recording


def test_recording_start_warns_without_sim_connection(app_client):
    """SimLink 起了但没连上 MSFS：开始记录返回 warnings（不阻断），并透传原始错误。"""
    service = app_client.app.state.service

    class FakeSimLink:
        def __init__(self) -> None:
            self.actions: list[str] = []

        async def command(self, action: str, **_kwargs):
            self.actions.append(action)
            return {"recording_id": "fake-rec",
                    "recording_started_at": "2026-10-24T00:00:00Z"}

        async def status(self):
            return {"source": "simconnect", "sim_connected": False, "version": "0.1.0",
                    "reconnect_attempts": 3,
                    "last_connect_error": "COMException: 0x80004005"}

    service.set_simlink("http://127.0.0.1:1", "token")
    service._simlink_client = FakeSimLink()
    asyncio.run(service.poll_simlink_once())
    assert service.flights.simlink_connected is True
    assert service.flights.sim_connected is False

    res = app_client.post("/local/recording/start", json={})
    assert res.status_code == 200
    warnings = res.json()["warnings"]
    assert warnings and "没连上模拟器" in warnings[0]
    assert "COMException" in warnings[0]
    assert service.recording_status()["simlink_source"] == "simconnect"
    service.flights.stop(abort=True)


def test_simlink_client_reuses_connection(app_client):
    """同一事件循环复用一条 httpx 客户端（D-27 残留）。

    每次新建 `httpx.AsyncClient` 在 Windows 上要重建 SSL 上下文（实测约 0.5s/次），
    轮询按请求建客户端会变成 2s 一次的 CPU 尖峰。
    """
    from aoc_core.simlink import SimLinkClient

    client = SimLinkClient("http://127.0.0.1:1", "token")

    async def reuse() -> bool:
        first = client._client()
        second = client._client()
        await client.aclose()
        return first is second and first.is_closed

    assert asyncio.run(reuse()) is True


def test_poll_interval_backs_off_when_sim_not_connected(app_client):
    """未连模拟器时轮询退到 5s；连上/录制中才 1s；没有 SimLink 15s。"""
    service = app_client.app.state.service
    assert service._poll_interval(True) == service.POLL_IDLE_S
    service.set_simlink("http://127.0.0.1:1", "token")
    service.flights.sim_connected = False
    assert service._poll_interval(True) == service.POLL_SLOW_S
    assert service._poll_interval(True) == service.POLL_SLOW_S
    service.flights.sim_connected = True
    assert service._poll_interval(True) == service.POLL_FAST_S
    service.flights.sim_connected = False
    assert service._poll_interval(False) == service.POLL_SLOW_S  # 首次失败 5s
    assert service._poll_interval(False) == 2 * service.POLL_SLOW_S  # 连续失败翻倍


def test_ui_pulse_and_simlink_reconnect(app_client, monkeypatch):
    """前端 2s 轮询走 pulse；没有 SimLink 时 reconnect 明确 503；日志目录可打开。"""
    pulse = app_client.get("/local/ui/pulse").json()
    assert "recording" in pulse and "ops" in pulse
    assert pulse["ops"]["state"] in ("IDLE", "GROUND", "FLIGHT")
    assert app_client.post("/local/simlink/reconnect").status_code == 503

    import os

    opened: list[str] = []
    monkeypatch.setattr(os, "startfile", lambda path: opened.append(path), raising=False)
    res = app_client.post("/local/system/open-logs").json()
    assert res["ok"] is True
    assert res["path"].endswith("logs")
    assert opened == [res["path"]]


def test_settlement_detail_flattens_flight_fields(app_client, navdata_path):
    """结算详情与列表同名字段：Drawer 标题不再出现「— ????→????」。"""
    app_client.put("/local/settings", json={"navdata_path": str(navdata_path)})
    service = app_client.app.state.service
    service.ops.seed_demo()
    result = service.ops.draw({"max_legs": 1, "max_block_minutes": 480, "window_hours": 168,
                               "min_turnaround_min": 45, "max_turnaround_min": 360})
    roster = service.ops.confirm_roster(result["candidates"][0]["candidate_token"], 0)
    started = service.ops.start_leg(roster["id"], 1)
    task = started["task"]
    flight = service.db.insert_flight({
        "id": task["flight_record_id"], "status": "COMPLETED",
        "callsign": task["callsign"],
        "dep_icao": task["dep_icao"], "arr_icao": task["arr_icao"],
        "distance_nm": 612.4, "block_minutes": 131.2, "fuel_used_kg": 5210,
        "scheduled_dep_utc": task.get("scheduled_dep_utc"),
        "takeoff_utc": task["started_at"], "landing_utc": task["started_at"],
        "block_off_utc": task["started_at"], "block_on_utc": task["started_at"],
    })
    service.ops.on_flight_finalized(flight)

    listing = app_client.get("/local/ops/settlements").json()["items"][0]
    detail = app_client.get(f"/local/ops/settlements/{listing['id']}").json()
    for key in ("callsign", "dep_icao", "arr_icao"):
        assert detail[key]
        assert detail[key] == listing[key]
    assert "????" not in f"{detail['callsign']} {detail['dep_icao']} {detail['arr_icao']}"
    # 详情页仍在用的嵌套对象保留
    assert detail["flight"]["id"] == listing["flight_record_id"]

def test_roster_exists_and_task_recover_endpoints(app_client, navdata_path):
    """UI-01 / 1.6：已有班表时「确认」返回 409 ROSTER_EXISTS（抽班本身仍可出候选）。"""
    app_client.put("/local/settings", json={"navdata_path": str(navdata_path)})
    service = app_client.app.state.service
    service.ops.seed_demo()
    drawn = service.ops.draw({"max_legs": 1, "max_block_minutes": 480, "window_hours": 168,
                              "min_turnaround_min": 45})
    service.ops.confirm_roster(drawn["candidates"][0]["candidate_token"], 0)

    again = app_client.post("/local/ops/rosters/draw", json={
        "max_legs": 1, "max_block_minutes": 480, "window_hours": 168, "min_turnaround_min": 45})
    assert again.status_code == 200
    assert again.json()["candidates"]

    res = app_client.post("/local/ops/rosters/confirm", json={
        "candidate_token": again.json()["candidates"][0]["candidate_token"], "candidate_index": 0})
    assert res.status_code == 409
    assert res.json()["code"] == "ROSTER_EXISTS"
    assert res.json()["details"]["roster_id"]

    idle = app_client.post("/local/ops/tasks/recover", json={"reason": "test"})
    assert idle.status_code == 200
    assert idle.json()["recovered"] is False


def test_runway_override_endpoints(app_client, navdata_path):
    """§36 兜底 C：手工覆盖优先于 navdata，删除后还原，越界 422。"""
    app_client.put("/local/settings", json={"navdata_path": str(navdata_path)})
    saved = app_client.put("/local/navdata/runway-overrides/ZBAA/18",
                          json={"length_m": 1234, "width_m": 60, "hdg": 90})
    assert saved.status_code == 200

    items = app_client.get("/local/navdata/runway-overrides").json()["items"]
    assert items["ZBAA"]["18"]["length_m"] == 1234

    detail = app_client.get("/local/airports/ZBAA").json()
    row = next(r for r in detail["runways"] if r["ident"] == "18")
    assert row["source"] == "override"
    assert row["length_m"] == 1234
    # 60 m 宽 → 翼展上限 80 m（§26 档位）
    assert detail["max_wingspan_m"] == 80

    removed = app_client.delete("/local/navdata/runway-overrides/ZBAA/18")
    assert removed.status_code == 200 and removed.json()["deleted"] is True
    restored = app_client.get("/local/airports/ZBAA").json()
    row = next(r for r in restored["runways"] if r["ident"] == "18")
    assert row["source"] == "navdata"

    bad = app_client.put("/local/navdata/runway-overrides/ZBAA/18", json={"length_m": 1})
    assert bad.status_code == 422


def test_local_runtime_requires_token_and_host_guard(app_client):
    """本地安全边界：/local/runtime 需令牌且脱敏；非 loopback Host 返回 403。"""
    import json

    paths = app_client.app.state.paths
    paths.runtime.write_text(
        json.dumps({"port": 8765, "token": "secret-tok", "simlink_token": "sl-tok"}),
        encoding="utf-8",
    )
    unauth = app_client.get("/local/runtime", headers={"X-AOC-Token": ""})
    assert unauth.status_code == 401
    ok = app_client.get("/local/runtime")
    assert ok.status_code == 200
    assert ok.json() == {"port": 8765}

    bad_host = app_client.get("/local/health", headers={"Host": "evil.example.com:8765"})
    assert bad_host.status_code == 403
    assert bad_host.json()["code"] == "HOST_FORBIDDEN"


def test_notifications_latest_returns_newest_first(app_client):
    """C-02：StandOverlay 传入 latest=1 时返回最新到达通知而非最早一条。"""
    service = app_client.app.state.service
    service.ops._create_notice(
        kind="ARRIVAL", flight_record_id="f-old", airport_icao="RJGG",
        title="OLD_RJGG", body="old", payload={},
    )
    service.ops._create_notice(
        kind="ARRIVAL", flight_record_id="f-new", airport_icao="ZBAA",
        title="NEW_ZBAA", body="new", payload={},
    )
    asc = app_client.get("/local/notifications?include_acked=1&limit=1").json()["items"]
    desc = app_client.get("/local/notifications?include_acked=1&limit=1&latest=1").json()["items"]
    assert asc[0]["title"] == "OLD_RJGG"
    assert desc[0]["title"] == "NEW_ZBAA"


def test_online_binding_records_outbox_and_flushes_to_server(app_client, navdata_path, tmp_path):
    """HY3-P0-06：本地录制结束后自动入本地 Outbox，经 /sync/batch 结算后再 ack。"""
    import sys
    from fastapi.testclient import TestClient

    server_dir = ROOT / "apps" / "server"
    if str(server_dir) not in sys.path:
        sys.path.insert(0, str(server_dir))

    from aoc_server.config import Settings
    from aoc_server.main import create_app

    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    (dist / "index.html").write_text("<div>admin</div>", encoding="utf-8")
    srv_app = create_app(Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'e2e.sqlite').as_posix()}",
        secret="e2e-test-secret-" + "x" * 32,
        admin_static_dir=dist,
        bootstrap_password="admin12345",
        seed_demo=True,
        briefing_weather_enabled=False,
    ))

    with TestClient(srv_app) as srv:
        adm = srv.post("/api/v1/admin/auth/login", json={"username": "admin", "password": "admin12345"})
        csrf = {"X-CSRF-Token": adm.json()["csrf_token"]}
        assert srv.post("/api/v1/admin/users", headers=csrf, json={
            "username": "e2epilot", "password": "pilot12345", "role": "PILOT",
        }).status_code == 200
        tok = srv.post("/api/v1/auth/login", json={
            "username": "e2epilot", "password": "pilot12345",
        }).json()["access_token"]
        pilot_h = {"Authorization": f"Bearer {tok}"}

        flights = srv.get("/api/v1/flights", params={"status": "SCHEDULED", "limit": 5}, headers=pilot_h).json()
        target = flights[0]
        roster = srv.post("/api/v1/roster/draw", headers=pilot_h, json={"flight_ids": [target["id"]], "max_legs": 1}).json()
        leg = roster["legs"][0]
        started = srv.post(f"/api/v1/flights/{leg['id']}/start", headers=pilot_h).json()

        app_client.put("/local/settings", json={"navdata_path": str(navdata_path)})
        bind_res = app_client.post("/local/online/bind", json={
            "server_url": "http://127.0.0.1:8080",
            "flight_id": leg["id"],
            "roster_id": roster["id"],
            "flight_number": leg["flight_number"],
            "dep_icao": leg["dep_icao"],
            "arr_icao": leg["arr_icao"],
            "briefing": started["briefing"],
        })
        assert bind_res.status_code == 200
        latest_notice = app_client.get("/local/notifications?include_acked=1&limit=1&latest=1").json()["items"][0]
        assert latest_notice["kind"] == "DISPATCH_BRIEFING"

        service = app_client.app.state.service
        service.flights.start(flight_id="local-e2e-rec", started_at="2026-10-20T00:00:00Z", manual=True)
        service.flights.ingest(make_points())
        recorded = service.flights.stop()
        assert recorded["status"] == "COMPLETED"

        status = app_client.get("/local/online/status").json()
        assert status["binding"] is None
        pending = status["pending"]
        assert [p["item_type"] for p in pending] == ["TRACK", "LANDING"]

        batch = srv.post("/api/v1/sync/batch", headers=pilot_h, json={
            "items": [{"id": p["id"], "type": p["item_type"], "payload": p["payload"]} for p in pending],
        })
        assert batch.status_code == 200, batch.text
        results = batch.json()["results"]
        assert [r["status"] for r in results] == ["ok", "ok"]

        ack = app_client.post("/local/online/outbox/ack", json={"results": results})
        assert ack.status_code == 200
        assert ack.json()["pending"] == []
        assert all(row["status"] == "SENT" for row in ack.json()["items"])
        assert srv.get(f"/api/v1/flights/{leg['id']}", headers=pilot_h).json()["flight"]["status"] == "COMPLETED"


def test_default_home_cross_platform_and_simlink_ignores_socks_proxy(monkeypatch):
    import sys
    from aoc_core import paths as core_paths
    from aoc_core.simlink import SimLinkClient

    monkeypatch.delenv("AOC_HOME", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert str(core_paths.default_home()).endswith("Library/Application Support/AOC")

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", "/tmp/xdg-aoc-test")
    assert str(core_paths.default_home()) == "/tmp/xdg-aoc-test/aoc"

    monkeypatch.setenv("ALL_PROXY", "socks5h://127.0.0.1:7891")
    client = SimLinkClient("http://127.0.0.1:1", "tok")

    async def probe() -> bool:
        c = client._client()
        await client.aclose()
        return c is not None

    assert asyncio.run(probe()) is True



