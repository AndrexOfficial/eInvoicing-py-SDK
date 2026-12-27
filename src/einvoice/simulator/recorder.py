"""Il registro degli scambi: cosa è partito e cosa è tornato.

    wire.log.exchanges[-1].request_json()            # il corpo dell'ultima richiesta
    wire.log.save("aruba.json")                      # senza credenziali né dati personali
    compare_logs(prima.log, dopo.log)                # cosa cambia fra due versioni

Le credenziali non entrano mai nel registro, nemmeno in memoria. I dati
personali ci restano finché vive il processo, perché le prove devono poterli
guardare, e spariscono quando il registro si salva: un documento diventa
``«file: 4213 byte»``, un nome ``«testo 3, 14 caratteri»``
(:mod:`einvoice.simulator.privacy`). ``save(…, personal_data=True)`` li tiene,
per chi lo chiede.
"""
from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..errors import ValidationError
from .model import SimRequest, SimResponse
from .privacy import MASK, Anonymizer, clean_body, clean_headers, is_secret

__all__ = ["Exchange", "ExchangeLog", "Difference", "compare", "load", "LOG_FORMAT"]

LOG_FORMAT = "einvoice-simulator-log/1"
#: Quanti scambi restano in memoria.
_REMEMBER = 1000


@dataclass(frozen=True)
class Exchange:
    """Una richiesta e la sua risposta."""

    number: int
    at: datetime
    #: ``auth``, ``send``, ``status``… ``unknown`` se l'indirizzo non esiste.
    operation: str
    method: str
    path: str
    query: dict[str, str] = field(default_factory=dict)
    request_headers: dict[str, str] = field(default_factory=dict)
    request_body: bytes = field(default=b"", repr=False)
    #: ``answered``, ``not_sent`` (niente è partito) o ``answer_lost``.
    outcome: str = "answered"
    #: Il guasto messo in scena, se c'era.
    fault: str | None = None
    #: Il codice HTTP o SMTP; ``OK``, ``NO``, ``BYE`` per IMAP.
    status: int | str | None = None
    response_headers: dict[str, str] = field(default_factory=dict)
    response_body: bytes = field(default=b"", repr=False)
    #: I pezzi del percorso che sono di chi chiama, non parole dell'API.
    private: tuple[str, ...] = ()

    def request_json(self) -> Any:
        return json.loads(self.request_body)

    def response_json(self) -> Any:
        return json.loads(self.response_body)

    def to_dict(self, anonymizer: Anonymizer | None = None, *,
                requests: Anonymizer | None = None) -> dict[str, Any]:
        """Lo scambio come dati; con ``anonymizer`` senza quelli personali.
        ``requests`` è quello delle richieste, se è un altro."""
        a, told = requests or anonymizer, anonymizer
        sent, received = (h.get("content-type", "") for h in (
            self.request_headers, self.response_headers))
        return {
            "number": self.number, "at": self.at.isoformat(), "operation": self.operation,
            "method": self.method, "path": a.path(self.path, self.private) if a else self.path,
            "query": a.tree(self.query) if a else self.query,
            "request_headers": a.tree(self.request_headers) if a else self.request_headers,
            "request_body": a.body(self.request_body, sent) if a else _readable(self.request_body),
            "outcome": self.outcome, "fault": self.fault, "status": self.status,
            "response_headers": told.tree(self.response_headers) if told else self.response_headers,
            "response_body": told.body(self.response_body, received) if told else _readable(
                self.response_body),
        }

    def __str__(self) -> str:
        end = self.status if self.outcome == "answered" else self.outcome
        return (f"#{self.number} {self.operation}: {self.method} {self.path} → {end}"
                + (f" [{self.fault}]" if self.fault else ""))


def _readable(body: bytes) -> Any:
    if not body:
        return None
    text = body.decode("utf-8", "backslashreplace")
    try:
        return json.loads(text)
    except ValueError:
        return text


