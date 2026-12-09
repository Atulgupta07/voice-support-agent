"""Async PostgreSQL-to-Excel exporter producing Amazon_Support_Master.xlsx."""

from __future__ import annotations

import asyncio
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Optional, Sequence
from uuid import UUID

import asyncpg
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from db.database import VoiceDatabase, get_database_url

DEFAULT_WORKBOOK_NAME = "Amazon_Support_Master.xlsx"

HEADER_FILL = PatternFill(start_color="232F3E", end_color="232F3E", fill_type="solid")
HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
BODY_FONT = Font(name="Calibri", size=10, color="1F2937")
ALT_ROW_FILL = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
ALERT_FILL = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
THIN_BORDER_SIDE = Side(border_style="thin", color="D1D5DB")
CELL_BORDER = Border(
    left=THIN_BORDER_SIDE,
    right=THIN_BORDER_SIDE,
    top=THIN_BORDER_SIDE,
    bottom=THIN_BORDER_SIDE,
)


def _normalize_cell_value(value: Any) -> Any:
    """Convert UUIDs and timezone-aware datetimes into Excel-compatible values."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone().replace(tzinfo=None)
    return value


def _records_to_dataframe(records: Sequence[asyncpg.Record], columns: list[str]) -> pd.DataFrame:
    """Convert asyncpg records into a normalized pandas DataFrame."""
    if not records:
        return pd.DataFrame(columns=columns)
    rows = [
        {col: _normalize_cell_value(record[col]) for col in columns}
        for record in records
    ]
    return pd.DataFrame(rows, columns=columns)


def _write_styled_sheet(
    workbook: Workbook,
    title: str,
    df: pd.DataFrame,
    highlight_column: Optional[str] = None,
    highlight_values: tuple[Any, ...] = (),
) -> None:
    """Populate and style a worksheet from a DataFrame."""
    ws = workbook.create_sheet(title=title)
    ws.views.sheetView[0].showGridLines = True

    headers = list(df.columns)
    ws.append(headers)

    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = CELL_BORDER

    ws.row_dimensions[1].height = 26

    highlight_col_idx = headers.index(highlight_column) + 1 if highlight_column in headers else None

    for row_idx, row in enumerate(df.itertuples(index=False, name=None), start=2):
        ws.append(list(row))
        should_highlight = (
            highlight_col_idx is not None
            and row[highlight_col_idx - 1] in highlight_values
        )
        row_fill = ALERT_FILL if should_highlight else (ALT_ROW_FILL if row_idx % 2 == 1 else None)

        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            cell.font = BODY_FONT
            cell.border = CELL_BORDER
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if isinstance(cell.value, datetime):
                cell.number_format = "yyyy-mm-dd hh:mm:ss"
            if row_fill is not None:
                cell.fill = row_fill

    ws.freeze_panes = "A2"
    if headers:
        last_col = get_column_letter(len(headers))
        last_row = max(len(df) + 1, 1)
        ws.auto_filter.ref = f"A1:{last_col}{last_row}"

    for col_idx, header in enumerate(headers, start=1):
        max_len = len(str(header))
        for val in df.iloc[:, col_idx - 1].tolist():
            if val is not None:
                max_len = max(max_len, len(str(val)))
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 4, 14), 48)


async def _fetch_sheet_dataframes(pool: asyncpg.Pool) -> dict[str, pd.DataFrame]:
    """Fetch all five reporting views concurrently from PostgreSQL."""
    all_calls_query = """
        SELECT
            cl.call_id,
            cl.created_at,
            cl.phone_number,
            c.full_name AS caller_name,
            c.preferred_language,
            cl.order_id,
            cl.purpose,
            cl.sub_category,
            cl.issue_summary,
            cl.needs_human,
            cl.call_status,
            cl.call_duration_sec
        FROM call_logs cl
        JOIN customers c ON c.customer_id = cl.customer_id
        ORDER BY cl.created_at DESC
    """
    callbacks_query = """
        SELECT
            hc.callback_id,
            hc.created_at,
            hc.caller_name,
            hc.phone_number,
            hc.order_id,
            hc.requested_slot,
            hc.escalation_reason,
            hc.agent_status,
            hc.assigned_agent,
            hc.call_id,
            hc.customer_id
        FROM human_callbacks hc
        ORDER BY (hc.agent_status = 'Pending') DESC, hc.created_at DESC
    """
    complaints_query = """
        SELECT
            cl.call_id,
            cl.created_at,
            cl.phone_number,
            c.full_name AS caller_name,
            cl.order_id,
            cl.sub_category,
            cl.issue_summary,
            cl.needs_human,
            cl.call_status
        FROM call_logs cl
        JOIN customers c ON c.customer_id = cl.customer_id
        WHERE cl.purpose = 'Complaint'
        ORDER BY cl.created_at DESC
    """
    appointments_query = """
        SELECT
            cl.call_id,
            cl.created_at,
            cl.phone_number,
            c.full_name AS caller_name,
            cl.order_id,
            cl.sub_category,
            hc.requested_slot,
            cl.issue_summary,
            COALESCE(hc.agent_status, cl.call_status) AS appointment_status
        FROM call_logs cl
        JOIN customers c ON c.customer_id = cl.customer_id
        LEFT JOIN human_callbacks hc ON hc.call_id = cl.call_id
        WHERE cl.purpose = 'Appointment'
        ORDER BY cl.created_at DESC
    """
    customers_query = """
        SELECT
            customer_id,
            phone_number,
            full_name,
            preferred_language,
            total_calls,
            created_at,
            updated_at
        FROM customers
        ORDER BY updated_at DESC
    """

    async with pool.acquire() as conn:
        all_calls_rows = await conn.fetch(all_calls_query)
        callbacks_rows = await conn.fetch(callbacks_query)
        complaints_rows = await conn.fetch(complaints_query)
        appointments_rows = await conn.fetch(appointments_query)
        customers_rows = await conn.fetch(customers_query)

    return {
        "1_All_Calls_Log": _records_to_dataframe(
            all_calls_rows,
            [
                "call_id",
                "created_at",
                "phone_number",
                "caller_name",
                "preferred_language",
                "order_id",
                "purpose",
                "sub_category",
                "issue_summary",
                "needs_human",
                "call_status",
                "call_duration_sec",
            ],
        ),
        "2_Human_Callback_Queue": _records_to_dataframe(
            callbacks_rows,
            [
                "callback_id",
                "created_at",
                "caller_name",
                "phone_number",
                "order_id",
                "requested_slot",
                "escalation_reason",
                "agent_status",
                "assigned_agent",
                "call_id",
                "customer_id",
            ],
        ),
        "3_Complaints": _records_to_dataframe(
            complaints_rows,
            [
                "call_id",
                "created_at",
                "phone_number",
                "caller_name",
                "order_id",
                "sub_category",
                "issue_summary",
                "needs_human",
                "call_status",
            ],
        ),
        "4_Appointments": _records_to_dataframe(
            appointments_rows,
            [
                "call_id",
                "created_at",
                "phone_number",
                "caller_name",
                "order_id",
                "sub_category",
                "requested_slot",
                "issue_summary",
                "appointment_status",
            ],
        ),
        "5_Customer_Profiles": _records_to_dataframe(
            customers_rows,
            [
                "customer_id",
                "phone_number",
                "full_name",
                "preferred_language",
                "total_calls",
                "created_at",
                "updated_at",
            ],
        ),
    }


def _build_workbook(sheets: dict[str, pd.DataFrame], output_path: Path) -> Path:
    """Render the 5-tab styled Excel workbook and replace the destination atomically."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    default_sheet = workbook.active
    workbook.remove(default_sheet)

    highlight_rules: dict[str, tuple[Optional[str], tuple[Any, ...]]] = {
        "1_All_Calls_Log": ("needs_human", (True,)),
        "2_Human_Callback_Queue": ("agent_status", ("Pending",)),
        "3_Complaints": ("needs_human", (True,)),
        "4_Appointments": ("appointment_status", ("Pending",)),
        "5_Customer_Profiles": (None, ()),
    }

    for tab_name, df in sheets.items():
        highlight_col, highlight_vals = highlight_rules[tab_name]
        _write_styled_sheet(
            workbook=workbook,
            title=tab_name,
            df=df,
            highlight_column=highlight_col,
            highlight_values=highlight_vals,
        )

    fd, tmp_name = tempfile.mkstemp(
        dir=str(output_path.parent),
        prefix=".tmp_amazon_support_",
        suffix=".xlsx",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        workbook.save(tmp_path)
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return output_path


async def export_master_workbook(
    output_path: str | Path = DEFAULT_WORKBOOK_NAME,
    db: Optional[VoiceDatabase] = None,
    database_url: Optional[str] = None,
) -> Path:
    """Query PostgreSQL asynchronously and atomically write Amazon_Support_Master.xlsx."""
    target = Path(output_path)
    if db is not None and db.pool is not None:
        sheets = await _fetch_sheet_dataframes(db.pool)
        return _build_workbook(sheets, target)

    pool = await asyncpg.create_pool(
        dsn=database_url or get_database_url(),
        min_size=1,
        max_size=5,
    )
    try:
        sheets = await _fetch_sheet_dataframes(pool)
        return _build_workbook(sheets, target)
    finally:
        await pool.close()


if __name__ == "__main__":
    exported = asyncio.run(export_master_workbook())
    print(f"Exported workbook to {exported.resolve()}")
