"""0-AI 趣味 AOC 签派简报生成（时间对比 + METAR 特殊天气 + 目的地美食与航路景点）。"""
from __future__ import annotations

import copy
import hashlib
import math
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from ..models import Aircraft, Airport, Company, FlightInstance
from . import store
from .briefing_data import DEFAULT_BRIEFING_CATALOG
from .weather import analyze_weather_hazards, fetch_metars

_EARTH_RADIUS_NM = 3440.065


def validate_briefing_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("briefing payload 必须是对象")
    tips_raw = payload.get("airport_tips") or {}
    pois_raw = payload.get("route_pois") or []
    if not isinstance(tips_raw, dict):
        raise ValueError("airport_tips 必须是字典（ICAO -> {city, foods, tips}）")
    if not isinstance(pois_raw, list):
        raise ValueError("route_pois 必须是数组")

    clean_tips: dict[str, dict[str, Any]] = {}
    for code, item in tips_raw.items():
        icao = str(code or "").strip().upper()
        if not icao or not isinstance(item, dict):
            continue
        clean_tips[icao] = {
            "city": str(item.get("city") or icao).strip()[:60],
            "foods": [str(x).strip()[:60] for x in (item.get("foods") or []) if str(x).strip()][:8],
            "tips": [str(x).strip()[:240] for x in (item.get("tips") or []) if str(x).strip()][:8],
        }

    clean_pois: list[dict[str, Any]] = []
    for item in pois_raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()[:80]
        if not name:
            continue
        lat = float(item["lat"])
        lon = float(item["lon"])
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise ValueError(f"景点 {name} 经纬度越界")
        clean_pois.append({
            "name": name,
            "lat": round(lat, 4),
            "lon": round(lon, 4),
            "note": str(item.get("note") or "").strip()[:240],
        })
    return {"airport_tips": clean_tips, "route_pois": clean_pois}


def merge_catalog(overrides: dict[str, Any] | None) -> dict[str, Any]:
    merged_tips = copy.deepcopy(DEFAULT_BRIEFING_CATALOG["airport_tips"])
    base_pois = copy.deepcopy(DEFAULT_BRIEFING_CATALOG["route_pois"])
    if isinstance(overrides, dict):
        for code, entry in (overrides.get("airport_tips") or {}).items():
            icao = str(code or "").strip().upper()
            if icao and isinstance(entry, dict):
                merged_tips[icao] = copy.deepcopy(entry)
        custom_pois = overrides.get("route_pois") or []
        if isinstance(custom_pois, list) and custom_pois:
            by_name = {str(p["name"]): p for p in base_pois}
            for poi in custom_pois:
                if isinstance(poi, dict) and poi.get("name"):
                    by_name[str(poi["name"])] = copy.deepcopy(poi)
            base_pois = list(by_name.values())
    return {"airport_tips": merged_tips, "route_pois": base_pois}


def effective_catalog(db: Session, company_id: str) -> dict[str, Any]:
    _, overrides = store.setting_payload(db, company_id, store.BRIEFING)
    return merge_catalog(overrides)


