"""Route modules for the FastAPI web UI."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter

from ..context import AppContext
from . import archives, auth, changes, duplicates, media, plans, review, setup

ROUTERS: tuple[Callable[[AppContext], APIRouter], ...] = (
    auth.router,
    setup.router,
    duplicates.router,
    review.router,
    archives.router,
    plans.router,
    changes.router,
    media.router,
)

__all__ = ["ROUTERS"]
