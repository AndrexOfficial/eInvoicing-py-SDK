"""L'invio, provato per intero senza uscire dalla macchina.

    python send_in_simulator.py          # serve l'extra [providers]

È l'adattatore di produzione di un intermediario (qui Aruba): le richieste sono quelle vere,
risponde il simulatore. Non servono credenziali.
"""
import asyncio

from first_invoice import build_invoice

from einvoice import EInvoiceEngine, OutcomeUnknown, get_renderer, transport_for_provider


async def send(scenario: str) -> None:
    transport = transport_for_provider("aruba", environment="simulator", scenario=scenario)
    engine = EInvoiceEngine(renderer=get_renderer("fatturapa"), transport=transport)
    try:
        result = await engine.process(build_invoice())
    except OutcomeUnknown as exc:
        # La risposta si è persa: il documento può essere arrivato. Rimandarlo alla cieca
        # farebbe due fatture, quindi prima si chiede.
        recovery = await transport.recover(exc.attempt.rendered, build_invoice(), raw=exc.raw)
        print(f"{scenario}: dopo il controllo, {recovery.state}. {recovery.message}")
        return
    # L'esito di SdI arriva dopo l'invio: con una notifica, o chiedendo lo stato.
    status = await transport.fetch_status(result.submission.provider_id)
    print(f"{scenario}: {result.submission.environment}, {status.status}, {status.sdi_status or status.message}")


async def main() -> None:
    await send("delivered")
    await send("rejected:00404")
    await send("timeout_after")


if __name__ == "__main__":
    asyncio.run(main())
