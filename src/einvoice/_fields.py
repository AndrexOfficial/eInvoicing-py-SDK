"""Un oggetto JSON letto campo per campo, con il percorso di ciò che non va.

Il JSON di :mod:`einvoice.serde` arriva da una coda, da un archivio, da una
richiesta HTTP, e un campo può avere qualunque tipo. Passarlo com'era ai modelli
dava ``number: null`` come fattura numero «None», ``"false"`` come vero, un IBAN
scritto al posto sbagliato come nessun IBAN, e per il resto un ``TypeError`` che
non diceva dove. Qui ogni campo si chiede per tipo: o è di quel tipo, o esce un
:class:`~einvoice.errors.ValidationError` con il suo percorso.

Due larghezze restano, perché chi scrive il JSON a mano ne ha bisogno: un numero
va bene dove serve un testo (il CAP ``10121``), e un campo facoltativo a ``null``
vale come assente.
"""
from __future__ import annotations

import base64
import json
import math
from collections.abc import Mapping
from contextlib import suppress
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any, TypeVar

from ._messages import kind_of, shown, shown_code
from .errors import ValidationError
from .money import D

__all__ = ["Fields", "load_json", "member", "optional_member"]

_E = TypeVar("_E", bound=Enum)


class _UnknownCode(ValidationError, ValueError):
    """Un codice fuori dall'elenco. Anche un ``ValueError``, che è ciò che dà un
    ``Enum``: chi lo intercettava continua a farlo."""


def member(kind: type[_E], value: object, where: str) -> _E:
    """La voce di un elenco, anche dal suo codice scritto come testo («N4», «TD04»).

    :raises ValidationError: il codice non è nell'elenco.
    """
    with suppress(ValueError):
        return kind(value)
    allowed = ", ".join(str(each.value) for each in kind)
    raise _UnknownCode(f"{where}: {shown_code(value)} non valido. Ammessi: {allowed}")


def optional_member(kind: type[_E], value: object, where: str) -> _E | None:
    """Come :func:`member`; niente, o la casella vuota di un modulo, è nessun codice."""
    return None if value in (None, "") else member(kind, value, where)


def load_json(raw: str | bytes) -> Any:
    """:func:`json.loads` per un testo che arriva da fuori.

    :raises ValidationError: non è JSON, non è UTF-8, ha troppi livelli, o porta
        ``NaN`` e ``Infinity``, che JSON non prevede e Python accetta.
    """
    def refuse(name: str) -> None:
        raise ValueError(f"{name} non è un numero")

    try:
        return json.loads(raw, parse_constant=refuse)
    except RecursionError:
        raise ValidationError("JSON non valido: troppi livelli uno dentro l'altro") from None
    except ValueError as exc:
        raise ValidationError(f"JSON non valido: {exc}") from exc


