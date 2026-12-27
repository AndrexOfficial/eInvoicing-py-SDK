"""Le parole di Sage E-Invoicing: l'allegato, gli indirizzi, gli stati, i motivi.

Le tabelle stanno sotto https://developer.sage.com/e-invoicing/docs/v1.15.0/, lette il 2026-12-26:
``guides/send-e-invoices/upload-attachments`` e ``references/electronic-addresses`` per l'invio,
``guides/invoicing-scenarios/self-billing-france`` per i tipi di documento,
``support/processing-error-codes`` per gli errori,
``guides/invoice-lifecycle/{send-a-status-update,lifecycle-reason-codes}`` per le risposte.
"""
from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

from ...errors import ValidationError
from ...formats.base import RenderedDocument
from ...models import Invoice, Party
from ...parsing import detect_standard
from .._fields import read_path
from ..base import STATUS_ERROR, STATUS_NOT_DELIVERED
from ..inbound import RESPONSES, invoices_in

__all__ = ["address_of", "attachment_of", "came_in", "from_buyer", "holds_file", "reason_code", "record_in",
           "routing_of", "stopped", "told_reasons", "type_code", "without_links"]

# ── ciò che parte ──────────────────────────────────────────────────────

#: Lo schema degli indirizzi elettronici francesi.
_FRENCH = "0225"
_ADDRESS = re.compile(r"(?P<siren>\d{9})(?:_(?P<siret>(?P=siren)\d{5})(?P<routing>_.+)?|(?P<suffix>_.+))?")
_NAME_MAX = 128
#: I tipi (BT-3) di una fattura emessa da chi compra: lì vendita e acquisto si scambiano.
_FROM_BUYER = frozenset({"389", "261"})
#: Il tipo di un documento, il primo che si incontra in una UBL e in una CII.
_TYPE = re.compile(rb"<(?:[\w.\-]+:)?(?:Invoice|CreditNote)?TypeCode\b[^>]*>\s*(\d+)\s*<")


def attachment_of(rendered: RenderedDocument) -> tuple[dict[str, str], bytes]:
    """Come si dichiara il file, una UBL o un PDF Factur-X da solo, e l'XML che porta.

    :raises ValidationError: è altro, o il PDF non ha dentro la fattura.
    """
    content = rendered.content
    if content.startswith(b"%PDF"):
        (_name, content), *_others = invoices_in(content, "documento.pdf")
        kind, role = "application/pdf", "FacturX"
    elif _is_ubl(content):
        kind, role = "ubl-2.1/xml", "UBL"
    else:
        raise ValidationError("Sage prende una fattura UBL (get_renderer('ubl')) o un PDF Factur-X, e questo file è "
                              "altro.")
    return {"filename": rendered.filename[-_NAME_MAX:], "mimetype": kind, "filetype": role}, content


def from_buyer(xml: bytes) -> bool:
    """La fattura l'ha emessa chi compra, per conto di chi vende."""
    found = _TYPE.search(xml)
    return found is not None and found[1].decode() in _FROM_BUYER


def _is_ubl(content: bytes) -> bool:
    try:
        return detect_standard(content) == "ubl"
    except ValidationError:
        return False


def type_code(invoice: Invoice, by_buyer: bool) -> str:
    """Una vendita (``AR``) o un acquisto (``AP``), visti da chi invia: chi compra manda le fatture
    che emette al posto di chi vende."""
    return f"{'AP' if by_buyer else 'AR'}_{'CreditNote' if invoice.document_type.is_credit_note else 'Invoice'}"


def routing_of(invoice: Invoice, by_buyer: bool) -> dict[str, dict[str, str]]:
    """Da quale indirizzo parte e a quale arriva.

    :raises ValidationError: a uno dei due manca un indirizzo francese.
    """
    ends = (invoice.seller, invoice.buyer)
    sender, recipient = reversed(ends) if by_buyer else ends
    return {"sender": address_of(sender, "chi invia"), "recipient": address_of(recipient, "chi riceve")}


