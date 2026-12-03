"""aoc-core：个人模式本地 API sidecar（FastAPI，仅 127.0.0.1）。

启动：
    python apps/aoc-core/main.py --port 0 --static-dir apps/client/dist --open

Tauri 会传入 --port/--token/--home；浏览器开发模式直接打开 bootstrap 页面。
所有 /local/*（bootstrap/health 除外）都要求 X-AOC-Token，防止本机跨站请求。
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import secrets
import socket
import sys
import threading
import time
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

def _find_root(start: Path) -> Path:
    """兼容三种布局：仓库源码、Tauri resources/aoc-core、PyInstaller onedir（D-30）。"""
    env = os.environ.get("AOC_ROOT")
    if env and Path(env).is_dir():
        return Path(env)
    if getattr(sys, "frozen", False):
        # PyInstaller 6：--onedir 的 data/ 在 _internal（_MEIPASS）下
        return Path(getattr(sys, "_MEIPASS", str(Path(sys.executable).parent)))
    for parent in (start, *start.parents):
        if (parent / "packages" / "aoc_core").is_dir():
            return parent
    return start.parents[2]


ROOT = _find_root(Path(__file__).resolve().parent)
for pkg in (ROOT / "packages" / "aoc_protocol", ROOT / "packages" / "aoc_core",
            ROOT / "packages" / "aoc_navdata", ROOT / "packages" / "aoc_route",
            ROOT / "packages" / "aoc_integrations"):
    if str(pkg) not in sys.path:
        sys.path.insert(0, str(pkg))

from aoc_core import __version__  # noqa: E402
from aoc_core.lock import InstanceLocked, SingleInstance  # noqa: E402
from aoc_core.ops import OpsError  # noqa: E402
from aoc_core.ops import hoppie as hoppie_link  # noqa: E402
from aoc_core.paths import AppPaths  # noqa: E402
from aoc_core.service import PersonalService, PositionGateError  # noqa: E402
from aoc_protocol.schemas import (  # noqa: E402
    CoverageRequest,
    FlownLegIn,
    RecommendRequest,
    RouteRequest,
    ValidateRouteRequest,
    VolantaSyncRequest,
)

log = logging.getLogger("aoc-core")
PUBLIC_PATHS = {"/local/bootstrap", "/local/health", "/healthz", "/readyz"}


def _is_loopback_host(request: Request) -> bool:
    raw = (request.headers.get("host") or "").strip()
    if not raw:
        return True
    if raw.startswith("["):
        host = raw[1:].split("]", 1)[0]
    else:
        host = raw.rsplit(":", 1)[0]
    host = host.lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return True
    if host == "testserver" and request.client is not None and request.client.host == "testclient":
        return True
    return False


@dataclass
class CoreConfig:
    home: Path | None = None
    port: int = 0
    token: str = ""
    static_dir: Path | None = None
    open_browser: bool = False
    simlink_url: str | None = None
    simlink_token: str | None = None


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def create_app(config: CoreConfig) -> FastAPI:
    paths = AppPaths.create(config.home)
    # 单实例锁：同一份本机库只允许一个 AOC 进程写（M2 §4.1）
    instance_lock = SingleInstance(paths.lock)
    instance_lock.acquire()
    service = PersonalService(paths)
    if config.simlink_url and config.simlink_token:
        service.set_simlink(config.simlink_url, config.simlink_token)
    static_dir = config.static_dir or (ROOT / "apps" / "client" / "dist")
    token = config.token or secrets.token_urlsafe(24)
    started_at = _now()

    # 顶部状态条 1s TTL：前端 2s 轮询（pulse / ops/status 都会读它）时不必每次重查班表与任务
    _ops_cache: dict[str, Any] = {"at": 0.0, "data": None}

    def _cached_ops_status() -> dict[str, Any]:
        now = time.monotonic()
        cached = _ops_cache.get("data")
        if cached is not None and now - float(_ops_cache.get("at") or 0.0) < 1.0:
            return cached  # type: ignore[return-value]
        data = service.ops_status()
        _ops_cache["at"] = now
        _ops_cache["data"] = data
        return data

    async def _watch_simlink() -> None:
        """发现 SimLink 运行时文件：只在 mtime 变化时读盘/改配置（5s 一次，省 CPU 与 IO）。"""
        last: str | None = None
        last_mtime: int | None = None
        runtime_path = paths.home / "simlink-runtime.json"
        while True:
            try:
                mtime = runtime_path.stat().st_mtime_ns
            except OSError:
                mtime = None
            if mtime is not None and mtime != last_mtime:
                last_mtime = mtime
                runtime = _read_json(runtime_path)
                if runtime and runtime.get("url") and runtime.get("token"):
                    key = f"{runtime['url']}|{runtime['token']}"
                    if key != last:
                        service.set_simlink(runtime["url"], runtime["token"])
                        last = key
            await asyncio.sleep(5.0)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        watcher = asyncio.create_task(_watch_simlink())
        await service.start_polling()
        if config.open_browser:
            threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{config.port}/")).start()
        try:
            yield
        finally:
            watcher.cancel()
            await service.close()
            instance_lock.release()

    app = FastAPI(title="AOC Core", version=__version__, lifespan=lifespan)
    app.state.service = service
    app.state.token = token
    app.state.paths = paths
    app.state.started_at = started_at
    app.state.config = config

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173",
                       "http://127.0.0.1:5199", "http://localhost:5199",
                       "tauri://localhost", "https://tauri.localhost"],
        allow_methods=["*"], allow_headers=["*"], allow_credentials=False,
    )

    @app.middleware("http")
    async def auth_and_request_id(request: Request, call_next):
        request_id = secrets.token_hex(8)
        if not _is_loopback_host(request):
            return JSONResponse(status_code=403, content={
                "code": "HOST_FORBIDDEN", "message": "仅允许本机 loopback 访问",
                "request_id": request_id})
        if request.method == "OPTIONS":
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        path = request.url.path
        if path.startswith("/local") and path not in PUBLIC_PATHS:
            supplied = request.headers.get("X-AOC-Token") or request.headers.get("Authorization", "").removeprefix("Bearer ")
            if not supplied or not hmac.compare_digest(supplied, token):
                return JSONResponse(status_code=401, content={
                    "code": "AUTH_INVALID", "message": "本地令牌无效，请重新打开 Dimensionet 客户端",
                    "request_id": request_id})
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.exception_handler(ValueError)
    async def value_error_handler(request: Request, exc: ValueError):
        return JSONResponse(status_code=422, content={
            "code": "PARAM_OUT_OF_RANGE", "message": str(exc),
            "request_id": request.headers.get("X-Request-ID", "")})

    OPS_CONFLICT = {"AIRCRAFT_LOCKED", "INVALID_STATE", "TASK_IN_PROGRESS", "INSTANCE_UNAVAILABLE",
                    "CANDIDATE_EXPIRED", "LOCK_EXPIRED", "DUPLICATE_REGISTRATION", "DUPLICATE_ROUTE",
                    "DUPLICATE_TYPE", "AIRCRAFT_TYPE_IN_USE",
                    # §41：录制与任务错序 / 班表过期
                    "RECORDING_IN_PROGRESS", "ROSTER_EXPIRED",
                    # UI-01：已有未完成班表时禁止再抽（不能同时锁两架飞机）
                    "ROSTER_EXISTS",
                    "CONFIG_VERSION_CONFLICT", "VERSION_CONFLICT", "INVALID_TOKEN"}

    @app.exception_handler(OpsError)
    async def ops_error_handler(request: Request, exc: OpsError):
        status = 409 if exc.code in OPS_CONFLICT else (404 if exc.code == "NOT_FOUND" else 422)
        return JSONResponse(status_code=status, content={
            "code": exc.code, "message": exc.message, "details": exc.details,
            "request_id": request.headers.get("X-Request-ID", "")})

    # ---------------- 基础 ----------------
    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/readyz")
    def readyz():
        nav = service.navdata_status()
        return {"ok": True, "db": str(paths.db), "navdata": nav.available,
                "route_engine": nav.available, "simlink": service.flights.simlink_connected}

    @app.get("/local/bootstrap")
    def bootstrap():
        return {
            "token": token,
            "version": __version__,
            "url": f"http://127.0.0.1:{config.port}",
            "home": str(paths.home),
            "logs": str(paths.logs),
            "db": str(paths.db),
            "navdata": service.navdata_status().model_dump(),
            "recording": service.recording_status(),
            "simlink": {
                "configured": service._simlink_client is not None,
                "connected": service.flights.simlink_connected,
                "version": service.flights.simlink_version,
            },
            "started_at": started_at,
        }

    @app.get("/local/health")
    def local_health():
        return {
            "ok": True, "version": __version__, "db": str(paths.db),
            "navdata": service.navdata_status().model_dump(),
            "recording": service.recording_status(),
            "simlink_connected": service.flights.simlink_connected,
            "started_at": started_at,
        }

    @app.get("/local/runtime")
    def runtime():
        data = dict(_read_json(paths.runtime) or {})
        data.pop("token", None)
        data.pop("simlink_token", None)
        return data

    # ---------------- 系统 ----------------
    @app.post("/local/system/open-external")
    def open_external(body: dict[str, Any]):
        """用系统默认浏览器打开外链（SimBrief 等），只接受 http/https。"""
        url = str(body.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(status_code=400, detail="只支持 http/https 链接")
        try:
            opened = bool(webbrowser.open(url))
        except Exception as exc:  # noqa: BLE001
            log.warning("open-external failed: %s", exc)
            opened = False
        return {"ok": opened, "url": url}

    @app.post("/local/system/open-logs")
    def open_logs():
        """打开日志目录（SimLink 连不上时的排查入口）；纯浏览器形态前端降级为显示路径。"""
        target = paths.logs
        opened = False
        try:
            starter = getattr(os, "startfile", None)  # 仅 Windows
            if starter is not None:
                starter(str(target))
                opened = True
            else:
                opened = bool(webbrowser.open(target.as_uri()))
        except Exception as exc:  # noqa: BLE001
            log.warning("open-logs failed: %s", exc)
        return {"ok": opened, "path": str(target)}

    # ---------------- 设置 ----------------
    @app.get("/local/settings")
    def get_settings():
        return {"settings": service.settings}

    @app.put("/local/settings")
    def put_settings(patch: dict[str, Any]):
        return {"settings": service.update_settings(patch)}

    @app.get("/local/aircraft-types")
    def aircraft_types():
        return {"items": service.catalog.list()}

    # ---------------- navdata / 机场 ----------------
    @app.get("/local/navdata/status")
    def navdata_status():
        return service.navdata_status().model_dump()

    @app.post("/local/navdata/select")
    def navdata_select(body: dict[str, Any]):
        return service.select_navdata(body.get("path")).model_dump()

    @app.get("/local/airports")
    def airports(q: str = Query(default="", max_length=40), limit: int = Query(default=20, ge=1, le=50)):
        return {"items": [a.model_dump() for a in service.search_airports(q, limit)]}

    @app.get("/local/airports/{icao}")
    def airport(icao: str):
        info = service.airport_detail(icao)
        if not info:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "机场不在 navdata 中"})
        return info

    # ---------------- 推荐 ----------------
    @app.post("/local/recommend")
    def recommend(request: RecommendRequest):
        return service.recommend(request).model_dump()

    # ---------------- 航路 ----------------
    @app.post("/local/routes/generate")
    def route_generate(request: RouteRequest):
        return service.generate_route(request.dep, request.arr, request.cruise_fl,
                                      request.aircraft_type, request.force_graph).model_dump()

    @app.get("/local/routes/simbrief")
    def route_simbrief(dep: str, arr: str, aircraft_type: str | None = None,
                       route: str | None = None, callsign: str | None = None,
                       zfw_kg: float | None = None, registration: str | None = None):
        """公开 SimBrief 预填：呼号拆 airline/fltnum，配载用 manualzfw（ZFW kg ÷ 1000，单位吨）。"""
        return {"simbrief_url": service.route.simbrief(
            dep, arr, aircraft=aircraft_type, route=route, callsign=callsign,
            zfw_kg=zfw_kg, registration=registration)}

    @app.get("/local/routes/engine")
    def route_engine():
        """诊断用：图是否就绪、AIP 数据来源与条数、后台任务状态。"""
        return service.route_engine_status()

    @app.post("/local/routes/aip/sync")
    def route_aip_sync(body: dict[str, Any] | None = None):
        return service.sync_aip(force=bool((body or {}).get("force")))

    @app.post("/local/routes/coverage")
    def route_coverage(request: CoverageRequest):
        return service.route.coverage(request.dep, request.arr, request.cruise_fl).model_dump()

    @app.post("/local/routes/validate")
    def route_validate(request: ValidateRouteRequest):
        return service.route.validate(request.tokens, request.cruise_fl).model_dump()

    @app.post("/local/routes/export")
    def route_export(request: RouteRequest, format: str = Query(default="pln")):
        if format == "pln":
            try:
                text = service.export_pln(request.dep, request.arr, request.cruise_fl)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail={"code": "INVALID_ROUTE", "message": str(exc)}) from exc
            return Response(content=text, media_type="application/xml",
                            headers={"Content-Disposition": f'attachment; filename="{request.dep}-{request.arr}.pln"'})
        result = service.generate_route(request.dep, request.arr, request.cruise_fl,
                                        request.aircraft_type, request.force_graph)
        return PlainTextResponse(result.route or "", headers={
            "X-Route-Status": result.status,
            "X-Route-Source": result.route_source,
        })

    # ---------------- 飞行记录 ----------------
    @app.get("/local/flights")
    def flights(limit: int = Query(default=50, ge=1, le=500), offset: int = Query(default=0, ge=0),
                search: str | None = None, status: str | None = None):
        items, total = service.list_flights(limit, offset, search, status)
        return {"items": items, "total": total,
                "next_cursor": str(offset + limit) if offset + limit < total else None}

    @app.get("/local/flights/{flight_id}")
    def flight(flight_id: str):
        item = service.get_flight(flight_id)
        if not item:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "飞行记录不存在"})
        return item

    @app.patch("/local/flights/{flight_id}")
    def flight_update(flight_id: str, body: dict[str, Any]):
        item = service.update_flight(flight_id, body)
        if not item:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "飞行记录不存在"})
        return item

    @app.delete("/local/flights/{flight_id}")
    def flight_delete(flight_id: str):
        return {"ok": service.delete_flight(flight_id)}

    @app.get("/local/flights/{flight_id}/track")
    def flight_track(flight_id: str):
        if not service.get_flight(flight_id):
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "飞行记录不存在"})
        return service.get_track(flight_id)

    @app.get("/local/flights/{flight_id}/export")
    def flight_export(flight_id: str, format: str = Query(default="gpx")):
        try:
            text, filename = service.export_track_text(flight_id, format)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": str(exc)}) from exc
        media = {"gpx": "application/gpx+xml", "csv": "text/csv", "json": "application/json",
                 "html": "text/html"}.get(format, "text/plain")
        return Response(content=text, media_type=media,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    # ---------------- 已飞航段 / Volanta ----------------
    @app.get("/local/flown-legs")
    def flown_legs():
        return {"items": [leg.model_dump() for leg in service.list_flown_legs()]}

    @app.post("/local/flown-legs")
    def flown_leg_add(leg: FlownLegIn):
        saved = service.add_flown_leg(leg)
        if saved is None:
            return {"ok": False, "duplicate": True}
        return {"ok": True, "item": saved.model_dump()}

    @app.delete("/local/flown-legs/{leg_id}")
    def flown_leg_delete(leg_id: str):
        return {"ok": service.db.delete_flown_leg(leg_id)}

    @app.get("/local/volanta/status")
    def volanta_status():
        return service.volanta_status()

    @app.post("/local/volanta/sync")
    def volanta_sync(request: VolantaSyncRequest):
        return service.sync_volanta(request.token, request.csv_text).model_dump()

    @app.get("/local/volanta/flights")
    def volanta_flights():
        return {"items": service.volanta_flights()}

    @app.get("/local/volanta/flights/{flight_id}")
    def volanta_flight(flight_id: str):
        item = service.volanta_flight(flight_id)
        if item is None:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "导入航班不存在"})
        return item

    # ---------------- 统计 / 地图 ----------------
    @app.get("/local/stats")
    def stats():
        return service.stats().model_dump()

    @app.get("/local/map")
    def map_data(year: int | None = None):
        return service.map_data(year)

    # ---------------- 录制 ----------------
    @app.get("/local/recording/status")
    def recording_status():
        return service.recording_status()

    @app.post("/local/recording/start")
    async def recording_start(body: dict[str, Any] | None = None):
        """开始录制；`partial=true` = 已在空中也按部分记录开始（走复核，D-2）。

        不再接受 `actual_zfw_kg`（§32 方案 B）：ZFW/油量由 SimLink 在推出事件里回传。
        """
        body = body or {}
        try:
            return await service.start_recording(partial=bool(body.get("partial")))
        except PositionGateError as exc:
            raise HTTPException(status_code=409, detail={
                "code": "POSITION_GATE", "message": str(exc), "gate": exc.gate}) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail={"code": "SIMLINK_UNAVAILABLE",
                                                         "message": str(exc)}) from exc

    @app.post("/local/recording/stop")
    async def recording_stop(body: dict[str, Any] | None = None):
        return await service.stop_recording(abort=bool((body or {}).get("abort")))

    @app.get("/local/simlink/status")
    async def simlink_status():
        client = service._simlink_client
        if client is None:
            return {"configured": False, "connected": False}
        try:
            status = await client.status()
            return {"configured": True, "connected": True, **status}
        except Exception as exc:  # noqa: BLE001
            return {"configured": True, "connected": False, "error": type(exc).__name__}

    @app.post("/local/simlink/reconnect")
    async def simlink_reconnect():
        """让 SimLink 立刻重建 SimConnect（默认是 5s 退避的后台重连，这里是手动触发）。"""
        client = service._simlink_client
        if client is None:
            raise HTTPException(status_code=503, detail={
                "code": "SIMLINK_UNAVAILABLE", "message": "SimLink 未运行，请先启动 aoc-simlink.exe"})
        try:
            status = await client.command("reconnect")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=503, detail={
                "code": "SIMLINK_UNAVAILABLE",
                "message": f"SimLink 未响应: {type(exc).__name__}"}) from exc
        return {"ok": True, "status": status}

    @app.get("/local/ui/pulse")
    def ui_pulse():
        """前端 2s 轮询合并成一条：录制状态 + 运营状态（少一半请求与序列化）。"""
        return {"recording": service.recording_status(), "ops": _cached_ops_status()}

    # ---------------- 档案 ----------------
    @app.post("/local/export")
    def export_archive():
        path = service.export_archive()
        return {"ok": True, "path": str(path), "bytes": path.stat().st_size, "format": "zip"}

    @app.get("/local/export/archive")
    def export_archive_download():
        path = service.export_archive()
        return FileResponse(path, media_type="application/zip", filename=path.name)

    @app.post("/local/import-archive")
    def import_archive(body: dict[str, Any]):
        try:
            return service.import_archive(body.get("path", ""))
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=422, detail={"code": "IMPORT_FAILED", "message": str(exc)}) from exc

    # ---------------- 单机运营模式（M2） ----------------
    @app.get("/local/navdata/runway-overrides")
    def navdata_runway_overrides():
        """§36 兜底 C（1.4）：手工跑道覆盖表（场景库扫不到 / add-on 机场）。"""
        return {"items": service.ops.runway_overrides()}

    @app.put("/local/navdata/runway-overrides/{icao}/{ident}")
    def navdata_runway_override_set(icao: str, ident: str, body: dict[str, Any]):
        return service.set_runway_override(icao, ident, body or {})

    @app.delete("/local/navdata/runway-overrides/{icao}/{ident}")
    def navdata_runway_override_delete(icao: str, ident: str):
        return service.delete_runway_override(icao, ident)

    # ---------------- docs/12：停机位 / 航站楼 / 到达提醒 ----------------
    @app.get("/local/navdata/stand-overrides")
    def navdata_stand_overrides():
        """手工机位覆盖（场景库没扫到 / add-on 机场）。"""
        return {"items": service.ops.stand_overrides()}

    @app.put("/local/navdata/stand-overrides/{icao}/{ident}")
    def navdata_stand_override_set(icao: str, ident: str, body: dict[str, Any]):
        return service.set_stand_override(icao, ident, body or {})

    @app.delete("/local/navdata/stand-overrides/{icao}/{ident}")
    def navdata_stand_override_delete(icao: str, ident: str):
        return service.delete_stand_override(icao, ident)

    @app.get("/local/airports/{icao}/terminals")
    def airport_terminals(icao: str):
        """某机场的航站楼定义 + 承运人规则（地图框选/预览用）。"""
        return {"terminals": service.ops.terminals(icao),
                "rules": service.ops.terminal_rules(icao)}

    @app.put("/local/airports/{icao}/terminals/{terminal}")
    def airport_terminal_set(icao: str, terminal: str, body: dict[str, Any]):
        return service.ops.set_terminal(icao, terminal, body or {})

    @app.delete("/local/airports/{icao}/terminals/{terminal}")
    def airport_terminal_delete(icao: str, terminal: str):
        return service.ops.delete_terminal(icao, terminal)

    @app.get("/local/terminal-rules")
    def terminal_rules(icao: str | None = None):
        return {"items": service.ops.terminal_rules(icao)}

    @app.post("/local/terminal-rules")
    def terminal_rule_add(body: dict[str, Any]):
        return service.ops.set_terminal_rule(body or {})

    @app.patch("/local/terminal-rules/{rule_id}")
    def terminal_rule_update(rule_id: str, body: dict[str, Any]):
        return service.ops.set_terminal_rule(body or {}, rule_id)

    @app.delete("/local/terminal-rules/{rule_id}")
    def terminal_rule_delete(rule_id: str):
        return service.ops.delete_terminal_rule(rule_id)

    @app.get("/local/stand/channel")
    def stand_channel(arr: str | None = None):
        """设置页的「当前生效通道 + 原因码」（§6.4）。"""
        return service.stand_channel((arr or "").upper() or None)

    @app.get("/local/hoppie/status")
    def hoppie_status():
        logon = service.ops.hoppie_logon()
        return {
            "configured": bool(logon),
            "masked": hoppie_link.mask(logon),
            "enabled": bool(service.settings.get("hoppie_enabled")),
            "from": service.settings.get("hoppie_from") or "AOCDISP",
            "callsign": service.settings.get("hoppie_callsign")
            or (service.ops.active_task() or {}).get("callsign"),
            "channel": service.stand_channel(None),
        }

    @app.post("/local/hoppie/logon")
    def hoppie_set_logon(body: dict[str, Any]):
        """保存 Hoppie logon code（DPAPI 加密后只存本机库，不回显明文）。"""
        return service.ops.set_hoppie_logon((body or {}).get("logon"))

    @app.post("/local/hoppie/test")
    def hoppie_test(body: dict[str, Any] | None = None):
        """发一条测试 telex（`SENT` 只代表已交网络，Hoppie 没有回执）。"""
        payload = body or {}
        callsign = str(payload.get("callsign") or service.stand_callsign() or "").strip().upper()
        if not callsign:
            raise HTTPException(status_code=422, detail={
                "code": "VALIDATION", "message": "缺少呼号：请先填写 Hoppie 呼号或开始一个航班"})
        packet = str(payload.get("packet") or "AOC TEST ACARS LINK").upper()[:200]
        return service.ops.hoppie_send(
            packet, from_=str(service.settings.get("hoppie_from") or "AOCDISP"),
            to=callsign)

    @app.get("/local/notifications")
    def notifications(since: int | None = None, limit: int = 50,
                      include_acked: bool = False, latest: bool = False):
        """游标拉取（Tauri Rust / 便携启动器 / 前端共用一条队列，§6）。"""
        items = service.ops.list_notices(since=since, limit=limit,
                                       include_acked=include_acked, latest=latest)
        return {"items": items, "cursor": items[-1]["seq"] if items else (since or 0)}

    @app.post("/local/notifications/{notice_id}/ack")
    def notification_ack(notice_id: str, body: dict[str, Any] | None = None):
        return service.ops.ack_notice(notice_id, str((body or {}).get("by") or "ui"))


    @app.get("/local/ops/dashboard")
    def ops_dashboard():
        return service.ops.dashboard()

    @app.get("/local/ops/profile")
    def ops_profile():
        return service.ops.profile() or {}

    @app.put("/local/ops/profile")
    def ops_profile_update(body: dict[str, Any]):
        return service.ops.update_profile(body)

    @app.post("/local/ops/seed")
    def ops_seed():
        return service.ops.seed_demo()

    @app.post("/local/ops/reset")
    def ops_reset():
        return service.ops.reset()

    @app.get("/local/ops/aircraft-types")
    def ops_aircraft_types():
        return {"items": service.ops.list_types()}

    @app.post("/local/ops/aircraft-types")
    def ops_aircraft_type_add(body: dict[str, Any]):
        """新增自定义机型模板（CUSTOM）；参数非法返回 PARAM_OUT_OF_RANGE（带 key）。"""
        return service.ops.create_type(body)

    @app.patch("/local/ops/aircraft-types/{type_id}")
    def ops_aircraft_type_update(type_id: str, body: dict[str, Any]):
        """修改自定义机型；内置（BUILTIN）只允许「复制为自定义」后再改。"""
        return service.ops.update_type(type_id, body)

    @app.post("/local/ops/aircraft-types/{type_id}/reset-wingspan")
    def ops_aircraft_type_reset_wingspan(type_id: str):
        """§38 P2：内置机型翼展被兜底值写坏时，按内置真值重置单行（写 TYPE_WINGSPAN_FIX 审计）。"""
        return service.ops.reset_type_wingspan(type_id)

    @app.delete("/local/ops/aircraft-types/{type_id}")
    def ops_aircraft_type_delete(type_id: str):
        return {"ok": service.ops.delete_type(type_id)}

    @app.get("/local/ops/fleet")
    def ops_fleet():
        return {"items": service.ops.list_fleet()}

    @app.post("/local/ops/fleet")
    def ops_fleet_add(body: dict[str, Any]):
        # 没指定机型时用当前模拟器机模标题做自动匹配（自定义机型可填 title_keyword）
        payload = dict(body)
        if not payload.get("type_id") and not payload.get("aircraft_title"):
            payload["aircraft_title"] = service.flights.aircraft_title
        return service.ops.add_aircraft(payload)

    @app.get("/local/ops/fleet/{aircraft_id}")
    def ops_fleet_item(aircraft_id: str):
        item = service.ops.get_aircraft(aircraft_id)
        if not item:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "飞机不存在"})
        return item

    @app.patch("/local/ops/fleet/{aircraft_id}")
    def ops_fleet_update(aircraft_id: str, body: dict[str, Any]):
        return service.ops.update_aircraft(aircraft_id, body)

    @app.post("/local/ops/fleet/{aircraft_id}/release")
    def ops_fleet_release(aircraft_id: str, body: dict[str, Any] | None = None):
        return service.ops.release_aircraft(aircraft_id, (body or {}).get("reason"))

    @app.post("/local/ops/fleet/{aircraft_id}/ferry")
    def ops_fleet_ferry(aircraft_id: str, body: dict[str, Any]):
        """快速调机（§35）：付费把飞机在 AOC 侧移到目标机场，需在模拟器里重新进入。"""
        return service.ops.fast_ferry(aircraft_id, body.get("to_icao") or "",
                                      body.get("hold"))

    @app.get("/local/ops/routes")
    def ops_routes():
        return {"items": service.ops.list_routes()}

    @app.post("/local/ops/routes")
    def ops_route_add(body: dict[str, Any]):
        return service.ops.add_route(body)

    @app.patch("/local/ops/routes/{route_id}")
    def ops_route_update(route_id: str, body: dict[str, Any]):
        return service.ops.update_route(route_id, body)

    @app.delete("/local/ops/routes/{route_id}")
    def ops_route_delete(route_id: str):
        return {"ok": service.ops.delete_route(route_id)}

    @app.get("/local/ops/schedules")
    def ops_schedules():
        return {"items": service.ops.list_schedules()}

    @app.post("/local/ops/schedules")
    def ops_schedule_add(body: dict[str, Any]):
        return service.ops.add_schedule(body)

    @app.patch("/local/ops/schedules/{schedule_id}")
    def ops_schedule_update(schedule_id: str, body: dict[str, Any]):
        return service.ops.update_schedule(schedule_id, body)

    @app.delete("/local/ops/schedules/{schedule_id}")
    def ops_schedule_delete(schedule_id: str):
        return {"ok": service.ops.delete_schedule(schedule_id)}

    @app.post("/local/ops/schedules/generate")
    def ops_generate(days: int = Query(default=7, ge=1, le=31)):
        return {"created": service.ops.generate_instances(days)}

    @app.get("/local/ops/instances")
    def ops_instances(status: str | None = None, dep: str | None = None,
                      arr: str | None = None, days: int = Query(default=7, ge=1, le=31)):
        return {"items": service.ops.list_instances(status=status, dep=dep, arr=arr, days=days)}

    @app.post("/local/ops/instances/{instance_id}/cancel")
    def ops_instance_cancel(instance_id: str):
        return service.ops.cancel_instance(instance_id)

    @app.post("/local/ops/rosters/draw")
    def ops_roster_draw(body: dict[str, Any] | None = None):
        return service.ops.draw(body or {})

    @app.post("/local/ops/rosters/confirm")
    def ops_roster_confirm(body: dict[str, Any]):
        # UI-01 / D-10：replace=true 时允许用新候选替换一张尚未开始首段的 LOCKED 班表
        return service.ops.confirm_roster(body.get("candidate_token", ""),
                                          int(body.get("candidate_index") or 0),
                                          bool(body.get("replace") or False))

    @app.get("/local/ops/rosters")
    def ops_rosters():
        return {"items": service.ops.list_rosters()}

    @app.get("/local/ops/rosters/current")
    def ops_roster_current():
        return service.ops.current_roster() or {}

    @app.get("/local/ops/rosters/{roster_id}")
    def ops_roster_item(roster_id: str):
        item = service.ops.roster(roster_id)
        if not item:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "班表不存在"})
        return item

    @app.post("/local/ops/rosters/{roster_id}/redraw")
    def ops_roster_redraw(roster_id: str):
        return service.ops.redraw(roster_id)

    @app.post("/local/ops/rosters/{roster_id}/cancel")
    def ops_roster_cancel(roster_id: str, body: dict[str, Any] | None = None):
        return service.ops.cancel_roster(roster_id, (body or {}).get("reason"))

    @app.post("/local/ops/rosters/{roster_id}/expire")
    def ops_roster_expire(roster_id: str):
        return service.ops.expire_roster(roster_id)

    @app.post("/local/ops/rosters/{roster_id}/legs/{sequence}/start")
    def ops_leg_start(roster_id: str, sequence: int, body: dict[str, Any] | None = None):
        """开始航段；可带 `actual_zfw_kg`，低于配载单时在 `warnings[]` 提示（不阻断）。"""
        return service.ops.start_leg(roster_id, sequence, (body or {}).get("actual_zfw_kg"))

    @app.post("/local/ops/rosters/{roster_id}/legs/{sequence}/void")
    def ops_leg_void(roster_id: str, sequence: int, body: dict[str, Any] | None = None):
        """本段作废重飞（§33 / D-3）：退回 PLANNED，并冲销结算/账本/机队位置。"""
        return service.ops.void_leg(roster_id, sequence, reason=(body or {}).get("reason"))

    @app.get("/local/ops/free-flights/airports")
    def ops_free_airports():
        """有可用飞机的机场：出发机场下拉只列这些（不再列无机队机场）。"""
        return {"items": service.ops.free_airports()}

    @app.get("/local/ops/free-flights/aircraft")
    def ops_free_aircraft(dep: str | None = None, type_id: str | None = None):
        return {"items": service.ops.free_aircraft(dep, type_id)}

    @app.post("/local/ops/free-flights")
    def ops_free_create(body: dict[str, Any]):
        return service.ops.create_free_flight(body)

    @app.get("/local/ops/free-flights/current")
    def ops_free_current():
        return service.ops.current_free_flight() or {}

    @app.post("/local/ops/free-flights/{free_id}/heartbeat")
    def ops_free_heartbeat(free_id: str):
        return service.ops.heartbeat_free(free_id)

    @app.post("/local/ops/free-flights/{free_id}/start")
    def ops_free_start(free_id: str, body: dict[str, Any] | None = None):
        """开始自由飞；可带 `actual_zfw_kg`，偏低时只给 `warnings[]`。"""
        return service.ops.start_free_flight(free_id, (body or {}).get("actual_zfw_kg"))

    @app.post("/local/ops/free-flights/{free_id}/cancel")
    def ops_free_cancel(free_id: str):
        return service.ops.cancel_free(free_id)

    @app.get("/local/ops/active")
    def ops_active():
        return {"task": service.ops.active_task(),
                "roster": service.ops.current_roster(),
                "free_flight": service.ops.current_free_flight()}

    @app.get("/local/ops/status")
    def ops_status():
        return _cached_ops_status()

    @app.get("/local/ops/flight-status")
    async def ops_flight_status():
        """执行页实时状态：速度/高度/位置/ETE/ETA + 实际 ZFW（取 SimLink 最新采样）。"""
        return await service.ops_flight_status()

    @app.get("/local/flights/{flight_id}/stand")
    def flight_stand(flight_id: str):
        """预计机位（定稿值）+ 实际到机位样本（复盘用，§7.2）。"""
        return {"stand": service.ops.flight_stand(flight_id),
                "sample": service.ops.stand_sample_for(flight_id)}

    @app.post("/local/flights/{flight_id}/stand")
    def flight_stand_set(flight_id: str, body: dict[str, Any] | None = None):
        payload = body or {}
        return {"stand": service.ops.set_flight_stand(
            flight_id, str(payload.get("stand_ident") or ""),
            force=bool(payload.get("force")))}

    @app.get("/local/ops/load-sheets/{flight_id}")
    def ops_load_sheet(flight_id: str):
        item = service.ops.load_sheet(flight_id)
        if not item:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "配载单不存在"})
        return item

    @app.get("/local/ops/legs/simbrief")
    def ops_leg_simbrief(roster_id: str | None = None, sequence: int | None = None,
                         free_id: str | None = None, flight_record_id: str | None = None):
        """SimBrief 预填（含 kg 配载，不含高度）：班表航段 / 自由飞 / 已开始的航班记录。"""
        return service.simbrief_for_leg(roster_id=roster_id, sequence=sequence, free_id=free_id,
                                        flight_record_id=flight_record_id)

    @app.post("/local/ops/tasks/abort")
    async def ops_task_abort(body: dict[str, Any] | None = None):
        """放弃当前航班：停止录制、取消航段与剩余班表、释放飞机（不结算）。"""
        reason = (body or {}).get("reason")
        return await service.abort_task(reason)

    @app.post("/local/ops/tasks/recover")
    async def ops_task_recover(body: dict[str, Any] | None = None):
        """卡死恢复（1.6）：停掉没绑到任务上的录制、解除航段/任务，**机队位置保持现状**。"""
        return await service.recover_stuck((body or {}).get("reason"))

    @app.get("/local/ops/finance/summary")
    def ops_finance_summary():
        return service.ops.finance_summary()

    @app.get("/local/ops/settlements")
    def ops_settlements(limit: int = Query(default=100, ge=1, le=500), status: str | None = None):
        return {"items": service.ops.settlements(limit, status)}

    @app.get("/local/ops/settlements/{settlement_id}")
    def ops_settlement(settlement_id: str):
        item = service.ops.settlement(settlement_id)
        if not item:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "结算不存在"})
        return item

    @app.get("/local/ops/flights/{flight_id}/settlement")
    def ops_flight_settlement(flight_id: str):
        item = service.ops.settlement_for_flight(flight_id)
        if not item:
            raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "该航班尚未结算"})
        return item

    @app.get("/local/ops/review")
    def ops_review():
        return {"items": service.ops.review_queue()}

    @app.post("/local/ops/review/{settlement_id}")
    def ops_review_resolve(settlement_id: str, body: dict[str, Any]):
        return service.ops.resolve_review(settlement_id, body.get("action", ""),
                                          body.get("note"), body.get("payout_factor"))

    @app.get("/local/ops/ledger")
    def ops_ledger(limit: int = Query(default=200, ge=1, le=1000)):
        return service.ops.ledger(limit)

    @app.get("/local/ops/config")
    def ops_config():
        return service.ops.config()

    @app.post("/local/ops/config/preview")
    def ops_config_preview(body: dict[str, Any]):
        return service.ops.preview_config(body.get("economy"), body.get("policy"),
                                          body.get("anomalies"))

    @app.post("/local/ops/config/publish")
    def ops_config_publish(body: dict[str, Any]):
        return service.ops.publish_config(body.get("economy"), body.get("policy"),
                                          body.get("note", ""), body.get("expected_version"))

    @app.post("/local/ops/config/rollback")
    def ops_config_rollback(body: dict[str, Any]):
        return service.ops.rollback_config(int(body.get("version") or 0), body.get("note"))

    @app.get("/local/ops/config/history")
    def ops_config_history(limit: int = Query(default=50, ge=1, le=200)):
        return {"items": service.ops.config_history(limit)}

    @app.get("/local/ops/config/resolve")
    def ops_config_resolve(aircraft_id: str | None = None):
        return service.ops.resolve_effective_policy(aircraft_id)

    @app.get("/local/ops/audit")
    def ops_audit(limit: int = Query(default=100, ge=1, le=500)):
        return {"items": service.ops.audit_log(limit)}

    # ---------------- 联机闭环与持久 Outbox ----------------
    @app.get("/local/online/status")
    def online_status():
        return service.online_status()

    @app.post("/local/online/bind")
    def online_bind(body: dict[str, Any]):
        return service.bind_online_flight(body or {})

    @app.delete("/local/online/bind")
    def online_unbind():
        return service.clear_online_binding()

    @app.post("/local/online/outbox/ack")
    def online_outbox_ack(body: dict[str, Any]):
        return service.ack_online_outbox(list((body or {}).get("results") or []))

    # ---------------- 静态 SPA ----------------
    assets = static_dir / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str):
        if full_path.startswith("local/"):
            return JSONResponse(status_code=404, content={"code": "NOT_FOUND"})
        index = static_dir / "index.html"
        candidate = (static_dir / full_path).resolve()
        if full_path and candidate.is_file() and static_dir.resolve() in candidate.parents:
            return FileResponse(candidate)
        if index.exists():
            return FileResponse(index)
        return JSONResponse({
            "ok": True, "message": "AOC core 已启动，但前端未构建。",
            "hint": "在 apps/client 执行 npm install && npm run build，或用 npm run dev（Vite 代理 /local）。",
        })

    return app


def _now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_runtime(paths: AppPaths, port: int, token: str, simlink: dict | None) -> None:
    payload = {
        "pid": os.getpid(),
        "port": port,
        "url": f"http://127.0.0.1:{port}",
        "token": token,
        "started_at": _now(),
        "version": __version__,
        "simlink": simlink or {},
    }
    paths.runtime.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _ensure_streams(logs_dir: Path) -> None:
    """可执行版（PyInstaller --noconsole）没有 stdout/stderr。

    没有真流时 `uvicorn` 的 formatter 会在 `sys.stdout.isatty()` 上抛
    AttributeError（Unable to configure formatter 'default'），日志与
    `print(..., file=sys.stderr)` 也会失效。这里把它们接到 logs 目录。
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is not None:
            continue
        try:
            setattr(sys, name, open(logs_dir / f"{name}.log", "a", encoding="utf-8", buffering=1))
        except OSError:
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AOC core sidecar")
    parser.add_argument("--home", default=None, help="数据目录（默认 %%LOCALAPPDATA%%/AOC）")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--token", default=os.environ.get("AOC_TOKEN", ""))
    parser.add_argument("--static-dir", default=None)
    parser.add_argument("--open", action="store_true")
    parser.add_argument("--simlink-url", default=os.environ.get("AOC_SIMLINK_URL"))
    parser.add_argument("--simlink-token", default=os.environ.get("AOC_SIMLINK_TOKEN"))
    parser.add_argument("--version", action="store_true", help="打印版本后退出（CI 探活用）")
    return parser