class Fields:
    """Un oggetto JSON e il punto del documento in cui sta."""

    __slots__ = ("_data", "_root", "name")

    def __init__(self, data: Any, name: str, *, root: bool = False):
        if not isinstance(data, Mapping):
            raise ValidationError(f"{name}: atteso un oggetto")
        self._data, self._root = data, root
        #: Il percorso, che apre ogni messaggio (``lines[0].discounts[1]``).
        self.name = name

    def path(self, key: str) -> str:
        return key if self._root else f"{self.name}.{key}"

    def __contains__(self, key: str) -> bool:
        return self._data.get(key) is not None

    def _wrong(self, key: str, wanted: str, value: Any) -> ValidationError:
        return ValidationError(f"{self.path(key)}: {wanted}, non {kind_of(value)}")

    def _need(self, key: str) -> Any:
        if key not in self:
            raise ValidationError(f"{self.name}: campo obbligatorio '{key}' mancante")
        return self._data[key]

    # ── testi ──────────────────────────────────────────────────────────

    def _text(self, key: str, value: Any) -> str:
        if isinstance(value, str):
            return value
        number = isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)
        if number and (isinstance(value, int) or math.isfinite(value)):
            with suppress(ValueError):      # oltre sys.get_int_max_str_digits()
                return str(value)
        raise self._wrong(key, "atteso un testo", value)

    def text(self, key: str) -> str | None:
        return self._text(key, self._data[key]) if key in self else None

    def required_text(self, key: str) -> str:
        return self._text(key, self._need(key))

    def texts(self, key: str) -> list[str]:
        return [self._text(f"{key}[{i}]", v) for i, v in enumerate(self._list(key))]

    # ── numeri ─────────────────────────────────────────────────────────

    def _amount(self, key: str, value: Any) -> Decimal:
        try:
            return D(value)
        except ValidationError as exc:
            raise ValidationError(f"{self.path(key)}: {exc}") from exc

    def amount(self, key: str) -> Decimal | None:
        return self._amount(key, self._data[key]) if key in self else None

    def required_amount(self, key: str) -> Decimal:
        return self._amount(key, self._need(key))

    def _whole(self, key: str, value: Any) -> int:
        if not isinstance(value, bool):
            with suppress(ValidationError):
                number = D(value)
                if number == number.to_integral_value():
                    return int(number)
        raise self._wrong(key, "atteso un numero intero", value)

    def whole(self, key: str) -> int | None:
        return self._whole(key, self._data[key]) if self._data.get(key) not in (None, "") else None

    def wholes(self, key: str) -> list[int]:
        return [self._whole(f"{key}[{i}]", v) for i, v in enumerate(self._list(key))]

    def flag(self, key: str) -> bool:
        """``true`` o ``false`` (anche 1 e 0, come li tiene qualche database)."""
        value = self._data.get(key)
        if value is None:
            return False
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        raise self._wrong(key, "atteso true o false", value)

    # ── date e codici ──────────────────────────────────────────────────

    def day(self, key: str) -> date | None:
        return self.required_day(key) if self._data.get(key) not in (None, "") else None

    def required_day(self, key: str) -> date:
        value = self._need(key)
        if isinstance(value, date) and not isinstance(value, datetime):
            return value
        if isinstance(value, str):
            with suppress(ValueError):
                return date.fromisoformat(value)
        raise ValidationError(
            f"{self.path(key)}: data non valida ({shown(value)}), attesa YYYY-MM-DD")

    def instant(self, key: str) -> datetime | None:
        value = self._data.get(key)
        if value in (None, "") or isinstance(value, datetime):
            return value or None
        if isinstance(value, str):
            with suppress(ValueError):
                return datetime.fromisoformat(value)
        raise ValidationError(
            f"{self.path(key)}: data e ora non valide ({shown(value)}), attese in ISO 8601")

    def choice(self, kind: type[_E], key: str) -> _E | None:
        return optional_member(kind, self._data.get(key), self.path(key))

    def required_choice(self, kind: type[_E], key: str) -> _E:
        found = self.choice(kind, key)
        if found is None:
            raise ValidationError(f"{self.name}: campo obbligatorio '{key}' mancante")
        return found

    # ── oggetti, liste, contenuti ──────────────────────────────────────

    def _list(self, key: str) -> list[Any]:
        value = self._data.get(key)
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
            raise self._wrong(key, "attesa una lista", value)
        return list(value)

    def object(self, key: str) -> Fields | None:
        return Fields(self._data[key], self.path(key)) if key in self else None

    def required_object(self, key: str) -> Fields:
        return Fields(self._need(key), self.path(key))

    def objects(self, key: str) -> list[Fields]:
        return [Fields(v, f"{self.path(key)}[{i}]") for i, v in enumerate(self._list(key))]

    def required_objects(self, key: str) -> list[Fields]:
        self._need(key)
        return self.objects(key)

    def binary(self, key: str) -> bytes:
        """Un contenuto in base64, anche spezzato in righe."""
        value = self._need(key)
        if isinstance(value, str):
            with suppress(ValueError):
                return base64.b64decode(value.encode("ascii").translate(None, b" \t\r\n"),
                                        validate=True)
        raise ValidationError(f"{self.path(key)}: base64 non valido")
