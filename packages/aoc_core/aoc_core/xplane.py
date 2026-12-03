"""X-Plane 11/12 跨平台原生 UDP RREF 遥测采集器（仅标准库，不依赖 .NET / FSUIPC）。

实现 X-Plane 标准 RREF 订阅协议（默认 127.0.0.1:49000），并向上层
`PersonalService.poll_simlink_once()` 暴露与 `SimLinkClient` 完全一致的异步接口。
"""
from __future__ import annotations

import logging
import socket
import struct
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("aoc-core.xplane")

MPS_TO_KT = 1.9438444924406
METERS_TO_FT = 3.2808398950131
RREF_PACKET_BYTES = 413

# 仅订阅公开标准 X-Plane 11/12 DataRefs，不做机模私有逆向
XPLANE_DATAREFS: tuple[tuple[str, str], ...] = (
    ("lat", "sim/flightmodel/position/latitude"),
    ("lon", "sim/flightmodel/position/longitude"),
    ("elev_m", "sim/flightmodel/position/elevation"),
    ("agl_m", "sim/flightmodel/position/y_agl"),
    ("gs_mps", "sim/flightmodel/position/groundspeed"),
    ("ias_kt", "sim/flightmodel/position/indicated_airspeed"),
    ("vs_fpm", "sim/flightmodel/position/vh_ind_fpm"),
    ("hdg_true", "sim/flightmodel/position/true_psi"),
    ("pitch_deg", "sim/flightmodel/position/theta"),
    ("bank_deg", "sim/flightmodel/position/phi"),
    ("g", "sim/flightmodel/forces/g_nrml"),
    ("on_ground", "sim/flightmodel/failures/onground_any"),
    ("paused", "sim/time/paused"),
    ("sim_rate", "sim/time/sim_speed"),
    ("fuel_kg", "sim/flightmodel/weight/m_fuel_total"),
    ("total_kg", "sim/flightmodel/weight/m_total"),
    ("parking_brake", "sim/cockpit2/controls/parking_brake_ratio"),
    ("eng0", "sim/flightmodel/engine/ENGN_running[0]"),
    ("eng1", "sim/flightmodel/engine/ENGN_running[1]"),
    ("gear", "sim/flightmodel2/gear/deploy_ratio[0]"),
    ("flaps", "sim/flightmodel2/controls/flap_handle_deploy_ratio"),
)

_IDX_TO_KEY = {idx: key for idx, (key, _) in enumerate(XPLANE_DATAREFS)}


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def build_rref_request(freq_hz: int, index: int, dataref: str) -> bytes:
    """构造 X-Plane UDP RREF 订阅/退订包（413 字节：`RREF\\x00` + int32 freq + int32 idx + 400B path）。"""
    path = dataref.encode("ascii")[:399].ljust(400, b"\x00")
    return b"RREF\x00" + struct.pack("<ii", int(freq_hz), int(index)) + path


def parse_rref_packet(packet: bytes) -> list[tuple[int, float]]:
    """解析 X-Plane UDP RREF 回包（`RREF,` + N × `<if` 8 字节记录）。"""
    if len(packet) < 13 or not packet.startswith(b"RREF"):
        return []
    out: list[tuple[int, float]] = []
    offset = 5
    while offset + 8 <= len(packet):
        idx, value = struct.unpack_from("<if", packet, offset)
        out.append((idx, float(value)))
        offset += 8
    return out


