# Primi passi

Dall'installazione a una fattura consegnata nel simulatore, poi le altre cose che si fanno il primo giorno. I blocchi
di Python formano un programma solo: la suite di prove li esegue in quest'ordine.

## Installazione

Serve Python 3.11 o successivo. Il nucleo non ha dipendenze: scrive, controlla e legge i documenti con la sola
libreria standard.

```bash
pip install "einvoice @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"
pip install "einvoice[providers,pdf] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"
```

| Extra | Aggiunge | Serve per |
|---|---|---|
| `providers` | httpx | trasmettere, e usare il simulatore dei fornitori |
| `signing` | cryptography | firmare `.p7m`, controllare un certificato, KSeF, alcune notifiche firmate |
| `pdf` | reportlab | la copia leggibile di fatture, preventivi, DDT e scontrini |
| `xades` | lxml, cryptography | firmare e verificare le Facturae spagnole |
| `verifactu` | httpx, cryptography, segno | mandare i registri VERI\*FACTU e disegnarne il QR |
| `all` | tutto | |

Il repository è privato: i due comandi funzionano con le credenziali di git di chi ha accesso. Un progetto che usa il
pacchetto lo riceve come file, e non ne ha bisogno: [DISTRIBUTION.md](DISTRIBUTION.md).

Su PyPI il nome `einvoice` è di un altro progetto: un `pip install einvoice` senza l'indirizzo qui sopra installa un
pacchetto diverso, con un modulo dallo stesso nome.

## Una fattura italiana

```python
from datetime import date, timedelta
from decimal import Decimal

from einvoice import Address, BankAccount, Invoice, LineItem, Party, Payment, PaymentMeans

seller = Party(
    name="Officina Esempio S.r.l.", vat_number="01234567897", tax_regime="RF01",
    address=Address("Via Roma 1", "00184", "Roma", "RM"))
buyer = Party(
    name="Cliente Esempio S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG",
    address=Address("Corso Italia 2", "20122", "Milano", "MI"))

invoice = Invoice(
    number="2026/1", date=date.today(), seller=seller, buyer=buyer,
    lines=[
        LineItem("Tagliando completo", quantity=1, unit_price=Decimal("180.00"), vat_rate=22),
        LineItem.from_gross("Olio motore", 4, Decimal("14.50"), 22),    # prezzo IVA compresa
    ],
    payments=[Payment(PaymentMeans.BANK_TRANSFER, due_date=date.today() + timedelta(days=30),
                      account=BankAccount("IT60X0542811101000000123456"))])

print(invoice.taxable_total(), invoice.tax_total(), invoice.total_document())   # → 227.54 50.06 277.60
```

- Gli importi sono `Decimal`, interi o stringhe. Un `float` porta errori di arrotondamento e va evitato.
- `sdi_code` è il codice destinatario del cliente. Chi non lo ha dà una PEC (`pec=`); senza nessuno dei due la fattura
  finisce nell'area riservata del cliente.
- I totali li calcola il pacchetto: non si passano.

## Controllare prima di emettere

```python
from einvoice import ValidationError

try:
    invoice.validate()
except ValidationError as exc:
    print("da correggere:", exc)

for finding in invoice.check():
    print(finding.code, finding.message)
```

`validate()` solleva quando il documento è sbagliato. `check()` restituisce i dubbi: una partita IVA che non torna,
un'aliquota che quel paese non usa, una scadenza prima della data. Una fattura con un dubbio si può emettere, e la
decisione è di una persona: conviene mostrarli prima dell'invio.

## Scrivere il file

```python
from einvoice import get_renderer

document = get_renderer("fatturapa", progressivo_invio=1).render(invoice)
print(document.filename)            # → IT01234567897_00001.xml
xml = document.content              # i byte da trasmettere e da conservare
```

`progressivo_invio` finisce nel nome del file, e SdI accetta ogni nome una volta sola (la seconda risponde 00002). Viene
da un contatore del tuo database e cambia a ogni file, anche per la stessa fattura corretta e rimandata. Se
trasmette un intermediario che dà lui il nome, come Aruba, il numero non conta.

