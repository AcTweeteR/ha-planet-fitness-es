"""Deterministic local Spanish reply parser for Planet Fitness watch contexts.

Runs 100% locally in Home Assistant OS with zero LLM or external API calls.
Only invoked when an unambiguous Planet Fitness watch selection or confirmation
context is active for the conversation.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .models import normalize_text

ReplyIntent = Literal[
    "select_index",
    "select_time",
    "select_first",
    "select_last",
    "confirm_single",
    "decline_continue",
    "cancel_search",
    "pause_search",
    "resume_search",
    "unknown",
]

_ORDINAL_WORDS: dict[str, int] = {
    "primera": 1,
    "primero": 1,
    "1a": 1,
    "1o": 1,
    "segunda": 2,
    "segundo": 2,
    "2a": 2,
    "2o": 2,
    "tercera": 3,
    "tercero": 3,
    "3a": 3,
    "3o": 3,
    "cuarta": 4,
    "cuarto": 4,
    "quinta": 5,
    "quinto": 5,
    "sexta": 6,
    "sexto": 6,
    "septima": 7,
    "septimo": 7,
    "octava": 8,
    "octavo": 8,
    "novena": 9,
    "noveno": 9,
    "decima": 10,
    "decimo": 10,
}

_PURE_NUMBER_RE = re.compile(
    r"^(?:(?:coge|reserva|elige|quiero|me\s+quedo\s+con|ponme)\s+)?(?:la\s+|el\s+|opcion\s+|numero\s+|n\s*)?([1-9]|10)$"
)
_ORDINAL_RE = re.compile(
    r"^(?:(?:coge|reserva|elige|quiero|me\s+quedo\s+con|ponme)\s+)?(?:la\s+|el\s+|opcion\s+)?("
    + "|".join(_ORDINAL_WORDS)
    + r")$"
)
_FIRST_RE = re.compile(
    r"^(?:(?:coge|reserva|elige|quiero|ponme)\s+)?(?:la\s+|el\s+)?(?:mas\s+temprana|mas\s+temprano|mas\s+pronto|primera|primero)$"
)
_LAST_RE = re.compile(
    r"^(?:(?:coge|reserva|elige|quiero|ponme)\s+)?(?:la\s+|el\s+)?(?:mas\s+tarde|mas\s+tardia|mas\s+tardio|ultima|ultimo)$"
)
_TIME_RE = re.compile(
    r"^(?:(?:coge|reserva|elige|quiero|ponme)\s+)?(?:(?:la\s+)?(?:de\s+)?(?:las?\s+)?)?([01]?\d|2[0-3]):([0-5]\d)$"
)
_SINGLE_CONFIRM_PHRASES: frozenset[str] = frozenset(
    {
        "si",
        "confirmar",
        "confirmo",
        "confirmada",
        "esa",
        "ese",
        "esta",
        "cogela",
        "cogelo",
        "reservala",
        "reservalo",
        "dale",
        "vale",
        "ok",
        "perfecto",
        "adelante",
        "si cogela",
        "si reservala",
        "si por favor",
        "si reservamela",
        "reservamela",
        "pillala",
    }
)
_DECLINE_CONTINUE_PHRASES: frozenset[str] = frozenset(
    {
        "no",
        "ninguna",
        "ninguno",
        "sigue buscando",
        "seguir buscando",
        "espera",
        "esperar",
        "otra",
        "no gracias",
        "ninguna sigue buscando",
        "paso",
    }
)
_CANCEL_SEARCH_PHRASES: frozenset[str] = frozenset(
    {
        "cancela",
        "cancelar",
        "cancela la busqueda",
        "cancelar la busqueda",
        "cancela busqueda",
        "deja de buscar",
        "olvidalo",
        "para la busqueda",
        "parar la busqueda",
        "deten la busqueda",
        "borra la busqueda",
        "anula la busqueda",
        "ya no busques",
    }
)
_PAUSE_SEARCH_PHRASES: frozenset[str] = frozenset(
    {
        "pausa",
        "pausar",
        "pausa la busqueda",
        "pausar la busqueda",
    }
)
_RESUME_SEARCH_PHRASES: frozenset[str] = frozenset(
    {
        "reanuda",
        "reanudar",
        "reanuda la busqueda",
        "vuelve a buscar",
        "volver a buscar",
        "retoma la busqueda",
    }
)


@dataclass(frozen=True)
class ParsedReply:
    """Result of deterministic Spanish reply parsing."""

    intent: ReplyIntent
    index: int | None = None
    time_hhmm: str | None = None
    raw_normalized: str = ""


def parse_user_reply(text: str | None) -> ParsedReply:
    """Parse short natural Spanish responses locally with zero LLM usage."""
    norm = normalize_text(text)
    # Strip punctuation EXCEPT ':' so HH:MM times like '16:40' stay intact
    cleaned = norm.replace("\ufe0f", "").replace("\u20e3", "")
    cleaned = re.sub(r"[?!.,;¡¿]+", " ", cleaned)
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        return ParsedReply(intent="unknown", raw_normalized="")

    # Reject complex modification requests so they pass through to Alfred/LLM
    if any(
        kw in cleaned
        for kw in (
            "despues de",
            "antes de",
            "mejor manana",
            "mejor busca",
            "cambia",
            "amplia",
            "entre las",
        )
    ):
        return ParsedReply(intent="unknown", raw_normalized=cleaned)

    if cleaned in _CANCEL_SEARCH_PHRASES:
        return ParsedReply(intent="cancel_search", raw_normalized=cleaned)
    if cleaned in _PAUSE_SEARCH_PHRASES:
        return ParsedReply(intent="pause_search", raw_normalized=cleaned)
    if cleaned in _RESUME_SEARCH_PHRASES:
        return ParsedReply(intent="resume_search", raw_normalized=cleaned)
    if cleaned in _DECLINE_CONTINUE_PHRASES:
        return ParsedReply(intent="decline_continue", raw_normalized=cleaned)
    if cleaned in _SINGLE_CONFIRM_PHRASES:
        return ParsedReply(intent="confirm_single", raw_normalized=cleaned)

    # Anchored first / earliest / last / latest shortcuts (never substring-match unrelated chat!)
    if _FIRST_RE.fullmatch(cleaned):
        return ParsedReply(intent="select_first", index=1, raw_normalized=cleaned)
    if _LAST_RE.fullmatch(cleaned):
        return ParsedReply(intent="select_last", raw_normalized=cleaned)

    # Anchored ordinal selection ("la segunda", "coge la tercera", "reserva la segunda")
    ord_match = _ORDINAL_RE.fullmatch(cleaned)
    if ord_match:
        return ParsedReply(
            intent="select_index",
            index=_ORDINAL_WORDS[ord_match.group(1)],
            raw_normalized=cleaned,
        )

    # Anchored numeric selection ("1", "2", "coge la 2", "reserva 3")
    num_match = _PURE_NUMBER_RE.fullmatch(cleaned)
    if num_match:
        return ParsedReply(
            intent="select_index",
            index=int(num_match.group(1)),
            raw_normalized=cleaned,
        )

    # Anchored specific HH:MM time ("la de las 16:40", "16:40", "reserva la de las 17:20")
    time_match = _TIME_RE.fullmatch(cleaned)
    if time_match:
        hh = int(time_match.group(1))
        mm = int(time_match.group(2))
        return ParsedReply(
            intent="select_time",
            time_hhmm=f"{hh:02d}:{mm:02d}",
            raw_normalized=cleaned,
        )

    return ParsedReply(intent="unknown", raw_normalized=cleaned)
