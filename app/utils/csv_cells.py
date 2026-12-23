"""Cells of exported CSV files."""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

_FORMULA_STARTS = ("=", "+", "-", "@", "＝", "＋", "－", "＠")


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def safe_row(row: Iterable[Any]) -> list[Any]:
    """The row, with text that a spreadsheet would run as a formula marked as text (a leading ').

    Names, notes and what a device or website answered end up in these files.
    """
    return [
        "'" + cell
        if isinstance(cell, str) and cell.lstrip(" \t\r\n\ufeff\0").startswith(_FORMULA_STARTS) and not _is_number(cell)
        else cell
        for cell in row
    ]
