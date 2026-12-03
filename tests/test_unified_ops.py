"""统一积分总账（1.5*QAR*ln(1+h)）、跨客户端防双吃与运营融合测试。"""
from __future__ import annotations

import concurrent.futures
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


def test_operating_brands_jumpseat_and_simbrief_opr_prefill(server: TestClient) -> None:
    from aoc_route.simbrief import build_url

    admin_h = _admin_login(server)
    assert server.post("/api/v1/admin/brands", headers=admin_h, json={
        "code": "OVO_MAIN", "name": "5th Dimension", "callsign_prefix": "OVO",
        "opr_tag": "5TH DIMENSION COASTAL", "allow_jumpseat": True, "sidestory_tag": "EP-01",
    }).status_code == 200
    assert server.post("/api/v1/admin/brands", headers=admin_h, json={
        "code": "SOC_NOJS", "name": "SOC Relay", "callsign_prefix": "OVO",
        "opr_tag": "SOC RELAY", "allow_jumpseat": False,
    }).status_code == 200

    _, pilot_h = _make_pilot(server, admin_h, "pilot_js")
    assert len(server.get("/api/v1/brands", headers=pilot_h).json()) == 2

    js = server.post("/api/v1/jumpseat", headers=pilot_h, json={
        "from_icao": "ZBAA", "to_icao": "ZSSS", "brand_code": "OVO_MAIN",
    })
    assert js.status_code == 200
    assert js.json()["flight_hours_awarded"] == 0.0
    assert js.json()["points_awarded"] == 0.0

    # Jumpseat 禁止的分支直接 403
    blocked = server.post("/api/v1/jumpseat", headers=pilot_h, json={
        "to_icao": "ZUUU", "brand_code": "SOC_NOJS",
    })
    assert blocked.status_code == 403

    url = build_url("ZBAA", "ZSSS", aircraft="A320", callsign="OVO001", opr_tag="5TH DIMENSION COASTAL")
    assert "OPR%2F5TH+DIMENSION+COASTAL" in url or "OPR%2F5TH%20DIMENSION%20COASTAL" in url


def test_ga135_virtual_pool_whitelist_and_forbidden_heavy_types(server: TestClient) -> None:
    admin_h = _admin_login(server)
    _, pilot_h = _make_pilot(server, admin_h, "pilot_ga")

    bad = server.post("/api/v1/roster/draw", headers=pilot_h, json={
        "mode": "GA135", "dep_icao": "ZBAA", "arr_icao": "ZBTJ", "aircraft_type_icao": "B73G",
    })
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "GA135_TYPE_FORBIDDEN"

    ok = server.post("/api/v1/roster/draw", headers=pilot_h, json={
        "mode": "GA135", "dep_icao": "ZPPP", "arr_icao": "ZUUU",
        "aircraft_type_icao": "PC12", "tags": ["HIGHLAND", "SHORT_HOP"],
    })
    assert ok.status_code == 200, ok.text
    data = ok.json()
    assert data["mode"] == "GA135"
    assert data["aircraft"]["type"]["icao"] == "PC12"
    assert "GA135:HIGHLAND,SHORT_HOP" == data["legs"][0]["route_string"]


def test_relay_campaign_concurrent_claim_and_location_advance(server: TestClient) -> None:
    admin_h = _admin_login(server)
    _, p1 = _make_pilot(server, admin_h, "relay_p1")
    _, p2 = _make_pilot(server, admin_h, "relay_p2")

    camp = server.post("/api/v1/admin/relay/campaigns", headers=admin_h, json={
        "code": "OVO-WORLD-1", "title": "五维一号全球接力", "aircraft_reg": "B-5D01",
        "aircraft_type_icao": "A321", "start_icao": "ZBAA",
    })
    assert camp.status_code == 200, camp.text
    cid = camp.json()["id"]

    def try_claim(headers: dict[str, str]) -> int:
        return server.post(f"/api/v1/relay/campaigns/{cid}/claim", headers=headers,
                           json={"to_icao": "RJTT"}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        codes = list(pool.map(try_claim, [p1, p2]))
    assert sorted(codes) == [200, 409]

    # 找出抢到租约的飞行员完成航段，专机位置应从 ZBAA 推进到实际到达机场 RJAA
    listing = server.get("/api/v1/relay/campaigns", headers=p1).json()[0]
    holder_headers = p1 if p2 and listing["active_lease"]["user_id"] != server.get("/api/v1/auth/me", headers=p2).json()["user"]["id"] else p2
    done = server.post(f"/api/v1/relay/campaigns/{cid}/complete", headers=holder_headers, json={
        "actual_arr_icao": "RJAA", "external_flight_id": "soc-relay-001",
    })
    assert done.status_code == 200, done.text
    assert done.json()["campaign"]["current_icao"] == "RJAA"
    assert done.json()["campaign"]["active_lease"] is None

    # 下一位飞行员直接从 RJAA 续飞
    other_headers = p2 if holder_headers is p1 else p1
    next_claim = server.post(f"/api/v1/relay/campaigns/{cid}/claim", headers=other_headers, json={"to_icao": "ZSPD"})
    assert next_claim.status_code == 200
    assert next_claim.json()["lease"]["from_icao"] == "RJAA"

