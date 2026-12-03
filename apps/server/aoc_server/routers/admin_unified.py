"""管理端：外部账号绑定（SOC/VATSIM）与 SOC 航班导入。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..errors import bad_request, not_found
from ..models import AppUser, PilotExternalLink
from ..security import AdminContext, client_ip, get_db, require_admin, require_admin_or_dispatcher
from ..services import scoring, store

router = APIRouter(prefix="/admin", tags=["admin-unified"])


class ExternalLinkIn(BaseModel):
    provider: str = Field(default="SOC", min_length=2, max_length=16)
    external_id: str = Field(min_length=1, max_length=64)
    display_label: str | None = Field(default=None, max_length=120)
    verified: bool = True


def _link_dict(row: PilotExternalLink) -> dict[str, Any]:
    return {
        "id": row.id,
        "user_id": row.user_id,
        "provider": row.provider,
        "external_id": row.external_id,
        "display_label": row.display_label,
        "verified": row.verified,
        "created_at": store.iso(row.created_at),
    }


@router.get("/users/{user_id}/external-links")
def list_external_links(user_id: str,
                        ctx: AdminContext = Depends(require_admin_or_dispatcher),
                        db: Session = Depends(get_db)) -> list[dict]:
    user = db.get(AppUser, user_id)
    if not user or user.company_id != ctx.company.id:
        raise not_found("USER_NOT_FOUND", "用户不存在")
    rows = db.scalars(select(PilotExternalLink).where(
        PilotExternalLink.company_id == ctx.company.id,
        PilotExternalLink.user_id == user.id,
    )).all()
    return [_link_dict(r) for r in rows]


@router.post("/users/{user_id}/external-links")
def upsert_external_link(user_id: str, body: ExternalLinkIn, request: Request,
                         ctx: AdminContext = Depends(require_admin),
                         db: Session = Depends(get_db)) -> dict:
    user = db.get(AppUser, user_id)
    if not user or user.company_id != ctx.company.id:
        raise not_found("USER_NOT_FOUND", "用户不存在")
    provider = body.provider.strip().upper()
    if provider not in {"SOC", "VATSIM"}:
        raise bad_request("PROVIDER_INVALID", "provider 仅支持 SOC / VATSIM")
    ext_id = body.external_id.strip()
    conflict_row = db.scalar(select(PilotExternalLink).where(
        PilotExternalLink.company_id == ctx.company.id,
        PilotExternalLink.provider == provider,
        PilotExternalLink.external_id == ext_id,
        PilotExternalLink.user_id != user.id,
    ))
    if conflict_row:
        raise bad_request("EXTERNAL_ID_TAKEN", f"{provider} ID {ext_id} 已绑定给其他飞行员")
    row = db.scalar(select(PilotExternalLink).where(
        PilotExternalLink.company_id == ctx.company.id,
        PilotExternalLink.user_id == user.id,
        PilotExternalLink.provider == provider,
    ))
    if row:
        row.external_id = ext_id
        row.display_label = body.display_label
        row.verified = body.verified
    else:
        row = PilotExternalLink(
            company_id=ctx.company.id,
            user_id=user.id,
            provider=provider,
            external_id=ext_id,
            display_label=body.display_label,
            verified=body.verified,
        )
        db.add(row)
    store.audit(
        db, company_id=ctx.company.id, actor=ctx.user, action="EXTERNAL_LINK_UPSERT",
        entity="app_user", entity_id=user.id,
        after={"provider": provider, "external_id": ext_id}, ip=client_ip(request),
    )
    db.flush()
    return _link_dict(row)


@router.post("/soc/import")
def soc_import(body: dict[str, Any],
               ctx: AdminContext = Depends(require_admin_or_dispatcher),
               db: Session = Depends(get_db)) -> dict:
    records = body.get("records")
    if not isinstance(records, list):
        raise bad_request("RECORDS_INVALID", "records 必须是数组")
    return scoring.import_soc_flights(db, ctx.company, ctx.user, records)
