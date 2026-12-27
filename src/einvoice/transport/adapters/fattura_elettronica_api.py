"""Fattura Elettronica API: le fatture ricevute, col loro file già nell'elenco.

L'invio, lo stato e la notifica di SdI sono le chiamate del preset. Qui c'è ciò che ha una
forma sua:

* ogni voce dell'elenco porta l'originale e una copia senza firma: il file c'è già, e la copia
  non si tiene;
* ``GET /fatture/{id}`` risponde anche per una fattura inviata, che non è un documento ricevuto;
* le notifiche hanno due formati. Il v2 porta una fattura (``fattura-ricezione``), il v1, degli
  account più vecchi, l'elenco di tutte le novità.

Le pagine, lette il 2026-12-26: https://www.fattura-elettronica-api.it/docs/fattura-elettronica-api.yaml
e https://www.fattura-elettronica-api.it/documentazione/.
"""
from __future__ import annotations

import contextlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from ...errors import ProviderError
from ...naming import safe_filename, storable_name
from .._hub_inbound import _flag, _suffix
from ..inbound import ReceivedDocument
from ..presets.facts import InboxShape
from ._intermediary import ItalianIntermediary

__all__ = ["FatturaElettronicaApiTransport"]

#: L'originale con la sua firma, e la copia senza.
_FILES = ("sdi_fattura_base64", "sdi_fattura_xml")


class FatturaElettronicaApiTransport(ItalianIntermediary):
    """L'API di ITALA Tecnologia Informatica, con le fatture ricevute."""

    company_parameter = "partita_iva"

    def _company(self) -> str:
        """Una partita IVA: il filtro non ne prende altre, e non prende un codice fiscale."""
        asked = self._tax_ids()
        if len(asked) > 1 or not all(one.isdigit() for one in asked):
            raise ProviderError(f"{self.name}: l'elenco si restringe a una partita IVA sola, e 'company_id' porta "
                                "altro. La richiesta non è partita.")
        return "".join(asked)

    # ── ciò che arriva ─────────────────────────────────────────────────
    def _entry(self, shape: InboxShape, item: dict[str, Any]) -> ReceivedDocument:
        """Una voce col suo file. Se non si legge resta senza, e lo richiede
        :meth:`fetch_received`: un file rovinato non nasconde le altre fatture."""
        document = super()._entry(shape, item)
        kept = {name: value for name, value in item.items() if name not in _FILES}
        content = None
        with contextlib.suppress(ProviderError):
            content = self._content(item, shape.file_field) if shape.file_field else None
        if content is None:
            return replace(document, raw=kept)
        name = document.filename or safe_filename(document.provider_id, suffix=_suffix(content), fallback="documento")
        return replace(document, content=content, filename=storable_name(name), raw=kept)

    def _content(self, answer: dict[str, Any], field: str) -> bytes:
        """:raises ProviderError: la risposta parla di una fattura inviata."""
        if _flag(answer.get("ricezione")) is False:
            raise ProviderError(f"{self.name}: questa fattura è stata inviata, non ricevuta. Il suo stato si legge "
                                "con fetch_status.")
        return super()._content(answer, field)

    async def fetch_received(self, provider_id: str) -> ReceivedDocument:
        document = await super().fetch_received(provider_id)
        return replace(document, raw={name: value for name, value in document.raw.items() if name not in _FILES})

    # ── le notifiche ───────────────────────────────────────────────────
    def parse_received(self, payload: dict) -> ReceivedDocument | None:
        """La fattura che una notifica porta, col suo file. Il formato v1 può portarne più
        d'una: :meth:`parse_received_all`."""
        return next(iter(self.parse_received_all(payload)), None)

    def parse_received_all(self, payload: Mapping[str, Any] | Sequence[Any]) -> list[ReceivedDocument]:
        """Le fatture ricevute di una notifica. Nel formato v2 è una. Nel v1 il corpo è un
        elenco, con anche le novità delle fatture inviate: quelle si saltano."""
        told = [payload] if isinstance(payload, Mapping) else payload
        found = [self._announced(dict(one)) for one in told if isinstance(one, Mapping)]
        return [document for document in found if document is not None]

    def _announced(self, told: dict[str, Any]) -> ReceivedDocument | None:
        """La fattura di una notifica v2, o di una voce del v1."""
        announced = super().parse_received(told)
        received = "event" not in told and _flag(told.get("ricezione"))
        fields = told.get("fattura") if announced else told if received else None
        shape = self._shape("inbox", InboxShape, self._documented, self.config.extra)
        if shape is None or not isinstance(fields, dict):
            return announced
        with contextlib.suppress(ProviderError):  # una voce senza identificativo
            return replace(self._entry(shape, fields), environment=self._stamp())
        return announced
