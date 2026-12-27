# /// script
# requires-python = ">=3.11"
# dependencies = [
#   "einvoice[providers] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK.git@0.13.0",
#   "fastapi",
#   "uvicorn",
# ]
# ///
"""Una piccola API che emette fatture e riceve gli esiti.

    uv run fastapi_service.py
    curl localhost:8000/invoices -H "content-type: application/json" -d '{
      "customer": "Cliente Esempio S.p.A.", "vat_number": "09876543217", "sdi_code": "ABCDEFG",
      "street": "Corso Italia 2", "postcode": "20122", "city": "Milano", "province": "MI",
      "items": [{"description": "Tagliando", "quantity": 1, "unit_price": "180.00"}]}'
    curl localhost:8000/invoices/2026-1

Senza configurazione usa il simulatore. Il registro in memoria sta al posto del database:
in produzione numeri, documenti ed esiti si salvano, e i contatori avanzano in una transazione.
"""
import os
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from einvoice import (
    Address,
    EInvoiceEngine,
    Invoice,
    InvoiceState,
    Lifecycle,
    LineItem,
    OutcomeUnknown,
    Party,
    Payment,
    ProviderError,
    RenderedDocument,
    ValidationError,
    WebhookRejected,
    get_renderer,
    transport_for_provider,
    verify_webhook,
)

PROVIDER = "b2brouter"
WEBHOOK_SECRET = os.environ.get("APP_WEBHOOK_SECRET", "simulator")
MAX_BODY = 5_000_000  # byte: una notifica o una fattura non ne ha bisogno di più

SELLER = Party(name="Officina Esempio S.r.l.", vat_number="01234567897",
               address=Address("Via Roma 1", "00184", "Roma", "RM"))

app = FastAPI(title="Fatture")
transport = transport_for_provider(
    PROVIDER, environment=os.environ.get("APP_INVOICE_ENVIRONMENT", "simulator"),
    **{name: value for name in ("api_key", "company_id") if (value := os.environ.get(f"APP_INVOICE_{name.upper()}"))})


class Item(BaseModel):
    description: str
    quantity: Annotated[Decimal, Field(gt=0)]
    unit_price: Decimal
    vat_rate: Decimal = Decimal(22)


class Order(BaseModel):
    customer: str
    vat_number: str
    sdi_code: str
    street: str
    postcode: str
    city: str
    province: str
    due_in_days: Annotated[int, Field(ge=0, le=365)] = 30
    items: Annotated[list[Item], Field(min_length=1, max_length=5000)]

    def to_invoice(self, number: str) -> Invoice:
        return Invoice(
            number=number, date=date.today(), seller=SELLER,
            buyer=Party(name=self.customer, vat_number=self.vat_number, sdi_code=self.sdi_code,
                        address=Address(self.street, self.postcode, self.city, self.province)),
            lines=[LineItem(i.description, i.quantity, i.unit_price, i.vat_rate) for i in self.items],
            payments=[Payment(due_date=date.today() + timedelta(days=self.due_in_days))])


@dataclass
class Record:
    """Ciò che serve sapere di una fattura emessa, anche dopo un riavvio."""

    invoice: Invoice
    lifecycle: Lifecycle = field(default_factory=Lifecycle)
    provider_id: str | None = None
    todo: str = ""
    sent: RenderedDocument | None = None
    raw: dict[str, Any] = field(default_factory=dict)


RECORDS: dict[str, Record] = {}


@app.post("/invoices", status_code=202)
async def create(order: Order, tasks: BackgroundTasks) -> dict[str, Any]:
    number = f"{date.today().year}-{len(RECORDS) + 1}"
    try:
        invoice = order.to_invoice(number)
        invoice.validate()
    except ValidationError as exc:
        raise HTTPException(422, str(exc)) from None
    RECORDS[number] = Record(invoice)  # prima si salva, poi si manda
    tasks.add_task(send, RECORDS[number])
    return {"number": number, "total": str(invoice.total_document()),
            "warnings": [str(finding) for finding in invoice.check()]}


async def send(record: Record) -> None:
    engine = EInvoiceEngine(get_renderer("ubl"), transport)
    try:
        result = await engine.process(record.invoice, lifecycle=record.lifecycle)
    except OutcomeUnknown as exc:
        # Può essere arrivata: si controlla con recover(), non si rimanda.
        record.todo, record.raw = "check", exc.raw
        record.sent = exc.attempt.rendered
    except ProviderError as exc:
        record.todo = f"{'retry' if exc.retryable else 'fix'}: {exc}"
    else:
        record.provider_id, record.sent, record.todo = result.submission.provider_id, result.document, ""


@app.post("/invoices/{number}/check")
async def check(number: str) -> dict[str, Any]:
    """La ripresa dopo un esito sconosciuto. In produzione la lancia un lavoro periodico."""
    record = found(number)
    if record.todo == "check" and record.sent is not None:
        recovery = await transport.recover(record.sent, record.invoice, raw=record.raw)
        if recovery.result is not None:
            record.provider_id, record.todo = recovery.result.provider_id, ""
        elif recovery.safe_to_resend:
            record.lifecycle.transition(InvoiceState.FAILED, recovery.message)
            record.todo = "retry"
    return read(number)


@app.get("/invoices/{number}")
def read(number: str) -> dict[str, Any]:
    record = found(number)
    return {"number": number, "state": record.lifecycle.state.value, "todo": record.todo,
            "trail": record.lifecycle.audit_trail()}


@app.post("/webhooks/invoices", status_code=204)
async def webhook(request: Request) -> Response:
    """L'indirizzo dato al fornitore. La firma si controlla sul corpo com'è arrivato."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY:
            raise HTTPException(413)
    try:
        payload = verify_webhook(PROVIDER, body=body, headers=request.headers, secret=WEBHOOK_SECRET).json()
    except WebhookRejected:
        raise HTTPException(401) from None
    notification = transport.parse_notification(payload)
    if notification is not None and notification.provider_id:
        for record in RECORDS.values():
            if record.provider_id == notification.provider_id:
                record.lifecycle.apply(notification)  # un doppione o un messaggio in ritardo non fa danni
    return Response(status_code=204)


def found(number: str) -> Record:
    if number not in RECORDS:
        raise HTTPException(404)
    return RECORDS[number]


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app)
