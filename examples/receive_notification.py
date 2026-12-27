"""Un esito che arriva da fuori: verificarlo, leggerlo, far avanzare la fattura.

    python receive_notification.py       # serve l'extra [providers]

La prima parte riceve la notifica HTTP di un fornitore che le firma (B2Brouter), la seconda
una ricevuta XML di SdI. I messaggi li prepara il simulatore, senza rete.
"""
import asyncio
from collections.abc import Mapping

from first_invoice import build_invoice

from einvoice import (
    EInvoiceEngine,
    Lifecycle,
    Transport,
    WebhookRejected,
    describe_sdi_error,
    get_renderer,
    parse_sdi_receipt,
    transport_for_provider,
    verify_webhook,
)
from einvoice.mock import MockEnvironment
from einvoice.simulator import simulator_of

SECRET = "simulator"  # il segreto concordato col fornitore: in produzione, dalle credenziali


def on_notification(transport: Transport, lifecycle: Lifecycle, body: bytes, headers: Mapping[str, str]) -> int:
    """Ciò che fa l'indirizzo pubblico che riceve le notifiche. Restituisce lo stato HTTP."""
    try:
        verified = verify_webhook("b2brouter", body=body, headers=headers, secret=SECRET)
    except WebhookRejected:
        return 401  # chiunque può scrivere a quell'indirizzo: senza firma non si legge
    notification = transport.parse_notification(verified.json())
    if notification is not None:  # None: un messaggio che non riguarda l'esito
        lifecycle.apply(notification)
    return 200


async def provider_notification() -> None:
    transport = transport_for_provider("b2brouter", environment="simulator", scenario="delivered")
    engine = EInvoiceEngine(renderer=get_renderer("ubl"), transport=transport)
    result = await engine.process(build_invoice())
    print("dopo l'invio:", result.lifecycle.state)
    for hook in simulator_of(transport).webhooks():
        answer = on_notification(transport, result.lifecycle, hook.body, hook.headers)
        print(f"notifica {hook.kind}: HTTP {answer}, fattura {result.lifecycle.state}")
    forged = on_notification(transport, result.lifecycle, b'{"state": "accepted"}', hook.headers)
    print("notifica falsa: HTTP", forged)


def sdi_receipt() -> None:
    run = MockEnvironment().simulate(build_invoice(), scenario="rejected:00404")
    for xml in run.receipts:
        receipt = parse_sdi_receipt(xml.content)
        print(f"ricevuta {receipt.kind} per {receipt.filename}")
        for error in receipt.errors:
            print(f"  {error.code} {error.description}")
            known = describe_sdi_error(error.code)
            if known is not None:
                print(f"  che cosa fare: {known.hint}")


if __name__ == "__main__":
    asyncio.run(provider_notification())
    sdi_receipt()
