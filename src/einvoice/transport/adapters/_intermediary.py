"""Ciò che hanno in comune gli intermediari italiani: di quale azienda sono le fatture
ricevute, e com'è scritto il file.

Un account può tenere più aziende. Senza ``company_id`` si leggono le fatture di tutte; con
``company_id`` solo le sue, col filtro che il fornitore documenta.
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import re
from dataclasses import replace
from typing import Any, ClassVar, TypeVar
from urllib.parse import parse_qs, quote

from ...errors import ProviderError
from .._fields import read_path
from .._hub_inbound import _is_document
from ..generic_hub import GenericHubTransport
from ..presets.facts import EvidenceShape, InboxShape, ResponseShape

__all__ = ["ItalianIntermediary"]

_T = TypeVar("_T", InboxShape, EvidenceShape, ResponseShape)
#: Una partita IVA (o il codice fiscale di una società), col prefisso o senza; il codice
#: fiscale di una persona.
_TAX_ID = re.compile(r"(?:IT)?(\d{11})|([A-Z0-9]{16})")


class ItalianIntermediary(GenericHubTransport):
    """Un hub che riceve FatturaPA per una o più aziende."""

    #: Il parametro con cui l'elenco si restringe a un'azienda. Vuoto: non ne ha uno.
    company_parameter: ClassVar[str] = ""
    promises_identifier = True

    def _own(self, knob: str) -> bool:
        """Chi chiama ha portato la sua forma (``extra["inbox"]``…), e quella resta com'è."""
        return self.config.extra.get(knob) is not None

    async def _call(self, method: str, path: str, **sent: Any) -> dict:
        """I parametri viaggiano fuori dall'indirizzo: un errore lo mostra, e fra loro c'è una
        partita IVA o il nome di un file."""
        address, _, query = path.partition("?")
        if query:
            sent["params"] = parse_qs(query, keep_blank_values=True)
        return await super()._call(method, address, **sent)

    # ── di quale azienda ───────────────────────────────────────────────
    def _tax_ids(self) -> list[str]:
        """Le partite IVA e i codici fiscali in ``company_id``, separati da virgole, senza
        il prefisso del paese.

        :raises ProviderError: c'è scritto altro. Di un'azienda che non conosce il fornitore
            dà un elenco vuoto, che si legge «non è arrivato niente».
        """
        written = "".join((self.config.company_id or "").split()).upper()
        found = [_TAX_ID.fullmatch(one) for one in written.split(",") if one]
        if not all(found):
            raise ProviderError(f"{self.name}: 'company_id' non porta partite IVA o codici fiscali italiani, separati "
                                "da virgole. La richiesta non è partita.")
        return [one[1] or one[2] for one in found if one]

    def _company(self) -> str:
        """Il valore di :attr:`company_parameter`. Vuoto: tutte le aziende dell'account."""
        return ",".join(self._tax_ids())

    def _required(self, knob: str, kind: type[_T], operation: str) -> _T:
        """La forma del preset, con l'elenco ristretto all'azienda."""
        shape = super()._required(knob, kind, operation)
        if not isinstance(shape, InboxShape) or not self.company_parameter or self._own(knob):
            return shape
        company = self._company()
        if not company:
            return shape
        return replace(shape, path=f"{shape.path}&{self.company_parameter}={quote(company, safe='')}")

    # ── il file ────────────────────────────────────────────────────────
    def _content(self, answer: dict[str, Any], field: str) -> bytes:
        """Il file di un campo. Prima si prova il base64: quello di una fattura firmata si
        legge anche come una firma scritta in testo, e resterebbe com'è."""
        written = read_path(answer, field) if field else None
        if isinstance(written, str):
            with contextlib.suppress(binascii.Error, ValueError):
                decoded = base64.b64decode("".join(written.split()), validate=True)
                if _is_document(decoded):
                    return decoded
        return super()._content(answer, field)
