"""Una richiesta letta come la legge il fornitore: chi entra, i campi di un modulo,
le sue parti, la firma di una notifica.

Serve alle prove che ricostruiscono un contratto pubblico. Le letture sono quelle
della libreria standard, così la richiesta non si confronta col codice che l'ha scritta.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from datetime import datetime
from email import message_from_bytes
from typing import NamedTuple
from urllib.parse import parse_qs

import httpx


class Part(NamedTuple):
    """Una parte di un modulo ``multipart/form-data``."""

    filename: str | None
    kind: str
    content: bytes


def basic(username: str, password: str = "") -> str:
    """L'intestazione ``Authorization`` dell'accesso Basic."""
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def form(request: httpx.Request) -> dict[str, str]:
    """I campi di un modulo ``application/x-www-form-urlencoded``."""
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    found = parse_qs(request.content.decode(), strict_parsing=True, keep_blank_values=True)
    assert all(len(values) == 1 for values in found.values()), "un campo ripetuto"
    return {name: values[0] for name, values in found.items()}


def parts(request: httpx.Request) -> dict[str, Part]:
    """Le parti di un modulo, per nome."""
    kind = request.headers["content-type"]
    assert kind.startswith("multipart/form-data; boundary=")
    message = message_from_bytes(f"Content-Type: {kind}\r\n\r\n".encode() + request.content)
    listed = [(str(part.get_param("name", header="content-disposition")),
               Part(part.get_filename(), part.get_content_type(), part.get_payload(decode=True)))
              for part in message.get_payload()]
    assert len(dict(listed)) == len(listed), "una parte ripetuta"
    return dict(listed)


def stamped(body: bytes, secret: str, at: datetime) -> str:
    """``t=<secondi>,v1=<firma>``: HMAC-SHA256 di «secondi.corpo», in esadecimale."""
    stamp = str(int(at.timestamp()))
    digest = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={digest}"
