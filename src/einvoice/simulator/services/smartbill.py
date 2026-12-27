"""SmartBill, API V1: le serie, la fattura campo per campo, lo storno, il totale, il PDF.

Percorsi, risposte e testi degli errori sono quelli di https://api.smartbill.ro/, letta il 2026-12-26; ciò che
la fattura rifiuta sta in :mod:`._smartbill_account`.

L'account ha una serie di comodo, ``SIM-FCT-`` e otto lettere sue. ``extra={"simulated_series": {"FCT": 7}}`` ne mette
altre al suo posto, col loro prossimo numero (``"0007"`` se si scrive con gli zeri): così si prova la numerazione.

ANAF non risponde nell'API: una fattura scartata è stata emessa lo stesso, qui come in produzione, e lo
dice solo il documento del simulatore (``wire.documents``). L'invio automatico a e-Factura è acceso.

Sono nostri, perché la pagina non li dice: il totale negativo di uno storno, il PDF vuoto, un errore 400 per
ciò che il simulatore non sa scrivere.
"""
from __future__ import annotations

import re
from decimal import InvalidOperation
from typing import Any

from ...countries import renderer_for_country
from ...errors import EInvoiceError
from ...mock.days import fiscal_day
from ...models import Invoice
from ...transport._address import SIMULATOR_DOMAIN
from ..model import SimRequest, SimResponse, json_response, text_response
from ..network import SimulatedDocument, SimulatedNetwork
from ..scenarios import Plan
from . import _smartbill_account as account
from .base import Settings
from .hub import HubService

__all__ = ["SmartBillService"]

_CALLS = {
    ("GET", "/series"): "access", ("GET", "/tax"): "tax", ("POST", "/invoice/v2"): "send",
    ("POST", "/invoice/reverse"): "send", ("GET", "/invoice/paymentstatus"): "total", ("GET", "/invoice/pdf"): "pdf",
    ("PUT", "/invoice/cancel"): "cancel"}
_PLACE = re.compile(r"/(?:series|tax|invoice/(?:v2|reverse|paymentstatus|pdf|cancel))$")
_ANYWHERE = "https://cloud.smartbill.ro." + SIMULATOR_DOMAIN
_PDF = b"%PDF-1.4\n%%EOF\n"
_EMPTY = {"message": "", "number": "", "series": "", "url": ""}
_WRONG_LOGIN = "Autentificare esuata. Va rugam verificati datele si incercati din nou."
_NO_COMPANY = "Firma la care incercati sa va conectati nu mai este disponibila in Cloud."
_NOT_YOURS = "Firma la care incercati sa va conectati nu este disponibila pentru acest utilizator."
_NO_SERIES = "Seria nu a fost gasita! Folositi o serie creata in contul de cloud."
_GATEWAY = ("<html>\n<head><title>502 Bad Gateway</title></head>\n<body>\n<center><h1>502 Bad Gateway</h1></center>\n"
            "<hr><center>nginx</center>\n</body>\n</html>\n")


