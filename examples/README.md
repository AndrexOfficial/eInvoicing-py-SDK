# Esempi

Programmi completi, eseguiti dalla suite di prove a ogni modifica (`tests/test_examples.py`). Usano dati inventati e
non aprono connessioni: dove serve un fornitore risponde il [simulatore](../docs/SIMULATOR.md).

```bash
git clone https://github.com/AndrexOfficial/eInvoicing-py-SDK && cd eInvoicing-py-SDK
pip install ".[providers]"
cd examples && python first_invoice.py
```

| Programma | Che cosa mostra |
|---|---|
| [first_invoice.py](first_invoice.py) | Una fattura italiana dal modello al file XML, con i controlli prima di scrivere |
| [send_in_simulator.py](send_in_simulator.py) | L'invio per intero: consegna, scarto di SdI, risposta persa e ripresa senza un doppione |
| [sandbox_to_production.py](sandbox_to_production.py) | Lo stesso codice in simulatore, sandbox e produzione; la diagnosi prima di accendere; il blocco della produzione su staging |
| [receive_notification.py](receive_notification.py) | La notifica di un fornitore con la firma verificata, e una ricevuta di SdI col suo codice d'errore |
| [received_invoice.py](received_invoice.py) | Le fatture ricevute: totali controllati, allegati salvati con un nome sicuro, integrazione TD17 |
| [deferred_invoice.py](deferred_invoice.py) | I documenti di trasporto di un mese raccolti in fatture differite |
| [receipt_and_closing.py](receipt_and_closing.py) | Gli scontrini di una giornata, la chiusura e l'IVA del mese, con uno scontrino poi fatturato |
| [fastapi_service.py](fastapi_service.py) | Una piccola API che emette, riceve gli esiti e riprende gli invii incerti. Dichiara da sé le sue dipendenze: `uv run fastapi_service.py` |

Gli altri programmi importano da `first_invoice.py` le due aziende d'esempio: si lanciano da questa cartella.

Per passare dal tuo codice d'esempio alla produzione c'è [PRODUCTION.md](../docs/PRODUCTION.md).
