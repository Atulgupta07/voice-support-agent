"""Asynchronous PostgreSQL database layer for the Amazon India Voice Agent."""

from __future__ import annotations

import os
from typing import Optional
from uuid import UUID

import asyncpg

DEFAULT_DATABASE_URL = "postgresql://postgres:postgres@localhost:5432/amazon_voice_db"
VALID_PURPOSES = ("Inquiry", "Complaint", "Appointment")


def get_database_url() -> str:
    """Return the configured PostgreSQL connection URL."""
    return os.getenv("DATABASE_URL", DEFAULT_DATABASE_URL)


def normalize_purpose(purpose: Optional[str]) -> str:
    """Normalize call purpose to one of the schema-enforced values."""
    if not purpose:
        return "Inquiry"
    cleaned = purpose.strip().title()
    if cleaned in VALID_PURPOSES:
        return cleaned
    return "Inquiry"


class VoiceDatabase:
    """Async PostgreSQL wrapper managing customer, call log, and callback records."""

    def __init__(self, database_url: Optional[str] = None) -> None:
        self.database_url = database_url or get_database_url()
        self.pool: Optional[asyncpg.Pool] = None

    async def __aenter__(self) -> VoiceDatabase:
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def connect(self) -> asyncpg.Pool:
        """Initialize the asyncpg connection pool if not already created."""
        if self.pool is None:
            self.pool = await asyncpg.create_pool(
                dsn=self.database_url,
                min_size=10,
                max_size=50,
            )
        return self.pool

    async def close(self) -> None:
        """Close the asyncpg connection pool cleanly."""
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    def _require_pool(self) -> asyncpg.Pool:
        if self.pool is None:
            raise RuntimeError("Database pool is not initialized. Call connect() first.")
        return self.pool

    async def _get_or_create_customer(
        self,
        conn: asyncpg.Connection,
        phone_number: str,
        full_name: Optional[str] = None,
        preferred_language: Optional[str] = None,
    ) -> UUID:
        """Fetch existing customer_id by phone_number or insert a new customer record."""
        row = await conn.fetchrow(
            """
            SELECT customer_id, full_name, preferred_language
            FROM customers
            WHERE phone_number = $1
            """,
            phone_number,
        )
        if row is not None:
            if (full_name and full_name != row["full_name"]) or (
                preferred_language and preferred_language != row["preferred_language"]
            ):
                await conn.execute(
                    """
                    UPDATE customers
                    SET full_name = COALESCE($2, full_name),
                        preferred_language = COALESCE(NULLIF($3, ''), preferred_language),
                        updated_at = NOW()
                    WHERE customer_id = $1
                    """,
                    row["customer_id"],
                    full_name,
                    preferred_language,
                )
            return row["customer_id"]

        return await conn.fetchval(
            """
            INSERT INTO customers (phone_number, full_name, preferred_language, total_calls)
            VALUES ($1, $2, COALESCE(NULLIF($3, ''), 'English'), 1)
            RETURNING customer_id
            """,
            phone_number,
            full_name,
            preferred_language,
        )

    async def upsert_customer(
        self,
        phone_number: str,
        full_name: Optional[str] = None,
        preferred_language: Optional[str] = None,
    ) -> UUID:
        """Insert a customer or increment total_calls and update profile on conflict."""
        pool = self._require_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                return await conn.fetchval(
                    """
                    INSERT INTO customers (phone_number, full_name, preferred_language, total_calls)
                    VALUES ($1, $2, COALESCE(NULLIF($3, ''), 'English'), 1)
                    ON CONFLICT (phone_number) DO UPDATE
                    SET full_name = COALESCE(EXCLUDED.full_name, customers.full_name),
                        preferred_language = COALESCE(
                            NULLIF(EXCLUDED.preferred_language, ''),
                            customers.preferred_language
                        ),
                        total_calls = customers.total_calls + 1,
                        updated_at = NOW()
                    RETURNING customer_id
                    """,
                    phone_number,
                    full_name,
                    preferred_language,
                )

    async def save_call_profile(
        self,
        phone_number: str,
        caller_name: Optional[str] = None,
        order_id: Optional[str] = None,
        purpose: str = "Inquiry",
        sub_category: Optional[str] = None,
        issue_summary: Optional[str] = None,
        needs_human: bool = False,
        call_status: str = "Completed",
        call_duration_sec: int = 0,
        customer_id: Optional[UUID] = None,
        preferred_language: Optional[str] = None,
    ) -> UUID:
        """Persist a structured call summary to call_logs inside a transaction."""
        pool = self._require_pool()
        normalized_purpose = normalize_purpose(purpose)

        async with pool.acquire() as conn:
            async with conn.transaction():
                resolved_customer_id = customer_id or await self._get_or_create_customer(
                    conn=conn,
                    phone_number=phone_number,
                    full_name=caller_name,
                    preferred_language=preferred_language,
                )
                return await conn.fetchval(
                    """
                    INSERT INTO call_logs (
                        customer_id,
                        phone_number,
                        order_id,
                        purpose,
                        sub_category,
                        issue_summary,
                        needs_human,
                        call_status,
                        call_duration_sec
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    RETURNING call_id
                    """,
                    resolved_customer_id,
                    phone_number,
                    order_id,
                    normalized_purpose,
                    sub_category,
                    issue_summary,
                    bool(needs_human),
                    call_status,
                    int(call_duration_sec),
                )

    async def schedule_human_callback(
        self,
        phone_number: str,
        caller_name: Optional[str] = None,
        order_id: Optional[str] = None,
        requested_slot: Optional[str] = None,
        escalation_reason: Optional[str] = None,
        call_id: Optional[UUID] = None,
        customer_id: Optional[UUID] = None,
        agent_status: str = "Pending",
        assigned_agent: str = "Unassigned",
    ) -> UUID:
        """Create a human callback record linked to a call_log and customer."""
        pool = self._require_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                resolved_customer_id = customer_id or await self._get_or_create_customer(
                    conn=conn,
                    phone_number=phone_number,
                    full_name=caller_name,
                )

                resolved_call_id = call_id
                if resolved_call_id is None:
                    resolved_call_id = await conn.fetchval(
                        """
                        SELECT call_id
                        FROM call_logs
                        WHERE customer_id = $1
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        resolved_customer_id,
                    )

                if resolved_call_id is None:
                    resolved_call_id = await conn.fetchval(
                        """
                        INSERT INTO call_logs (
                            customer_id,
                            phone_number,
                            order_id,
                            purpose,
                            sub_category,
                            issue_summary,
                            needs_human,
                            call_status,
                            call_duration_sec
                        )
                        VALUES ($1, $2, $3, 'Appointment', 'Human Callback', $4, TRUE, 'Escalated', 0)
                        RETURNING call_id
                        """,
                        resolved_customer_id,
                        phone_number,
                        order_id,
                        escalation_reason,
                    )
                else:
                    await conn.execute(
                        """
                        UPDATE call_logs
                        SET needs_human = TRUE
                        WHERE call_id = $1
                        """,
                        resolved_call_id,
                    )

                return await conn.fetchval(
                    """
                    INSERT INTO human_callbacks (
                        call_id,
                        customer_id,
                        caller_name,
                        phone_number,
                        order_id,
                        requested_slot,
                        escalation_reason,
                        agent_status,
                        assigned_agent
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    RETURNING callback_id
                    """,
                    resolved_call_id,
                    resolved_customer_id,
                    caller_name,
                    phone_number,
                    order_id,
                    requested_slot,
                    escalation_reason,
                    agent_status,
                    assigned_agent,
                )