class SmartBillService(HubService):
    """Le chiamate di SmartBill; l'accesso ``Basic`` è quello di ogni hub."""

    operations = (*HubService.operations, "tax", "total", "pdf", "cancel")  # type: ignore[assignment]

    def __init__(self, settings: Settings, network: SimulatedNetwork) -> None:
        super().__init__(settings, network)
        given = settings.extra.get("simulated_series") or {network.ids.text().replace("SIM-", "SIM-FCT-")[:16]: 1}
        #: Serie → il prossimo numero, con le cifre con cui si scrive.
        self._series = {str(name): str(number) for name, number in given.items()}

    def route(self, request: SimRequest) -> str | None:
        found = _PLACE.search(request.path.rstrip("/"))
        return _CALLS.get((request.method, found[0])) if found else None

    # ── le risposte ───────────────────────────────────────────────────
    def error(self, status: int, message: str, *, operation: str = "") -> SimResponse:
        super().error(status, message, operation=operation)  # ricorda che un accesso è stato rifiutato
        if status == 401:
            why = message if message in (_NO_COMPANY, _NOT_YOURS) else _WRONG_LOGIN
            return json_response({
                "key": "!.oresp@&", "successfully": False, "errorText": why, "errorCode": "0", "message": "",
                "operationExecuted": False, "cooldown": 0, "needsConsent": False}, status)
        return json_response({"errorText": message, **_EMPTY}, status)

    def _invalid(self, why: str, status: int = 400) -> SimResponse:
        """La fattura non è stata emessa: l'errore ha i campi della risposta buona."""
        return json_response({"errorText": why, **_EMPTY, "documentUrl": "", "documentId": -1,
                              "documentViewUrl": ""}, status)

    @staticmethod
    def _unread(request: SimRequest, status: int, code: str, message: str, param: str = "") -> SimResponse:
        """La richiesta si ferma prima della fatturazione: qui ``errorText`` non c'è."""
        return json_response({"status": status, "type": "invalid_request_error", "instance": request.path, "errors": [{
            "code": code, "message": message, "docUrl": "https://api.smartbill.ro/#v3-error-invalid_request_error",
            **({"param": param} if param else {})}]}, status)

    def respond(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        """Prima l'utente, poi l'azienda: ogni chiamata dice quale."""
        if self.authorized(request):
            body = request.json_object()
            if request.method == "POST" and "companyVatCode" in body and body["companyVatCode"] is None:
                return self.error(500, "Internal Server Error!")
            company = str(request.query.get("cif") or body.get("companyVatCode") or "")
            if not self.accepts("company_id", company):
                return self.error(401, _NOT_YOURS if company else _NO_COMPANY)
        return super().respond(request, operation, plan)

    def account(self, request: SimRequest) -> SimResponse:
        """``GET /series``: qui ci sono solo serie di fatture."""
        kind = request.query.get("type", "f")
        if kind not in ("f", "p", "c"):
            return self.error(400, f"Tipul documentului nu poate fi {kind}! Parametrul type poate lua valorile: 'f' "
                                   "pentru factura, 'p' pentru proforma si 'c' pentru chitanta.")
        return json_response({"errorText": "", **_EMPTY, "list": [
            {"name": name, "nextNumber": int(number), "type": "f"} for name, number in self._series.items()
            if kind == "f"]})

    def answer(self, request: SimRequest, operation: str, plan: Plan) -> SimResponse:
        if operation == "send":
            return self._write(request, plan)
        if operation == "tax":
            return json_response({"errorText": "", **_EMPTY, "taxes": account.TAXES})
        name, number = request.query.get("seriesname", ""), request.query.get("number", "")
        document = self.network.documents.get(f"{name}/{number}")
        if operation == "pdf":
            return self._pdf(request, document)
        if operation == "total":
            return self._total(number, document)
        if not number or not name:
            return self.error(400, "Numarul facturii trebuie specificat in url in parametrul 'number'!" if not number
                              else "Seria facturii trebuie specificata in url in parametrul 'seriesname'!")
        if document is None:
            return self.error(400, f"Factura cu seria si numarul {name}{number} nu a fost gasita!")
        done = (f"Factura {name}{number} este deja anulata." if document.notes.get("cancelled")
                else f"Factura cu seria si numarul {name}{number} a fost anulata cu succes.")
        document.notes["cancelled"] = True
        return json_response({"errorText": "", **_EMPTY, "message": done})

    def _total(self, number: str, document: SimulatedDocument | None) -> SimResponse:
        if document is None:
            return json_response({"errorText": "Factura nu a fost gasita" if number else
                                  "Numarul facturii trebuie specificat", **_EMPTY, "paid": False}, 400)
        total = float(document.notes["total"])
        return json_response({"errorText": "", **_EMPTY, "invoiceTotalAmount": total, "paidAmount": 0,
                              "unpaidAmount": total, "paid": False})

    def _pdf(self, request: SimRequest, document: SimulatedDocument | None) -> SimResponse:
        """Un file, o un 502: questa chiamata non ha errori suoi."""
        if request.header("Accept") == "application/pdf":
            return self._unread(request, 406, "invalid_accept_header",
                                "The requested resource is not available in the requested format.")
        if document is None:
            return text_response(_GATEWAY, 502)
        name = f"factura{document.key.replace('/', '')}.pdf"
        return SimResponse(200, {"Content-Type": request.header("Accept") or "application/octet-stream",
                                 "Content-Disposition": f'attachment; filename="{name}"'}, _PDF)

    # ── una fattura nuova ─────────────────────────────────────────────
    def _write(self, request: SimRequest, plan: Plan) -> SimResponse:
        """Una fattura o uno storno: prende il prossimo numero della serie e va ad ANAF."""
        if not request.header("Content-Type").lower().startswith("application/json"):
            return self._unread(request, 415, "invalid_content_type", "Content-Type: application/json")
        body = request.json()
        if not isinstance(body, dict):
            return self._unread(request, 400, "json_parse_error", "Error parsing JSON request input.")
        name = str(body.get("seriesName") or "")
        reversing = request.path.rstrip("/").endswith("/reverse")
        refused = self._refused_storno(request, body) if reversing else self._refused_invoice(request, body)
        if refused is not None:
            return refused
        number, today = self._series[name], fiscal_day(self.network.now())
        try:
            invoice = account.storno_of(
                self.network.documents[f"{name}/{body['number']}"].notes["invoice"], f"{name}{number}",
                account.day_of(body.get("issueDate")) or today) if reversing else account.invoice_from(
                    body, f"{name}{number}", today)
            document = self._sent(f"{name}/{number}", invoice, plan)
        except (EInvoiceError, InvalidOperation, ValueError, TypeError, KeyError) as exc:
            return self._invalid(f"Simulatore: {exc}")
        if reversing:
            self.network.documents[f"{name}/{body['number']}"].notes["reversed"] = True
        self._series[name] = str(int(number) + 1).zfill(len(number))
        place = 2_100_000_000 + len(self.network.documents)
        return json_response({
            "errorText": "", **_EMPTY, "number": number, "series": name,
            "documentUrl": f"{_ANYWHERE}/documente/editare/factura/{place}/", "documentId": place,
            "documentViewUrl": f"{_ANYWHERE}/documente/extern/pf/factura/{document.notes['mark']}?srvid=2"})

    def _sent(self, key: str, invoice: Invoice, plan: Plan) -> SimulatedDocument:
        """La fattura scritta e mandata ad ANAF, con l'identificativo che le dà l'adattatore."""
        rendered = renderer_for_country("RO", b2g=True).render(invoice)
        submission = self.network.submit(rendered.content, filename=rendered.filename, plan=plan, standard="ubl",
                                         country="RO", b2g=True)
        storno, total = invoice.document_type.is_credit_note, invoice.total_document()
        return self.network.remember(key, submission, plan, invoice=invoice, storno=storno,
                                     mark=self.network.ids.text(), total=-total if storno else total)

    def _refused_invoice(self, request: SimRequest, body: dict[str, Any]) -> SimResponse | None:
        wrong = account.unmapped(body)
        if wrong:
            return self._unread(request, 400, "json_mapping_error", *wrong)
        if body.get("seriesName") not in self._series:
            return self._invalid(_NO_SERIES)
        why = account.wrong_invoice(body)
        return self._invalid(why, 410 if why == account.MANY else 400) if why else None

    def _refused_storno(self, request: SimRequest, body: dict[str, Any]) -> SimResponse | None:
        name, number = str(body.get("seriesName") or ""), str(body.get("number") or "")
        document, day = self.network.documents.get(f"{name}/{number}"), account.day_of(body.get("issueDate"))
        if body.get("issueDate") and day is None:
            return self._unread(request, 400, "json_mapping_error", "Could not map property: issueDate.", "issueDate")
        if not number or not name:
            return self.error(400, "Numarul facturii trebuie specificat in parametrul 'number'!" if not number
                              else "Seria facturii trebuie specificata in parametrul 'seriesname'!")
        if document is None:
            return self.error(400, f"Factura cu seria si numarul {name}{number} nu a fost gasita!")
        checks = (
            (document.notes.get("cancelled"), f"Factura {name}{number} este anulata."),
            (document.notes["storno"], f"Factura {name}{number} este de tip storno. Nu se poate storna."),
            (document.notes.get("reversed"), "Factura este deja stornata."),
            (day is not None and day < document.notes["invoice"].date,
             "Data emiterii facturii storno nu poate fi anterioara datei emiterii facturii stornate."))
        why = next((text for wrong, text in checks if wrong), "")
        return self.error(400, why) if why else None