def address_of(party: Party, who: str) -> dict[str, str]:
    """L'indirizzo elettronico, col tipo che gli dà Sage; dove la fattura non lo porta, il SIREN.

    :raises ValidationError: non c'è, o non ha la forma di quelli francesi.
    """
    given = (party.endpoint_id or "").strip()
    if not given or party.endpoint_scheme != _FRENCH:
        given = _siren_of(party)
    if not given:
        raise ValidationError(f"Sage consegna solo a un indirizzo elettronico francese, e {who} non ne ha uno. Va "
                              f"scritto in endpoint_id con endpoint_scheme='{_FRENCH}', o basta il SIREN in "
                              "registration_number.")
    found = _ADDRESS.fullmatch(given)
    if found is None:
        raise ValidationError(f"L'indirizzo elettronico di {who} non ha una forma francese (schema {_FRENCH}): SIREN, "
                              "SIREN_SIRET, SIREN_SIRET_CODICE o SIREN_SUFFISSO.")
    kind = ("fr.sirensiret_routing" if found["routing"] else "fr.sirensiret" if found["siret"]
            else "fr.siren_suffix" if found["suffix"] else "fr.siren")
    return {"accessPointAddressType": kind, "accessPointAddress": given}


def _siren_of(party: Party) -> str:
    """Il SIREN: da solo, all'inizio di un SIRET o alla fine della partita IVA. Vuoto se non c'è."""
    for number in (party.registration_number, party.tax_code):
        digits = "".join((number or "").split())
        if re.fullmatch(r"\d{9}(\d{5})?", digits):
            return digits[:9]
    found = re.fullmatch(r"[0-9A-Z]{2}(\d{9})", party.normalized_vat()) if party.country_code == "FR" else None
    return found[1] if found else ""


# ── ciò che Sage dice di una fattura ───────────────────────────────────

_LINKS = frozenset({"uploadUrl", "downloadUrl"})
#: Che cosa dice Sage di un file che non ha preso (``attachmentStatus``).
_BAD_FILE = {
    "QUARANTINED": "l'antivirus lo ha fermato", "FILE_TOO_LARGE": "è troppo grande",
    "INVALID_FILE_TYPE": "non è del tipo dichiarato", "SCAN_FAILED": "il controllo antivirus non è riuscito",
    "ERROR": "Sage non è riuscita a prenderlo"}
_NO_PLATFORM = "Il destinatario non ha una piattaforma attiva su cui riceverla (NON_TRANSMISE)."
_NOT_ENABLED = "L'indirizzo di chi invia non è abilitato a inviare."
#: Gli errori che fermano una fattura. Gli altri possono passare da soli, e Sage dice di non rimandarla.
_STOPS = {
    "ERR-RECEIVING-NOT-26": (STATUS_NOT_DELIVERED, _NO_PLATFORM),
    "ERR-SENDING-DOC-010": (STATUS_ERROR, _NOT_ENABLED), "ERR-RECEIVING-NOT-27": (STATUS_ERROR, _NOT_ENABLED),
    "ERR-SENDING-DOC-009": (STATUS_ERROR, "Per Sage è già stata trasmessa: cercare l'altra prima di rimandarla."),
    "ATTACHMENT_UPLOAD_FAILED": (STATUS_ERROR, "Il file della fattura non è stato preso."),
}


def without_links(value: Any) -> Any:
    """``value`` senza gli indirizzi dei file: chi ne ha uno apre il file, o ne carica un altro."""
    if isinstance(value, dict):
        return {name: without_links(inner) for name, inner in value.items() if name not in _LINKS}
    return [without_links(inner) for inner in value] if isinstance(value, list) else value


def record_in(item: Any) -> dict[str, Any]:
    """Una fattura di un elenco coi campi sotto ``attributes``. La guida li mette lì, la pagina di
    riferimento dentro ``attributes.documents``."""
    inner = read_path(item, "attributes.documents.0")
    return {**item, "attributes": inner} if isinstance(inner, dict) else dict(item)


def came_in(record: dict[str, Any]) -> bool:
    """Questa fattura è arrivata. Chi riceve ha un acquisto, e una vendita solo se l'ha emessa chi
    compra."""
    purchase = str(read_path(record, "attributes.eInvoiceTypeCode") or "").startswith("AP")
    return purchase != (str(read_path(record, "attributes.documentTypeCode")) in _FROM_BUYER)


def _files(record: dict[str, Any]) -> list[dict[str, Any]]:
    listed = read_path(record, "attributes.attachments")
    return [one for one in listed if isinstance(one, dict)] if isinstance(listed, list) else []


def holds_file(record: dict[str, Any]) -> bool:
    """A Sage il file è arrivato: lo dice lui, o la fattura è andata oltre la creazione."""
    if read_path(record, "attributes.currentStatus.status") not in (None, "New"):
        return True
    return bool(read_path(record, "attributes.availableAttachments")) or any(
        one.get("attachmentStatus") not in (None, "PENDING") for one in _files(record))


