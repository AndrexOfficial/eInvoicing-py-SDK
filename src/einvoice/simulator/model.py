"""La richiesta e la risposta, senza una libreria HTTP di mezzo.

I servizi del simulatore leggono un :class:`SimRequest` e restituiscono un
:class:`SimResponse`. Le stesse due classi arrivano dal filo degli adattatori
(``httpx``) e dal server locale (``http.server``): un fornitore è scritto una
volta sola e risponde allo stesso modo a entrambi.

Quello che HTTP non sa dire con un codice di stato è un'eccezione:
:class:`NotSent` (niente è partito) e :class:`AnswerLost` (la richiesta è
partita, la risposta non è mai arrivata).
"""
from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

__all__ = [
    "SimRequest", "SimResponse", "NotSent", "AnswerLost",
    "json_response", "text_response", "xml_response", "decode_base64",
]


class NotSent(Exception):
    """Il collegamento non si è aperto: al fornitore non è arrivato niente."""


class AnswerLost(Exception):
    """La richiesta è partita e la risposta non è arrivata.

    ``processed`` dice al simulatore (mai all'adattatore, che non può saperlo)
    se il fornitore l'ha elaborata.
    """

    def __init__(self, message: str, *, processed: bool) -> None:
        super().__init__(message)
        self.processed = processed


@dataclass(frozen=True)
class SimRequest:
    """Una richiesta HTTP arrivata al simulatore."""

    method: str
    #: Il percorso com'è nell'indirizzo, ancora codificato (``%2F`` resta tale).
    path: str
    query: Mapping[str, str] = field(default_factory=dict)
    #: I nomi sono minuscoli.
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    host: str = ""

    @classmethod
    def build(cls, method: str, url: str, headers: Mapping[str, str] | None = None,
              body: bytes = b"") -> SimRequest:
        """Una richiesta da un indirizzo intero o da un percorso."""
        parts = urlsplit(url)
        return cls(method=method.upper(), path=parts.path or "/",
                   query=dict(parse_qsl(parts.query, keep_blank_values=True)),
                   headers={k.lower(): v for k, v in (headers or {}).items()},
                   body=body, host=parts.netloc)

    def header(self, name: str) -> str:
        return self.headers.get(name.lower(), "")

    @property
    def segments(self) -> tuple[str, ...]:
        """I pezzi del percorso, decodificati uno per uno."""
        return tuple(unquote(part) for part in self.path.split("/") if part)

    def json(self) -> Any:
        """Il corpo come JSON; ``None`` se non lo è."""
        try:
            return json.loads(self.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def json_object(self) -> dict[str, Any]:
        """Il corpo come oggetto JSON; vuoto se è altro."""
        found = self.json()
        return found if isinstance(found, dict) else {}

    def form(self) -> dict[str, str]:
        """Il corpo come ``application/x-www-form-urlencoded``."""
        return dict(parse_qsl(self.body.decode("utf-8", "replace"), keep_blank_values=True))

    def credentials(self) -> tuple[str, str]:
        """``(schema, valore)`` dell'intestazione ``Authorization``, lo schema minuscolo."""
        scheme, _, value = self.header("Authorization").partition(" ")
        return scheme.lower(), value.strip()


@dataclass(frozen=True)
class SimResponse:
    """La risposta del fornitore simulato."""

    status: int = 200
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def with_headers(self, **headers: str) -> SimResponse:
        """La stessa risposta con altre intestazioni (``Retry_After="2"``)."""
        added = {name.replace("_", "-"): value for name, value in headers.items()}
        return SimResponse(self.status, {**self.headers, **added}, self.body)


def json_response(payload: Any, status: int = 200) -> SimResponse:
    return SimResponse(status, {"Content-Type": "application/json"},
                       json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def text_response(text: str, status: int = 200, mime: str = "text/html; charset=utf-8") -> SimResponse:
    return SimResponse(status, {"Content-Type": mime}, text.encode("utf-8"))


def xml_response(content: bytes | str, status: int = 200,
                 mime: str = "text/xml; charset=utf-8") -> SimResponse:
    body = content.encode("utf-8") if isinstance(content, str) else content
    return SimResponse(status, {"Content-Type": mime}, body)


def decode_base64(value: Any) -> bytes | None:
    """I byte dietro un campo base64; ``None`` se il campo non lo è."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return base64.b64decode("".join(value.split()), validate=True)
    except (binascii.Error, ValueError):
        return None
