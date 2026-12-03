"""统一积分总账（1.5*QAR*ln(1+h)）、跨客户端防双吃与运营融合测试。"""
from __future__ import annotations

import math
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aoc_server.config import Settings
from aoc_server.main import create_app
from aoc_server.services.scoring import compute_soc_points

ADMIN_PASSWORD = "admin12345"


def make_settings(tmp_path: Path) -> Settings:
    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    (dist / "index.html").write_text("<div>admin</div>", encoding="utf-8")
    return Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'unified.sqlite').as_posix()}",
        secret="unified-secret-" + "x" * 32,
        admin_static_dir=dist,
        bootstrap_password=ADMIN_PASSWORD,
        seed_demo=True,
        briefing_weather_enabled=False,
    )


@pytest.fixture()
def server(tmp_path: Path):
    with TestClient(create_app(make_settings(tmp_path))) as client:
        yield client


def _admin_login(client: TestClient) -> dict[str, str]:
    res = client.post("/api/v1/admin/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD})
    assert res.status_code == 200
    return {"X-CSRF-Token": res.json()["csrf_token"]}


def _make_pilot(client: TestClient, admin_h: dict[str, str], username: str) -> tuple[str, dict[str, str]]:
    res = client.post("/api/v1/admin/users", headers=admin_h, json={
        "username": username, "password": "pilot12345", "role": "PILOT", "display_name": username.upper(),
    })
    assert res.status_code == 200
    uid = res.json()["id"]
    tok = client.post("/api/v1/auth/login", json={"username": username, "password": "pilot12345"}).json()["access_token"]
    return uid, {"Authorization": f"Bearer {tok}"}


def test_soc_points_formula_and_short_leg_guardrail() -> None:
    expected = round(1.5 * 95.0 * math.log(1.0 + 2.0), 2)
    assert compute_soc_points(95.0, 2.0) == pytest.approx(expected)
    assert compute_soc_points(100.0, 0.15) == 0.0
    assert compute_soc_points(0.0, 3.0) == 0.0


def test_cross_source_anti_double_dipping_suppress_and_reversal(server: TestClient) -> None:
    admin_h = _admin_login(server)
    uid_a, p_a = _make_pilot(server, admin_h, "ovo0001")
    uid_b, p_b = _make_pilot(server, admin_h, "ovo0002")

    assert server.post(f"/api/v1/admin/users/{uid_a}/external-links", headers=admin_h, json={
        "provider": "SOC", "external_id": "SOC-001", "display_label": "OVO0001",
    }).status_code == 200
    assert server.post(f"/api/v1/admin/users/{uid_b}/external-links", headers=admin_h, json={
        "provider": "SOC", "external_id": "SOC-002", "display_label": "OVO0002",
    }).status_code == 200

    # 场景 1：先走 Dimensionet 落地记分，随后同时间段权威 SOC 到账 → 自动冲销客户端旧分，只留 SOC 分数
    flights = server.get("/api/v1/flights", params={"status": "SCHEDULED", "limit": 5}, headers=p_a).json()
    target_a = flights[0]
    leg_a = server.post("/api/v1/roster/draw", headers=p_a, json={"flight_ids": [target_a["id"]], "max_legs": 1}).json()["legs"][0]
    assert server.post(f"/api/v1/flights/{leg_a['id']}/start", headers=p_a).status_code == 200
    assert server.post(f"/api/v1/flights/{leg_a['id']}/landing", headers=p_a, json={
        "actual_dep_utc": leg_a["scheduled_dep_utc"],
        "actual_arr_utc": leg_a["scheduled_arr_utc"],
        "fuel_used_kg": 3000,
        "landing": {"vs_fpm": -140, "g_force": 1.2},
    }).status_code == 200

    before = server.get("/api/v1/points/me", headers=p_a).json()
    assert before["total_points"] > 0

    soc_imp = server.post("/api/v1/admin/soc/import", headers=admin_h, json={
        "records": [{
            "external_flight_id": "soc-flt-1",
            "soc_pilot_id": "SOC-001",
            "dep_icao": target_a["dep_icao"],
            "arr_icao": target_a["arr_icao"],
            "actual_dep_utc": leg_a["scheduled_dep_utc"],
            "actual_arr_utc": leg_a["scheduled_arr_utc"],
            "flight_hours": 1.8,
            "qar_score": 92.0,
            "aircraft_reg": "B-9999",
        }],
    })
    assert soc_imp.status_code == 200, soc_imp.text
    assert soc_imp.json()["imported"] == 1
    assert soc_imp.json()["reversed"] == 1

    after = server.get("/api/v1/points/me", headers=p_a).json()
    assert after["total_points"] == pytest.approx(compute_soc_points(92.0, 1.8))

    # 场景 2：先有 SOC 到账，再飞同时段 Dimensionet → 客户端记分直接进入 DUPLICATE_SUPPRESSED（0 分）
    flights_b = server.get("/api/v1/flights", params={"status": "SCHEDULED", "limit": 5}, headers=p_b).json()
    target_b = next(f for f in flights_b if f["id"] != target_a["id"])
    assert server.post("/api/v1/admin/soc/import", headers=admin_h, json={
        "records": [{
            "external_flight_id": "soc-flt-2",
            "soc_pilot_id": "SOC-002",
            "dep_icao": target_b["dep_icao"],
            "arr_icao": target_b["arr_icao"],
            "actual_dep_utc": target_b["scheduled_dep_utc"],
            "actual_arr_utc": target_b["scheduled_arr_utc"],
            "flight_hours": 1.5,
            "qar_score": 88.0,
        }],
    }).json()["imported"] == 1

    leg_b = server.post("/api/v1/roster/draw", headers=p_b, json={"flight_ids": [target_b["id"]], "max_legs": 1}).json()["legs"][0]
    assert server.post(f"/api/v1/flights/{leg_b['id']}/start", headers=p_b).status_code == 200
    assert server.post(f"/api/v1/flights/{leg_b['id']}/landing", headers=p_b, json={
        "actual_dep_utc": leg_b["scheduled_dep_utc"],
        "actual_arr_utc": leg_b["scheduled_arr_utc"],
        "fuel_used_kg": 3000,
    }).status_code == 200

    pts_b = server.get("/api/v1/points/me", headers=p_b).json()
    assert pts_b["total_points"] == pytest.approx(compute_soc_points(88.0, 1.5))
    assert any(e["source"] == "DIMENSIONET" and e["status"] == "DUPLICATE_SUPPRESSED" and e["points"] == 0.0
               for e in pts_b["entries"])

    board = server.get("/api/v1/leaderboard", headers=p_a).json()
    assert len(board) == 2