class ExchangeLog:
    """Gli scambi di un fornitore simulato, dal più vecchio."""

    def __init__(self, provider: str, shape: str = "") -> None:
        self.provider = provider
        self.shape = shape
        self._exchanges: deque[Exchange] = deque(maxlen=_REMEMBER)
        self._count = 0

    @property
    def exchanges(self) -> list[Exchange]:
        return list(self._exchanges)

    def __iter__(self) -> Iterator[Exchange]:
        return iter(self.exchanges)

    def __len__(self) -> int:
        return len(self._exchanges)

    def of(self, operation: str) -> list[Exchange]:
        """Gli scambi di una sola operazione (``send``, ``status``…)."""
        return [e for e in self._exchanges if e.operation == operation]

    def clear(self) -> None:
        self._exchanges.clear()
        self._count = 0

    def add(self, at: datetime, operation: str, request: SimRequest,
            response: SimResponse | None, *, fault: str | None = None,
            outcome: str = "answered", status: int | str | None = None,
            private: tuple[str, ...] = ()) -> Exchange:
        """Registra uno scambio. ``status`` serve ai protocolli che non hanno i
        codici di HTTP."""
        self._count += 1
        answer = response or SimResponse(status=0)
        exchange = Exchange(
            number=self._count, at=at, operation=operation, method=request.method,
            path=request.path,
            query={name: MASK if is_secret(name) else value for name, value in request.query.items()},
            request_headers=clean_headers(request.headers),
            request_body=clean_body(request.body, request.header("Content-Type")),
            outcome=outcome, fault=fault,
            status=status or (response.status or None if response else None),
            response_headers=clean_headers(answer.headers),
            response_body=clean_body(answer.body, answer.headers.get("Content-Type", "")), private=private)
        self._exchanges.append(exchange)
        return exchange

    def to_dict(self, *, personal_data: bool = False) -> dict[str, Any]:
        """Il registro come dati. Senza ``personal_data`` nessun nome, partita
        IVA, indirizzo o documento."""
        anonymizer = None if personal_data else Anonymizer()
        return {"format": LOG_FORMAT, "provider": self.provider, "shape": self.shape,
                "simulated": True, "personal_data": personal_data,
                "exchanges": [e.to_dict(anonymizer) for e in self._exchanges]}

    def save(self, path: str | Path, *, personal_data: bool = False) -> Path:
        """Scrive il registro in un file JSON e ne restituisce il percorso."""
        target = Path(path)
        target.write_text(json.dumps(self.to_dict(personal_data=personal_data),
                                     ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return target


# ── rileggere e confrontare ────────────────────────────────────────────────


def load(path: str | Path) -> dict[str, Any]:
    """Un registro salvato.

    :raises ValidationError: il file non è un registro del simulatore.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValidationError(f"Registro del simulatore non leggibile: {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != LOG_FORMAT:
        raise ValidationError(f"{path}: non è un registro del simulatore ({LOG_FORMAT})")
    return data


@dataclass(frozen=True)
class Difference:
    """Un punto in cui due registri non coincidono."""

    #: ``exchanges[2].request_body.companyId``
    where: str
    before: Any
    after: Any

    def __str__(self) -> str:
        return f"{self.where}: {self.before!r} → {self.after!r}"


#: Ciò che cambia a ogni esecuzione senza voler dire niente.
_VOLATILE = frozenset({"at", "content-length", "host", "user-agent", "timestampms",
                       "encryptedinvoicecontent", "encryptedinvoicehash", "encryptedtoken",
                       # L'istante e l'impronta che firmano le chiamate di Apix.
                       "t", "d",
                       # Basware vuole un UUID nuovo a ogni richiesta.
                       "x-bw-request-id",
                       # Nei messaggi di posta.
                       "date", "message-id", "x-riferimento-message-id"})
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}[\d:.]*(?:Z|[+-]\d{2}:?\d{2})?"
                      r"|\d{2}-[A-Z][a-z]{2}-\d{4}")
_IDENTIFIER = re.compile(r"A?-?SIM-?[0-9A-Za-z~.:_\-]+|\b9\d{11}(?:\d{3})?\b|[0-9A-Z\-]*FA15E[0-9A-F\-]+"
                         r"|(?:\d{10}|«NIP»)-\d{8}-MOCK[0-9A-F\-]+|MOCK-?[0-9A-Z]{10,}|mock-[0-9a-f\-]{36}"
                         r"|MIMEBoundary_\w+|[0-9a-f]{32}@einvoice")
#: Il segno che separa le parti di un messaggio, scelto a caso ogni volta.
_BOUNDARY = re.compile(r"boundary=(?:\"[^\"]*\"|[^;\s]+)")


class _Plain:
    """Un registro senza istanti e con gli identificativi numerati in ordine."""

    def __init__(self) -> None:
        self._ids: dict[str, int] = {}

    def __call__(self, value: Any) -> Any:
        if isinstance(value, dict):
            return {k: self(v) for k, v in value.items() if k.lower() not in _VOLATILE}
        if isinstance(value, list):
            return [self(v) for v in value]
        if not isinstance(value, str):
            return value
        return _IDENTIFIER.sub(
            lambda m: f"«id {self._ids.setdefault(m[0], len(self._ids) + 1)}»",
            _INSTANT.sub("«istante»", _BOUNDARY.sub("boundary=…", value)))


def compare(before: ExchangeLog | dict[str, Any],
            after: ExchangeLog | dict[str, Any]) -> list[Difference]:
    """Le differenze fra due registri: due versioni dell'adattatore, o ieri e oggi.

    Istanti, identificativi e parti cifrate cambiano a ogni esecuzione e non contano. In
    un registro salvato i testi non ci sono più: di uno cambiato si vede solo la
    lunghezza. Fra due registri in memoria si vede anche che è un altro testo, senza
    scriverlo.
    """
    left, right = (log.to_dict() if isinstance(log, ExchangeLog) else log for log in (before, after))
    if isinstance(before, ExchangeLog) and isinstance(after, ExchangeLog):
        seen: dict[str, int] = {}
        left, right = ({"exchanges": [e.to_dict(told, requests=sent) for e in log]}
                       for log, told, sent in ((before, Anonymizer(), Anonymizer(seen)),
                                               (after, Anonymizer(), Anonymizer(seen))))
    return list(_differences(_Plain()(left).get("exchanges"), _Plain()(right).get("exchanges"), "exchanges"))


def _differences(before: Any, after: Any, where: str) -> Iterator[Difference]:
    if isinstance(before, dict) and isinstance(after, dict):
        for name in sorted(set(before) | set(after)):
            yield from _differences(before.get(name), after.get(name), f"{where}.{name}")
    elif isinstance(before, list) and isinstance(after, list):
        for index in range(max(len(before), len(after))):
            yield from _differences(before[index] if index < len(before) else None,
                                    after[index] if index < len(after) else None,
                                    f"{where}[{index}]")
    elif before != after:
        yield Difference(where, before, after)
