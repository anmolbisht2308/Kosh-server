"""Formatting shared by the assistant's modules: rupees in Indian style, percentages, and cleaning names that came
from uploaded statements before they reach a prompt."""

from __future__ import annotations

import re
import unicodedata


def _group(n: int) -> str:
    """12,34,567: Indian digit grouping."""
    s = str(abs(n))
    if len(s) <= 3:
        return s
    head, tail = s[:-3], s[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    if head:
        parts.insert(0, head)
    return ",".join(parts) + "," + tail


def rupees(x: float | None, signed: bool = False) -> str:
    if x is None:
        return "unknown"
    n = round(x)
    sign = "-" if n < 0 else ("+" if signed and n > 0 else "")
    return f"{sign}₹{_group(n)}"


def short_rupees(x: float | None) -> str:
    """₹12.3 L / ₹1.24 Cr for big totals."""
    if x is None:
        return "unknown"
    a = abs(x)
    sign = "-" if x < 0 else ""
    if a >= 1e7:
        return f"{sign}₹{a / 1e7:.2f} Cr"
    if a >= 1e5:
        return f"{sign}₹{a / 1e5:.2f} L"
    return rupees(x)


def pct(x: float | None, digits: int = 1, signed: bool = False) -> str:
    if x is None:
        return "unknown"
    return f"{x * 100:+.{digits}f}%" if signed else f"{x * 100:.{digits}f}%"


_UNSAFE = re.compile(r"[<>\[\]{}`|*_#\\]")


def clean(text: object, limit: int = 90) -> str:
    """A name from a statement, safe to put in a prompt and a table: no control or zero-width characters, no markup,
    one line, capped. Statement text is data; this keeps it from looking like instructions or formatting."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = "".join(ch for ch in s if unicodedata.category(ch)[0] != "C")  # control, format (zero-width), private use
    s = _UNSAFE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit].rstrip() or "Unnamed holding"
