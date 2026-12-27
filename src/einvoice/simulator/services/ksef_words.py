"""Ciò che KSeF dice: codici, testi, forme degli errori.

Dall'OpenAPI pubblica (``https://api-test.ksef.mf.gov.pl/docs/v2/openapi.json``,
2.11.0-te, letta il 2026-12-26). I testi polacchi sono quelli del documento.

Il corpo di un 5xx e di un indirizzo sconosciuto non è documentato: qui segue la
forma dei 401 e 403 (``application/problem+json``).
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ..model import SimResponse, json_response

__all__ = ["INVOICE_STATUS", "SESSION_CLOSED", "invoice_code", "exception", "problem",
           "too_many", "unauthenticated", "not_permitted", "gone"]

#: ``SessionInvoiceStatusResponse.status``: codice → testo.
INVOICE_STATUS = {
    100: "Faktura przyjęta do dalszego przetwarzania",
    150: "Trwa przetwarzanie",
    200: "Sukces",
    405: "Przetwarzanie anulowane z powodu błędu sesji",
    410: "Nieprawidłowy zakres uprawnień",
    415: "Brak możliwości wysyłania faktury z załącznikiem",
    430: "Błąd weryfikacji pliku faktury",
    435: "Błąd odszyfrowania pliku",
    440: "Duplikat faktury",
    450: "Błąd weryfikacji semantyki dokumentu faktury",
    500: "Nieznany błąd (500)",
    550: "Operacja została anulowana przez system",
}
#: «Sesja interaktywna zamknięta».
SESSION_CLOSED = 170

_DESCRIPTIONS = {
    21001: "Nieczytelna treść.",
    21111: "Nieprawidłowe wyzwanie autoryzacyjne.",
    21155: "Przekroczono dozwoloną liczbę faktur w sesji.",
    21164: "Faktura o podanym identyfikatorze nie istnieje.",
    21173: "Brak sesji o wskazanym numerze referencyjnym.",
    21175: "Wynik zapytania o podanym identyfikatorze nie istnieje.",
    21180: "Status sesji nie pozwala na wykonanie operacji.",
    21182: "Osiągnięto limit trwających eksportów.",
    21183: "Zakres filtrowania wykracza poza dostępny zakres danych.",
    21301: "Brak autoryzacji.",
    21304: "Brak uwierzytelnienia.",
    21402: "Nieprawidłowy rozmiar pliku.",
    21403: "Nieprawidłowy skrót pliku.",
    21405: "Błąd walidacji danych wejściowych.",
    21470: "Przesłany identyfikator klucza jest nieznany lub wskazuje na wycofany klucz.",
}


def invoice_code(codes: tuple[str, ...]) -> int:
    """Il codice di KSeF per i rilievi della rete simulata.

    Un codice scritto nello scenario (``rejected:430``) vale com'è.
    """
    for code in codes:
        if code.isdigit() and int(code) in INVOICE_STATUS and int(code) >= 400:
            return int(code)
        if code == "MOCK-DUPLICATE":
            return 440
    return 450


def exception(code: int, at: datetime, *details: str) -> SimResponse:
    """Un 400 nella forma ``ExceptionResponse``."""
    return json_response({"exception": {
        "exceptionDetailList": [{"exceptionCode": code, "exceptionDescription": _DESCRIPTIONS[code],
                                 "details": list(details) or None}],
        "referenceNumber": None, "serviceCode": "SIMULATOR", "serviceCtx": "einvoice",
        "serviceName": "einvoice.simulator", "timestamp": at.isoformat()}}, 400)


def problem(status: int, title: str, detail: str, at: datetime, path: str = "",
            **fields: Any) -> SimResponse:
    """Un errore in ``application/problem+json``."""
    body = {"title": title, "status": status, "detail": detail, "instance": path or None,
            "traceId": "simulator", "timestamp": at.isoformat(), **fields}
    return SimResponse(status, {"Content-Type": "application/problem+json"},
                       json.dumps(body, ensure_ascii=False).encode("utf-8"))


def unauthenticated(at: datetime) -> SimResponse:
    return problem(401, "Unauthorized", "Wymagane jest uwierzytelnienie.", at)


def not_permitted(at: datetime) -> SimResponse:
    return problem(
        403, "Forbidden",
        "Brak wymaganych uprawnień do wykonania operacji w bieżącym kontekście.", at,
        reasonCode="missing-permissions",
        security={"requiredAnyOfPermissions": ["InvoiceWrite"], "presentPermissions": []})


def gone(at: datetime) -> SimResponse:
    return problem(410, "Gone", "Operacja wygasła i nie jest już dostępna.", at)


def too_many(detail: str) -> SimResponse:
    return json_response({"status": {"code": 429, "description": "Too Many Requests",
                                     "details": [detail]}}, 429)