La stessa fattura in un altro formato:

```python
from einvoice import renderer_for_country

ubl = get_renderer("ubl").render(invoice)               # Peppol BIS 3
facturx = get_renderer("cii").render(invoice)           # Factur-X e ZUGFeRD, solo l'XML
german = renderer_for_country("DE", b2g=True)           # XRechnung per la pubblica amministrazione tedesca
```

## Provarne l'invio

```python
import asyncio

from einvoice import EInvoiceEngine, transport_for_provider

transport = transport_for_provider("aruba", environment="simulator", scenario="delivered")
engine = EInvoiceEngine(get_renderer("fatturapa"), transport)
result = asyncio.run(engine.process(invoice))
print(result.lifecycle.state.value)                     # → sent

status = asyncio.run(transport.fetch_status(result.submission.provider_id))
print(status.status)                                    # → delivered
```

Risponde il simulatore, con le chiamate vere di Aruba e senza uscire dalla macchina. Con `scenario="rejected:00404"` la
fattura è scartata, con `"timeout_after"` la risposta si perde dopo l'invio: sono i casi da provare prima di andare
avanti. L'elenco è in [SIMULATOR.md](SIMULATOR.md).

Per l'ambiente di prova del fornitore cambiano l'ambiente e le credenziali, e il resto del programma no:

```python
from einvoice import check_provider

report = asyncio.run(check_provider("aruba", environment="sandbox", access=False))
print(report.ready, report.missing)                     # → False ('username', 'password')
for sentence in report.sentences():
    print(sentence)
```

`check_provider` dice che cosa farebbe un invio, senza mandare niente. Prima della produzione c'è
[PRODUCTION.md](PRODUCTION.md).

## Leggere una fattura ricevuta

```python
from einvoice import compare_declared_totals, parse_invoices

for received in parse_invoices(xml):                    # FatturaPA, UBL, CII, KSeF, Facturae
    print(received.seller.name, received.number, received.total_document())
    for attachment in received.attachments:
        print(attachment.safe_filename)                 # il nome originale può contenere un percorso

# Il totale scritto nel file, meno quello che producono le sue righe:
print(compare_declared_totals(xml)["difference"])       # → 0.00
```

Un file che non si può leggere è un `ValidationError`. Un `.p7m` si apre prima con `unwrap_signed_file(nome, contenuto)`,
che non verifica la firma. [PARSING.md](PARSING.md) dice che cosa si conserva di ogni formato.

## Correggere una fattura emessa

```python
from einvoice import credit_note_for

credit = credit_note_for(invoice, number="NC-2026/1", date=date.today(), amount=Decimal("61.00"))
print(credit.document_type.value, credit.total_document())      # → TD04 61.00
```

Gli importi di una nota di credito sono positivi: il verso lo dà il tipo di documento. Senza `amount` e `lines` la nota
storna tutto. [CORRECTIONS.md](CORRECTIONS.md) ha gli altri casi.

## Salvare e rileggere

```python
from einvoice import invoice_from_json, invoice_to_json

saved = invoice_to_json(invoice)
assert invoice_from_json(saved).total_document() == invoice.total_document()
```

Il JSON porta gli importi come testo e resta leggibile dalle versioni successive ([STABILITY.md](STABILITY.md)). Lo
stesso formato si usa dalla riga di comando:

```bash
einvoice check fattura.json                     # i dubbi, uno per riga
einvoice render fattura.json -o fattura.xml     # il file
einvoice inspect ricevuta.xml                   # chi, quanto, e se il totale torna
einvoice check-provider aruba                   # che cosa manca per trasmettere
```

## E poi

- [Gli esempi](../examples/README.md): notifiche, ripresa dopo un esito sconosciuto, DDT e differite, cassa, una API.
- [INTEGRATION.md](INTEGRATION.md): il pacchetto dentro una piattaforma con molti emittenti.
- [COVERAGE.md](COVERAGE.md): che cosa è coperto, che cosa è stato verificato e come.
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md): gli errori più probabili e i codici di SdI.
