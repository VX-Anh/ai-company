"""Repo của một ticket: một chỗ duy nhất để policy, graph, cổng trước review và tool cùng dùng."""

from __future__ import annotations

from aico.core.models import Ticket

# Repo của ticket không ghi `project` khi runtime cũng không đặt AICO_DEFAULT_PROJECT.
FALLBACK_PROJECT = "group/pilot-repo"


def effective_default_project(configured: str | None) -> str:
    """Repo mặc định hiệu lực: AICO_DEFAULT_PROJECT, không đặt thì FALLBACK_PROJECT."""
    return configured or FALLBACK_PROJECT


def resolve_project(ticket: Ticket, default_project: str | None) -> str | None:
    """Repo của ticket: trường `project`, thiếu thì repo mặc định (truyền repo hiệu lực vào đây)."""
    return ticket.project or default_project