def _bearing_rad(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dlon = lon2 - lon1
    y = math.sin(dlon) * math.cos(lat2)
    x = math.cos(lat1) * math.sin(lat2) - math.sin(lat1) * math.cos(lat2) * math.cos(dlon)
    return math.atan2(y, x)


def _angular_dist(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2.0) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
    return 2.0 * math.asin(min(1.0, math.sqrt(max(0.0, a))))


def find_enroute_pois(dep_lat: float, dep_lon: float, arr_lat: float, arr_lon: float,
                      pois: list[dict[str, Any]], *, corridor_nm: float = 85.0,
                      limit: int = 2) -> list[dict[str, Any]]:
    """按大圆航线横向偏差与沿程占比挑出沿途景点（不含纯随机胡编）。"""
    lat1, lon1 = math.radians(dep_lat), math.radians(dep_lon)
    lat2, lon2 = math.radians(arr_lat), math.radians(arr_lon)
    total_ang = _angular_dist(lat1, lon1, lat2, lon2)
    if total_ang <= 1e-4:
        return []
    brg_ab = _bearing_rad(lat1, lon1, lat2, lon2)
    matches: list[dict[str, Any]] = []
    for poi in pois:
        try:
            plat = math.radians(float(poi["lat"]))
            plon = math.radians(float(poi["lon"]))
        except (KeyError, TypeError, ValueError):
            continue
        ang_ap = _angular_dist(lat1, lon1, plat, plon)
        brg_ap = _bearing_rad(lat1, lon1, plat, plon)
        sin_xt = math.sin(ang_ap) * math.sin(brg_ap - brg_ab)
        xt_rad = math.asin(max(-1.0, min(1.0, sin_xt)))
        xt_nm = abs(xt_rad) * _EARTH_RADIUS_NM
        if xt_nm > corridor_nm:
            continue
        cos_xt = max(1e-6, math.cos(xt_rad))
        along_rad = math.acos(max(-1.0, min(1.0, math.cos(ang_ap) / cos_xt)))
        # 检查是否位于起飞点正向（夹角小于 90°）
        if math.cos(brg_ap - brg_ab) < 0:
            continue
        progress = along_rad / total_ang
        if not (0.06 <= progress <= 0.94):
            continue
        side = "右侧" if sin_xt >= 0 else "左侧"
        matches.append({
            "name": str(poi["name"]),
            "note": str(poi.get("note") or ""),
            "side": side,
            "offset_nm": round(xt_nm, 1),
            "progress_pct": round(progress * 100),
        })
    matches.sort(key=lambda item: (item["offset_nm"], item["progress_pct"]))
    selected = matches[:max(1, limit)]
    selected.sort(key=lambda item: item["progress_pct"])
    return selected


def _pick_deterministic(items: list[str], seed: str, count: int) -> list[str]:
    if not items:
        return []
    digest = int.from_bytes(hashlib.sha256(seed.encode("utf-8")).digest()[:4], "big")
    out: list[str] = []
    for offset in range(min(count, len(items))):
        out.append(items[(digest + offset) % len(items)])
    return out


def _punctuality_text(delay_minutes: int) -> str:
    if abs(delay_minutes) <= 5:
        return "准点撤轮挡"
    if delay_minutes < 0:
        return f"提前 {abs(delay_minutes)} 分钟撤轮挡"
    return f"晚点 {delay_minutes} 分钟撤轮挡"


def _airport_coords(db: Session, icao: str) -> tuple[float, float] | None:
    row = db.get(Airport, icao.upper())
    if row:
        return float(row.lat), float(row.lon)
    # 延迟导入避免循环依赖
    from .ops import AIRPORTS

    for ident, _, lat, lon, *_ in AIRPORTS:
        if ident == icao.upper():
            return float(lat), float(lon)
    return None


def build_dispatch_briefing(
    db: Session,
    company: Company,
    flight: FlightInstance,
    aircraft: Aircraft | None,
    *,
    actual_off_block_utc: datetime,
    fetch_weather: bool = True,
) -> dict[str, Any]:
    """构建 0-AI 趣味签派简报（时间 + 气象 + 目的地美食/Tips + 航路景点）。"""
    eobt = flight.scheduled_dep_utc
    delay_minutes = round((actual_off_block_utc - eobt).total_seconds() / 60.0)
    punctuality = _punctuality_text(delay_minutes)
    block_minutes = max(15, int(round(flight.block_minutes or 60)))
    eta = actual_off_block_utc + timedelta(minutes=block_minutes)

    metars = fetch_metars([flight.dep_icao, flight.arr_icao], enabled=fetch_weather)
    hazards: list[dict[str, str]] = []
    for code in dict.fromkeys([flight.dep_icao, flight.arr_icao]):
        raw = (metars.get(code) or {}).get("raw")
        hazards.extend(analyze_weather_hazards(raw, code))

    catalog = effective_catalog(db, company.id)
    arr_entry = (catalog.get("airport_tips") or {}).get(flight.arr_icao.upper()) or {}
    city = str(arr_entry.get("city") or flight.arr_icao)
    foods = _pick_deterministic(list(arr_entry.get("foods") or []), f"{flight.id}:food", 2)
    tips = _pick_deterministic(list(arr_entry.get("tips") or []), f"{flight.id}:tip", 2)

    dep_xy = _airport_coords(db, flight.dep_icao)
    arr_xy = _airport_coords(db, flight.arr_icao)
    enroute_pois: list[dict[str, Any]] = []
    if dep_xy and arr_xy:
        enroute_pois = find_enroute_pois(
            dep_xy[0], dep_xy[1], arr_xy[0], arr_xy[1],
            list(catalog.get("route_pois") or []),
            corridor_nm=85.0, limit=2,
        )

    eobt_hm = eobt.strftime("%H:%MZ")
    aobt_hm = actual_off_block_utc.strftime("%H:%MZ")
    eta_hm = eta.strftime("%H:%MZ")
    reg = aircraft.registration if aircraft else "UNASSIGNED"

    lines = [
        f"[{company.icao} AOC 签派放行] {flight.flight_number} ({reg}) {flight.dep_icao} → {flight.arr_icao}",
        f"计划撤轮挡 {eobt_hm} ｜ 实际开始 {aobt_hm}（{punctuality}）｜ 预计到达 {eta_hm}（约 {block_minutes} 分钟）",
    ]
    if hazards:
        lines.append("特殊天气：" + "；".join(h["summary"] for h in hazards[:3]))
    elif metars:
        lines.append("特殊天气：起降机场实况平稳，暂无雷暴/大风/低能见度告警。")
    else:
        lines.append("特殊天气：暂未获取到实时 METAR，请在进近前关注 ATIS。")

    if enroute_pois:
        poi_txt = "；".join(
            f"航程约 {p['progress_pct']}% 处{p['side']}约 {p['offset_nm']}nm 可看【{p['name']}】({p['note']})"
            for p in enroute_pois
        )
        lines.append("沿途风景：" + poi_txt)
    if foods:
        lines.append(f"{city}补给推荐：" + "、".join(foods))
    if tips:
        lines.append("签派贴士：" + tips[0])

    hazard_tags = ",".join(dict.fromkeys(h["kind"] for h in hazards)) or "WX_OK"
    poi_tag = enroute_pois[0]["name"] if enroute_pois else "ENROUTE"
    acars_telex = (
        f"AOC REL {flight.flight_number} {flight.dep_icao}-{flight.arr_icao} "
        f"EOBT {eobt_hm} AOBT {aobt_hm} ETA {eta_hm} {hazard_tags} {poi_tag}"
    )[:220].upper()

    return {
        "flight_id": flight.id,
        "flight_number": flight.flight_number,
        "dep_icao": flight.dep_icao,
        "arr_icao": flight.arr_icao,
        "aircraft_reg": aircraft.registration if aircraft else None,
        "eobt_utc": store.iso(eobt),
        "aobt_utc": store.iso(actual_off_block_utc),
        "delay_minutes": delay_minutes,
        "punctuality": punctuality,
        "sta_utc": store.iso(flight.scheduled_arr_utc),
        "eta_utc": store.iso(eta),
        "block_minutes": block_minutes,
        "weather": {
            "dep_metar": (metars.get(flight.dep_icao) or {}).get("raw"),
            "arr_metar": (metars.get(flight.arr_icao) or {}).get("raw"),
            "hazards": hazards,
        },
        "destination": {
            "icao": flight.arr_icao,
            "city": city,
            "foods": foods,
            "tips": tips,
        },
        "enroute_pois": enroute_pois,
        "message_zh": "\n".join(lines),
        "acars_telex": acars_telex,
        "generated_at": store.iso(actual_off_block_utc),
    }
