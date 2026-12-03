"""M3 联机模式：账号/权限/CSRF、抽班并发、离线补传、复核、配置版本、审计。"""
from __future__ import annotations

import concurrent.futures
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from aoc_server.config import Settings
from aoc_server.main import create_app

ADMIN_PASSWORD = "admin12345"


def make_settings(tmp_path: Path, *, max_failures: int = 100, seed_demo: bool = True) -> Settings:
    dist = tmp_path / "dist"
    dist.mkdir(exist_ok=True)
    (dist / "index.html").write_text("<!doctype html><div id=\"root\">admin</div>",
                                     encoding="utf-8")
    return Settings(
        database_url=f"sqlite+pysqlite:///{(tmp_path / 'server.sqlite').as_posix()}",
        secret="test-secret-" + "x" * 40,
        admin_static_dir=dist,
        bootstrap_password=ADMIN_PASSWORD,
        seed_demo=seed_demo,
        briefing_weather_enabled=False,
        login_max_failures=max_failures,
        login_window_seconds=300,
    )


@pytest.fixture()
def server(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        yield client


def admin_login(client: TestClient) -> tuple[dict[str, str], str]:
    res = client.post("/api/v1/admin/auth/login",
                      json={"username": "admin", "password": ADMIN_PASSWORD})
    assert res.status_code == 200, res.text
    data = res.json()
    return {"X-CSRF-Token": data["csrf_token"]}, data["csrf_token"]


def create_user(client: TestClient, headers: dict[str, str], username: str,
                password: str = "pilot12345", role: str = "PILOT") -> None:
    res = client.post("/api/v1/admin/users", headers=headers, json={
        "username": username, "password": password, "role": role,
        "display_name": username.title()})
    assert res.status_code == 200, res.text


def pilot_login(client: TestClient, username: str, password: str = "pilot12345") -> dict[str, str]:
    res = client.post("/api/v1/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def scheduled_flights(client: TestClient, headers: dict[str, str], limit: int = 10) -> list[dict]:
    res = client.get("/api/v1/flights", params={"status": "SCHEDULED", "limit": limit},
                     headers=headers)
    assert res.status_code == 200, res.text
    return res.json()


def draw(client: TestClient, headers: dict[str, str], flight_id: str,
         aircraft_id: str | None = None, key: str | None = None) -> dict:
    body = {"flight_ids": [flight_id], "max_legs": 1}
    if aircraft_id:
        body["aircraft_id"] = aircraft_id
    extra = {"Idempotency-Key": key} if key else {}
    res = client.post("/api/v1/roster/draw", headers={**headers, **extra}, json=body)
    assert res.status_code == 200, res.text
    return res.json()


def ready_flight(client: TestClient, headers: dict[str, str]) -> dict:
    flights = scheduled_flights(client, headers)
    assert flights
    roster = draw(client, headers, flights[0]["id"])
    leg = roster["legs"][0]
    assert client.post(f"/api/v1/flights/{leg['id']}/start", headers=headers).status_code == 200
    return leg


def land(client: TestClient, headers: dict[str, str], leg: dict, **extra) -> dict:
    body = {
        "actual_dep_utc": leg["scheduled_dep_utc"],
        "actual_arr_utc": leg["scheduled_arr_utc"],
        "fuel_used_kg": 3000,
        "landing": {"vs_fpm": -160, "g_force": 1.35, "runway": "18L"},
        **extra,
    }
    res = client.post(f"/api/v1/flights/{leg['id']}/landing", headers=headers, json=body)
    assert res.status_code == 200, res.text
    return res.json()


def test_health_meta_and_admin_spa(server: TestClient) -> None:
    assert server.get("/health").json()["api_version"] == "v1"
    meta = server.get("/api/v1/meta").json()
    assert "outbox" in meta["features"]
    page = server.get("/admin/economy")
    assert page.status_code == 200 and "root" in page.text
    res = server.get("/api/v1/admin/economy")
    assert res.status_code == 401
    assert res.headers["content-type"].startswith("application/json")


def test_admin_read_endpoints_are_json(server: TestClient) -> None:
    headers, _ = admin_login(server)
    paths = [
        "/api/v1/admin/overview", "/api/v1/admin/company", "/api/v1/admin/economy",
        "/api/v1/admin/policy", "/api/v1/admin/schema", "/api/v1/admin/fleet/types",
        "/api/v1/admin/fleet/aircraft", "/api/v1/admin/network/routes",
        "/api/v1/admin/network/schedules", "/api/v1/admin/network/flights",
        "/api/v1/admin/network/airports", "/api/v1/admin/network/waypoints",
        "/api/v1/admin/ops/flights", "/api/v1/admin/ops/review",
        "/api/v1/admin/ops/locks", "/api/v1/admin/users", "/api/v1/admin/invites",
        "/api/v1/admin/audit", "/api/v1/admin/system",
    ]
    for path in paths:
        res = server.get(path, headers=headers)
        assert res.status_code == 200, (path, res.text)
        assert res.headers["content-type"].startswith("application/json"), path
    csv_res = server.get("/api/v1/admin/audit?format=csv", headers=headers)
    assert csv_res.status_code == 200
    assert csv_res.headers["content-type"].startswith("text/csv")
    # 兼容 03/06 文档中的旧路径
    assert server.get("/api/v1/admin/settings/schema", headers=headers).status_code == 200
    resolved = server.post("/api/v1/admin/settings/settlement-policy/resolve", headers=headers,
                           json={"pilot": {"id": "p1", "username": "pilot"},
                                 "anomalies": [{"kind": "DATA_GAP", "units": 1.2, "value": 12}]})
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["evaluation"]["payout_factor"] == pytest.approx(0.94)


def test_admin_csrf_and_pilot_role(server: TestClient) -> None:
    headers, _ = admin_login(server)
    no_csrf = server.post("/api/v1/admin/users", json={
        "username": "nocsrf", "password": "pilot12345"})
    assert no_csrf.status_code == 403
    assert no_csrf.json()["error"]["code"] == "CSRF_INVALID"
    create_user(server, headers, "pilot")
    pilot = pilot_login(server, "pilot")
    server.cookies.clear()
    assert server.get("/api/v1/admin/overview", headers=pilot).status_code == 401
    res = server.post("/api/v1/admin/auth/login",
                      json={"username": "pilot", "password": "pilot12345"})
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "ADMIN_REQUIRED"


def test_login_rate_limit(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path, max_failures=2))
    with TestClient(app) as client:
        for _ in range(2):
            assert client.post("/api/v1/admin/auth/login",
                               json={"username": "admin", "password": "bad"}).status_code == 401
        res = client.post("/api/v1/admin/auth/login",
                          json={"username": "admin", "password": ADMIN_PASSWORD})
        assert res.status_code == 401
        assert res.json()["error"]["code"] == "LOGIN_RATE_LIMITED"


def test_draw_idempotent_and_settlement_reconciliation(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot")
    pilot = pilot_login(server, "pilot")
    flights = scheduled_flights(server, pilot)
    roster = draw(server, pilot, flights[0]["id"], key="draw-once")
    repeat = draw(server, pilot, flights[0]["id"], key="draw-once")
    assert repeat["id"] == roster["id"]
    leg = roster["legs"][0]
    sheet = server.get(f"/api/v1/flights/{leg['id']}/loadsheet", headers=pilot).json()["loadsheet"]
    assert sheet["pax_total"] > 0
    assert server.post(f"/api/v1/flights/{leg['id']}/start", headers=pilot).status_code == 200
    track = server.post(f"/api/v1/flights/{leg['id']}/track", headers=pilot,
                        json={"chunks": [{"seq": 1, "points": [{"lat": 40, "lon": 116}]}]})
    assert track.status_code == 200
    result = land(server, pilot, leg)
    settlement = result["settlement"]
    assert settlement["status"] == "SETTLED"
    ledger = server.get("/api/v1/ledger", headers=pilot).json()
    credits = sum(e["amount"] for e in ledger["entries"] if e["direction"] == "CREDIT")
    debits = sum(e["amount"] for e in ledger["entries"] if e["direction"] == "DEBIT")
    assert ledger["balance"] == pytest.approx(5_000_000 + credits - debits, abs=0.02)
    assert server.get("/api/v1/roster/current", headers=pilot).json()["roster"] is None
    # 同一航班不能再抽
    again = server.post("/api/v1/roster/draw", headers=pilot,
                        json={"flight_ids": [flights[0]["id"]]})
    assert again.status_code == 409


def test_concurrent_draws_only_one_winner(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    for name in ("pilot_a", "pilot_b"):
        create_user(server, admin_headers, name)
    a = pilot_login(server, "pilot_a")
    b = pilot_login(server, "pilot_b")
    flights = scheduled_flights(server, a, limit=4)
    aircraft_id = server.get("/api/v1/aircraft", headers=a).json()[0]["id"]
    leg_a = flights[0]["id"]
    leg_b = next(f["id"] for f in flights if f["id"] != leg_a and f["dep_icao"] == "ZBAA")

    def attempt(headers: dict[str, str], flight_id: str) -> int:
        return server.post("/api/v1/roster/draw", headers=headers,
                           json={"flight_ids": [flight_id], "max_legs": 1,
                                 "aircraft_id": aircraft_id}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda args: attempt(*args), [(a, leg_a), (b, leg_b)]))
    assert sorted(results) == [200, 409]
    locks = server.get("/api/v1/admin/ops/locks", headers=admin_headers).json()
    assert len(locks) == 1


def test_offline_batch_outbox_is_idempotent(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot")
    pilot = pilot_login(server, "pilot")
    leg = ready_flight(server, pilot)
    landing = {
        "flight_id": leg["id"], "type": "LANDING",
        "actual_dep_utc": leg["scheduled_dep_utc"],
        "actual_arr_utc": leg["scheduled_arr_utc"], "fuel_used_kg": 2800,
    }
    items = [
        {"id": "start-1", "type": "START", "payload": {"flight_id": leg["id"]}},
        {"id": "track-1", "type": "TRACK",
         "payload": {"flight_id": leg["id"], "chunks": [{"seq": 1, "points": [{"lat": 40}]}]}},
        {"id": "track-2", "type": "TRACK",
         "payload": {"flight_id": leg["id"], "chunks": [{"seq": 1, "points": [{"lat": 40}]}]}},
        {"id": "land-1", "type": "LANDING", "payload": landing},
        {"id": "land-1", "type": "LANDING", "payload": landing},
    ]
    first = server.post("/api/v1/sync/batch", headers=pilot, json={"items": items})
    assert first.status_code == 200, first.text
    results = first.json()["results"]
    assert [r["status"] for r in results] == ["ok", "ok", "ok", "ok", "duplicate"]
    assert results[2]["result"]["duplicates"] == 1
    settlements = server.get("/api/v1/settlements", headers=pilot).json()
    assert len(settlements) == 1
    sync = server.get("/api/v1/sync", headers=pilot, params={"cursor": 0}).json()
    assert sync["events"] and sync["cursor"] > 0
    tail = server.get("/api/v1/sync", headers=pilot,
                      params={"cursor": sync["cursor"]}).json()
    assert tail["events"] == []


def test_held_review_weighted(server: TestClient) -> None:
    admin_headers, csrf = admin_login(server)
    create_user(server, admin_headers, "pilot")
    pilot = pilot_login(server, "pilot")
    leg = ready_flight(server, pilot)
    result = land(server, pilot, leg, anomaly_flags=["FUEL_JUMP"])
    settlement = result["settlement"]
    assert settlement["status"] == "HELD"
    queue = server.get("/api/v1/admin/ops/review", headers=admin_headers).json()
    assert [item["id"] for item in queue] == [settlement["id"]]
    res = server.post(f"/api/v1/admin/ops/review/{settlement['id']}", headers=admin_headers,
                      json={"action": "WEIGHTED", "factor": 0.85, "reason": "油量跳变已人工确认"})
    assert res.status_code == 200, res.text
    reviewed = res.json()
    assert reviewed["status"] == "SETTLED" and reviewed["factor"] == 0.85
    assert reviewed["action"] == "WEIGHTED"
    audits = server.get("/api/v1/admin/audit", headers=admin_headers,
                        params={"action": "SETTLEMENT_REVIEW"}).json()
    assert audits and audits[0]["reason"]


def test_reject_with_cost_mode_none_yields_void(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot")
    policy = server.get("/api/v1/admin/policy", headers=admin_headers).json()
    payload = dict(policy["payload"])
    payload["reject_cost_mode"] = "NONE"
    res = server.put("/api/v1/admin/policy", headers=admin_headers,
                     json={"version": policy["version"], "payload": payload,
                           "reason": "瞬移不承担成本"})
    assert res.status_code == 200, res.text
    pilot = pilot_login(server, "pilot")
    leg = ready_flight(server, pilot)
    settlement = land(server, pilot, leg, anomaly_flags=["TELEPORT"])["settlement"]
    assert settlement["status"] == "VOID"
    assert settlement["factor"] == 0 and settlement["profit"] == 0
    ledger = server.get("/api/v1/ledger", headers=pilot).json()
    assert ledger["entries"] == []


def test_config_version_conflict_and_rollback(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    current = server.get("/api/v1/admin/economy", headers=admin_headers).json()
    payload = dict(current["payload"])
    payload["fuel_price"] = 1.10
    first = server.put("/api/v1/admin/economy", headers=admin_headers,
                       json={"version": current["version"], "payload": payload,
                             "reason": "油价上涨"})
    assert first.status_code == 200, first.text
    assert first.json()["version"] == current["version"] + 1
    stale = server.put("/api/v1/admin/economy", headers=admin_headers,
                       json={"version": current["version"], "payload": payload})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CONFIG_VERSION_CONFLICT"
    rollback = server.post("/api/v1/admin/economy/rollback", headers=admin_headers,
                           json={"version": first.json()["version"],
                                 "target_version": current["version"], "reason": "回滚"})
    assert rollback.status_code == 200, rollback.text
    assert rollback.json()["payload"]["fuel_price"] == current["payload"]["fuel_price"]
    versions = server.get("/api/v1/admin/economy/versions",
                          headers=admin_headers).json()
    assert [v["version"] for v in versions[:2]] == [rollback.json()["version"],
                                                    first.json()["version"]]
    bad = server.put("/api/v1/admin/economy", headers=admin_headers,
                     json={"version": rollback.json()["version"],
                           "payload": {**payload, "fuel_price": -1}})
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "CONFIG_INVALID"


def test_password_reset_revokes_refresh_and_old_password(server: TestClient) -> None:
    headers, _ = admin_login(server)
    create_user(server, headers, "pilot")
    login = server.post("/api/v1/auth/login",
                        json={"username": "pilot", "password": "pilot12345"}).json()
    user = next(row for row in server.get("/api/v1/admin/users", headers=headers).json()
                if row["username"] == "pilot")
    res = server.post(f"/api/v1/admin/users/{user['id']}/reset-password", headers=headers,
                      json={"password": "newpass12345"})
    assert res.status_code == 200
    stale = server.post("/api/v1/auth/refresh",
                        json={"refresh_token": login["refresh_token"]})
    assert stale.status_code == 401
    assert server.post("/api/v1/auth/login", json={
        "username": "pilot", "password": "pilot12345"}).status_code == 401
    assert server.post("/api/v1/auth/login", json={
        "username": "pilot", "password": "newpass12345"}).status_code == 200


def test_concurrent_publish_only_one_commits(server: TestClient) -> None:
    headers, _ = admin_login(server)
    current = server.get("/api/v1/admin/economy", headers=headers).json()
    payloads = [{**current["payload"], "fuel_price": 1.08},
                {**current["payload"], "fuel_price": 1.12}]

    def publish(item: dict) -> int:
        return server.put("/api/v1/admin/economy", headers=headers, json={
            "version": current["version"], "payload": item, "reason": "并发发布测试"}).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(publish, payloads))
    assert sorted(results) == [200, 409]
    latest = server.get("/api/v1/admin/economy", headers=headers).json()
    assert latest["version"] == current["version"] + 1
    assert latest["payload"]["fuel_price"] in {1.08, 1.12}


def test_dispatcher_permissions(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "dispatcher", role="DISPATCHER")
    res = server.post("/api/v1/admin/auth/login",
                      json={"username": "dispatcher", "password": "pilot12345"})
    assert res.status_code == 200
    headers = {"X-CSRF-Token": res.json()["csrf_token"]}
    assert server.get("/api/v1/admin/policy", headers=headers).status_code == 200
    assert server.get("/api/v1/admin/ops/review", headers=headers).status_code == 200
    assert server.get("/api/v1/admin/economy", headers=headers).status_code == 403
    assert server.post("/api/v1/admin/users", headers=headers, json={
        "username": "x", "password": "pilot12345"}).status_code == 403


def test_invite_registration_and_flight_isolation(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    invite = server.post("/api/v1/admin/invites", headers=admin_headers,
                         json={"role": "PILOT", "max_uses": 1}).json()
    res = server.post("/api/v1/auth/register", json={
        "invite_code": invite["code"], "username": "invited", "password": "pilot12345"})
    assert res.status_code == 200, res.text
    assert server.post("/api/v1/auth/register", json={
        "invite_code": invite["code"], "username": "invited2", "password": "pilot12345"}
    ).status_code == 400
    invited = pilot_login(server, "invited")
    create_user(server, admin_headers, "other")
    other = pilot_login(server, "other")
    leg = ready_flight(server, invited)
    res = server.post(f"/api/v1/flights/{leg['id']}/start", headers=other)
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "NOT_YOUR_FLIGHT"


def test_csv_import_partial_and_balance_adjust(server: TestClient) -> None:
    headers, _ = admin_login(server)
    csv_text = (
        "flight_number,dep,arr,dep_local,days\n"
        "IMP101,ZBAA,ZSSS,07:00,0,1,2\n"
        "IMP102,ZBAA,ZUUU,08:00,0,1\n"
        "IMP103,ZBAA,ZSSS,25:00,0\n"
    )
    res = server.post("/api/v1/admin/network/schedules/import", headers=headers,
                      json={"csv": csv_text})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["imported"] == 2
    assert data["errors"][0]["line"] == 4
    before = server.get("/api/v1/admin/company", headers=headers).json()["balance"]
    assert server.post("/api/v1/admin/company/balance", headers=headers,
                       json={"amount": -1000}).status_code == 400
    res = server.post("/api/v1/admin/company/balance", headers=headers,
                      json={"amount": -1000, "reason": "测试调整"})
    assert res.status_code == 200
    assert res.json()["balance"] == pytest.approx(before - 1000)
    audits = server.get("/api/v1/admin/audit", headers=headers,
                        params={"action": "BALANCE_ADJUST"}).json()
    assert audits[0]["reason"] == "测试调整"


def test_pilot_policy_override_only_affects_that_pilot(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "vip_pilot")
    create_user(server, admin_headers, "normal_pilot")
    users = {row["username"]: row for row in
             server.get("/api/v1/admin/users", headers=admin_headers).json()}
    policy = server.get("/api/v1/admin/policy", headers=admin_headers).json()
    payload = dict(policy["payload"])
    payload["scope_mode"] = "ALLOW_OVERRIDES"
    payload["overrides"] = [{
        "scope_type": "PILOT", "scope_id": users["vip_pilot"]["id"],
        "policy": {"rules": {"DATA_GAP": {"enabled": True, "action": "ACCEPT"}}},
    }]
    res = server.put("/api/v1/admin/policy", headers=admin_headers,
                     json={"version": policy["version"], "payload": payload,
                           "reason": "VIP 飞行员数据缺口豁免"})
    assert res.status_code == 200, res.text
    vip = pilot_login(server, "vip_pilot")
    normal = pilot_login(server, "normal_pilot")
    vip_leg = ready_flight(server, vip)
    normal_leg = ready_flight(server, normal)
    vip_result = land(server, vip, vip_leg, data_gap_seconds=720)
    normal_result = land(server, normal, normal_leg, data_gap_seconds=720)
    assert vip_result["settlement"]["action"] == "ACCEPT"
    assert vip_result["settlement"]["factor"] == 1.0
    assert normal_result["settlement"]["action"] == "WEIGHTED"
    assert normal_result["settlement"]["factor"] == pytest.approx(0.94)


def test_published_fuel_price_applies_to_next_flight(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot")
    current = server.get("/api/v1/admin/economy", headers=admin_headers).json()
    payload = dict(current["payload"])
    payload["fuel_price"] = 1.10
    res = server.put("/api/v1/admin/economy", headers=admin_headers,
                     json={"version": current["version"], "payload": payload,
                           "reason": "油价调整"})
    assert res.status_code == 200, res.text
    pilot = pilot_login(server, "pilot")
    leg = ready_flight(server, pilot)
    settlement = land(server, pilot, leg, fuel_used_kg=3000)["settlement"]
    fuel = [item for item in settlement["cost_items"] if item["type"] == "COST_FUEL"]
    assert fuel and fuel[0]["amount"] == pytest.approx(3300)


def test_admin_created_aircraft_visible_to_player(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    types = server.get("/api/v1/admin/fleet/types", headers=admin_headers).json()
    chosen = next(item for item in types if item["icao"] == "A320")
    res = server.post("/api/v1/admin/fleet/aircraft", headers=admin_headers, json={
        "registration": "B-9001", "type_id": chosen["id"], "base_icao": "ZBAA",
        "current_icao": "ZBAA"})
    assert res.status_code == 200, res.text
    create_user(server, admin_headers, "pilot")
    pilot = pilot_login(server, "pilot")
    fleet = server.get("/api/v1/aircraft", headers=pilot).json()
    assert any(row["registration"] == "B-9001" for row in fleet)
    audits = server.get("/api/v1/admin/audit", headers=admin_headers,
                        params={"action": "AIRCRAFT_CREATE"}).json()
    assert audits and audits[0]["entity_id"] == res.json()["id"]


def test_force_release_lock_abandons_flight(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot")
    pilot = pilot_login(server, "pilot")
    leg = ready_flight(server, pilot)
    locks = server.get("/api/v1/admin/ops/locks", headers=admin_headers).json()
    assert len(locks) == 1
    res = server.post(f"/api/v1/admin/ops/locks/{locks[0]['id']}/release", headers=admin_headers,
                      json={"reason": "机组失联"})
    assert res.status_code == 200, res.text
    assert leg["id"] in res.json()["released_flights"]
    detail = server.get(f"/api/v1/flights/{leg['id']}", headers=pilot).json()
    assert detail["flight"]["status"] == "ABANDONED"
    assert server.get("/api/v1/roster/current", headers=pilot).json()["roster"] is None


def test_airports_require_auth_and_bootstrap_hides_password(server: TestClient) -> None:
    assert server.get("/api/v1/airports").status_code == 401
    assert server.get("/api/v1/admin/network/airports").status_code == 401
    assert "bootstrap_password" not in server.app.state.bootstrap_info
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot_air")
    pilot = pilot_login(server, "pilot_air")
    assert server.get("/api/v1/airports", headers=pilot).status_code == 200
    assert server.get("/api/v1/admin/network/airports", headers=admin_headers).status_code == 200


def test_production_requires_explicit_secret_and_bootstrap_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AOC_ENV", "production")
    monkeypatch.delenv("AOC_SECRET", raising=False)
    monkeypatch.setenv("AOC_SERVER_HOME", str(tmp_path))
    with pytest.raises(RuntimeError):
        Settings.from_env()

    monkeypatch.setenv("AOC_SECRET", "prod-secret-" + "y" * 40)
    settings = make_settings(tmp_path)
    settings.env = "production"
    settings.bootstrap_password = ""
    app = create_app(settings)
    with pytest.raises(RuntimeError):
        with TestClient(app):
            pass


def test_xff_spoof_cannot_bypass_login_rate_limit(tmp_path: Path) -> None:
    app = create_app(make_settings(tmp_path, max_failures=2))
    with TestClient(app) as client:
        for idx in range(2):
            res = client.post(
                "/api/v1/admin/auth/login",
                headers={"X-Forwarded-For": f"198.51.100.{idx + 1}"},
                json={"username": "admin", "password": "bad"},
            )
            assert res.status_code == 401
        res = client.post(
            "/api/v1/admin/auth/login",
            headers={"X-Forwarded-For": "198.51.100.99"},
            json={"username": "admin", "password": ADMIN_PASSWORD},
        )
        assert res.status_code == 401
        assert res.json()["error"]["code"] == "LOGIN_RATE_LIMITED"


def test_unstarted_held_flight_cannot_land(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot_unstarted")
    pilot = pilot_login(server, "pilot_unstarted")
    flights = scheduled_flights(server, pilot)
    leg = draw(server, pilot, flights[0]["id"])["legs"][0]
    res = server.post(f"/api/v1/flights/{leg['id']}/landing", headers=pilot, json={
        "actual_dep_utc": leg["scheduled_dep_utc"],
        "actual_arr_utc": leg["scheduled_arr_utc"],
        "fuel_used_kg": 3000,
    })
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "FLIGHT_NOT_ACTIVE"


def test_review_and_reject_do_not_move_aircraft_until_approved(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot_rev")
    create_user(server, admin_headers, "pilot_rej")

    pilot_rev = pilot_login(server, "pilot_rev")
    leg_rev = ready_flight(server, pilot_rev)
    res_rev = land(server, pilot_rev, leg_rev, anomaly_flags=["FUEL_JUMP"])
    assert res_rev["settlement"]["status"] == "HELD"
    aircraft_before = next(
        a for a in server.get("/api/v1/aircraft", headers=pilot_rev).json()
        if a["id"] == leg_rev["aircraft_id"]
    )
    assert aircraft_before["current_icao"] == leg_rev["dep_icao"]
    assert server.get(f"/api/v1/flights/{leg_rev['id']}", headers=pilot_rev).json()["flight"]["status"] == "IN_FLIGHT"

    approve = server.post(
        f"/api/v1/admin/ops/review/{res_rev['settlement']['id']}",
        headers=admin_headers,
        json={"action": "WEIGHTED", "factor": 0.9, "reason": "核验通过"},
    )
    assert approve.status_code == 200, approve.text
    aircraft_after = next(
        a for a in server.get("/api/v1/aircraft", headers=pilot_rev).json()
        if a["id"] == leg_rev["aircraft_id"]
    )
    assert aircraft_after["current_icao"] == leg_rev["arr_icao"]
    assert server.get(f"/api/v1/flights/{leg_rev['id']}", headers=pilot_rev).json()["flight"]["status"] == "COMPLETED"

    # REJECT 复核后飞机仍停留在起飞机场，并释放锁与班表
    types = server.get("/api/v1/admin/fleet/types", headers=admin_headers).json()
    chosen = next(item for item in types if item["icao"] == "A320")
    ac_res = server.post("/api/v1/admin/fleet/aircraft", headers=admin_headers, json={
        "registration": "B-9002", "type_id": chosen["id"], "base_icao": "ZBAA", "current_icao": "ZBAA",
    })
    assert ac_res.status_code == 200
    pilot_rej = pilot_login(server, "pilot_rej")
    zbaa_flight = next(f for f in scheduled_flights(server, pilot_rej, limit=10) if f["dep_icao"] == "ZBAA")
    leg_rej = draw(server, pilot_rej, zbaa_flight["id"], aircraft_id=ac_res.json()["id"])["legs"][0]
    assert server.post(f"/api/v1/flights/{leg_rej['id']}/start", headers=pilot_rej).status_code == 200
    res_rej = land(server, pilot_rej, leg_rej, anomaly_flags=["FUEL_JUMP"])
    assert res_rej["settlement"]["status"] == "HELD"
    reject = server.post(
        f"/api/v1/admin/ops/review/{res_rej['settlement']['id']}",
        headers=admin_headers,
        json={"action": "REJECT", "reason": "确认违规"},
    )
    assert reject.status_code == 200, reject.text
    ac_rejected = next(
        a for a in server.get("/api/v1/aircraft", headers=pilot_rej).json()
        if a["id"] == ac_res.json()["id"]
    )
    assert ac_rejected["current_icao"] == leg_rej["dep_icao"]
    assert ac_rejected["locked"] is False
    assert server.get("/api/v1/roster/current", headers=pilot_rej).json()["roster"] is None


def test_concurrent_same_flight_two_aircraft_only_one_winner(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    for name in ("pilot_f1", "pilot_f2"):
        create_user(server, admin_headers, name)
    p1 = pilot_login(server, "pilot_f1")
    p2 = pilot_login(server, "pilot_f2")
    flights = scheduled_flights(server, p1, limit=5)
    target = next(f for f in flights if f["dep_icao"] == "ZBAA")
    types = server.get("/api/v1/admin/fleet/types", headers=admin_headers).json()
    chosen = next(item for item in types if item["icao"] == "A320")
    ac1 = next(a for a in server.get("/api/v1/aircraft", headers=p1).json() if a["current_icao"] == "ZBAA")["id"]
    ac2 = server.post("/api/v1/admin/fleet/aircraft", headers=admin_headers, json={
        "registration": "B-9003", "type_id": chosen["id"], "base_icao": "ZBAA", "current_icao": "ZBAA",
    }).json()["id"]

    def attempt(headers: dict[str, str], aircraft_id: str) -> int:
        return server.post("/api/v1/roster/draw", headers=headers, json={
            "flight_ids": [target["id"]], "max_legs": 1, "aircraft_id": aircraft_id,
        }).status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda args: attempt(*args), [(p1, ac1), (p2, ac2)]))
    assert sorted(results) == [200, 409]


def test_weather_hazard_parser_and_enroute_poi_matching() -> None:
    from aoc_server.services.briefing import find_enroute_pois
    from aoc_server.services.briefing_data import DEFAULT_ROUTE_POIS
    from aoc_server.services.weather import analyze_weather_hazards

    storm = analyze_weather_hazards("ZSPD 031000Z 14022G35KT 0800 TSRA +SQ BKN012CB WS ALL RWY", "ZSPD")
    kinds = {h["kind"] for h in storm}
    assert {"THUNDERSTORM", "WIND", "LOW_VIS", "WINDSHEAR"} <= kinds

    snow = analyze_weather_hazards("ZBAA 031000Z 02008KT 4000 -SN FZFG OVC008 M04/M05", "ZBAA")
    assert any(h["kind"] == "ICING_SNOW" for h in snow)
    assert analyze_weather_hazards("ZBAA 031000Z 18006KT CAVOK 18/05 Q1018", "ZBAA") == []

    # ZBAA -> ZSSS 经过泰山（右侧 ~74nm）与渤海湾海岸线
    cn_pois = find_enroute_pois(40.0801, 116.5846, 31.1979, 121.3363, DEFAULT_ROUTE_POIS, corridor_nm=85.0)
    assert any(p["name"] == "泰山" for p in cn_pois)
    assert all(p["side"] in {"左侧", "右侧"} and 6 <= p["progress_pct"] <= 94 for p in cn_pois)

    # RJTT -> RJBB 经过富士山
    jp_pois = find_enroute_pois(35.5533, 139.7812, 34.4342, 135.2328, DEFAULT_ROUTE_POIS, corridor_nm=50.0)
    assert any(p["name"] == "富士山" for p in jp_pois)


def test_start_flight_emits_dispatch_briefing_and_admin_overrides(server: TestClient) -> None:
    admin_headers, _ = admin_login(server)
    create_user(server, admin_headers, "pilot_brief")
    pilot = pilot_login(server, "pilot_brief")

    cfg = server.get("/api/v1/admin/briefing", headers=admin_headers)
    assert cfg.status_code == 200, cfg.text
    cur_ver = cfg.json()["version"]

    flights = scheduled_flights(server, pilot)
    target = flights[0]
    # 为目的地写入公司自定义美食，验证无需 AI 即可立即生效
    upd = server.put(
        "/api/v1/admin/briefing",
        headers=admin_headers,
        json={
            "version": cur_ver,
            "reason": "补充自定义机场小吃",
            "payload": {
                "airport_tips": {
                    target["arr_icao"]: {
                        "city": "自定义测试城",
                        "foods": ["五维特调冰美式", "机务油条"],
                        "tips": ["落地后记得滑到航司专属远机位。"],
                    }
                },
                "route_pois": [],
            },
        },
    )
    assert upd.status_code == 200, upd.text

    leg = draw(server, pilot, target["id"])["legs"][0]
    started = server.post(f"/api/v1/flights/{leg['id']}/start", headers=pilot)
    assert started.status_code == 200, started.text
    briefing = started.json()["briefing"]
    assert briefing["flight_id"] == leg["id"]
    assert briefing["eobt_utc"] and briefing["aobt_utc"] and briefing["eta_utc"]
    assert briefing["destination"]["city"] == "自定义测试城"
    assert "五维特调冰美式" in briefing["destination"]["foods"]
    assert briefing["acars_telex"].startswith("AOC REL ")
    assert "实际开始" in briefing["message_zh"]

    fetched = server.get(f"/api/v1/flights/{leg['id']}/briefing", headers=pilot)
    assert fetched.status_code == 200
    assert fetched.json()["aobt_utc"] == briefing["aobt_utc"]

    sync = server.get("/api/v1/sync", headers=pilot, params={"cursor": 0}).json()
    assert any(ev["kind"] == "DISPATCH_BRIEFING" and ev["entity_id"] == leg["id"] for ev in sync["events"])


def test_alembic_baseline_upgrades_fresh_database(tmp_path: Path) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    db_path = tmp_path / "alembic-smoke.sqlite"
    url = f"sqlite+pysqlite:///{db_path.as_posix()}"
    ini_path = Path(__file__).resolve().parents[1] / "apps" / "server" / "alembic.ini"
    cfg = Config(str(ini_path))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    engine = create_engine(url, future=True)
    try:
        tables = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    unified_tables = {
        "pilot_external_link", "pilot_score_entry", "operating_brand",
        "pilot_jumpseat", "relay_campaign", "relay_lease",
    }
    assert {"company", "app_user", "aircraft", "flight_instance", "settlement", "sync_event"} | unified_tables <= tables

    command.downgrade(cfg, "0001_baseline")
    engine = create_engine(url, future=True)
    try:
        after_down = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert unified_tables.isdisjoint(after_down)

    command.upgrade(cfg, "head")
    engine = create_engine(url, future=True)
    try:
        after_up = set(inspect(engine).get_table_names())
    finally:
        engine.dispose()
    assert unified_tables <= after_up




