"""统一运营扩展 API：运营品牌（OPR/ + Jumpseat）与公共接力专机。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import RelayCampaign
from ..security import (AdminContext, UserContext, current_user, get_db,
                        require_admin, require_admin_or_dispatcher)
from ..services import unified_ops

router = APIRouter(tags=["unified-ops"])


@router.get("/brands")
def brands(ctx: UserContext = Depends(current_user), db: Session = Depends(get_db)) -> list[dict]:
    return unified_ops.list_brands(db, ctx.company.id)


@router.post("/admin/brands")
def upsert_brand(body: dict[str, Any], ctx: AdminContext = Depends(require_admin),
                 db: Session = Depends(get_db)) -> dict:
    return unified_ops.upsert_brand(db, ctx.company, ctx.user, body)


@router.post("/jumpseat")
def jumpseat(body: dict[str, Any], ctx: UserContext = Depends(current_user),
             db: Session = Depends(get_db)) -> dict:
    return unified_ops.jumpseat_pilot(db, ctx.company, ctx.user, body)


@router.get("/relay/campaigns")
def list_relay(ctx: UserContext = Depends(current_user), db: Session = Depends(get_db)) -> list[dict]:
    rows = db.scalars(select(RelayCampaign).where(
        RelayCampaign.company_id == ctx.company.id,
    ).order_by(RelayCampaign.created_at.desc())).all()
    return [unified_ops.campaign_dict(db, r) for r in rows]


@router.post("/admin/relay/campaigns")
def create_relay(body: dict[str, Any], ctx: AdminContext = Depends(require_admin_or_dispatcher),
                 db: Session = Depends(get_db)) -> dict:
    return unified_ops.create_relay_campaign(db, ctx.company, ctx.user, body)


@router.post("/relay/campaigns/{campaign_id}/claim")
def claim_relay(campaign_id: str, body: dict[str, Any],
                ctx: UserContext = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    return unified_ops.claim_relay_lease(db, ctx.company, ctx.user, campaign_id, body)


@router.post("/relay/campaigns/{campaign_id}/complete")
def complete_relay(campaign_id: str, body: dict[str, Any],
                   ctx: UserContext = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    return unified_ops.complete_relay_lease(db, ctx.company, ctx.user, campaign_id, body)


@router.post("/admin/relay/campaigns/{campaign_id}/release")
def release_relay(campaign_id: str, body: dict[str, Any],
                  ctx: AdminContext = Depends(require_admin_or_dispatcher),
                  db: Session = Depends(get_db)) -> dict:
    return unified_ops.release_relay_lease(db, ctx.company, ctx.user, campaign_id, body)