class XPlaneClient:
    """跨平台（Windows/macOS/Linux）X-Plane 11/12 UDP RREF 客户端，兼容 `SimLinkClient` 接口。"""

    def __init__(self, host: str = "127.0.0.1", port: int = 49000, *,
                 sample_hz: float = 1.0, auto_start: bool = True,
                 auto_start_mode: str = "engine"):
        self.host = (host or "127.0.0.1").strip()
        self.port = int(port or 49000)
        self._sample_hz = max(1, min(10, int(round(sample_hz or 1))))
        self._auto_start = auto_start
        self._auto_start_mode = auto_start_mode
        self._auto_stop_hold_s = 60.0

        self._lock = threading.Lock()
        self._raw: dict[str, float] = {}
        self._samples: deque[dict[str, Any]] = deque(maxlen=4000)
        self._events: deque[dict[str, Any]] = deque(maxlen=500)
        self._seq = -1
        self._evt_seq = -1
        self._last_rx = 0.0
        self._last_subscribe = 0.0
        self._last_error: str | None = None

        self._recording = False
        self._recording_id: str | None = None
        self._recording_started_at: str | None = None
        self._recording_started_mono = 0.0
        self._was_on_ground = True
        self._engine_cond_since: float | None = None
        self._engine_seconds = 0.0
        self._flight_seconds = 0.0
        self._last_tick_mono = time.monotonic()
        self._pushback_sent = False
        self._zfw_at_pushback: float | None = None
        self._fuel_at_pushback: float | None = None
        self._pushback_source: str | None = None

        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("0.0.0.0", 0))
        sock.settimeout(0.25)
        self._sock = sock
        self._subscribe(self._sample_hz)
        self._thread = threading.Thread(target=self._rx_loop, name="aoc-xplane-udp", daemon=True)
        self._thread.start()

    @property
    def local_port(self) -> int | None:
        return int(self._sock.getsockname()[1]) if self._sock else None

    def _subscribe(self, freq_hz: int) -> None:
        sock = self._sock
        if sock is None:
            return
        self._last_subscribe = time.monotonic()
        for idx, (_, dataref) in enumerate(XPLANE_DATAREFS):
            try:
                sock.sendto(build_rref_request(freq_hz, idx, dataref), (self.host, self.port))
            except OSError as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"

    def _rx_loop(self) -> None:
        while not self._stop.is_set():
            sock = self._sock
            if sock is None:
                break
            now = time.monotonic()
            # 无帧超过 5s 且距上次订阅超过 10s 时重发 RREF（支持先开客户端后开 X-Plane）
            if (now - self._last_rx) > 5.0 and (now - self._last_subscribe) >= 10.0:
                self._subscribe(self._sample_hz)
            try:
                data, _ = sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            pairs = parse_rref_packet(data)
            if pairs:
                self._ingest_pairs(pairs)

    def _build_sample_locked(self, now: float) -> dict[str, Any] | None:
        lat = self._raw.get("lat")
        lon = self._raw.get("lon")
        if lat is None or lon is None or not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return None
        alt_ft = self._raw.get("elev_m", 0.0) * METERS_TO_FT
        agl_ft = self._raw.get("agl_m", 0.0) * METERS_TO_FT
        gs_kt = self._raw.get("gs_mps", 0.0) * MPS_TO_KT
        on_ground = self._raw.get("on_ground", 1.0) >= 0.5
        paused = self._raw.get("paused", 0.0) >= 0.5
        sim_rate = max(0.0, self._raw.get("sim_rate", 1.0))
        fuel_kg = max(0.0, self._raw.get("fuel_kg", 0.0))
        total_kg = max(0.0, self._raw.get("total_kg", 0.0))
        parking_brake = self._raw.get("parking_brake", 0.0) >= 0.5
        eng_running = (self._raw.get("eng0", 0.0) >= 0.5) or (self._raw.get("eng1", 0.0) >= 0.5)
        t_offset = round(max(0.0, now - self._recording_started_mono), 2) if self._recording else 0.0
        return {
            "t": t_offset,
            "lat": round(lat, 6),
            "lon": round(lon, 6),
            "alt_ft": round(alt_ft, 1),
            "agl_ft": round(agl_ft, 1),
            "gs_kt": round(gs_kt, 1),
            "ias_kt": round(self._raw.get("ias_kt", 0.0), 1),
            "vs_fpm": round(self._raw.get("vs_fpm", 0.0), 1),
            "hdg_true": round(self._raw.get("hdg_true", 0.0) % 360.0, 1),
            "pitch_deg": round(self._raw.get("pitch_deg", 0.0), 2),
            "bank_deg": round(self._raw.get("bank_deg", 0.0), 2),
            "fuel_kg": round(fuel_kg, 1),
            "total_kg": round(total_kg, 1),
            "g": round(self._raw.get("g", 1.0), 3),
            "on_ground": on_ground,
            "paused": paused,
            "sim_rate": round(sim_rate, 2) if sim_rate > 0 else 1.0,
            "gear": round(self._raw.get("gear", 1.0 if on_ground else 0.0), 2),
            "flaps": round(self._raw.get("flaps", 0.0), 2),
            "parking_brake": parking_brake,
            "eng_running": eng_running,
        }

    def _emit_event_locked(self, kind: str, payload: dict[str, Any] | None = None) -> None:
        self._evt_seq += 1
        t_ms = int(round(max(0.0, time.monotonic() - self._recording_started_mono) * 1000))
        self._events.append({
            "seq": self._evt_seq,
            "type": kind,
            "t_offset_ms": t_ms,
            "payload": payload or {},
        })

    def _begin_recording_locked(self, now: float) -> None:
        if self._recording:
            return
        self._recording = True
        self._recording_id = str(uuid.uuid4())
        self._recording_started_at = _iso_now()
        self._recording_started_mono = now
        self._samples.clear()
        self._events.clear()
        self._seq = -1
        self._evt_seq = -1
        self._engine_seconds = 0.0
        self._flight_seconds = 0.0
        self._pushback_sent = False
        self._zfw_at_pushback = None
        self._fuel_at_pushback = None
        self._pushback_source = None

    def _ingest_pairs(self, pairs: list[tuple[int, float]]) -> None:
        now = time.monotonic()
        with self._lock:
            for idx, value in pairs:
                key = _IDX_TO_KEY.get(idx)
                if key:
                    self._raw[key] = value
            self._last_rx = now
            self._last_error = None
            sample = self._build_sample_locked(now)
            if sample is None:
                return

            dt = max(0.0, min(5.0, now - self._last_tick_mono))
            self._last_tick_mono = now
            if not sample["paused"]:
                if sample["eng_running"]:
                    self._engine_seconds += dt
                if not sample["on_ground"]:
                    self._flight_seconds += dt

            # 自动开录判定（engine / taxi / takeoff）
            if not self._recording and self._auto_start:
                if self._auto_start_mode == "takeoff":
                    trigger = (not sample["on_ground"]) and sample["agl_ft"] >= 50.0 and sample["gs_kt"] >= 40.0
                elif self._auto_start_mode == "taxi":
                    trigger = sample["on_ground"] and sample["gs_kt"] >= 3.0
                else:
                    trigger = sample["eng_running"] or (sample["on_ground"] and sample["gs_kt"] >= 3.0)
                if trigger:
                    if self._engine_cond_since is None:
                        self._engine_cond_since = now
                    elif (now - self._engine_cond_since) >= 1.0:
                        self._begin_recording_locked(now)
                        sample["t"] = 0.0
                else:
                    self._engine_cond_since = None

            if not self._pushback_sent and (sample["eng_running"] or (sample["on_ground"] and sample["gs_kt"] >= 2.0)):
                total_kg = float(sample.get("total_kg") or 0.0)
                fuel_kg = float(sample.get("fuel_kg") or 0.0)
                if total_kg > fuel_kg > 0:
                    self._zfw_at_pushback = round(total_kg - fuel_kg, 1)
                    self._fuel_at_pushback = round(fuel_kg, 1)
                    self._pushback_source = "engine" if sample["eng_running"] else "gs"
                    self._pushback_sent = True

            if self._recording:
                self._seq += 1
                stored = {**sample, "seq": self._seq}
                self._samples.append(stored)
                on_ground = bool(sample["on_ground"])
                if self._was_on_ground and not on_ground:
                    self._emit_event_locked("takeoff", {"agl_ft": sample["agl_ft"], "gs_kt": sample["gs_kt"]})
                elif not self._was_on_ground and on_ground:
                    self._emit_event_locked("landing", {"vs_fpm": sample["vs_fpm"], "g": sample["g"]})
                self._was_on_ground = on_ground
            else:
                self._was_on_ground = bool(sample["on_ground"])

    async def status(self) -> dict[str, Any]:
        self.start()
        with self._lock:
            now = time.monotonic()
            connected = self._last_rx > 0 and (now - self._last_rx) < 5.0
            latest = self._build_sample_locked(now)
            out: dict[str, Any] = {
                "sim_connected": connected,
                "source": "xplane",
                "version": "xplane-udp-rref",
                "last_connect_error": None if connected else (self._last_error or "等待 X-Plane UDP RREF 遥测帧"),
                "recording": self._recording,
                "recording_id": self._recording_id,
                "recording_started_at": self._recording_started_at,
                "engine_seconds": int(self._engine_seconds),
                "flight_seconds": int(self._flight_seconds),
                "engine_estimated": False,
                "zfw_at_pushback": self._zfw_at_pushback,
                "fuel_at_pushback": self._fuel_at_pushback,
                "pushback_source": self._pushback_source,
            }
            if latest:
                out.update(latest)
            return out

    async def latest_sample(self) -> dict[str, Any] | None:
        self.start()
        with self._lock:
            if self._samples:
                return dict(self._samples[-1])
            return self._build_sample_locked(time.monotonic())

    async def samples(self, since: int = -1, limit: int = 3000) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(s) for s in self._samples if int(s["seq"]) > since][:limit]

    async def events(self, since: int = -1, limit: int = 500) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._events if int(e["seq"]) > since][:limit]

    async def command(self, action: str, **kwargs: Any) -> dict[str, Any]:
        self.start()
        act = (action or "").strip().lower()
        with self._lock:
            if act == "start_recording":
                self._begin_recording_locked(time.monotonic())
            elif act == "stop_recording":
                self._recording = False
                self._recording_id = None
                self._recording_started_at = None
                self._engine_cond_since = None
            elif act == "set_auto_start":
                self._auto_start = bool(kwargs.get("enabled", True))
            elif act == "set_auto_start_mode":
                mode = str(kwargs.get("mode") or "engine").lower()
                if mode in {"engine", "taxi", "takeoff"}:
                    self._auto_start_mode = mode
            elif act == "set_auto_stop_hold":
                self._auto_stop_hold_s = float(kwargs.get("seconds") or 60.0)
            elif act == "set_rate":
                self._sample_hz = max(1, min(10, int(round(float(kwargs.get("hz") or 1.0)))))
                self._subscribe(self._sample_hz)
        return await self.status()

    async def aclose(self) -> None:
        self._stop.set()
        if self._sock is not None:
            self._subscribe(0)
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
