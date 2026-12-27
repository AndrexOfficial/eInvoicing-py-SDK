"""La stampa di una fattura in Exact Online, che la registra, ne scrive il documento e la manda.

Fonti, lette il 2026-12-26: https://start.exactonline.nl/docs/HlpRestAPIResourcesDetails.aspx, alle voci
``SalesInvoicePrintedSalesInvoices`` («Set to True if the invoice should be sent via peppol to the invoice customer»),
``DocumentsDocuments`` e ``DocumentsDocumentAttachments``.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date
from typing import Any, NamedTuple

from ...errors import ProviderError
from .._hub_inbound import _file_answer, document_bytes
from ..base import STATUS_ERROR, STATUS_SUBMITTED
from ._exact_account import ExactAccount
from ._exact_document import bare
from ._exact_odata import known_id, one_guid, path_in

__all__ = ["ANSWERS", "FINAL", "WAYS", "delivery", "print_request", "written_document"]

#: Ciò che dice la risposta alla stampa.
ANSWERS = ("Document", *(f"{what}Creation{how}" for what in ("Document", "Peppol", "Email", "PostboxMessage")
                         for how in ("Success", "Error")))
FINAL = "Una fattura registrata non si riapre: rimediare in Exact e mandarla da lì, non da qui."


class _Way(NamedTuple):
    """Un modo di mandare la fattura: il campo che lo chiede, l'inizio di quelli che rispondono, come si dice."""

    asks: str
    answers: tuple[str, ...]
    told: str


#: I valori di ``extra["send_via"]``.
WAYS = {
    "peppol": _Way("SendInvoiceViaPeppol", ("Peppol",), "e mandata con Peppol"),
    "email": _Way("SendEmailToCustomer", ("Email",), "e mandata per email"),
    "postbox": _Way("SendInvoiceToCustomerPostbox", ("PostboxMessage",), "e mandata alla casella del cliente"),
    "account": _Way("SendOutputBasedOnAccount", ("Peppol", "Email", "PostboxMessage"),
                    "e mandata nel modo scritto nella scheda del cliente"),
    "none": _Way("", (), "")}


def print_request(way: str, provider_id: str, day: date, added: Mapping[str, Any]) -> dict[str, Any]:
    """Il corpo di ``POST PrintedSalesInvoices``. Ogni modo di mandarla è detto, anche con un «no»: la scheda del
    cliente può averne uno suo."""
    return {**added, "InvoiceID": provider_id, "InvoiceDate": day.isoformat(),
            **{one.asks: one is WAYS[way] for one in WAYS.values() if one.asks}}


def delivery(way: str, done: Mapping[str, Any] | None) -> tuple[str, str]:
    """Che ne è stato di una fattura registrata, da ciò che dice la stampa: lo stato e una frase. ``None``: la risposta
    si è persa."""
    told, answers = "La fattura è registrata in Exact", WAYS[way].answers
    if done is None and answers:
        return STATUS_SUBMITTED, f"{told}. La risposta che dice se è partita si è persa: guardarlo lì."
    done = done or {}
    errors = "; ".join(bare(done[f"{name}CreationError"]) for name in answers if done.get(f"{name}CreationError"))
    if errors:
        return STATUS_ERROR, f"{told}, ma non è partita: {errors}. {FINAL}"
    if any(done.get(f"{name}CreationSuccess") for name in answers):
        return STATUS_SUBMITTED, f"{told} {WAYS[way].told}."
    if way in ("account", "none"):
        return STATUS_SUBMITTED, f"{told} e non è stata mandata: consegnarla al cliente."
    return STATUS_ERROR, f"{told}, che non conferma di averla mandata. {FINAL}"


async def written_document(account: ExactAccount, provider_id: str, document: Any = None) -> bytes:
    """Il documento di una fattura registrata: l'XML, se c'è, o il PDF. ``document`` è quello nominato dalla stampa;
    senza, si cercano quelli della fattura.

    :raises ProviderError: non c'è, o la risposta è un'altra cosa.
    """
    documents = [document] if document else [one.get("ID") for one in await account.entries(
        "documents/Documents", "ID", where=one_guid("FinancialTransactionEntryID", known_id(provider_id)))]
    asked = " or ".join(one_guid("Document", known_id(str(one))) for one in documents)
    listed = await account.entries("documents/DocumentAttachments", "FileName", "Url", where=asked) if asked else []
    found = next((one for kind in (".xml", ".pdf") for one in listed
                  if str(one.get("FileName") or "").lower().endswith(kind)), None)
    path = path_in(str(found.get("Url") or ""), "/docs/") if found else ""
    if not path:
        raise ProviderError(f"{account.hub.name}: fra i documenti della fattura non c'è un file da scaricare.")
    # «To get the file in its original format (xml, jpg, pdf, etc.) append &Download=1 to the url».
    answer = await account.hub._call("GET", f"{path}{'&' if '?' in path else '?'}Download=1",
                                     headers={"Accept": "*/*"}, read=_file_answer)
    content = document_bytes(answer.get("_content"))
    if content is None:
        raise ProviderError(f"{account.hub.name}: la risposta non è il documento della fattura.")
    return content
