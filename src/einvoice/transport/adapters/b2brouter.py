"""B2Brouter: l'invio e lo stato sono quelli del preset, qui ci sono le ricevute e le risposte.

* ``GET /invoices/{id}/responses`` elenca ciò che la rete ha risposto a una fattura inviata: le
  ricevute di SdI, l'UPO di KSeF, le risposte di Peppol, gli stati della piattaforma francese. Il
  file di ognuna si scarica a parte. Accanto c'è il documento legale, che l'archivio di B2Brouter
  tiene com'è partito.
* ``POST /invoices/{id}/mark_as`` cambia lo stato di una fattura, e alcune risposte vogliono un
  campo loro: ``dispute`` per contestare, ``amount`` per approvare in parte, ``payment_date`` per
  un incasso.

Le pagine, lette il 2026-12-26: https://developer.b2brouter.net/reference/list-invoice-responses,
https://developer.b2brouter.net/reference/mark-as-invoice,
https://docs.b2brouter.net/en/developers/essential-guides/download-invoice/.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from ...errors import ProviderError
from ...naming import storable_name
from .._fields import identifier, read_path, strings_in
from .._http import json_bytes
from .._hub_inbound import moment
from ..generic_hub import GenericHubTransport
from ..inbound import RESPONSES, Evidence
from ._answered import require_taken
from ._replies import file_bytes, require_identifier

if TYPE_CHECKING:
    from ...formats.base import RenderedDocument
    from ...models import Invoice
    from ..base import SubmissionResult

__all__ = ["B2BRouterTransport"]

#: Le risposte e lo stato che le dice. ``annotated`` da solo vuol dire «contabilizzata» e non
#: avvisa nessuno, ``accepted`` con un importo vuol dire «approvata in parte».
_STATES = {"acknowledged": "read", "accepted": "accepted", "partly_accepted": "accepted", "refused": "refused",
           "disputed": "annotated", "paid": "paid", "collected": "paid"}
#: Quelle che B2Brouter non prende senza un motivo a parole.
_EXPLAINED = ("disputed", "partly_accepted")
#: I nomi di una ricevuta che si riconosce da come comincia.
_WRITTEN = (".xml", ".p7m")


class B2BRouterTransport(GenericHubTransport):
    """L'API di B2Brouter, con le ricevute della rete e le risposte alle fatture ricevute."""

    async def _send(self, method: str, path: str, token: str, sent: dict[str, Any]) -> dict:
        return await super()._send(method, path, token, {"explain": _problem, **sent})

    async def transmit(self, rendered: RenderedDocument, invoice: Invoice) -> SubmissionResult:
        """Manda il documento. Una risposta senza ``invoice.id`` lascia il dubbio (``OutcomeUnknown``)."""
        return require_identifier(await super().transmit(rendered, invoice), legacy=self._gate.legacy)

    # ── le prove di un documento inviato ───────────────────────────────
    async def fetch_evidence(self, provider_id: str) -> list[Evidence]:
        """Il documento legale, e dalla più vecchia le ricevute che la rete ha mandato con un
        file. Vuoto finché la fattura non è partita."""
        proofs = await super().fetch_evidence(provider_id)
        answer = await self._call("GET", self._at("/invoices/{id}/responses", provider_id))
        listed = answer.get("responses")
        if not isinstance(listed, list):
            raise ProviderError(f"{self.name}: la risposta non porta l'elenco delle ricevute.", raw=answer)
        for one in listed:
            attachment = one.get("attachment") if isinstance(one, dict) else None
            if attachment:  # una ricevuta può essere solo un cambio di stato
                proofs.append(await self._receipt(provider_id, one, attachment))
        return proofs

    async def _receipt(self, provider_id: str, answer: dict[str, Any], attachment: dict[str, Any]) -> Evidence:
        """Una ricevuta col suo file. Il nome nell'indirizzo è quello dato: con un altro è un 404."""
        key, name = identifier(attachment.get("id")) or "", identifier(attachment.get("filename")) or ""
        if not key or not name:
            raise ProviderError(f"{self.name}: una ricevuta è senza l'indirizzo del suo file.", raw=answer)
        found = await self._file(self._at("/attachments/download/{id}/{name}", key, name=name), "", "*/*")
        content = self._content(found, "") if name.lower().endswith(_WRITTEN) else file_bytes(self.name, found, name)
        if not content:
            raise ProviderError(f"{self.name}: il file di una ricevuta è vuoto. Riprovare più tardi.", raw=answer)
        return Evidence(self.name, provider_id, "receipt", content,
                        filename=storable_name(name), at=moment(answer.get("received_at")), raw=answer)

    # ── le risposte ────────────────────────────────────────────────────
    async def send_response(self, provider_id: str, response: str, *, reason: str = "", note: str = "",
                            amount: Decimal | None = None, on: date | None = None) -> None:
        """Cambia lo stato della fattura. Dove il canale lo prevede, B2Brouter lo dice a chi l'ha
        emessa.

        * ``refused``: ``note`` è il motivo, ``reason`` il codice della DGFiP, se c'è.
        * ``disputed`` vuole ``note``.
        * ``partly_accepted`` vuole ``note`` e ``amount``, la parte approvata con l'IVA.
        * ``collected`` è per una fattura emessa, e la chiude: ``on`` è il giorno dell'incasso (Francia).

        Con le altre risposte viaggia solo ``note``.

        :raises NotSupported: la risposta non c'è, o di un incasso è stato dato l'importo.
        """
        if response not in RESPONSES:
            raise ValueError(f"risposta {response!r} sconosciuta: {', '.join(RESPONSES)}")
        if response not in _STATES:
            raise self._not_supported("respond", f"{RESPONSES[response]}» non c'è fra le risposte che manda: «"
                                      + "», «".join(RESPONSES[known] for known in _STATES))
        if response in _EXPLAINED and not note.strip():
            raise ValueError(f"{self.name}: la risposta {response!r} vuole il motivo a parole (note)")
        if response == "partly_accepted" and amount is None:
            raise ValueError(f"{self.name}: la risposta {response!r} vuole l'importo approvato (amount)")
        if response == "collected" and amount is not None:
            raise self._not_supported("respond", "l'incasso chiude la fattura: per un importo non c'è un campo")
        more: dict[str, dict[str, Any]] = {
            "refused": {"reason_code": reason}, "disputed": {"dispute": True}, "partly_accepted": {"amount": amount},
            "collected": {"payment_date": on.isoformat() if on else ""}}
        said = {"state": _STATES[response], "reason": note, **more.get(response, {})}
        answer = await self._call("POST", self._at("/invoices/{id}/mark_as", provider_id), document=False,
                                  headers={"Content-Type": "application/json"},
                                  content=json_bytes({name: value for name, value in said.items() if value != ""}))
        # «State successfully switched - returns full invoice representation»
        require_taken(self.name, answer, identifier(read_path(answer, "invoice.id")))


def _problem(resp: Any) -> str:
    """Il motivo di un errore: un elenco di frasi in ``errors``, o ``error`` col suo messaggio."""
    told = resp.json()
    single = told.get("error")
    return "; ".join(strings_in(single.get("message") if isinstance(single, dict) else told.get("errors")))
