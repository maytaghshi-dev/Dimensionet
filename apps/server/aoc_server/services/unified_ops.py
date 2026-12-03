"""运营品牌（OPR/ + Jumpseat）与全球公共专机接力活动。"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..db import utcnow
from ..errors import bad_request, conflict, forbidden, not_found
from ..models import AppUser, Company, OperatingBrand, PilotJumpseat, RelayCampaign, RelayLease
from . import store

RELAY_LEASE_HOURS = 4


def brand_dict(row: OperatingBrand) -> dict[str, Any]:
    return {
        "id": row.id,
        "code": row.code,
        "name": row.name,
        "callsign_prefix": row.callsign_prefix,
        "opr_tag": row.opr_tag,
        "allow_jumpseat": row.allow_jumpseat,
        "sidestory_tag": row.sidestory_tag,
        "active": row.active,
    }


def list_brands(db: Session, company_id: str) -> list[dict[str, Any]]:
    rows = db.scalars(select(OperatingBrand).where(
        OperatingBrand.company_id == company_id, OperatingBrand.active.is_(True),
    ).order_by(OperatingBrand.code)).all()
    return [brand_dict(r) for r in rows]


def upsert_brand(db: Session, company: Company, admin: AppUser, body: dict[str, Any]) -> dict[str, Any]:
    code = str(body.get("code") or "").strip().upper()[:16]
    name = str(body.get("name") or "").strip()[:120]
    prefix = str(body.get("callsign_prefix") or code).strip().upper()[:16]
    opr_tag = str(body.get("opr_tag") or name or code).strip().upper()[:64]
    if not code or not name:
        raise bad_request("BRAND_INVALID", "运营品牌 code 与 name 不能为空")
    row = db.scalar(select(OperatingBrand).where(
        OperatingBrand.company_id == company.id, OperatingBrand.code == code,
    ))
    if row:
        row.name = name
        row.callsign_prefix = prefix
        row.opr_tag = opr_tag
        row.allow_jumpseat = bool(body.get("allow_jumpseat", row.allow_jumpseat))
        row.sidestory_tag = body.get("sidestory_tag")
        row.active = bool(body.get("active", True))
    else:
        row = OperatingBrand(
            company_id=company.id, code=code, name=name, callsign_prefix=prefix,
            opr_tag=opr_tag, allow_jumpseat=bool(body.get("allow_jumpseat", True)),
            sidestory_tag=body.get("sidestory_tag"), active=bool(body.get("active", True)),
        )
        db.add(row)
    store.audit(db, company_id=company.id, actor=admin, action="BRAND_UPSERT",
                entity="operating_brand", entity_id=code, after=brand_dict(row))
    db.flush()
    return brand_dict(row)


def jumpseat_pilot(db: Session, company: Company, user: AppUser, body: dict[str, Any]) -> dict[str, Any]:
    to_icao = str(body.get("to_icao") or "").strip().upper()[:8]
    from_icao = str(body.get("from_icao") or "").strip().upper()[:8] or None
    brand_code = str(body.get("brand_code") or "").strip().upper()[:16] or None
    if len(to_icao) < 3:
        raise bad_request("ICAO_INVALID", "目标机场 ICAO 无效")
    if brand_code:
        brand = db.scalar(select(OperatingBrand).where(
            OperatingBrand.company_id == company.id, OperatingBrand.code == brand_code,
        ))
        if brand and not brand.allow_jumpseat:
            raise forbidden("JUMPSEAT_FORBIDDEN", f"品牌 {brand_code} 不允许 Jumpseat 传送")
    row = PilotJumpseat(
        company_id=company.id, user_id=user.id, from_icao=from_icao, to_icao=to_icao,
        brand_code=brand_code, note=str(body.get("note") or "定班无收益调人定位")[:255],
    )
    db.add(row)
    store.emit(db, company.id, "PILOT_JUMPSEAT", entity="jumpseat", entity_id=to_icao,
               payload={"from_icao": from_icao, "to_icao": to_icao, "brand_code": brand_code},
               user_id=user.id)
    db.flush()
    return {
        "id": row.id,
        "from_icao": row.from_icao,
        "to_icao": row.to_icao,
        "brand_code": row.brand_code,
        "flight_hours_awarded": 0.0,
        "points_awarded": 0.0,
        "created_at": store.iso(row.created_at),
    }


def _expire_stale_leases(db: Session, campaign_id: str) -> None:
    now = utcnow()
    stale = db.scalars(select(RelayLease).where(
        RelayLease.campaign_id == campaign_id,
        RelayLease.status == "ACTIVE",
        RelayLease.expires_at <= now,
    )).all()
    for row in stale:
        row.status = "EXPIRED"
    if stale:
        db.flush()


def lease_dict(row: RelayLease) -> dict[str, Any]:
    return {
        "id": row.id,
        "campaign_id": row.campaign_id,
        "user_id": row.user_id,
        "from_icao": row.from_icao,
        "to_icao": row.to_icao,
        "status": row.status,
        "expires_at": store.iso(row.expires_at),
        "completed_at": store.iso(row.completed_at),
        "external_flight_id": row.external_flight_id,
        "created_at": store.iso(row.created_at),
    }


def campaign_dict(db: Session, row: RelayCampaign) -> dict[str, Any]:
    _expire_stale_leases(db, row.id)
    active = db.scalar(select(RelayLease).where(
        RelayLease.campaign_id == row.id, RelayLease.status == "ACTIVE",
    ))
    recent = db.scalars(select(RelayLease).where(
        RelayLease.campaign_id == row.id, RelayLease.status == "COMPLETED",
    ).order_by(RelayLease.completed_at.desc()).limit(5)).all()
    return {
        "id": row.id,
        "code": row.code,
        "title": row.title,
        "aircraft_reg": row.aircraft_reg,
        "aircraft_type_icao": row.aircraft_type_icao,
        "current_icao": row.current_icao,
        "version": row.version,
        "is_delivery": row.is_delivery,
        "target_icao": row.target_icao,
        "active": row.active,
        "active_lease": lease_dict(active) if active else None,
        "recent_legs": [lease_dict(r) for r in recent],
    }


def create_relay_campaign(db: Session, company: Company, admin: AppUser,
                          body: dict[str, Any]) -> dict[str, Any]:
    code = str(body.get("code") or "").strip().upper()[:32]
    title = str(body.get("title") or "").strip()[:160]
    reg = str(body.get("aircraft_reg") or "").strip().upper()[:16]
    type_icao = str(body.get("aircraft_type_icao") or "A320").strip().upper()[:16]
    start_icao = str(body.get("start_icao") or body.get("current_icao") or "ZBAA").strip().upper()[:8]
    if not code or not title or not reg:
        raise bad_request("RELAY_INVALID", "code / title / aircraft_reg 不能为空")
    row = RelayCampaign(
        company_id=company.id, code=code, title=title, aircraft_reg=reg,
        aircraft_type_icao=type_icao, current_icao=start_icao, version=1,
        is_delivery=bool(body.get("is_delivery", False)),
        target_icao=str(body.get("target_icao") or "").strip().upper()[:8] or None,
        active=True,
    )
    db.add(row)
    db.flush()
    store.audit(db, company_id=company.id, actor=admin, action="RELAY_CREATE",
                entity="relay_campaign", entity_id=row.id, after={"code": code, "current_icao": start_icao})
    return campaign_dict(db, row)


def claim_relay_lease(db: Session, company: Company, user: AppUser,
                      campaign_id: str, body: dict[str, Any]) -> dict[str, Any]:
    campaign = db.scalar(select(RelayCampaign).where(
        RelayCampaign.id == campaign_id, RelayCampaign.company_id == company.id,
    ).with_for_update())
    if not campaign or not campaign.active:
        raise not_found("RELAY_NOT_FOUND", "接力活动不存在或已结束")
    _expire_stale_leases(db, campaign.id)
    active = db.scalar(select(RelayLease).where(
        RelayLease.campaign_id == campaign.id, RelayLease.status == "ACTIVE",
    ))
    if active:
        raise conflict("RELAY_ALREADY_CLAIMED", f"专机已被 {active.user_id} 领取执飞")
    to_icao = str(body.get("to_icao") or "").strip().upper()[:8]
    if len(to_icao) < 3:
        raise bad_request("ICAO_INVALID", "必须申报目标落地机场 to_icao")
    now = utcnow()
    res = db.execute(
        update(RelayCampaign)
        .where(RelayCampaign.id == campaign.id, RelayCampaign.version == campaign.version)
        .values(version=campaign.version + 1)
    )
    if res.rowcount != 1:
        raise conflict("RELAY_ALREADY_CLAIMED", "专机已被其他飞行员抢先领取")
    db.refresh(campaign)
    lease = RelayLease(
        company_id=company.id, campaign_id=campaign.id, user_id=user.id,
        from_icao=campaign.current_icao, to_icao=to_icao,
        status="ACTIVE", expires_at=now + timedelta(hours=RELAY_LEASE_HOURS),
    )
    db.add(lease)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise conflict("RELAY_ALREADY_CLAIMED", "专机已被其他飞行员抢先领取") from exc
    store.emit(db, company.id, "RELAY_CLAIMED", entity="relay_campaign", entity_id=campaign.id,
               payload={"from_icao": lease.from_icao, "to_icao": to_icao}, user_id=user.id)
    return {"campaign": campaign_dict(db, campaign), "lease": lease_dict(lease)}


def complete_relay_lease(db: Session, company: Company, actor: AppUser,
                         campaign_id: str, body: dict[str, Any],
                         *, is_admin: bool = False) -> dict[str, Any]:
    campaign = db.scalar(select(RelayCampaign).where(
        RelayCampaign.id == campaign_id, RelayCampaign.company_id == company.id,
    ).with_for_update())
    if not campaign:
        raise not_found("RELAY_NOT_FOUND", "接力活动不存在")
    lease = db.scalar(select(RelayLease).where(
        RelayLease.campaign_id == campaign.id, RelayLease.status == "ACTIVE",
    ).with_for_update())
    if not lease:
        raise conflict("RELAY_NO_ACTIVE_LEASE", "当前没有进行中的接力领取记录")
    if lease.user_id != actor.id and not is_admin:
        raise forbidden("NOT_YOUR_LEASE", "只能由本人或管理员提交接力完成")
    arr_icao = str(body.get("actual_arr_icao") or lease.to_icao).strip().upper()[:8]
    if len(arr_icao) < 3:
        raise bad_request("ICAO_INVALID", "actual_arr_icao 无效")
    lease.status = "COMPLETED"
    lease.completed_at = utcnow()
    lease.external_flight_id = body.get("external_flight_id")
    campaign.current_icao = arr_icao
    campaign.version += 1
    if campaign.is_delivery and campaign.target_icao and arr_icao == campaign.target_icao:
        campaign.active = False
    store.emit(db, company.id, "RELAY_COMPLETED", entity="relay_campaign", entity_id=campaign.id,
               payload={"from_icao": lease.from_icao, "arr_icao": arr_icao}, user_id=lease.user_id)
    db.flush()
    return {"campaign": campaign_dict(db, campaign), "lease": lease_dict(lease)}


def release_relay_lease(db: Session, company: Company, admin: AppUser,
                        campaign_id: str, body: dict[str, Any]) -> dict[str, Any]:
    campaign = db.scalar(select(RelayCampaign).where(
        RelayCampaign.id == campaign_id, RelayCampaign.company_id == company.id,
    ).with_for_update())
    if not campaign:
        raise not_found("RELAY_NOT_FOUND", "接力活动不存在")
    lease = db.scalar(select(RelayLease).where(
        RelayLease.campaign_id == campaign.id, RelayLease.status == "ACTIVE",
    ).with_for_update())
    if lease:
        lease.status = "CANCELLED"
    if body.get("move_to_icao"):
        campaign.current_icao = str(body["move_to_icao"]).strip().upper()[:8]
    campaign.version += 1
    store.audit(db, company_id=company.id, actor=admin, action="RELAY_RELEASE",
                entity="relay_campaign", entity_id=campaign.id,
                reason=str(body.get("reason") or "管理员释放接力租约"),
                after={"current_icao": campaign.current_icao})
    db.flush()
    return campaign_dict(db, campaign)