def told_reasons(status: Any) -> str:
    """I motivi di uno stato, col codice e il testo di chi l'ha dato."""
    found = []
    for told in _entries(read_path(status, "statusAttributes")):
        code = told.get("reasonCode") or told.get("motifCode")
        text = told.get("notes") or told.get("motifNote") or told.get("reasonText")
        found.append(": ".join(str(part) for part in (code, text) if part))
    return "; ".join(dict.fromkeys(filter(None, found)))


def _entries(attributes: Any) -> Iterator[dict[str, Any]]:
    """I dati di uno stato: un oggetto, o un elenco di oggetti, per ogni nome."""
    for value in attributes.values() if isinstance(attributes, dict) else ():
        yield from (one for one in (value if isinstance(value, list) else [value]) if isinstance(one, dict))


def stopped(record: dict[str, Any]) -> tuple[str | None, str]:
    """L'ultimo tentativo non riuscito: lo stato, se ha fermato la fattura, e che cosa è successo.

    Uno stato che non passa non cambia ``currentStatus`` e si vede solo nella cronologia.
    """
    bad = next((one["attachmentStatus"] for one in _files(record) if one.get("attachmentStatus") in _BAD_FILE), None)
    if bad:
        return STATUS_ERROR, f"Il file della fattura non è stato preso: {_BAD_FILE[bad]} ({bad})."
    if not holds_file(record):
        return None, "Il file della fattura non risulta ancora arrivato, e senza non parte."
    listed = read_path(record, "attributes.history")
    steps = [one for one in listed if isinstance(one, dict)] if isinstance(listed, list) else []
    last = max(steps, key=lambda one: str(read_path(one, "meta.createdAt") or ""), default={})
    if last.get("operationStatus") != "ERROR":
        return (STATUS_NOT_DELIVERED, _NO_PLATFORM) if "NON_TRANSMISE" in told_reasons(last) else (None, "")
    code = str(last.get("errorCode") or "senza codice")
    if code in _STOPS:
        status, why = _STOPS[code]
        return status, f"{why} ({code})"
    return None, (f"Il passaggio a «{last.get('status')}» non è riuscito ({code}). Sage può riprovare da sola: non "
                  "rimandarla. Se resta così per sei giorni, scrivere alla loro assistenza.")


# ── i motivi di una risposta ───────────────────────────────────────────

_NO, _PART, _DISPUTE, _HOLD = "refused", "partly_accepted", "disputed", "under_query"
#: I motivi, per le risposte che li ammettono (lifecycle-reason-codes).
_REASONS: dict[tuple[str, ...], tuple[str, ...]] = {
    (_NO, _DISPUTE): ("ADR_ERR", "CALCUL_ERR", "CONTRAT_TERM", "DEST_ERR", "DOUBLE_FACT", "DOUBLON", "EMMET_INC",
                      "MONTANTTOTAL_ERR", "NON_CONFORME", "TRANSAC_INC", "TX_TVA_ERR"),
    (_NO, _PART, _DISPUTE, _HOLD): ("CMD_ERR", "REF_CT_ABSENT"),
    (_PART, _DISPUTE, _HOLD): ("CODE_ROUTAGE_ERR", "REF_ERR", "SIRET_ERR"),
    (_PART, _DISPUTE): ("ART_ERR", "MODPAI_ERR", "PU_ERR", "QTE_ERR", "QUALITE_ERR", "REM_ERR"),
    (_DISPUTE,): ("DEST_INC",),
    (_HOLD,): ("JUSTIF_ABS",),
    # Questi in un rifiuto valgono solo per una fattura alla pubblica amministrazione.
    (_NO, _PART, _DISPUTE): ("AUTRE", "LIVR_INCOMP"),
    (_NO, _DISPUTE, _HOLD): ("COORD_BANC_ERR",),
    (_NO,): ("CONTACT_ACHTR", "RETRAIT_MAN_SERV", "ST_CT_NON_DECLAR", "SUPPR_COMP_AVOIR", "TRANSF_PMNT_REGIE"),
}


def reason_code(response: str, reason: str) -> str:
    """Il codice di un motivo. Uno che Sage non elenca passa: lo giudica lei.

    :raises ValueError: è di un'altra risposta.
    """
    allowed = next((answers for answers, codes in _REASONS.items() if reason in codes), (response,))
    if response not in allowed:
        raise ValueError(f"Sage: il motivo {reason} non va con «{RESPONSES[response]}», va con «"
                         + "», «".join(RESPONSES[one] for one in allowed) + "»")
    return reason
