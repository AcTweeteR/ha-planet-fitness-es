"""Single-use, requester- and chat-bound confirmation challenges for write operations."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .const import (
    DEFAULT_CONFIRMATION_TTL_SECONDS,
    MAX_ACTIVE_CONFIRMATIONS,
    MAX_CONFIRMATION_TTL_SECONDS,
)
from .models import normalize_text


@dataclass
class PendingConfirmation:
    """One single-use confirmation bound to requester, chat, operation, and snapshot."""

    token: str
    entry_id: str
    operation_type: str
    requester_id: str
    chat_id: str
    summary: str
    params: dict[str, Any]
    created_at: datetime
    expires_at: datetime
    consumed: bool = False
    consumed_at: datetime | None = None


class ConfirmationStore:
    """In-memory bounded store of single-use confirmation tokens."""

    def __init__(self) -> None:
        self._items: dict[str, PendingConfirmation] = {}

    def _purge(self, now: datetime) -> None:
        expired = [
            tok
            for tok, item in self._items.items()
            if item.expires_at <= now
            or (
                item.consumed
                and item.consumed_at is not None
                and now - item.consumed_at > timedelta(minutes=15)
            )
        ]
        for tok in expired:
            self._items.pop(tok, None)

    def create(
        self,
        *,
        entry_id: str,
        operation_type: str,
        requester_id: str,
        chat_id: str,
        summary: str,
        params: dict[str, Any],
        ttl_seconds: int = DEFAULT_CONFIRMATION_TTL_SECONDS,
        now: datetime | None = None,
    ) -> PendingConfirmation:
        """Create a new single-use confirmation challenge without evicting live tokens."""
        ts = now or datetime.now(UTC)
        self._purge(ts)
        active_count = sum(1 for i in self._items.values() if not i.consumed)
        if active_count >= MAX_ACTIVE_CONFIRMATIONS:
            raise ValueError("Too many active pending confirmation challenges")

        bounded_ttl = max(30, min(int(ttl_seconds), MAX_CONFIRMATION_TTL_SECONDS))
        norm_req = normalize_text(requester_id)
        norm_chat = normalize_text(chat_id)
        if not norm_req or not norm_chat:
            raise ValueError("requester_id and chat_id must be non-empty")

        token = secrets.token_urlsafe(12)
        item = PendingConfirmation(
            token=token,
            entry_id=entry_id,
            operation_type=operation_type,
            requester_id=norm_req,
            chat_id=norm_chat,
            summary=summary,
            params=dict(params),
            created_at=ts,
            expires_at=ts + timedelta(seconds=bounded_ttl),
        )
        self._items[token] = item
        return item

    def consume(
        self,
        *,
        token: str,
        requester_id: str,
        chat_id: str,
        entry_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[PendingConfirmation | None, str | None]:
        """Validate and atomically consume a confirmation token."""
        ts = now or datetime.now(UTC)
        item = self._items.get(token.strip())
        if item is None:
            return None, "invalid_or_unknown_token"
        if item.consumed:
            return None, "token_already_used"
        if ts >= item.expires_at:
            self._items.pop(item.token, None)
            return None, "token_expired"
        if entry_id and item.entry_id != entry_id:
            return None, "entry_mismatch"
        if normalize_text(requester_id) != item.requester_id:
            return None, "requester_mismatch"
        if normalize_text(chat_id) != item.chat_id:
            return None, "chat_mismatch"

        item.consumed = True
        item.consumed_at = ts
        return item, None

    def clear_entry(self, entry_id: str) -> None:
        """Remove all confirmations for an unloaded/removed config entry."""
        for tok in [t for t, it in self._items.items() if it.entry_id == entry_id]:
            self._items.pop(tok, None)
