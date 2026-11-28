"""Output sanitization, formatting, and CSV formula-safety helpers."""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any, Iterable, Sequence

from rich.console import Console
from rich.table import Table

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_terminal_text(value: Any, max_len: int = 200) -> str:
    """Strip ASCII/C1 control characters and ANSI escapes before terminal output."""
    if value is None:
        return ""
    text = str(value)
    text = _CONTROL_CHAR_RE.sub(" ", text).strip()
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def sanitize_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula-injection prefixes in CSV cells."""
    if value is None:
        return ""
    text = _CONTROL_CHAR_RE.sub(" ", str(value))
    if text.startswith(_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def format_price_gbp(value: Any) -> str:
    """Format a numeric GBP price cleanly."""
    if value is None or value == "":
        return "—"
    try:
        return f"£{float(value):.2f}"
    except (TypeError, ValueError):
        return sanitize_terminal_text(value, 32)


def emit_json(payload: Any) -> None:
    """Write deterministic, banner-free JSON to stdout."""
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def emit_csv(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> None:
    """Write formula-safe CSV to stdout."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([sanitize_csv_cell(h) for h in headers])
    for row in rows:
        writer.writerow([sanitize_csv_cell(cell) for cell in row])
    print(buf.getvalue(), end="")


def render_table(title: str, columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    """Render a clean Rich table to stdout."""
    console = Console(stderr=False)
    table = Table(title=sanitize_terminal_text(title, 120), show_lines=False)
    for col in columns:
        table.add_column(sanitize_terminal_text(col, 64))
    for row in rows:
        table.add_row(*[sanitize_terminal_text(cell, 160) for cell in row])
    console.print(table)
