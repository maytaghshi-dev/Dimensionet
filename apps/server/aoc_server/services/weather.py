"""0-AI 免费实时气象拉取（NOAA AviationWeather）与 METAR 特殊天气解析。"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

METAR_ENDPOINT = "https://aviationweather.gov/api/data/metar"
CACHE_TTL_SECONDS = 300.0
REQUEST_TIMEOUT_SECONDS = 3.0

_CACHE_LOCK = threading.Lock()
_METAR_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

_WIND_RE = re.compile(r"\b(?:\d{3}|VRB)(\d{2,3})(?:G(\d{2,3}))?KT\b")
_VIS_METERS_RE = re.compile(r"\b(\d{4})\b")
_TS_RE = re.compile(r"\b(?:\+|-|VC)?(?:TS(?:RA|SN|GR|GS|PL)?|SQ)\b")
_CB_RE = re.compile(r"\b(?:FEW|SCT|BKN|OVC)\d{3}(?:CB|TCU)\b")
_ICE_RE = re.compile(r"\b(?:\+|-|VC)?(?:FZRA|FZDZ|FZFG|SN|GS|GR|PL|IC|BLSN)\b")
_FOG_RE = re.compile(r"\b(?:\+|-|VC)?(?:FG|BR|HZ|FU|SA|DU)\b")


def fetch_metars(icaos: list[str], *, enabled: bool = True,
                 timeout: float = REQUEST_TIMEOUT_SECONDS) -> dict[str, dict[str, Any]]:
    """从 NOAA AviationWeather 获取最新 METAR（免密钥，失败静默降级为空字典）。"""
    clean = [c.strip().upper() for c in icaos if c and c.strip()]
    if not enabled or not clean:
        return {}
    now = time.monotonic()
    result: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    with _CACHE_LOCK:
        for code in clean:
            hit = _METAR_CACHE.get(code)
            if hit and (now - hit[0]) < CACHE_TTL_SECONDS:
                result[code] = hit[1]
            else:
                missing.append(code)
    if not missing:
        return result

    qs = urllib.parse.urlencode({"ids": ",".join(dict.fromkeys(missing)), "format": "json"})
    url = f"{METAR_ENDPOINT}?{qs}"
    req = urllib.request.Request(url, headers={"User-Agent": "Dimensionet-AOC/1.0"})
    try:
        # 不走环境变量代理，避免内网/本地代理异常影响服务端请求生命周期
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return result

    if isinstance(payload, list):
        stamp = time.monotonic()
        with _CACHE_LOCK:
            for item in payload:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("icaoId") or "").strip().upper()
                if not code:
                    continue
                raw = str(item.get("rawOb") or "").strip()
                entry = {
                    "icao": code,
                    "raw": raw,
                    "flt_cat": item.get("fltCat"),
                    "temp_c": item.get("temp"),
                    "wdir": item.get("wdir"),
                    "wspd_kt": item.get("wspd"),
                    "wgst_kt": item.get("wgst"),
                }
                _METAR_CACHE[code] = (stamp, entry)
                result[code] = entry
    return result


def analyze_weather_hazards(raw_metar: str | None, icao: str) -> list[dict[str, str]]:
    """纯规则解析 METAR 特殊天气（雷暴、大风阵风、低能见度、结冰/降雪、风切变）。"""
    code = (icao or "").strip().upper()
    raw = (raw_metar or "").strip().upper()
    if not raw or not code:
        return []

    # 剥离站号与发布时间头部（例如 `ZBAA 030900Z ...`），避免 0309 误匹配能见度
    tokens = raw.split()
    body_tokens = tokens[2:] if len(tokens) >= 2 and tokens[1].endswith("Z") else tokens
    # `RMK` 之后常为北美补充备注数值，同样不按主能见度解析
    if "RMK" in body_tokens:
        body_tokens = body_tokens[:body_tokens.index("RMK")]
    body = " ".join(body_tokens)

    hazards: list[dict[str, str]] = []
    if _TS_RE.search(body) or _CB_RE.search(body):
        hazards.append({
            "kind": "THUNDERSTORM",
            "icao": code,
            "summary": f"{code} 附近有雷暴/积雨云活动，注意绕飞与颠簸管理。",
        })

    wind = _WIND_RE.search(body)
    if wind:
        wspd = int(wind.group(1))
        wgst = int(wind.group(2) or 0)
        if wgst >= 22 or wspd >= 20:
            detail = f"{wspd}KT 阵风 {wgst}KT" if wgst else f"{wspd}KT"
            hazards.append({
                "kind": "WIND",
                "icao": code,
                "summary": f"{code} 地面风较强（{detail}），起降请留意侧风修正。",
            })

    if "WS " in f" {body} " or body.startswith("WS "):
        hazards.append({
            "kind": "WINDSHEAR",
            "icao": code,
            "summary": f"{code} 通报低空风切变，进近/复飞预留能量余量。",
        })

    low_vis = False
    if "FG" in body or "FZFG" in body or "BLSN" in body:
        low_vis = True
    else:
        for m in _VIS_METERS_RE.finditer(body):
            # 跳过跑道视程 Rxx/xxxx 里的后段，只查独立 4 位能见度组
            start = m.start()
            if start > 0 and body[start - 1] in {"/", "R"}:
                continue
            val = int(m.group(1))
            if val < 3000:
                low_vis = True
                break
        if not low_vis and re.search(r"\b(?:1/4|1/2|3/4|1|1\s+1/2)SM\b", body):
            low_vis = True
    if low_vis:
        hazards.append({
            "kind": "LOW_VIS",
            "icao": code,
            "summary": f"{code} 能见度偏低或有雾霾/低视程，关注盲降最低标准与滑行指引。",
        })
    elif _FOG_RE.search(body):
        hazards.append({
            "kind": "HAZE_MIST",
            "icao": code,
            "summary": f"{code} 报出轻雾/烟霾（BR/HZ），近地层可能出现斜视能见度下降。",
        })

    if _ICE_RE.search(body):
        hazards.append({
            "kind": "ICING_SNOW",
            "icao": code,
            "summary": f"{code} 存在降雪/冻雨或结冰降水特征，按需开启防冰并检查道面刹车。",
        })

    return hazards
