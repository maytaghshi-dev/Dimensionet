"""统一积分、多品牌子公司、135 通航与公共接力专机迁移。

Revision ID: 0002_unified_ops
Revises: 0001_baseline
Create Date: 2026-12-03
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from aoc_server.db import UTCDateTime

revision = "0002_unified_ops"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    insp = sa.inspect(bind)
    existing = set(insp.get_table_names())

    if "pilot_external_link" not in existing:
        op.create_table(
            "pilot_external_link",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("company_id", sa.String(36), sa.ForeignKey("company.id"), nullable=False),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_user.id"), nullable=False),
            sa.Column("provider", sa.String(16), nullable=False),
            sa.Column("external_id", sa.String(64), nullable=False),
            sa.Column("display_label", sa.String(120)),
            sa.Column("verified", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.UniqueConstraint("company_id", "provider", "external_id", name="uq_external_link_identity"),
            sa.UniqueConstraint("company_id", "user_id", "provider", name="uq_external_link_user_provider"),
        )
        op.create_index("ix_pilot_external_link_company_id", "pilot_external_link", ["company_id"])
        op.create_index("ix_pilot_external_link_user_id", "pilot_external_link", ["user_id"])

    if "pilot_score_entry" not in existing:
        op.create_table(
            "pilot_score_entry",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("company_id", sa.String(36), sa.ForeignKey("company.id"), nullable=False),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_user.id"), nullable=False),
            sa.Column("source", sa.String(16), nullable=False),
            sa.Column("external_flight_id", sa.String(120), nullable=False),
            sa.Column("flight_id", sa.String(36), sa.ForeignKey("flight_instance.id")),
            sa.Column("aircraft_reg", sa.String(16)),
            sa.Column("dep_icao", sa.String(8), nullable=False),
            sa.Column("arr_icao", sa.String(8), nullable=False),
            sa.Column("actual_dep_utc", UTCDateTime(), nullable=False),
            sa.Column("actual_arr_utc", UTCDateTime(), nullable=False),
            sa.Column("flight_hours", sa.Float(), nullable=False, server_default="0"),
            sa.Column("qar_score", sa.Float(), nullable=False, server_default="0"),
            sa.Column("points", sa.Float(), nullable=False, server_default="0"),
            sa.Column("rule_version", sa.String(32), nullable=False, server_default="soc-v1"),
            sa.Column("status", sa.String(24), nullable=False, server_default="POSTED"),
            sa.Column("suppressed_by_id", sa.String(36)),
            sa.Column("reason", sa.Text()),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.UniqueConstraint("company_id", "source", "external_flight_id", name="uq_score_source_flight"),
        )
        op.create_index("ix_pilot_score_entry_company_id", "pilot_score_entry", ["company_id"])
        op.create_index("ix_pilot_score_entry_user_id", "pilot_score_entry", ["user_id"])
        op.create_index("ix_score_user_window", "pilot_score_entry",
                        ["company_id", "user_id", "actual_dep_utc", "actual_arr_utc"])

    if "operating_brand" not in existing:
        op.create_table(
            "operating_brand",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("company_id", sa.String(36), sa.ForeignKey("company.id"), nullable=False),
            sa.Column("code", sa.String(16), nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("callsign_prefix", sa.String(16), nullable=False),
            sa.Column("opr_tag", sa.String(64), nullable=False),
            sa.Column("allow_jumpseat", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("sidestory_tag", sa.String(120)),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
            sa.UniqueConstraint("company_id", "code", name="uq_brand_company_code"),
        )
        op.create_index("ix_operating_brand_company_id", "operating_brand", ["company_id"])

    if "pilot_jumpseat" not in existing:
        op.create_table(
            "pilot_jumpseat",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("company_id", sa.String(36), sa.ForeignKey("company.id"), nullable=False),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_user.id"), nullable=False),
            sa.Column("from_icao", sa.String(8)),
            sa.Column("to_icao", sa.String(8), nullable=False),
            sa.Column("brand_code", sa.String(16)),
            sa.Column("note", sa.String(255)),
            sa.Column("created_at", UTCDateTime(), nullable=False),
        )
        op.create_index("ix_pilot_jumpseat_company_id", "pilot_jumpseat", ["company_id"])
        op.create_index("ix_pilot_jumpseat_user_id", "pilot_jumpseat", ["user_id"])

    if "relay_campaign" not in existing:
        op.create_table(
            "relay_campaign",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("company_id", sa.String(36), sa.ForeignKey("company.id"), nullable=False),
            sa.Column("code", sa.String(32), nullable=False),
            sa.Column("title", sa.String(160), nullable=False),
            sa.Column("aircraft_reg", sa.String(16), nullable=False),
            sa.Column("aircraft_type_icao", sa.String(16), nullable=False),
            sa.Column("current_icao", sa.String(8), nullable=False),
            sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("is_delivery", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("target_icao", sa.String(8)),
            sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
            sa.UniqueConstraint("company_id", "code", name="uq_relay_company_code"),
        )
        op.create_index("ix_relay_campaign_company_id", "relay_campaign", ["company_id"])

    if "relay_lease" not in existing:
        op.create_table(
            "relay_lease",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("company_id", sa.String(36), sa.ForeignKey("company.id"), nullable=False),
            sa.Column("campaign_id", sa.String(36), sa.ForeignKey("relay_campaign.id"), nullable=False),
            sa.Column("user_id", sa.String(36), sa.ForeignKey("app_user.id"), nullable=False),
            sa.Column("from_icao", sa.String(8), nullable=False),
            sa.Column("to_icao", sa.String(8), nullable=False),
            sa.Column("status", sa.String(16), nullable=False, server_default="ACTIVE"),
            sa.Column("expires_at", UTCDateTime(), nullable=False),
            sa.Column("completed_at", UTCDateTime()),
            sa.Column("external_flight_id", sa.String(120)),
            sa.Column("created_at", UTCDateTime(), nullable=False),
        )
        op.create_index("ix_relay_lease_company_id", "relay_lease", ["company_id"])
        op.create_index("ix_relay_lease_campaign_id", "relay_lease", ["campaign_id"])
        op.create_index("ix_relay_lease_user_id", "relay_lease", ["user_id"])
        op.create_index("ix_relay_lease_campaign_status", "relay_lease", ["campaign_id", "status"])
        op.create_index(
            "uq_relay_active_lease",
            "relay_lease",
            ["campaign_id"],
            unique=True,
            sqlite_where=sa.text("status = 'ACTIVE'"),
            postgresql_where=sa.text("status = 'ACTIVE'"),
        )


def downgrade() -> None:
    bind = op.get_bind()
    existing = set(sa.inspect(bind).get_table_names())
    for name in (
        "relay_lease",
        "relay_campaign",
        "pilot_jumpseat",
        "operating_brand",
        "pilot_score_entry",
        "pilot_external_link",
    ):
        if name in existing:
            op.drop_table(name)
