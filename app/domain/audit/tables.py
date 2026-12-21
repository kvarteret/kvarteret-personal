"""Append-only events shared by the domain modules."""

from sqlalchemy import BigInteger, Column, DateTime, JSON, Table, Text

from app.db.metadata import public_metadata

domain_events = Table(
    "domain_events",
    public_metadata,
    Column("id", BigInteger, primary_key=True),
    Column("event_type", Text, nullable=False),
    Column("actor_user_account_id", BigInteger, nullable=True),
    Column("subject_type", Text, nullable=False),
    Column("subject_id", BigInteger, nullable=False),
    Column("payload", JSON, nullable=False, server_default="{}"),
    Column("occurred_at", DateTime(timezone=True), nullable=False),
    Column("trace_id", Text),
)
