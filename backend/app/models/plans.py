"""Platform plan tables. No RLS and no firm data: the plan catalogue, trial claims and Polar webhook ids."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class Plan(Base):
    __tablename__ = "plans"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)  # trial|pro|max|company|pack|custom
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # personal|seats|pack|custom
    price_month_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    price_year_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    casper_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    seat_levels: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    min_seats: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    max_seats: Mapped[int | None] = mapped_column(Integer, nullable=True)
    polar_product_ids: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    public: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    sort: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TrialClaim(Base):
    __tablename__ = "trial_claims"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    normalized_email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    ip_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class PolarEvent(Base):
    __tablename__ = "polar_events"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)  # the webhook-id
    type: Mapped[str] = mapped_column(String(100), nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")  # claims so far
    # Only what apply reads (type, timestamp, data ids / product / units, customer.external_id), for an admin replay.
    payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
