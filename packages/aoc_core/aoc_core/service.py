"""个人模式应用服务：把本地库、navdata、航路、Volanta、SimLink、记录器串起来。

API 层（apps/aoc-core）只做参数校验与 JSON 序列化，业务都在这里。
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import os
import shutil
import socket
import threading
import time as _time
import tempfile
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, ClassVar

from aoc_integrations.volanta import VolantaClient, extract_track, parse_csv, parse_stored_flight
from aoc_navdata import NavData, NavDataError, haversine_nm
from aoc_protocol.schemas import (
    AirportOut,
    FlownLegIn,
    FlownLegOut,
    NavdataStatus,
    RecommendRequest,
    RecommendResponse,
    RouteResult,
    Settings,
    StatsOut,
    VolantaSyncResult,
)
from aoc_route import RouteService, build_pln
from aoc_route.aip import JP_ROUTES_TTL_DAYS, JP_ROUTES_URL, AipProvider, sync_jp_routes
from aoc_route.graph import GraphProvider

from .aircraft import AircraftCatalog
from .db import Database, utcnow
from .flights import FlightService
from .ops import OpsError, OpsService
from .ops import stands as stand_rules
from .ops.service import zfw_check
from .paths import AppPaths
from .recommend import recommend as build_recommend
from .simlink import SimLinkClient
from .xplane import XPlaneClient
from .stats import compute_stats
from .track import decode_chunks

def _resolve_root() -> Path:
    """仓库布局 / PyInstaller onedir 都能定位 `data`、`Pre-train`（D-30）。"""
    import os
    import sys

    env = os.environ.get("AOC_ROOT")
    if env and Path(env).is_dir():
        return Path(env)
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", str(Path(sys.executable).parent)))
    return Path(__file__).resolve().parents[3]


ROOT = _resolve_root()
log = logging.getLogger("aoc-core")


class PositionGateError(RuntimeError):
    """位置闸（§33）挡住开录：界面据此提示「请在 MSFS 里进入本场」或改用部分记录。"""

    def __init__(self, gate: dict[str, Any]):
        self.gate = gate or {}
        reason = self.gate.get("reason")
        if reason == "airborne":
            message = "飞机已在空中：可改为「按部分记录开始」（走复核），或先回到出发机场"
        else:
            dep = self.gate.get("dep_icao") or "出发机场"
            dist = self.gate.get("dep_distance_nm")
            message = (f"尚未进入飞行或位置不符：距 {dep} "
                       f"{dist if dist is not None else '?'} NM（需 ≤10 NM 且在地面）")
        super().__init__(message)


# §39：推出定稿的来源（engine / gs / start）。旧版 SimLink 只有 "pushback"（地速触发），
# 读到老值/老队列时按 gs 的别名兼容，其余未知值一律视为 None。
PUSHBACK_SOURCES = ("engine", "gs", "start")
_PUSHBACK_SOURCE_ALIASES = {"pushback": "gs"}


def _pushback_source(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    source = value.strip().lower()
    source = _PUSHBACK_SOURCE_ALIASES.get(source, source)
    return source if source in PUSHBACK_SOURCES else None


class PersonalService:
    def __init__(self, paths: AppPaths | None = None):
        self.paths = paths or AppPaths.create()
        self.db = Database(self.paths)
        self.db.init()
        self._repair_imported_flights()
        self._settings = self._load_settings()
        self.catalog = AircraftCatalog(ROOT / "data" / "aircraft_types.json")
        self._nav: NavData | None = None
        self._nav_path: tuple[str, str | None] | None = None
        self._nav_error: str | None = None
        self._route: RouteService | None = None
        self._simlink_url: str | None = None
        self._simlink_token: str | None = None
        self._http_simlink: SimLinkClient | None = None
        self._xplane_client: XPlaneClient | None = None
        self._simlink_client: Any = None
        self._evt_seq = -1
        # §33 位置闸：挡住的帧只推进游标（不建 recorder、不喂帧），开录时一次性跳过
        self._sim_cursor = -1
        self._sim_recording_id: str | None = None
        self._dep_sent: str | None = None
        self._last_gate: dict[str, Any] = {}
        # §32 推出定稿：已经写进任务的 ZFW 值（避免每轮重复落库）与一次性提示
        self._pushback_applied: float | None = None
        self._zfw_warnings: list[str] = []
        self._zfw_warning_seq = 0
        self._auto_start_sent: bool | None = None
        self._auto_start_mode_sent: str | None = None
        self._auto_stop_hold_sent: float | None = None
        self._last_persist = 0.0
        # docs/12：到达提醒节流 + BeyondATC 在线探测缓存（Q-7 让位）
        self._stand_tick_at = 0.0
        self._batc_checked_at = 0.0
        self._batc_online_cache: bool | None = None
        self._poller_task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._last_status: dict[str, Any] = {}
        self._poll_failures = 0
        self._aip_thread: threading.Thread | None = None
        self._graph_thread: threading.Thread | None = None
        # 图对象在 RouteService 重建之间共享，避免后台建完图又被换掉
        self._graph_provider = self._make_graph_provider()
        self.flights = FlightService(
            self.db, self.paths, lambda: self.nav, lambda: self.settings,
            aircraft_type=lambda: self.settings.get("aircraft_type", "A320"),
            callsign=lambda: self.settings.get("callsign", "AOC001"),
            type_matcher=self._match_aircraft_type,
        )
        self.flights.resume()
        self._build_route()
        # M2 单机运营模式（无服务端）：本地 SQLite 内完成机队/班表/结算/账本
        self.ops = OpsService(self.db, lambda: self.nav, self.catalog)
        self._wire_ops_hooks()
        self._configure_sim_source()
        # 后台补齐航路数据：日本 AIP 缓存 + 用用户 navdata 建图（失败不影响启动）
        self._start_data_tasks()

    def _wire_ops_hooks(self) -> None:
        self.flights.ops_context = self.ops.context_for_recording
        self.flights.on_finalized = self._on_flight_finalized
        # 1.6：改绑「无主自动开录」时回填推出定稿值（推出可能发生在任务开始之前）
        self.ops.pushback_provider = self._pushback_snapshot
        # §36 兜底 C：navdata 可能在 ops 建好之前就被读过，这里补一次覆盖
        self._apply_runway_overrides(self._nav)
        self._apply_stand_overrides(self._nav)

    def _pushback_snapshot(self) -> dict:
        """当前这条录制的推出定稿快照（未推出时为空值）。"""
        return {
            "zfw_kg": self.flights.zfw_at_pushback,
            "fuel_kg": self.flights.fuel_at_pushback,
            "source": self.flights.pushback_source,
        }

    def _match_aircraft_type(self, title: str | None) -> str | None:
        """按 SimLink 的 aircraft_title 匹配机型（机队/机型模板的 title_keyword）。"""
        ops = getattr(self, "ops", None)
        if not title or ops is None:
            return None
        try:
            matched = ops.match_type_by_title(title)
        except Exception:  # noqa: BLE001
            return None
        return (matched or {}).get("icao") or None

    # -- settings --------------------------------------------------------
    @property
    def settings(self) -> dict[str, Any]:
        return self._settings

    def _load_settings(self) -> dict[str, Any]:
        default = Settings().model_dump()
        stored = self.db.setting_get("settings") or {}
        merged = _deep_merge(default, stored if isinstance(stored, dict) else {})
        try:
            return Settings(**merged).model_dump()
        except Exception:  # noqa: BLE001
            return default

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        merged = _deep_merge(self._settings, patch)
        validated = Settings(**merged).model_dump()
        old_nav = (self._settings.get("navdata_path"),
                   self._settings.get("scenery_navdata_path"),
                   self._settings.get("runway_data_source"))
        old_graph = (self._settings.get("pre_train_dir"), self._settings.get("network_pkl"))
        old_sim = (self._settings.get("sim_source"), self._settings.get("xplane_host"),
                   self._settings.get("xplane_port"))
        self._settings = validated
        self.db.setting_set("settings", validated)
        if (validated.get("navdata_path"), validated.get("scenery_navdata_path"),
                validated.get("runway_data_source")) != old_nav:
            self._close_nav()
        if (validated.get("pre_train_dir"), validated.get("network_pkl")) != old_graph:
            self._graph_provider = self._make_graph_provider()
        if (validated.get("sim_source"), validated.get("xplane_host"),
                validated.get("xplane_port")) != old_sim:
            self._configure_sim_source()
        self._build_route()
        self._start_data_tasks()
        return validated

    # -- navdata ---------------------------------------------------------
    def _navdata_candidate(self) -> str | None:
        path = self._settings.get("navdata_path")
        if path:
            return path
        env = os.environ.get("AOC_NAVDATA")
        if env:
            return env
        appdata = os.environ.get("APPDATA")
        lnm_default = (Path(appdata) / "ABarthel" / "little_navmap_db"
                       / "little_navmap_navigraph.sqlite" if appdata else None)
        candidates = (ROOT / "data" / "little_navmap_navigraph.sqlite",
                      ROOT / "data" / "navdata.sqlite")
        for candidate in (lnm_default, *candidates):
            if candidate is not None and candidate.exists():
                return str(candidate)
        return None

    def _close_nav(self) -> None:
        if self._nav is not None:
            self._nav.close()
        self._nav = None
        self._nav_path = None
        self._nav_error = None

    @property
    def nav(self) -> NavData | None:
        path = self._navdata_candidate()
        if not path:
            return None
        source = str(self._settings.get("runway_data_source") or "auto")
        scenery = self._scenery_candidate() if source != "navdata" else None
        key = (path, scenery)
        if self._nav is not None and self._nav_path == key:
            return self._nav
        self._close_nav()
        self._nav_path = key
        try:
            self._nav = NavData(path, scenery_path=scenery, runway_source=source)
            # §36 兜底 C（1.4）：手工跑道覆盖优先于场景库/navdata
            self._apply_runway_overrides(self._nav)
            self._apply_stand_overrides(self._nav)
        except (NavDataError, Exception) as exc:  # noqa: BLE001
            self._nav_error = f"{type(exc).__name__}: {exc}"
            self._nav = None
        return self._nav

    def _apply_runway_overrides(self, nav: NavData | None) -> None:
        ops = getattr(self, "ops", None)
        if nav is None or ops is None:
            return
        try:
            nav.set_runway_overrides(ops.runway_overrides())
        except Exception:  # noqa: BLE001
            return

    def set_runway_override(self, icao: str, ident: str, data: dict) -> dict:
        result = self.ops.set_runway_override(icao, ident, data)
        self._apply_runway_overrides(self._nav)
        return result

    def delete_runway_override(self, icao: str, ident: str) -> dict:
        result = self.ops.delete_runway_override(icao, ident)
        self._apply_runway_overrides(self._nav)
        return result

    def _apply_stand_overrides(self, nav: NavData | None) -> None:
        ops = getattr(self, "ops", None)
        if nav is None or ops is None:
            return
        try:
            nav.set_stand_overrides(ops.stand_overrides())
        except Exception:  # noqa: BLE001
            return

    def set_stand_override(self, icao: str, ident: str, data: dict) -> dict:
        result = self.ops.set_stand_override(icao, ident, data)
        self._apply_stand_overrides(self._nav)
        return result

    def delete_stand_override(self, icao: str, ident: str) -> dict:
        result = self.ops.delete_stand_override(icao, ident)
        self._apply_stand_overrides(self._nav)
        return result

    def _scenery_candidate(self) -> str | None:
        """游戏场景库（§36 / D-7）：Little Navmap 从 MSFS 扫出的 navdata。

        单测用 `AOC_NO_SCENERY=1` 关掉，避免读到本机的库导致跑道几何随机器变。
        """
        path = self._settings.get("scenery_navdata_path")
        if path:
            return str(path)
        if os.environ.get("AOC_NO_SCENERY"):
            return None
        env = os.environ.get("AOC_SCENERY_NAVDATA")
        if env:
            return env
        appdata = os.environ.get("APPDATA")
        if not appdata:
            return None
        base = Path(appdata) / "ABarthel" / "little_navmap_db"
        for name in ("little_navmap_msfs24.sqlite", "little_navmap_msfs2024.sqlite"):
            candidate = base / name
            if candidate.exists():
                return str(candidate)
        return None

    def navdata_status(self) -> NavdataStatus:
        nav = self.nav
        if nav is None:
            return NavdataStatus(available=False, path=self._navdata_candidate(),
                                 error=self._nav_error or "未配置 navdata")
        counts = nav.counts()
        status = NavdataStatus(
            available=True, path=str(nav.path), airac=nav.airac, version=nav.navdata_version,
            airports=counts["airports"], runways=counts["runways"], airways=counts["airways"],
            coverage_ready=counts["airways"] > 0,
        )
        # §36：跑道几何是否来自游戏场景库（缺失自动回落现实 navdata）
        status.scenery_path = str(nav.scenery_path) if nav.scenery_path else None
        status.scenery_available = nav.scenery_available()
        status.runway_data_source = self._settings.get("runway_data_source") or "auto"
        return status

    def select_navdata(self, path: str | None) -> NavdataStatus:
        if path:
            p = Path(path).expanduser()
            if not p.exists():
                raise ValueError(f"navdata 文件不存在: {p}")
            if p.is_dir():
                raise ValueError("请选择 SQLite 文件，不是目录")
            self.update_settings({"navdata_path": str(p.resolve())})
        else:
            self.update_settings({"navdata_path": None})
        return self.navdata_status()

    # -- route -----------------------------------------------------------
    def _aip_cache_path(self) -> Path:
        return self.paths.cache / "aip_routes_jp.csv"

    def _aip_settings(self) -> tuple[str | None, bool]:
        """(url, 是否自动同步)。`aip_url` 为空字符串表示关闭自动拉取。"""
        url = self._settings.get("aip_url")
        url = JP_ROUTES_URL if url is None else str(url).strip()
        return (url or None), bool(self._settings.get("aip_auto_sync", True))

    def _make_graph_provider(self) -> GraphProvider:
        # 默认"用完即卸"（算完航路把图还回去）；AOC_GRAPH_EAGER=1 时恢复常驻
        return GraphProvider(self._settings.get("pre_train_dir") or None,
                             self._settings.get("network_pkl") or None,
                             self.paths.cache,
                             keep_loaded=True if self._graph_eager() else None)

    def _build_route(self) -> None:
        aip_path = self._settings.get("aip_path") or None
        aip_source = "aip-file" if aip_path else None
        if not aip_path:
            cache = self._aip_cache_path()
            if cache.exists():
                aip_path = str(cache)
                aip_source = "jp-routes"
        self._route = RouteService(
            navdata=self.nav,
            aip=AipProvider(aip_path, default_source=aip_source),
            cache_dir=self.paths.cache,
            graph=self._graph_provider,
        )

    # 后台任务：都不阻塞启动，失败只写日志 ---------------------------------
    def _start_data_tasks(self) -> None:
        self._start_aip_sync()
        self._prime_graph()

    @staticmethod
    def _graph_eager() -> bool:
        """``AOC_GRAPH_EAGER=1`` 恢复"启动即加载航路图"的旧行为（排障用）。"""
        return bool(os.environ.get("AOC_GRAPH_EAGER"))

    def _prime_graph(self) -> None:
        """图懒加载：只定位缓存文件，不反序列化。

        航路图 pkl 读进内存要几百 MB（邻接表 + CSR + 标识符列表），而绝大多数会话
        根本不生成航路，所以把它推迟到第一次真正用到图时（见 ``generate_route``）。
        """
        if self._graph_eager():
            self._start_graph_build()
            return
        nav = self.nav
        if nav is None:
            return
        try:
            self._graph_provider.locate(nav.path, nav.airac)
        except Exception as exc:  # noqa: BLE001
            log.warning("航路图定位失败：%s: %s", type(exc).__name__, exc)

    def sync_aip(self, force: bool = False) -> dict[str, Any]:
        """同步日本 AIP 航路到本地缓存（网络优先，失败保留旧缓存）。"""
        cache = self._aip_cache_path()
        url, auto = self._aip_settings()
        if not url or (not auto and not force):
            return {"ok": False, "reason": "disabled", "refreshed": False,
                    "path": str(cache) if cache.exists() else None}
        if os.environ.get("AOC_NO_NET"):
            return {"ok": cache.exists(), "reason": "offline", "refreshed": False,
                    "path": str(cache) if cache.exists() else None}
        before = cache.stat().st_mtime_ns if cache.exists() else 0
        path = sync_jp_routes(cache, url=url, ttl_days=0 if force else JP_ROUTES_TTL_DAYS)
        refreshed = bool(path and path.exists() and path.stat().st_mtime_ns != before)
        if refreshed:
            # 重建 RouteService 后重新定位图缓存（懒加载：只定位，不反序列化）
            self._build_route()
            self._prime_graph()
        return {"ok": path is not None, "reason": "", "refreshed": refreshed,
                "path": str(path) if path else None}

    def _start_aip_sync(self, force: bool = False) -> None:
        if os.environ.get("AOC_NO_NET"):
            return
        if self._aip_thread is not None and self._aip_thread.is_alive():
            return
        self._aip_thread = threading.Thread(target=self._aip_worker, args=(force,),
                                            name="aoc-aip-sync", daemon=True)
        self._aip_thread.start()

    def _aip_worker(self, force: bool) -> None:
        try:
            info = self.sync_aip(force)
        except Exception as exc:  # noqa: BLE001
            log.warning("AIP 同步失败：%s: %s", type(exc).__name__, exc)
            return
        if info.get("refreshed"):
            log.info("日本 AIP 已同步：%s", info.get("path"))
        elif not info.get("ok"):
            log.info("日本 AIP 未同步（%s）", info.get("reason") or "unknown")

    def _start_graph_build(self) -> None:
        if os.environ.get("AOC_NO_GRAPH_BUILD"):
            return
        if self._graph_thread is not None and self._graph_thread.is_alive():
            return
        self._graph_thread = threading.Thread(target=self._graph_worker,
                                              name="aoc-graph-build", daemon=True)
        self._graph_thread.start()

    def _graph_worker(self) -> None:
        nav = self.nav
        if nav is None:
            log.info("未配置 navdata，跳过本地建图")
            return
        graph = self._graph_provider
        t0 = _time.perf_counter()
        try:
            ok = graph.ensure(nav.path, nav.airac)
        except Exception as exc:  # noqa: BLE001
            log.warning("本地建图失败：%s: %s", type(exc).__name__, exc)
            return
        if ok:
            log.info("航路图就绪：%s（%.1f s）", graph.pkl, _time.perf_counter() - t0)
        else:
            log.info("航路图不可用：%s", graph.error or "unknown")
        if not self._graph_eager():
            graph.release()          # 建完就落盘了，不必把图常驻在内存里

    def route_engine_status(self) -> dict[str, Any]:
        route = self.route
        graph, aip = self._graph_provider, route.aip
        route.prime_graph()          # 诊断接口不该把图读进内存，只定位缓存
        rows = aip.load()
        return {
            "graph_available": graph.available,
            "graph_loaded": graph.loaded,
            "graph_lazy": not self._graph_eager(),
            "graph_keep": graph.keep_loaded,
            "graph_idle_unload_s": graph.idle_unload_s,
            "graph_pkl": str(graph.pkl),
            "graph_error": graph.error,
            "graph_build_ms": graph.load_ms,
            "graph_building": bool(self._graph_thread and self._graph_thread.is_alive()),
            "aip_path": str(aip.path),
            "aip_status": aip.status,
            "aip_rows": len(rows),
            "aip_version": aip.version,
            "aip_cache": str(self._aip_cache_path()),
            "aip_syncing": bool(self._aip_thread and self._aip_thread.is_alive()),
        }

    @property
    def route(self) -> RouteService:
        if self._route is None:
            self._build_route()
        assert self._route is not None
        return self._route

    def generate_route(self, dep: str, arr: str, cruise_fl: int = 350,
                       aircraft: str | None = None, force_graph: bool = False) -> RouteResult:
        ac = aircraft or self._settings.get("aircraft_type") or "A320"
        result = self.route.generate(dep, arr, cruise_fl, ac, force_graph)
        if not self._graph_provider.available:
            # 缓存还没有：第一次只能走 SimBrief，顺手在后台建好，下一次就有图航路
            self._start_graph_build()
        return result

    # -- airports --------------------------------------------------------
    def search_airports(self, query: str, limit: int = 20) -> list[AirportOut]:
        nav = self.nav
        if nav is None:
            return []
        visited = self.db.visited_airports()
        return [AirportOut(
            icao=a["ident"], iata=a.get("iata"), name=a.get("name"), city=a.get("city"),
            country=a.get("country"), lat=a["lat"], lon=a["lon"], elev_ft=a.get("elev_ft"),
            longest_runway_m=a.get("longest_runway_m"),
            military=bool(a.get("military")),
            max_wingspan_m=a.get("max_wingspan_m"),
            visited=a["ident"] in visited,
        ) for a in nav.search_airports(query, limit)]

    def airport_detail(self, icao: str) -> dict | None:
        nav = self.nav
        if nav is None:
            return None
        info = nav.airport(icao)
        if not info:
            return None
        runways = nav.runways(icao)
        # §36：场景库命中时同时给出「现实 navdata」的对照长度，界面提示长度差
        reference = {str(r.get("name") or "").upper(): r.get("length_m")
                     for r in nav.navdata_runways(icao)}
        visited = self.db.visited_airports()
        # docs/12 §7.2：机位与「航站楼是哪片机位」一起返回（机场详情/维护卡片共用）
        stands = nav.stands(icao)
        terminals = self.ops.terminals(icao) if hasattr(self, "ops") else []
        return {
            **info, "icao": info["ident"],
            "visited": info["ident"] in visited,
            "runway_source": (runways[0].get("source") if runways else "navdata"),
            "stand_source": (stands[0].get("source") if stands else "none"),
            "stand_count": len(stands),
            "stands": [{
                "ident": s.get("ident"), "type": s.get("type"),
                "lat": s.get("lat"), "lon": s.get("lon"), "heading": s.get("heading"),
                "radius_m": s.get("radius_m"), "has_jetway": s.get("has_jetway"),
                "source": s.get("source"),
            } for s in stands[:400]],
            "terminals": terminals,
            "runways": [{
                "ident": r.get("name"), "heading": r.get("hdg"),
                "length_m": r.get("length_m"), "ils": r.get("ils"),
                # 来源与对照长度（scenery = 游戏内；reference = 现实 navdata）
                "source": r.get("source"),
                "length_reference_m": reference.get(str(r.get("name") or "").upper()),
                # 入口坐标（跑道接地区俯视图要用）：阈值端经纬度 + 标高
                "lat": r.get("lat"), "lon": r.get("lon"), "elev_ft": r.get("elev_ft"),
                # 内移入口（米）；旧库没有该列时为 0
                "displaced_threshold_m": r.get("displaced_threshold_m") or 0.0,
                # 跑道宽度（米）；旧库没有该列时为 None（前端用 45 m 兜底）
                "width_m": r.get("width_m"),
            } for r in runways],
        }

    def map_data(self, year: int | None = None) -> dict:
        nav = self.nav
        flights, _ = self.db.list_flights(limit=5000, status="COMPLETED")
        if year:
            flights = [f for f in flights if (f.get("block_off_utc") or "")[:4] == str(year)]
        aoc_counts: dict[tuple[str, str], int] = {}
        imported_counts: dict[tuple[str, str], int] = {}
        sources: dict[tuple[str, str], set[str]] = {}
        airports: set[str] = set()
        for f in flights:
            dep, arr = f.get("dep_icao"), f.get("arr_icao")
            if dep and arr:
                aoc_counts[(dep, arr)] = aoc_counts.get((dep, arr), 0) + 1
                sources.setdefault((dep, arr), set()).add("AOC")
                airports.update((dep, arr))
        # Volanta / 手动补录的航段：每条都计数（同一对机场飞过多次则线更粗）
        for leg in self.db.list_flown_legs():
            dep = (leg.get("dep_icao") or "").upper()
            arr = (leg.get("arr_icao") or "").upper()
            if not dep or not arr:
                continue
            if year and (leg.get("flight_date") or "")[:4] != str(year):
                continue
            key = (dep, arr)
            imported_counts[key] = imported_counts.get(key, 0) + 1
            sources.setdefault(key, set()).add((leg.get("source") or "MANUAL").upper())
            airports.update(key)
        # 同一对机场的班次取「本地记录」与「导入记录」的较大值：
        # 既不会把两边重复统计成双倍，也不会因为本地有一班就把导入的几十班压成 1
        legs = {key: max(aoc_counts.get(key, 0), imported_counts.get(key, 0))
                for key in set(aoc_counts) | set(imported_counts)}
        for icao in self.db.visited_airports():
            airports.add(icao)
        points = []
        for icao in airports:
            if nav is not None:
                info = nav.airport(icao)
                if info:
                    points.append({"icao": icao, "lat": info["lat"], "lon": info["lon"],
                                   "country": info.get("country"), "name": info.get("name"),
                                   "iata": info.get("iata"), "city": info.get("city"),
                                   "elev_ft": info.get("elev_ft"), "visited": True})
                    continue
            points.append({"icao": icao, "lat": None, "lon": None, "visited": True})
        return {
            "airports": points,
            "legs": [{"dep": d, "arr": a, "count": c,
                      "sources": sorted(sources.get((d, a), {"AOC"}))}
                     for (d, a), c in legs.items()],
            "flights": [{
                "id": f["id"], "dep_icao": f.get("dep_icao"), "arr_icao": f.get("arr_icao"),
                "block_off_utc": f.get("block_off_utc"), "aircraft_type": f.get("aircraft_type"),
                "landing_rating": f.get("landing_rating"),
            } for f in flights],
            "imported_flights": [
                f for f in self.db.list_volanta_flights()
                if not year or (f.get("flight_date") or "")[:4] == str(year)
            ],
        }

    # -- recommend -------------------------------------------------------
    def recommend(self, request: RecommendRequest) -> RecommendResponse:
        home = request.base_icao or self._settings.get("home_airport")
        if not home and self.db.list_flown_legs(1):
            home = self.db.list_flown_legs(1)[0].get("arr_icao")
        if home:
            request = request.model_copy(update={"base_icao": home})
        return build_recommend(
            request, self.nav, self.db.visited_arrivals(), self.db.visited_airports(),
            self.catalog, home_airport=home)

    # -- flights ---------------------------------------------------------
    def list_flights(self, limit: int = 50, offset: int = 0, search: str | None = None,
                     status: str | None = None) -> tuple[list[dict], int]:
        return self.db.list_flights(limit=limit, offset=offset, search=search, status=status)

    def get_flight(self, flight_id: str) -> dict | None:
        return self.db.get_flight(flight_id)

    def get_track(self, flight_id: str) -> dict:
        chunks = self.db.list_chunks(flight_id)
        points, segments = decode_chunks(chunks, self.paths)
        flight = self.db.get_flight(flight_id) or {}
        # 一条记录里可能混着 BIN_V1（旧）与 BIN_V2（跑道 10Hz）段
        encodings = {(c.get("encoding") or "BIN_V1") for c in chunks}
        encoding = encodings.pop() if len(encodings) == 1 else ("MIXED" if encodings else "BIN_V2")
        return {
            "flight_id": flight_id, "points": points, "segments": segments,
            "events": self.db.list_events(flight_id),
            "total_points": len(points), "raw_points": (flight.get("track_profile") or {}).get("raw_points"),
            "fidelity_m": flight.get("track_fidelity_m"),
            "encoding": encoding,
        }

    def delete_flight(self, flight_id: str) -> bool:
        ok = self.db.delete_flight(flight_id)
        folder = self.paths.tracks / flight_id
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
        return ok

    def update_flight(self, flight_id: str, data: dict) -> dict | None:
        allowed = {k: v for k, v in data.items() if k in ("notes", "dep_icao", "arr_icao", "callsign")}
        return self.db.update_flight(flight_id, allowed) if allowed else self.db.get_flight(flight_id)

    # -- recording -------------------------------------------------------
    def _configure_sim_source(self) -> None:
        source = str(self._settings.get("sim_source") or "auto").lower()
        host = str(self._settings.get("xplane_host") or "127.0.0.1")
        port = int(self._settings.get("xplane_port") or 49000)
        old = self._simlink_client
        if source == "xplane":
            if (self._xplane_client is None or self._xplane_client.host != host
                    or self._xplane_client.port != port):
                old_xp = self._xplane_client
                self._xplane_client = XPlaneClient(host, port)
                if old_xp is not None and old_xp is not old:
                    self._close_client_later(old_xp)
            self._simlink_client = self._xplane_client
        else:
            if self._xplane_client is not None:
                old_xp, self._xplane_client = self._xplane_client, None
                if old_xp is not old:
                    self._close_client_later(old_xp)
            self._simlink_client = self._http_simlink
        self._auto_start_sent = None
        if old is not None and old is not self._simlink_client:
            self._close_client_later(old)

    def set_simlink(self, url: str | None, token: str | None) -> None:
        self._simlink_url, self._simlink_token = url, token
        old_http = self._http_simlink
        self._http_simlink = SimLinkClient(url, token) if url and token else None
        self._configure_sim_source()
        if old_http is not None and old_http is not self._simlink_client:
            self._close_client_later(old_http)

    @staticmethod
    def _close_client_later(client: Any) -> None:
        """丢掉旧客户端的连接池/UDP 套接字；没有运行中的事件循环时交给 GC。"""
        closer = getattr(client, "aclose", None)
        if closer is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(closer())
        task.add_done_callback(lambda t: t.cancelled() or t.exception())

    def recording_status(self) -> dict:
        st = self.flights.status().model_dump()
        st["simlink_last"] = self._last_status
        # 位置闸（§33）：执行页按它禁用「开始记录」/提示部分记录
        st["gate"] = self._last_gate or self.position_gate()
        return st

    # -- 当前状态（顶部状态条：空闲 / 地面等待 / 飞行中） ------------------
    AIRBORNE_PHASES = {"TAKEOFF", "CLIMB", "CRUISE", "DESCENT", "APPROACH", "LANDING"}

    def ops_status(self) -> dict:
        """顶部状态条：空闲 / 地面等待 / 飞行中（API 层按 1s TTL 缓存，见 main.py）。"""
        task = self.ops.active_task()
        roster = self.ops.current_roster() or {}
        free = self.ops.current_free_flight() or {}
        rec = self.flights.status()
        phase = (rec.phase or "").upper()
        legs = roster.get("legs") or []
        dep = (task or {}).get("dep_icao") or (legs[0].get("dep_icao") if legs else None) \
            or free.get("dep_icao")
        arr = (task or {}).get("arr_icao") or (legs[-1].get("arr_icao") if legs else None) \
            or free.get("arr_icao")
        airborne = bool(rec.active and phase in self.AIRBORNE_PHASES)
        waiting = bool(task) or rec.active or roster.get("status") == "LOCKED" \
            or free.get("status") == "LOCKED"
        next_leg = next((l for l in legs if l.get("status") == "PLANNED"), None)
        return {
            "state": "FLIGHT" if airborne else ("GROUND" if waiting else "IDLE"),
            "phase": phase,
            "recording": bool(rec.active),
            "callsign": (task or {}).get("callsign") or free.get("callsign")
            or (next_leg or {}).get("callsign"),
            "dep_icao": dep,
            "arr_icao": arr,
            "task_kind": (task or {}).get("kind"),
            "roster_status": roster.get("status"),
            "free_flight_status": free.get("status"),
        }

    # -- 航班运营：SimBrief 预填与放弃任务 --------------------------------
    def simbrief_for_leg(self, *, roster_id: str | None = None, sequence: int | None = None,
                         free_id: str | None = None,
                         flight_record_id: str | None = None) -> dict:
        ctx = self.ops.simbrief_context(roster_id=roster_id, sequence=sequence,
                                        free_id=free_id, flight_record_id=flight_record_id)
        url = self.route.simbrief(
            ctx.get("dep") or "", ctx.get("arr") or "", aircraft=ctx.get("aircraft_type"),
            callsign=ctx.get("callsign"), zfw_kg=ctx.get("zfw_kg"),
            registration=ctx.get("registration"))
        return {"simbrief_url": url, "payload": ctx}

    async def abort_task(self, reason: str | None = None) -> dict:
        """放弃当前航班：录制中先停止录制，再取消航段、释放飞机。"""
        task = self.ops.active_task()
        if not task:
            return {"ok": True, "aborted": False}
        rec = self.flights.status()
        if rec.active and rec.flight_id == task.get("flight_record_id"):
            await self.stop_recording(abort=True)
            if not self.ops.active_task():
                return {"ok": True, "aborted": True, "task": task}
        return self.ops.abort_task(reason, task=task)

    async def recover_stuck(self, reason: str | None = None) -> dict:
        """卡死恢复（1.6）：先停掉「没绑到任务上」的录制，再解开任务，机队位置保持现状。

        典型现场（§41）：SimLink 自动开录建了一条 PERSONAL 记录，任务却指向另一个
        （甚至不存在的）记录 id，执行页一直显示「开始记录」，`void` 又会把飞机位置
        写回出发机场 —— 与真实位置不符。这里只做解除，不搬飞机、不冲销账本。
        """
        task = self.ops.active_task()
        current = self.flights.status()
        stopped = False
        if current.active and (not task or current.flight_id != task.get("flight_record_id")):
            await self.stop_recording(abort=True)
            stopped = True
        result = self.ops.recover_task(reason)
        result["stopped_recording"] = stopped
        result["recording_id"] = current.flight_id if stopped else None
        return result

    async def start_recording(self, partial: bool = False) -> dict:
        """开始录制。ZFW/油量不再在开录时取样（§32 方案 B）：由推出事件回传定稿值。"""
        if not self._simlink_client:
            raise RuntimeError("SimLink 未连接，无法开始记录；请确认模拟器和 SimLink 已启动")
        # §41：任务已开始、但正在录的还是另一条记录 —— 明确报错，别静默返回旧状态
        current = self.flights.status()
        task = self.ops.active_task()
        if current.active and task and current.flight_id != task.get("flight_record_id"):
            raise OpsError("RECORDING_IN_PROGRESS",
                           "已有一条记录在录制且不属于本次任务，请先结束它再开始记录")
        gate = self.position_gate()
        if not gate.get("ok") and not partial:
            raise PositionGateError(gate)
        already = bool(self._last_status.get("recording"))
        try:
            resp = await self._simlink_client.command("start_recording")
        except Exception as exc:  # noqa: BLE001
            self.flights.last_error = f"SimLink 未响应: {type(exc).__name__}"
            raise RuntimeError("SimLink 未连接，无法开始记录；请确认模拟器和 SimLink 已启动") from exc
        self._evt_seq = -1
        # 没连上模拟器时只给 warnings、不阻断（demo/replay 源不受影响）
        warnings = self.simlink_warnings()
        # 已经在录（自动开录卡在幽灵机阶段）时跳过闸前帧；新开一条记录则从 0 开始
        self.flights.start(resp.get("recording_id"), resp.get("recording_started_at"),
                           manual=True, partial=bool(partial) and not gate.get("ok"),
                           skip_seq=self._sim_cursor if already else -1)
        return {**self.recording_status(), "warnings": warnings, "gate": gate}

    def simlink_warnings(self) -> list[str]:
        """SimLink 在跑但没连上模拟器：这次记录可能 0 个采样点，开始前提示。"""
        if self.flights.sim_connected:
            return []
        if not self.flights.simlink_connected:
            return []
        source = (self.flights.simlink_source or self._last_status.get("source") or "").lower()
        if source and source != "simconnect":
            return []
        detail = self.flights.last_connect_error or self._last_status.get("last_connect_error")
        message = "SimLink 已运行，但没连上模拟器（MSFS）；这次记录可能没有任何采样点"
        if detail:
            message += f"：{detail}"
        return [message]

    # -- 位置闸（§33 / D-1） ----------------------------------------------
    DEP_GATE_NM = 10.0

    def recording_departure(self) -> str | None:
        try:
            return self.ops.recording_departure()
        except Exception:  # noqa: BLE001
            return None

    def position_gate(self, status: dict[str, Any] | None = None) -> dict[str, Any]:
        """开录准入（§33 第 1 道闸）：距出发机场 ≤10 NM 且在地面才建录。

        navdata 缺失 / 查不到出发机场时闸降级为「只做瞬移断点」，不能因此不让录。
        """
        status = status if status is not None else self._last_status
        lat, lon = status.get("lat"), status.get("lon")
        on_ground = status.get("on_ground")
        dep = self.recording_departure()
        gate: dict[str, Any] = {
            "ok": True, "dep_icao": dep, "dep_distance_nm": None,
            "on_ground": None if on_ground is None else bool(on_ground),
            "reason": None,
        }
        if dep and lat is not None and lon is not None:
            info = self.nav.airport(dep) if self.nav is not None else None
            if info:
                gate["dep_distance_nm"] = round(
                    haversine_nm(float(lat), float(lon), info["lat"], info["lon"]), 2)
        if gate["on_ground"] is False:
            gate.update(ok=False, reason="airborne")
        elif gate["dep_distance_nm"] is not None and gate["dep_distance_nm"] > self.DEP_GATE_NM:
            gate.update(ok=False, reason="not_at_departure")
        return gate

    async def _push_departure(self, client: SimLinkClient) -> None:
        """把出发机场坐标下发给 SimLink（预录截断要用，SimLink 没有导航库）。"""
        dep = self.recording_departure() or ""
        if self._dep_sent == dep:
            return
        info = self.nav.airport(dep) if (dep and self.nav is not None) else None
        try:
            await client.command("set_dep_airport", icao=dep or None,
                                 lat=(info or {}).get("lat"), lon=(info or {}).get("lon"))
            self._dep_sent = dep
        except Exception:  # noqa: BLE001 - 老版本 SimLink 没有这个命令
            pass

    async def _advance_cursor(self, client: SimLinkClient) -> None:
        """位置闸挡住期间只推进游标：不建 recorder、也不喂帧（否则幽灵帧会进记录）。"""
        try:
            samples = await client.samples(self._sim_cursor)
            for sample in samples:
                seq = sample.get("seq")
                if isinstance(seq, int):
                    self._sim_cursor = max(self._sim_cursor, seq)
            for ev in await client.events(self._evt_seq):
                seq = ev.get("seq")
                if isinstance(seq, int) and seq > self._evt_seq:
                    self._evt_seq = seq
        except Exception:  # noqa: BLE001
            pass

    async def latest_sample(self) -> dict[str, Any] | None:
        client = self._simlink_client
        if client is None:
            return None
        try:
            return await client.latest_sample()
        except Exception:  # noqa: BLE001
            return None

    async def ops_flight_status(self) -> dict[str, Any]:
        """执行页实时状态：取 SimLink 最新采样，组装速度/高度/位置/ETE 与 ZFW。

        未起飞、地速 < 50kt 或没有采样时 `remaining_nm`/`ete_min`/`eta_utc` 为 null，
        界面显示「—」，不猜测。
        """
        out: dict[str, Any] = {
            "available": False, "on_ground": None,
            "gs_kt": None, "ias_kt": None, "alt_ft": None, "agl_ft": None,
            "lat": None, "lon": None, "vs_fpm": None, "phase": None,
            "remaining_nm": None, "ete_min": None, "eta_utc": None,
            # docs/12 §5.2：修正后的 ETA 与置信度（老字段 eta_utc 不动）
            "eta_refined_min": None, "eta_refined_utc": None, "eta_confidence": None,
            # docs/12 §7.2：机位卡 / 通道原因码 / 最近一条通知
            "stand": None, "stand_channel": None, "notice": None,
            "total_weight_kg": None, "fuel_weight_kg": None, "actual_zfw_kg": None,
            # 位置闸（§33）：前端据此禁用「开始记录」或改走部分记录
            "dep_icao": None, "dep_distance_nm": None, "position_ok": True,
            "position_reason": None, "partial_allowed": False,
            # §32 推出定稿：实际/计划 ZFW 与油量，前端不再自己比
            "planned_zfw_kg": None, "planned_fuel_kg": None, "fuel_at_pushback": None,
            # §40：差异由后端算（与结算/警告同一口径），前端只负责显示
            "zfw_delta_kg": None,
            "zfw_source": None, "zfw_state": "unknown",
            "zfw_warnings": [], "zfw_warning_seq": 0,
        }
        sample = await self.latest_sample()
        if sample:
            out["available"] = True
            for key in ("gs_kt", "ias_kt", "alt_ft", "agl_ft", "vs_fpm"):
                value = sample.get(key)
                out[key] = round(float(value), 1) if isinstance(value, (int, float)) else None
            for key in ("lat", "lon"):
                value = sample.get(key)
                out[key] = round(float(value), 5) if isinstance(value, (int, float)) else None
            out["on_ground"] = bool(sample.get("on_ground"))
            total = sample.get("total_weight_kg")
            fuel = sample.get("fuel_weight_kg")
            if isinstance(total, (int, float)):
                out["total_weight_kg"] = round(float(total), 1)
            if isinstance(fuel, (int, float)):
                out["fuel_weight_kg"] = round(float(fuel), 1)
            if out["total_weight_kg"] is not None and out["fuel_weight_kg"] is not None:
                out["actual_zfw_kg"] = round(out["total_weight_kg"] - out["fuel_weight_kg"], 1)
        phase = self._last_status.get("phase")
        if not phase:
            phase = self.flights.status().phase
            phase = getattr(phase, "value", phase)
        out["phase"] = str(phase) if phase else None
        gate = self.position_gate({
            "lat": out["lat"], "lon": out["lon"], "on_ground": out["on_ground"]})
        out.update({
            "dep_icao": gate["dep_icao"], "dep_distance_nm": gate["dep_distance_nm"],
            "position_ok": gate["ok"], "position_reason": gate["reason"],
            "partial_allowed": gate["reason"] == "airborne",
        })
        task = self.ops.active_task()
        arr = (task or {}).get("arr_icao")
        if arr and out["lat"] is not None and out["lon"] is not None:
            arr_info = self.nav.airport(arr) if self.nav is not None else None
            if arr_info:
                remaining = haversine_nm(out["lat"], out["lon"], arr_info["lat"], arr_info["lon"])
                out["remaining_nm"] = round(remaining, 1)
                gs = out["gs_kt"] or 0.0
                if not out["on_ground"] and gs >= 50:
                    ete = remaining / gs * 60.0
                    out["ete_min"] = round(ete, 1)
                    out["eta_utc"] = (datetime.now(timezone.utc) + timedelta(minutes=ete)) \
                        .isoformat(timespec="seconds").replace("+00:00", "Z")
                    # §5.2：下降段地速会掉到 140 kt，裸算 ETA 越接近越低估，这里按三档修正
                    refined, confidence = stand_rules.eta_refined(
                        remaining, gs, phase=out.get("phase"))
                    out["eta_refined_min"] = refined
                    out["eta_confidence"] = confidence
                    out["eta_refined_utc"] = (datetime.now(timezone.utc)
                                              + timedelta(minutes=refined)) \
                        .isoformat(timespec="seconds").replace("+00:00", "Z")
        # §32：推出后以 SimLink 回传的定稿值为准（展示与结算同一来源）
        pushback_zfw = self.flights.zfw_at_pushback
        if pushback_zfw is not None:
            out["actual_zfw_kg"] = round(float(pushback_zfw), 1)
        sheet = (self.ops.load_sheet(task["flight_record_id"])
                 if task and task.get("flight_record_id") else None) or {}
        planned_zfw = sheet.get("zfw_kg")
        planned_fuel = sheet.get("fuel_kg")
        out["planned_zfw_kg"] = round(float(planned_zfw), 1) if planned_zfw else None
        out["planned_fuel_kg"] = round(float(planned_fuel), 1) if planned_fuel else None
        out["fuel_at_pushback"] = self.flights.fuel_at_pushback
        if pushback_zfw is not None:
            out["zfw_source"] = self.flights.pushback_source or "gs"
        else:
            out["zfw_source"] = "preflight" if out["actual_zfw_kg"] is not None else None
        if out["actual_zfw_kg"] is None or out["planned_zfw_kg"] is None:
            out["zfw_state"] = "unknown"
        else:
            # §40：差异与状态用同一个函数、同一阈值（±0.5 kg 归零、±1 kg 分档），
            # 避免「状态 ok 但差异显示 -0 kg」这种两套口径
            _, delta, _ = zfw_check(out["actual_zfw_kg"], out["planned_zfw_kg"])
            out["zfw_delta_kg"] = delta
            out["zfw_state"] = ("unknown" if delta is None
                                else "short" if delta < -1 else ("over" if delta > 1 else "ok"))
        out["zfw_warnings"] = list(self._zfw_warnings)
        out["zfw_warning_seq"] = self._zfw_warning_seq
        # docs/12：机位卡（定稿值只读，重算/手工指定走 POST /local/flights/{id}/stand）
        flight_id = (task or {}).get("flight_record_id")
        out["stand"] = self.ops.flight_stand(flight_id)
        need_stand = out["stand"] is None
        if not need_stand and out["stand"].get("source") in (None, "none"):
            # 之前「没有机位数据」：只有现在数据真的到了才重算，否则每 2 s 白写一次库
            arr = out["stand"].get("airport_icao")
            need_stand = bool(self.nav is not None and arr and self.nav.stands(arr))
        if flight_id and need_stand:
            # P0 判据：打开执行页就能看到预计机位 —— 先算好（PROPOSED），T-30 只负责通知
            try:
                self.ops.ensure_flight_stand(
                    flight_id, size_filter=bool(self._settings.get("stand_size_filter", True)))
                out["stand"] = self.ops.flight_stand(flight_id)
            except Exception as exc:  # noqa: BLE001 - 选位失败不影响实时状态
                log.warning("预计机位计算失败：%s: %s", type(exc).__name__, exc)
        out["stand_channel"] = self.stand_channel(arr)
        out["notice"] = (self.ops.notice_for(flight_id, "STAND_CHANGED")
                         or self.ops.notice_for(flight_id, "STAND_ETA")
                         or self.ops.notice_for(flight_id, "ETA_ONLY"))
        return out

    # -- docs/12 到达提醒：通道判定 / 触发 / 投递 --------------------------
    BATC_PROBE = ("127.0.0.1", 41716)
    STAND_TICK_S = 5.0
    STAND_REASON_TEXT: ClassVar[dict[str, str]] = {
        "TYPE_UNSUPPORTED": "本机型未提供 AOC 机内消息通道，已在 AOC 浮窗显示",
        "HOPPIE_NOT_CONFIGURED": "未配置 Hoppie logon code（设置 → 到达提醒），已改用浮窗",
        "HOPPIE_OFFLINE": "Hoppie 不可达（或呼号与机上不一致），已改用浮窗",
        "BATC_AUTHORITATIVE": "BeyondATC 正在运行，机位以它的地面许可为准",
        "NO_STAND_DATA": "该机场没有停机位数据，只提供预计到达时刻",
    }

    def _batc_online(self) -> bool:
        """BeyondATC 在线探测（§6.2）：只看本机 41716 是否有进程在听，30 s 缓存。

        连不上就当它没跑；任何异常都返回 False（不让探测影响主流程）。
        """
        now = _time.monotonic()
        if self._batc_online_cache is not None and now - self._batc_checked_at < 30.0:
            return self._batc_online_cache
        online = False
        try:
            with socket.create_connection(self.BATC_PROBE, timeout=0.15):
                online = True
        except OSError:
            online = False
        self._batc_online_cache, self._batc_checked_at = online, now
        return online

    def stand_channel(self, arr_icao: str | None) -> dict:
        """当前生效通道 + 原因码（§6.4）：能进机舱就进机舱，进不去写明为什么。"""
        settings = self._settings
        has_stand_data = False
        if self.nav is not None and arr_icao:
            has_stand_data = bool(self.nav.stands(arr_icao))
        result: dict[str, Any] = {
            "arr_icao": arr_icao, "overlay": bool(settings.get("stand_show_overlay", True)),
            "system": True, "acars": False, "logon_configured": bool(self.ops.hoppie_logon()),
            "callsign": settings.get("hoppie_callsign") or None,
            "reason": None, "reason_text": None, "channel": "overlay",
        }
        if self._batc_online():
            result.update(channel="batc", reason="BATC_AUTHORITATIVE")
        elif result["logon_configured"] and settings.get("hoppie_enabled"):
            result.update(channel="acars", acars=True)
        elif not has_stand_data and arr_icao:
            result.update(reason="NO_STAND_DATA")
        elif not result["logon_configured"]:
            result.update(reason="HOPPIE_NOT_CONFIGURED")
        else:
            result.update(reason="HOPPIE_NOT_CONFIGURED")
        result["reason_text"] = self.STAND_REASON_TEXT.get(result["reason"] or "")
        return result

    def stand_callsign(self) -> str | None:
        """Hoppie 目的呼号：设置里填的优先，否则用当前任务呼号（`/local/hoppie/test` 也用这个）。"""
        task = self.ops.active_task() or {}
        settings_callsign = str(self._settings.get("hoppie_callsign") or "").strip().upper()
        if settings_callsign:
            return settings_callsign
        return str(task.get("callsign") or "").strip().upper() or None

    def _stand_tick(self, status: dict[str, Any]) -> None:
        """到达前提醒的触发点（§5.4）：T2 距离 或 T1 ETA 先到，T4 进近兜底。"""
        settings = self._settings
        if not settings.get("stand_notice", True):
            return
        now = _time.monotonic()
        if now - self._stand_tick_at < self.STAND_TICK_S:
            return
        self._stand_tick_at = now
        task = self.ops.active_task()
        if not task or not task.get("flight_record_id"):
            return
        lat, lon = status.get("lat"), status.get("lon")
        gs = status.get("gs_kt")
        if lat is None or lon is None or status.get("on_ground") is not False or not gs or gs < 50:
            return
        arr = str(task.get("arr_icao") or "").upper()
        info = self.nav.airport(arr) if (self.nav is not None and arr) else None
        if not info:
            return
        remaining = haversine_nm(float(lat), float(lon), info["lat"], info["lon"])
        phase = str(status.get("phase") or "").upper()
        eta_min, _confidence = stand_rules.eta_refined(remaining, float(gs), phase=phase)
        lead_min = float(settings.get("stand_lead_minutes") or 30)
        lead_nm = float(settings.get("stand_lead_nm") or 150)
        if remaining <= lead_nm:
            trigger = "distance"
        elif eta_min <= lead_min:
            trigger = "eta"
        elif phase in ("DESCENT", "APPROACH"):
            trigger = "phase"
        else:
            return
        eta_utc = (datetime.now(timezone.utc) + timedelta(minutes=eta_min)) \
            .isoformat(timespec="seconds").replace("+00:00", "Z")
        notice = self.ops.ensure_stand_notice(
            task["flight_record_id"], eta_min=eta_min, remaining_nm=round(remaining, 1),
            eta_utc=eta_utc, trigger=trigger,
            size_filter=bool(settings.get("stand_size_filter", True)))
        if notice:
            self._dispatch_notice(notice, task)

    def _dispatch_notice(self, notice: dict[str, Any], task: dict[str, Any]) -> None:
        """按 Q-6 双发：ACARS 为主 + 客户端镜像（镜像由队列消费者各弹一次）。"""
        settings = self._settings
        payload = dict(notice.get("payload") or {})
        channel = settings.get("stand_notice_channel") or "both"
        report = self.stand_channel(payload.get("arr_icao") or task.get("arr_icao"))
        extra: dict[str, Any] = {"channel": report.get("channel"), "reason": report.get("reason")}
        want_acars = channel in ("both", "acars") and report.get("acars")
        packet = payload.get("packet")
        callsign = self.stand_callsign()
        if want_acars and packet and callsign:
            if os.environ.get("AOC_NO_NET"):
                extra["acars"] = {"ok": False, "verdict": "OFFLINE", "error": "AOC_NO_NET"}
            else:
                try:
                    extra["acars"] = self.ops.hoppie_send(
                        packet, from_=str(settings.get("hoppie_from") or "AOCDISP"),
                        to=callsign, flight_record_id=notice.get("flight_record_id"))
                except Exception as exc:  # noqa: BLE001 - 投递失败绝不阻塞航班
                    log.warning("Hoppie 投递失败：%s: %s", type(exc).__name__, exc)
                    extra["acars"] = {"ok": False, "verdict": "FAILED",
                                      "error": f"{type(exc).__name__}: {exc}"}
        elif want_acars and not callsign:
            extra["acars"] = {"ok": False, "verdict": "NO_CALLSIGN"}
        else:
            extra["acars"] = {"ok": False, "verdict": "NOT_CONFIGURED",
                              "error": report.get("reason")}
        acars = extra.get("acars") or {}
        if want_acars and not acars.get("ok") and acars.get("verdict") not in ("OFFLINE",):
            # 投递失败要留原因码（HOPPIE_OFFLINE），别让界面以为「发了但没回执」
            extra["reason"] = "HOPPIE_OFFLINE"
            extra["reason_text"] = self.STAND_REASON_TEXT["HOPPIE_OFFLINE"]
        else:
            extra["reason_text"] = report.get("reason_text")
        self.ops.update_notice_payload(notice["id"], extra)

    async def stop_recording(self, abort: bool = False) -> dict:
        if self._simlink_client:
            try:
                await self._simlink_client.command("stop_recording")
            except Exception:  # noqa: BLE001
                pass
        flight = self.flights.stop(abort=abort)
        return {"ok": True, "flight": flight}

    # -- simlink polling -------------------------------------------------
    async def poll_simlink_once(self) -> bool:
        """读一次 SimLink 状态（录制中顺带取采样）。返回本轮是否成功握手。"""
        client = self._simlink_client
        if client is None:
            return True
        try:
            status = await client.status()
        except Exception as exc:  # noqa: BLE001
            if self.flights.simlink_connected:
                self.flights.last_error = f"SimLink 连接中断: {type(exc).__name__}"
            self.flights.simlink_connected = False
            return False
        self._last_status = status
        self.flights.simlink_connected = True
        self.flights.simlink_version = status.get("version")
        self.flights.sim_connected = bool(status.get("sim_connected"))
        self.flights.simlink_source = status.get("source") or self.flights.simlink_source
        self.flights.last_connect_error = status.get("last_connect_error")
        self.flights.aircraft_title = status.get("aircraft_title") or self.flights.aircraft_title
        self.flights.aircraft_atc_model = status.get("aircraft_atc_model") or self.flights.aircraft_atc_model
        self.flights.aircraft_atc_type = status.get("aircraft_atc_type") or self.flights.aircraft_atc_type
        # 发动机运转时间 / 已飞行时间由 SimLink 计时，这里只透传给 UI（不进结算）
        try:
            self.flights.engine_seconds = int(status.get("engine_seconds") or 0)
            self.flights.flight_seconds = int(status.get("flight_seconds") or 0)
        except (TypeError, ValueError):
            pass
        self.flights.engine_estimated = bool(status.get("engine_estimated"))
        # §32 方案 B：推出事件的 ZFW/油量才是定稿值（开录不再取快照，单一来源）
        pushback_zfw = status.get("zfw_at_pushback")
        pushback_fuel = status.get("fuel_at_pushback")
        # §39：engine / gs / start；旧版 SimLink 只有 "pushback"（地速触发），按 gs 的别名兼容
        self.flights.pushback_source = _pushback_source(status.get("pushback_source"))
        if isinstance(pushback_zfw, (int, float)) and float(pushback_zfw) > 0:
            self.flights.zfw_at_pushback = round(float(pushback_zfw), 1)
        if isinstance(pushback_fuel, (int, float)) and float(pushback_fuel) > 0:
            self.flights.fuel_at_pushback = round(float(pushback_fuel), 1)
        if (self.flights.zfw_at_pushback is not None
                and self._pushback_applied != self.flights.zfw_at_pushback):
            self._pushback_applied = self.flights.zfw_at_pushback
            warnings = self.ops.set_actual_zfw(
                self.flights.zfw_at_pushback,
                source=self.flights.pushback_source or "gs", final=True)
            if warnings:
                self._zfw_warnings = list(warnings)
                self._zfw_warning_seq += 1
        desired_auto = bool(self._settings.get("auto_start", True))
        if self._auto_start_sent != desired_auto:
            try:
                await client.command("set_auto_start", enabled=desired_auto)
                self._auto_start_sent = desired_auto
            except Exception:  # noqa: BLE001
                pass
        # 自动开录起点（§27）与自动收尾保持时间（§30）也下发给 SimLink
        desired_mode = str(self._settings.get("auto_start_on", "engine") or "engine")
        if self._auto_start_mode_sent != desired_mode:
            try:
                await client.command("set_auto_start_mode", mode=desired_mode)
                self._auto_start_mode_sent = desired_mode
            except Exception:  # noqa: BLE001
                pass
        desired_hold = float(self._settings.get("auto_stop_hold_s", 60) or 60)
        if self._auto_stop_hold_sent != desired_hold:
            try:
                await client.command("set_auto_stop_hold", seconds=desired_hold)
                self._auto_stop_hold_sent = desired_hold
            except Exception:  # noqa: BLE001
                pass
        recording = bool(status.get("recording"))
        rec = self.flights.recorder
        # 位置闸（§33）：距出发机场 >10 NM 或已在空中时不建录、不喂帧
        self._last_gate = self.position_gate(status)
        await self._push_departure(client)
        rid = status.get("recording_id")
        if rid != self._sim_recording_id:
            # 新的一段录制：SimLink 的 seq 从 0 重新开始，游标与推出定稿也要复位
            self._sim_recording_id = rid
            self._sim_cursor = -1
            self._evt_seq = -1
            self._pushback_applied = None
            self._zfw_warnings = []
            self.flights.zfw_at_pushback = None
            self.flights.fuel_at_pushback = None
        if recording:
            if rec is None:
                if not self._last_gate["ok"]:
                    await self._advance_cursor(client)
                    return True
                self.flights.start(status.get("recording_id"), status.get("recording_started_at"),
                                   manual=False, skip_seq=self._sim_cursor)
                self._evt_seq = -1
                rec = self.flights.recorder
            if rec is None:
                # 该 recording_id 已 COMPLETED（core 自动收尾后 SimLink 还没停）：本轮忽略
                return True
            samples = await client.samples(rec.last_seq)
            events = await client.events(self._evt_seq)
            for ev in events:
                seq = ev.get("seq")
                if isinstance(seq, int) and seq > self._evt_seq:
                    self._evt_seq = seq
            self.flights.ingest(samples, events, status.get("recording_id"),
                                status.get("recording_started_at"))
            if self.flights.auto_stopped:
                # core 已按「连续静止/停机刹车」收尾：让 SimLink 也停，避免下一轮空转
                self.flights.auto_stopped = False
                try:
                    await client.command("stop_recording")
                except Exception:  # noqa: BLE001
                    pass
            if _time.monotonic() - self._last_persist >= 5.0:
                self._last_persist = _time.monotonic()
                self.flights._save_persisted()
        elif rec is not None:
            # 收尾前把「到机位」的真实位置留一份样本（docs/12 S4：校验场景库编号）
            try:
                self.ops.record_stand_sample(rec.flight_id, status.get("lat"), status.get("lon"))
            except Exception as exc:  # noqa: BLE001 - 采样失败不影响收尾
                log.warning("机位样本写入失败：%s: %s", type(exc).__name__, exc)
            # SimLink 已停止（自动或外部），把已有数据收尾
            self.flights.stop(abort=False)
        # docs/12：到达前提醒的触发（节流在 _stand_tick 内部）
        try:
            self._stand_tick(status)
        except Exception as exc:  # noqa: BLE001 - 提醒失败绝不阻塞遥测
            log.warning("到达提醒判定失败：%s: %s", type(exc).__name__, exc)
        return True

    async def start_polling(self) -> None:
        if self._poller_task is not None:
            return
        self._stop.clear()
        self._poller_task = asyncio.create_task(self._poll_loop())

    POLL_FAST_S = 1.0
    POLL_SLOW_S = 5.0
    POLL_IDLE_S = 15.0

    def _poll_interval(self, ok: bool) -> float:
        """空闲自适应：录制/连上模拟器 1s；SimLink 在跑但没连模拟器 5s；失败 5s→15s。

        未连模拟器时没有任何数据要追，2s 档只会白烧 CPU（D-27 残留）；
        SimLink 自己会 5s 退避重连，5s 一次 `/status` 足够在 10s 内发现连上
        （T-13 验收：先开 AOC 再开 MSFS，`sim_connected` 10s 内变 true）。
        """
        if self._simlink_client is None:
            return self.POLL_IDLE_S
        if self.flights.recorder is not None:
            return self.POLL_FAST_S
        if not ok:
            self._poll_failures += 1
            return min(self.POLL_IDLE_S,
                       self.POLL_SLOW_S * (2 ** min(3, self._poll_failures - 1)))
        self._poll_failures = 0
        return self.POLL_FAST_S if self.flights.sim_connected else self.POLL_SLOW_S

    async def _poll_loop(self) -> None:
        while not self._stop.is_set():
            ok = True
            try:
                ok = await self.poll_simlink_once()
            except Exception as exc:  # noqa: BLE001
                ok = False
                self.flights.last_error = f"遥测轮询失败: {type(exc).__name__}: {exc}"
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._poll_interval(ok))
            except asyncio.TimeoutError:
                continue

    async def close(self) -> None:
        self._stop.set()
        if self._poller_task:
            self._poller_task.cancel()
            try:
                await self._poller_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        if self.flights.recorder is not None:
            try:
                self.flights.stop(abort=False)
            except Exception:  # noqa: BLE001
                pass
        seen_ids: set[int] = set()
        for client in (self._simlink_client, self._http_simlink, self._xplane_client):
            if client is not None and id(client) not in seen_ids:
                seen_ids.add(id(client))
                closer = getattr(client, "aclose", None)
                if closer is not None:
                    try:
                        await closer()
                    except Exception:  # noqa: BLE001
                        pass
        self._simlink_client = None
        self._http_simlink = None
        self._xplane_client = None
        self._close_nav()
        # 只关当前线程（事件循环线程）的常驻连接；其它线程随进程退出
        self.db.close()

    # -- flown legs / volanta -------------------------------------------
    def add_flown_leg(self, leg: FlownLegIn) -> FlownLegOut | None:
        data = leg.model_dump()
        if not self.db.add_flown_leg(data):
            return None
        rows = self.db.list_flown_legs(1)
        return FlownLegOut(**rows[0]) if rows else None

    def list_flown_legs(self) -> list[FlownLegOut]:
        return [FlownLegOut(**r) for r in self.db.list_flown_legs()]

    # 导入解析器升级后，用库里已存的原始数据补全/纠正历史行的版本号（见 _repair_imported_flights）
    IMPORTED_REPAIR_VERSION = 2

    def _repair_imported_flights(self) -> int:
        """用已存的原始数据补全旧导入数据的字段（航班号/注册号/日期/机型/时长等）。

        解析器改过字段映射后，历史行里的空值或错值（例如机型被存成嵌套对象的字符串）
        可以在不改动用户数据的前提下就地修正；只跑一次，之后靠版本号跳过。
        """
        marker = "imported_flight_repair"
        current = self.db.setting_get(marker) or 0
        if isinstance(current, int) and current >= self.IMPORTED_REPAIR_VERSION:
            return 0
        fixed = 0
        for flight_id, raw in self.db.volanta_raw_rows():
            leg = parse_stored_flight(raw)
            if leg and self.db.patch_volanta_flight(flight_id, leg):
                fixed += 1
        self.db.setting_set(marker, self.IMPORTED_REPAIR_VERSION)
        return fixed

    def sync_volanta(self, token: str | None = None, csv_text: str | None = None) -> VolantaSyncResult:
        """导入 Volanta 数据：完整航班原始 JSON + 轨迹都落库，只增不删。"""
        client: VolantaClient | None = None
        if csv_text:
            legs = parse_csv(csv_text)
            source = "CSV"
            diagnostic = f"CSV 解析 {len(legs)} 条"
            warnings: list[str] = []
        else:
            client = VolantaClient(token)
            resp = client.fetch_raw()
            legs = resp.get("flights", [])
            source = "VOLANTA"
            diagnostic = resp.get("diagnostic", "")
            warnings = list(resp.get("warnings", []))
        legs_imported = 0
        flights_stored = 0
        tracks_stored = 0
        for leg in legs:
            item = {**leg, "source": source}
            # 列表接口没带轨迹时，按需请求单航班详情（需配置 AOC_VOLANTA_FLIGHT_URL）
            if client is not None and not item.get("track") and item.get("external_id"):
                payload, _error = client.fetch_detail(str(item["external_id"]))
                if payload is not None:
                    item["raw"] = {"list": item.get("raw"), "detail": payload}
                    item["track"] = extract_track(payload)
            if self.db.upsert_volanta_flight(item):
                flights_stored += 1
            if item.get("track"):
                tracks_stored += 1
            if self.db.add_flown_leg(item):
                legs_imported += 1
        self.db.log_volanta_sync(source if legs else "ERROR", len(legs), legs_imported,
                                 "" if legs else diagnostic)
        return VolantaSyncResult(ok=not bool(warnings) or bool(legs), source=source,
                                 legs_found=len(legs), legs_imported=legs_imported,
                                 flights_stored=flights_stored, tracks_stored=tracks_stored,
                                 diagnostic=diagnostic, warnings=warnings)

    def volanta_flights(self, limit: int = 2000) -> list[dict]:
        return self.db.list_volanta_flights(limit)

    def volanta_flight(self, flight_id: str) -> dict | None:
        return self.db.get_volanta_flight(flight_id)

    def volanta_status(self) -> dict:
        return {
            "last_sync": self.db.last_volanta_sync(),
            "flown_legs": self.db.flown_legs_count(),
            "enabled": bool(self._settings.get("volanta_enabled")),
        }

    # -- stats -----------------------------------------------------------
    def stats(self) -> StatsOut:
        flights = self.db.all_completed_flights()
        return compute_stats(flights, self.nav, self.db.visited_airports())

    # -- export ----------------------------------------------------------
    def export_track_text(self, flight_id: str, fmt: str) -> tuple[str, str]:
        flight = self.db.get_flight(flight_id)
        if not flight:
            raise ValueError("飞行记录不存在")
        points, _segments = decode_chunks(self.db.list_chunks(flight_id), self.paths)
        start = flight.get("block_off_utc") or utcnow()
        if fmt == "gpx":
            return _gpx(flight, points, start), f"{flight_id}.gpx"
        if fmt == "csv":
            return _csv(points), f"{flight_id}.csv"
        if fmt == "html":
            # 单文件落地报告：内联 CSS/SVG，离线可看（版式对齐探针 report.html）
            from .report_html import build_report_html

            arr = (flight.get("arr_icao") or "").upper() or None
            info = self.nav.airport(arr) if (self.nav is not None and arr) else None
            return build_report_html(
                flight=flight, points=points,
                events=self.db.list_events(flight_id),
                runway=self._flight_runway(flight),
                arr_elev_ft=(info or {}).get("elev_ft"),
            ), f"{flight_id}.html"
        payload = {"flight": flight, "points": points,
                   "events": self.db.list_events(flight_id)}
        return json.dumps(payload, ensure_ascii=False, default=str), f"{flight_id}.json"

    def _flight_runway(self, flight: dict) -> dict | None:
        """记录用的跑道几何（报告里的接地区俯视图）：先按跑道号，再按接地点就近找。"""
        nav = self.nav
        if nav is None:
            return None
        arr = (flight.get("arr_icao") or "").upper()
        ident = (flight.get("runway_ident") or "").strip().upper()
        for runway in nav.runways(arr):
            if ident and (runway.get("name") or "").strip().upper() == ident:
                return runway
        lat, lon = flight.get("touchdown_lat"), flight.get("touchdown_lon")
        if lat is None or lon is None:
            return None
        return nav.find_runway(float(lat), float(lon), 0.0, max_nm=5.0, max_hdg_diff=180.0)

    def export_pln(self, dep: str, arr: str, cruise_fl: int = 350) -> str:
        result = self.generate_route(dep, arr, cruise_fl)
        if not result.route:
            raise ValueError("当前没有可用航路，无法导出 .pln；请使用 SimBrief")
        return build_pln(result, self.nav)

    def export_archive(self) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        target = self.paths.backups / f"AOC-backup-{stamp}.zip"
        db_backup = self.paths.backups / f"aoc-{stamp}.db"
        self.db.backup(db_backup)
        with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(db_backup, "aoc.db")
            zf.writestr("settings.json", json.dumps(self._settings, ensure_ascii=False, indent=2))
            if self.paths.tracks.exists():
                for path in self.paths.tracks.rglob("*"):
                    if path.is_file():
                        zf.write(path, str(path.relative_to(self.paths.home)))
        try:
            db_backup.unlink()
        except OSError:
            pass
        return target

    def import_archive(self, archive_path: str) -> dict:
        src = Path(archive_path)
        if not src.exists():
            raise ValueError("档案文件不存在")
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with zipfile.ZipFile(src) as zf:
                zf.extractall(tmp_path)
            db_file = tmp_path / "aoc.db"
            if not db_file.exists():
                raise ValueError("档案缺少 aoc.db")
            self.db.backup(self.paths.backups / f"pre-import-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.db")
            if self.flights.recorder is not None:
                self.flights.stop(abort=True)
            self._close_nav()
            # 常驻连接下不能直接覆盖 .db 文件：用备份 API 覆盖（其它线程的连接同样生效）
            self.db.restore_from(db_file)
            tracks = tmp_path / "tracks"
            if tracks.exists():
                shutil.rmtree(self.paths.tracks, ignore_errors=True)
                shutil.copytree(tracks, self.paths.tracks)
        self._settings = self._load_settings()
        self.flights = FlightService(
            self.db, self.paths, lambda: self.nav, lambda: self.settings,
            aircraft_type=lambda: self.settings.get("aircraft_type", "A320"),
            callsign=lambda: self.settings.get("callsign", "AOC001"),
            type_matcher=self._match_aircraft_type)
        self.flights.resume()
        self._build_route()
        self.ops = OpsService(self.db, lambda: self.nav, self.catalog)
        self._wire_ops_hooks()
        return {"ok": True, "settings": self._settings}

    # -- online binding & persistent outbox (HY3-P0-06) -------------------
    def online_status(self) -> dict[str, Any]:
        return {
            "binding": self.db.get_online_binding(),
            "pending": self.db.list_outbox(status="PENDING"),
            "items": self.db.list_outbox(limit=50),
        }

    def bind_online_flight(self, data: dict[str, Any]) -> dict[str, Any]:
        server_url = str(data.get("server_url") or "").strip().rstrip("/")
        flight_id = str(data.get("flight_id") or "").strip()
        if not server_url or not flight_id:
            raise ValueError("缺少 server_url 或 flight_id")
        binding = self.db.set_online_binding({**data, "server_url": server_url, "flight_id": flight_id})
        briefing = data.get("briefing")
        if isinstance(briefing, dict) and briefing.get("message_zh"):
            fnum = str(data.get("flight_number") or flight_id)
            dep = str(data.get("dep_icao") or "????")
            arr = str(data.get("arr_icao") or "????")
            self.ops._create_notice(
                kind="DISPATCH_BRIEFING",
                flight_record_id=flight_id,
                airport_icao=arr,
                title=f"{fnum} 签派放行 · {dep}→{arr}",
                body=str(briefing["message_zh"]),
                payload={"briefing": briefing},
            )
        return {"binding": binding}

    def clear_online_binding(self) -> dict[str, Any]:
        return {"cleared": self.db.clear_online_binding()}

    def ack_online_outbox(self, results: list[dict[str, Any]]) -> dict[str, Any]:
        self.db.ack_outbox(results or [])
        return {
            "pending": self.db.list_outbox(status="PENDING"),
            "items": self.db.list_outbox(limit=50),
        }

    def _on_flight_finalized(self, flight: dict[str, Any]) -> None:
        self.ops.on_flight_finalized(flight)
        binding = self.db.get_online_binding()
        if not binding or flight.get("status") != "COMPLETED":
            return
        fid = str(binding["flight_id"])
        server_url = str(binding["server_url"])
        track = self.get_track(flight["id"]) or {}
        pts = track.get("points") or []
        if pts:
            step = max(1, len(pts) // 360)
            compact = [
                {
                    "t": p.get("t"), "lat": p.get("lat"), "lon": p.get("lon"),
                    "alt_ft": p.get("alt_ft"), "gs_kt": p.get("gs_kt"),
                    "vs_fpm": p.get("vs_fpm"), "hdg_true": p.get("hdg_true"),
                }
                for p in pts[::step]
            ]
            if compact[-1] != pts[-1]:
                last = pts[-1]
                compact.append({
                    "t": last.get("t"), "lat": last.get("lat"), "lon": last.get("lon"),
                    "alt_ft": last.get("alt_ft"), "gs_kt": last.get("gs_kt"),
                    "vs_fpm": last.get("vs_fpm"), "hdg_true": last.get("hdg_true"),
                })
            chunks = [{"seq": idx + 1, "points": compact[i:i + 150]}
                      for idx, i in enumerate(range(0, min(len(compact), 450), 150))]
            self.db.enqueue_outbox(
                f"{fid}:TRACK", server_url, fid, "TRACK",
                {"flight_id": fid, "chunks": chunks},
            )
        landing_payload = {
            "flight_id": fid,
            "actual_dep_utc": flight.get("block_off_utc") or flight.get("takeoff_utc") or binding.get("started_at_utc"),
            "actual_arr_utc": flight.get("block_on_utc") or flight.get("landing_utc"),
            "fuel_used_kg": flight.get("fuel_used_kg"),
            "data_gap_seconds": flight.get("data_gap_seconds") or 0,
            "anomaly_flags": flight.get("anomaly_flags") or [],
            "landing": {
                "vs_fpm": flight.get("touchdown_vs_fpm"),
                "g_force": flight.get("touchdown_g"),
                "runway": flight.get("runway_ident"),
            },
        }
        self.db.enqueue_outbox(f"{fid}:LANDING", server_url, fid, "LANDING", landing_payload)
        self.db.clear_online_binding()


def _deep_merge(base: dict, patch: dict) -> dict:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _gpx(flight: dict, points: list[dict], start_iso: str) -> str:
    try:
        start = datetime.fromisoformat(start_iso.replace("Z", "+00:00"))
    except ValueError:
        start = datetime.now(timezone.utc)
    from datetime import timedelta
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="AOC" xmlns="http://www.topografix.com/GPX/1/1">',
        f"  <metadata><name>{flight.get('callsign') or flight['id']}</name></metadata>",
        "  <trk>",
        f"    <name>{flight.get('dep_icao') or '????'} → {flight.get('arr_icao') or '????'}</name>",
        "    <trkseg>",
    ]
    for p in points:
        ts = (start + timedelta(seconds=float(p["t"]))).isoformat(timespec="seconds").replace("+00:00", "Z")
        lines.append(
            f'      <trkpt lat="{float(p["lat"]):.6f}" lon="{float(p["lon"]):.6f}">'
            f"<ele>{float(p.get('alt_ft') or 0) * 0.3048:.1f}</ele><time>{ts}</time></trkpt>")
    lines += ["    </trkseg>", "  </trk>", "</gpx>", ""]
    return "\n".join(lines)


def _csv(points: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["t", "lat", "lon", "alt_ft", "gs_kt", "vs_fpm", "hdg_true", "fuel_kg", "g"])
    for p in points:
        writer.writerow([p.get("t"), p.get("lat"), p.get("lon"), p.get("alt_ft"),
                         p.get("gs_kt"), p.get("vs_fpm"), p.get("hdg_true"),
                         p.get("fuel_kg"), p.get("g")])
    return buf.getvalue()
