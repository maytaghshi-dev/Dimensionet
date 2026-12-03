"""统一积分总账：`1.5 * QAR * ln(1 + h)` + 跨客户端防双吃去重与冲销。"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import utcnow
from ..models import AppUser, Company, PilotExternalLink, PilotScoreEntry
from . import store

# 固定来源优先级（数字越小优先级越高；严禁「双报取高分」）
SOURCE_PRIORITY: dict[str, int] = {
    "SOC": 1,
    "DIMENSIONET": 2,
}
RULE_VERSION = "soc-v1"
DEFAULT_MIN_HOURS = 0.25
DEFAULT_MAX_HOURS = 18.0
DEFAULT_DAILY_CAP = 1500.0
DEFAULT_OVERLAP_MARGIN_MINUTES = 15


def compute_soc_points(
    qar_score: float,
    flight_hours: float,
    *,
    min_hours: float = DEFAULT_MIN_HOURS,
    max_hours: float = DEFAULT_MAX_HOURS,
) -> float:
    """统一积分公式：1.5 * QAR * ln(1 + 飞行小时数)，附带最小时长防刷门槛。"""
    hours = float(flight_hours or 0.0)
    qar = float(qar_score or 0.0)
    if hours < min_hours or qar <= 0.0:
        return 0.0
    clamped_qar = max(0.0, min(100.0, qar))
    clamped_hours = min(hours, max_hours)
    return round(1.5 * clamped_qar * math.log(1.0 + clamped_hours), 2)


def estimate_qar_from_flight(landing_json: dict[str, Any] | None, factor: float = 1.0) -> float:
    """将 Dimensionet 标准遥测与审核系数换算为 0–100 QAR 评分。"""
    score = 100.0
    landing = landing_json or {}
    try:
        vs = abs(float(landing.get("vs_fpm") or 0.0))
        if vs > 300.0:
            score -= min(30.0, (vs - 300.0) * 0.05)
    except (TypeError, ValueError):
        pass
    try:
        g = float(landing.get("g_force") or 1.0)
        if g > 1.7:
            score -= min(25.0, (g - 1.7) * 30.0)
    except (TypeError, ValueError):
        pass
    clamped_factor = max(0.0, min(1.0, float(factor or 0.0)))
    return round(max(0.0, min(100.0, score)) * clamped_factor, 1)


def score_entry_dict(row: PilotScoreEntry) -> dict[str, Any]:
    return {
        "id": row.id,
        "user_id": row.user_id,
        "source": row.source,
        "external_flight_id": row.external_flight_id,
        "flight_id": row.flight_id,
        "aircraft_reg": row.aircraft_reg,
        "dep_icao": row.dep_icao,
        "arr_icao": row.arr_icao,
        "actual_dep_utc": store.iso(row.actual_dep_utc),
        "actual_arr_utc": store.iso(row.actual_arr_utc),
        "flight_hours": row.flight_hours,
        "qar_score": row.qar_score,
        "points": row.points,
        "rule_version": row.rule_version,
        "status": row.status,
        "suppressed_by_id": row.suppressed_by_id,
        "reason": row.reason,
        "created_at": store.iso(row.created_at),
    }


def _day_net_points(db: Session, company_id: str, user_id: str, ref_utc: datetime) -> float:
    day_start = ref_utc.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    total = db.scalar(
        select(func.coalesce(func.sum(PilotScoreEntry.points), 0.0)).where(
            PilotScoreEntry.company_id == company_id,
            PilotScoreEntry.user_id == user_id,
            PilotScoreEntry.status.in_(["POSTED", "REVERSED"]),
            PilotScoreEntry.actual_arr_utc >= day_start,
            PilotScoreEntry.actual_arr_utc < day_end,
        )
    )
    return float(total or 0.0)


def record_flight_points(
    db: Session,
    company: Company,
    user: AppUser,
    *,
    source: str,
    external_flight_id: str,
    dep_icao: str,
    arr_icao: str,
    actual_dep_utc: datetime,
    actual_arr_utc: datetime,
    flight_hours: float,
    qar_score: float,
    aircraft_reg: str | None = None,
    flight_id: str | None = None,
    daily_cap: float = DEFAULT_DAILY_CAP,
    overlap_margin_minutes: int = DEFAULT_OVERLAP_MARGIN_MINUTES,
) -> dict[str, Any]:
    """幂等记分 + 跨客户端时段重叠去重/高优先级冲销（防双吃）。"""
    src = source.strip().upper()
    existing_same = db.scalar(
        select(PilotScoreEntry).where(
            PilotScoreEntry.company_id == company.id,
            PilotScoreEntry.source == src,
            PilotScoreEntry.external_flight_id == external_flight_id,
        )
    )
    if existing_same:
        return {"entry": score_entry_dict(existing_same), "idempotent": True, "reversed": 0}

    margin = timedelta(minutes=overlap_margin_minutes)
    overlaps = db.scalars(
        select(PilotScoreEntry).where(
            PilotScoreEntry.company_id == company.id,
            PilotScoreEntry.user_id == user.id,
            PilotScoreEntry.status == "POSTED",
            PilotScoreEntry.actual_dep_utc <= actual_arr_utc + margin,
            PilotScoreEntry.actual_arr_utc >= actual_dep_utc - margin,
        ).with_for_update()
    ).all()

    new_prio = SOURCE_PRIORITY.get(src, 99)
    blocker = next(
        (item for item in overlaps if SOURCE_PRIORITY.get(item.source, 99) <= new_prio),
        None,
    )
    if blocker is not None:
        suppressed = PilotScoreEntry(
            company_id=company.id,
            user_id=user.id,
            source=src,
            external_flight_id=external_flight_id,
            flight_id=flight_id,
            aircraft_reg=aircraft_reg,
            dep_icao=dep_icao.upper(),
            arr_icao=arr_icao.upper(),
            actual_dep_utc=actual_dep_utc,
            actual_arr_utc=actual_arr_utc,
            flight_hours=round(float(flight_hours), 3),
            qar_score=round(float(qar_score), 1),
            points=0.0,
            rule_version=RULE_VERSION,
            status="DUPLICATE_SUPPRESSED",
            suppressed_by_id=blocker.id,
            reason=f"与 {blocker.source} 航段时段重叠，按固定优先级抑制双吃",
        )
        db.add(suppressed)
        db.flush()
        return {"entry": score_entry_dict(suppressed), "idempotent": False, "reversed": 0}

    # 先冲销优先级更低的已记分记录（例如权威 SOC 到账覆盖客户端记录）
    raw_points = compute_soc_points(qar_score, flight_hours)
    posted = PilotScoreEntry(
        company_id=company.id,
        user_id=user.id,
        source=src,
        external_flight_id=external_flight_id,
        flight_id=flight_id,
        aircraft_reg=aircraft_reg,
        dep_icao=dep_icao.upper(),
        arr_icao=arr_icao.upper(),
        actual_dep_utc=actual_dep_utc,
        actual_arr_utc=actual_arr_utc,
        flight_hours=round(float(flight_hours), 3),
        qar_score=round(float(qar_score), 1),
        points=0.0,
        rule_version=RULE_VERSION,
        status="POSTED",
        reason=f"按 {RULE_VERSION} 计算入账",
    )
    db.add(posted)
    db.flush()

    reversed_count = 0
    for lower in overlaps:
        lower.status = "REVERSED"
        lower.suppressed_by_id = posted.id
        db.add(PilotScoreEntry(
            company_id=company.id,
            user_id=user.id,
            source=lower.source,
            external_flight_id=f"{lower.external_flight_id}:REVERSAL:{posted.id[:8]}",
            flight_id=lower.flight_id,
            aircraft_reg=lower.aircraft_reg,
            dep_icao=lower.dep_icao,
            arr_icao=lower.arr_icao,
            actual_dep_utc=lower.actual_dep_utc,
            actual_arr_utc=lower.actual_arr_utc,
            flight_hours=lower.flight_hours,
            qar_score=lower.qar_score,
            points=round(-float(lower.points), 2),
            rule_version=RULE_VERSION,
            status="REVERSED",
            suppressed_by_id=posted.id,
            reason=f"被高优先级来源 {src} 覆盖冲销",
        ))
        reversed_count += 1
    if reversed_count:
        db.flush()

    used_today = _day_net_points(db, company.id, user.id, actual_arr_utc)
    remaining_cap = max(0.0, round(daily_cap - used_today, 2))
    awarded = round(min(raw_points, remaining_cap), 2)
    posted.points = awarded
    if awarded < raw_points:
        posted.reason = f"触发单日积分上限（{daily_cap:.0f}），由 {raw_points:.2f} 截断为 {awarded:.2f}"
    store.emit(
        db, company.id, "POINTS_POSTED", entity="score_entry", entity_id=posted.id,
        payload={"source": src, "points": awarded, "reversed": reversed_count}, user_id=user.id,
    )
    db.flush()
    return {"entry": score_entry_dict(posted), "idempotent": False, "reversed": reversed_count}


def import_soc_flights(
    db: Session,
    company: Company,
    admin: AppUser,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """批量导入已核验 SOC 航班记录（仅取已审批航段，自动防双吃）。"""
    imported = 0
    duplicates = 0
    suppressed = 0
    reversed_total = 0
    unmatched: list[str] = []

    for rec in records:
        ext_id = str(rec.get("external_flight_id") or rec.get("id") or "").strip()
        if not ext_id:
            continue
        approved = rec.get("approved", True)
        if not approved:
            continue
        user: AppUser | None = None
        soc_pilot_id = str(rec.get("soc_pilot_id") or "").strip()
        if soc_pilot_id:
            link = db.scalar(
                select(PilotExternalLink).where(
                    PilotExternalLink.company_id == company.id,
                    PilotExternalLink.provider == "SOC",
                    PilotExternalLink.external_id == soc_pilot_id,
                )
            )
            if link:
                user = db.get(AppUser, link.user_id)
        if not user and rec.get("username"):
            user = db.scalar(
                select(AppUser).where(
                    AppUser.company_id == company.id,
                    AppUser.username == str(rec["username"]),
                )
            )
        if not user:
            unmatched.append(ext_id)
            continue

        dep_dt = _parse_utc(rec.get("actual_dep_utc")) or utcnow()
        arr_dt = _parse_utc(rec.get("actual_arr_utc")) or dep_dt
        hours = float(rec.get("flight_hours") or max(0.0, (arr_dt - dep_dt).total_seconds() / 3600.0))
        res = record_flight_points(
            db, company, user,
            source="SOC",
            external_flight_id=ext_id,
            dep_icao=str(rec.get("dep_icao") or "ZZZZ"),
            arr_icao=str(rec.get("arr_icao") or "ZZZZ"),
            actual_dep_utc=dep_dt,
            actual_arr_utc=arr_dt,
            flight_hours=hours,
            qar_score=float(rec.get("qar_score") or 0.0),
            aircraft_reg=rec.get("aircraft_reg"),
        )
        if res["idempotent"]:
            duplicates += 1
        elif res["entry"]["status"] == "DUPLICATE_SUPPRESSED":
            suppressed += 1
        else:
            imported += 1
            reversed_total += int(res.get("reversed") or 0)

    store.audit(
        db, company_id=company.id, actor=admin, action="SOC_FLIGHTS_IMPORT",
        after={"imported": imported, "duplicates": duplicates, "suppressed": suppressed,
               "reversed": reversed_total, "unmatched": len(unmatched)},
    )
    db.flush()
    return {
        "imported": imported,
        "duplicates": duplicates,
        "suppressed": suppressed,
        "reversed": reversed_total,
        "unmatched": unmatched,
    }


def _parse_utc(val: Any) -> datetime | None:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def pilot_points_summary(db: Session, company_id: str, user_id: str) -> dict[str, Any]:
    rows = db.scalars(
        select(PilotScoreEntry).where(
            PilotScoreEntry.company_id == company_id,
            PilotScoreEntry.user_id == user_id,
        ).order_by(PilotScoreEntry.created_at.desc()).limit(100)
    ).all()
    total_points = db.scalar(
        select(func.coalesce(func.sum(PilotScoreEntry.points), 0.0)).where(
            PilotScoreEntry.company_id == company_id,
            PilotScoreEntry.user_id == user_id,
            PilotScoreEntry.status.in_(["POSTED", "REVERSED"]),
        )
    )
    today_points = _day_net_points(db, company_id, user_id, utcnow())
    return {
        "total_points": round(float(total_points or 0.0), 2),
        "today_points": round(today_points, 2),
        "daily_cap": DEFAULT_DAILY_CAP,
        "rule_version": RULE_VERSION,
        "entries": [score_entry_dict(r) for r in rows],
    }


def leaderboard(db: Session, company_id: str, limit: int = 50) -> list[dict[str, Any]]:
    stmt = (
        select(
            AppUser.id,
            AppUser.username,
            AppUser.display_name,
            func.coalesce(func.sum(PilotScoreEntry.points), 0.0).label("total_points"),
            func.coalesce(func.sum(PilotScoreEntry.flight_hours), 0.0).label("total_hours"),
        )
        .join(PilotScoreEntry, PilotScoreEntry.user_id == AppUser.id)
        .where(
            AppUser.company_id == company_id,
            PilotScoreEntry.company_id == company_id,
            PilotScoreEntry.status.in_(["POSTED", "REVERSED"]),
        )
        .group_by(AppUser.id, AppUser.username, AppUser.display_name)
        .order_by(func.sum(PilotScoreEntry.points).desc())
        .limit(max(1, min(100, limit)))
    )
    return [
        {
            "user_id": row.id,
            "username": row.username,
            "display_name": row.display_name,
            "total_points": round(float(row.total_points or 0.0), 2),
            "total_hours": round(float(row.total_hours or 0.0), 2),
        }
        for row in db.execute(stmt).all()
    ]
