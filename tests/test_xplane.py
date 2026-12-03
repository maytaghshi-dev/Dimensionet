"""X-Plane 11/12 UDP RREF 原生跨平台采集测试（含 loopback UDP 回环闭环）。"""
from __future__ import annotations

import asyncio
import socket
import struct
import time

from aoc_core.xplane import (
    RREF_PACKET_BYTES,
    XPLANE_DATAREFS,
    XPlaneClient,
    build_rref_request,
    parse_rref_packet,
)


def _encode_rref_reply(values: dict[str, float]) -> bytes:
    buf = bytearray(b"RREF,")
    for idx, (key, _) in enumerate(XPLANE_DATAREFS):
        if key in values:
            buf += struct.pack("<if", idx, float(values[key]))
    return bytes(buf)


def test_rref_packet_encode_and_decode() -> None:
    pkt = build_rref_request(2, 5, "sim/flightmodel/position/elevation")
    assert len(pkt) == RREF_PACKET_BYTES
    assert pkt.startswith(b"RREF\x00")
    freq, idx = struct.unpack_from("<ii", pkt, 5)
    assert (freq, idx) == (2, 5)
    assert pkt[13:].startswith(b"sim/flightmodel/position/elevation\x00")

    reply = _encode_rref_reply({"lat": 40.08, "lon": 116.58, "gs_mps": 100.0})
    decoded = dict(parse_rref_packet(reply))
    assert abs(decoded[0] - 40.08) < 1e-4
    assert abs(decoded[1] - 116.58) < 1e-4
    assert abs(decoded[4] - 100.0) < 1e-4
    assert parse_rref_packet(b"BAD") == []


def test_xplane_client_udp_loopback_and_recording() -> None:
    async def run() -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        server.settimeout(1.0)
        port = int(server.getsockname()[1])

        client = XPlaneClient("127.0.0.1", port, auto_start=True, auto_start_mode="engine")
        try:
            client.start()
            # 收到至少一条 RREF 订阅包，并记录客户端 UDP 地址
            pkt, peer = server.recvfrom(1024)
            assert len(pkt) == RREF_PACKET_BYTES

            # 第 1 帧：地面开车，触发 pushback ZFW 并满足 engine 自动开录（需连续 >= 1s）
            ground_frame = _encode_rref_reply({
                "lat": 40.0801, "lon": 116.5846, "elev_m": 35.0, "agl_m": 0.0,
                "gs_mps": 2.0, "ias_kt": 4.0, "vs_fpm": 0.0, "hdg_true": 180.0,
                "g": 1.0, "on_ground": 1.0, "paused": 0.0, "sim_rate": 1.0,
                "fuel_kg": 8000.0, "total_kg": 62000.0, "eng0": 1.0, "eng1": 1.0,
            })
            server.sendto(ground_frame, peer)
            time.sleep(1.05)
            server.sendto(ground_frame, peer)

            # 第 2 帧：离地，触发 takeoff 事件并校验米->英尺、m/s->kt 换算
            airborne_frame = _encode_rref_reply({
                "lat": 39.95, "lon": 116.60, "elev_m": 1000.0, "agl_m": 965.0,
                "gs_mps": 100.0, "ias_kt": 210.0, "vs_fpm": 1800.0, "hdg_true": 175.0,
                "g": 1.15, "on_ground": 0.0, "paused": 0.0, "sim_rate": 1.0,
                "fuel_kg": 7800.0, "total_kg": 61800.0, "eng0": 1.0, "eng1": 1.0,
            })
            time.sleep(0.05)
            server.sendto(airborne_frame, peer)
            time.sleep(0.15)

            st = await client.status()
            assert st["source"] == "xplane"
            assert st["sim_connected"] is True
            assert st["recording"] is True
            assert st["zfw_at_pushback"] == 54000.0
            assert 190.0 < st["gs_kt"] < 200.0
            assert 3250.0 < st["alt_ft"] < 3320.0

            samples = await client.samples(-1)
            events = await client.events(-1)
            assert len(samples) >= 2
            assert any(e["type"] == "takeoff" for e in events)
        finally:
            await client.aclose()
            server.close()

    asyncio.run(run())


def test_personal_service_switches_to_xplane_source(app_client) -> None:
    res = app_client.put("/local/settings", json={
        "sim_source": "xplane", "xplane_host": "127.0.0.1", "xplane_port": 49011,
    })
    assert res.status_code == 200
    service = app_client.app.state.service
    from aoc_core.xplane import XPlaneClient
    assert isinstance(service._simlink_client, XPlaneClient)

    # 切回 simconnect 时关闭并卸载 XPlaneClient
    app_client.put("/local/settings", json={"sim_source": "simconnect"})
    assert service._xplane_client is None