def _emit(text: str) -> None:
    """`--noconsole` 冻结版里 `sys.stdout`/`sys.stderr` 都是 `None`，写不得。"""
    for stream in (sys.stdout, sys.__stdout__):
        if stream is None:
            continue
        try:
            stream.write(text)
            stream.flush()
        except (OSError, ValueError):
            pass
        return


def main() -> int:
    argv = sys.argv[1:]
    parser = build_parser()
    # `-h/--help` 交给 argparse 时会往 sys.stdout 写；冻结版该流是 None（老版本
    # argparse 直接抛 AttributeError → PyInstaller 弹模态框 → CI 卡到超时）。
    # 自己拦下来只保证退出码 0，`--version` 同理，供打包后探活。
    if "-h" in argv or "--help" in argv:
        _emit(parser.format_help())
        return 0
    if "--version" in argv or "-V" in argv:
        _emit(f"aoc-core {__version__}\n")
        return 0
    args = parser.parse_args(argv)

    home = Path(args.home) if args.home else None
    paths = AppPaths.create(home)
    _ensure_streams(paths.logs)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(sys.stderr),
                  logging.FileHandler(paths.logs / "aoc-core.log", encoding="utf-8")],
    )
    port = args.port or _free_port()
    token = args.token or secrets.token_urlsafe(24)
    simlink_runtime = _read_json(paths.home / "simlink-runtime.json") or {}
    _write_runtime(paths, port, token, {
        "url": simlink_runtime.get("url"),
        "token": simlink_runtime.get("token"),
        "port": simlink_runtime.get("port"),
    })
    config = CoreConfig(home=home, port=port, token=token,
                        static_dir=Path(args.static_dir) if args.static_dir else None,
                        open_browser=args.open and not os.environ.get("AOC_NO_BROWSER"),
                        simlink_url=args.simlink_url, simlink_token=args.simlink_token)
    try:
        app = create_app(config)
    except InstanceLocked as exc:
        log.error("%s", exc)
        print(str(exc), file=sys.stderr)
        return 2
    log.info("AOC core %s listening on http://127.0.0.1:%s (home=%s)", __version__, port, paths.home)
    try:
        # access log 默认会为每条请求写一行：前端轮询下每秒都在追加，
        # 空闲/录制时都只保留 WARN 以上（排障看 logs/aoc-core.log）。
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
    except KeyboardInterrupt:
        # 退出（Ctrl+C / 父进程关闭窗口）不是错误：PyInstaller --noconsole 版
        # 未捕获的 KeyboardInterrupt 会弹一个 traceback 对话框。
        return 0
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 - 冻结版要留日志而不是弹框
        log.exception("aoc-core 异常退出: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
