# Ricevere, conservare le prove, rispondere

Un trasporto porta fuori le fatture emesse e porta dentro quelle dei fornitori. Con i canali che lo permettono scarica
anche le ricevute dell'autorità e risponde a chi ha emesso una fattura.

| Operazione | Metodi | Che cosa fa |
|---|---|---|
| `receive` | `received`, `list_received`, `fetch_received`, `parse_received` | le fatture arrivate, col file originale |
| `confirm` | `confirm_received`, `received(confirm=True)` | le segna come prese dal fornitore |
| `evidence` | `fetch_evidence` | le ricevute, l'originale firmato dallo Stato, la prova di consegna |
| `respond` | `send_response` | accettata, contestata, rifiutata, pagata |

`transport.operations` dice quali sa fare il canale scelto, e
[PROVIDERS.md](PROVIDERS.md#che-cosa-si-fa-da-qui) le elenca per tutti. Una che non c'è solleva `NotSupported`, che è un
`ProviderError`. Le credenziali e le particolarità di ogni canale sono in [TRANSPORT.md](TRANSPORT.md#canali-inclusi).

## Le fatture ricevute

Qui il fornitore è simulato, e gli si fa arrivare una fattura:

```python
import asyncio
from datetime import date
from decimal import Decimal

from einvoice import Address, Invoice, LineItem, Party, get_renderer, transport_for_provider
from einvoice.simulator import simulated_wire

supplier = Party(name="Ricambi Esempio S.r.l.", vat_number="01234567897",
                 address=Address("Via Roma 1", "00184", "Roma", "RM"))
company = Party(name="Officina Esempio S.p.A.", vat_number="09876543217", sdi_code="ABCDEFG",
                address=Address("Corso Italia 2", "20122", "Milano", "MI"))
bill = Invoice(number="118/2026", date=date(2026, 12, 21), seller=supplier, buyer=company,
               lines=[LineItem("Disco freno anteriore", 2, Decimal("48.80"), 22)])
file = get_renderer("fatturapa").render(bill)

def simulated(provider):
    wire = simulated_wire(provider, samples=False)
    wire.arrive(file.content, filename=file.filename)
    return transport_for_provider(provider, environment="simulator", wire=wire)


async def read_inbox(transport, archive, known):
    async for document in transport.received(skip=known):
        if document.problem:                              # non si è scaricato: gli altri arrivano lo stesso
            print(document.provider_id, document.problem)
            continue
        archive[document.filename] = document.content     # l'originale, com'è arrivato
        for invoice in document.invoices():
            print(invoice.seller.name, invoice.number, invoice.total_document())
        known.add(document.provider_id)

archive, known = {}, set()
asyncio.run(read_inbox(simulated("aruba"), archive, known))
print(list(archive))                                      # → ['IT01234567897_00001.xml']
```

- **`content` è il file da conservare**, busta di firma compresa. `invoices()` apre ciò che lo avvolge (la firma, un
  archivio ZIP, la busta di Peppol, un PDF ibrido) e legge le fatture. La firma non è verificata: per quello c'è
  [SIGNING.md](SIGNING.md).
- **Il file viene da fuori.** Uno rovinato, enorme o che non è una fattura è un `ValidationError`, e il nome del file non
  porta mai una cartella. Per un file arrivato per un'altra strada c'è `invoices_in(contenuto, nome)`.
- **La stessa fattura può arrivare due volte**: a chi riprende dopo un'interruzione, a chi torna indietro di qualche
  giorno. Si riconosce da `provider_id`, e con `skip` non si riscarica: Openapi fa pagare ogni scarico, Maventa il primo
  di ogni fattura.
- **I limiti del fornitore si rispettano.** Dove le letture ammesse sono poche (Aruba, Fatture in Cloud, Invoicetronic)
  `received` aspetta e riprende. Credenziali rifiutate e un servizio che non risponde fermano la lettura.
- **`document.real`** dice se il documento arriva dalla produzione: ciò che si riceve in prova non si registra.

### Da dove riprendere

`since` è un giorno o un istante. Un giorno comincia alla prima mezzanotte dell'Unione, un istante senza fuso è in UTC.

| Il canale | Si riparte |
|---|---|
| tiene il segno (`"confirm" in transport.operations`) | da solo, con `received(confirm=True)`: dà solo le nuove |
| dice fino a quando l'elenco è completo (KSeF) | da `page.complete_until` |
| gli altri | da un giorno prima dell'ultima lettura, saltando con `skip` quelle che si hanno |

Con `confirm=True` una fattura è segnata come presa quando si chiede la seguente, cioè quando si è finito con lei: chi si
interrompe la ritrova la volta dopo. Uscire dal ciclo con `break` non conferma l'ultima.

```python
async def read_new(transport):
    return [document.invoices()[0].number async for document in transport.received(confirm=True)]

transport = simulated("billit")
print(asyncio.run(read_new(transport)))                   # → ['118/2026']
print(asyncio.run(read_new(transport)))                   # → []
```

`list_received` dà una pagina per volta senza i file, per chi vuole mostrarne l'elenco: `page.next` si ripassa come
`after`, e `page.message` dice ciò che l'elenco non mostra. Il file si scarica con `fetch_received(provider_id)`.

### Con le notifiche

Dove il fornitore avvisa di un arrivo, `parse_received` legge la notifica e dice quale documento scaricare. Prima si
verifica chi la manda ([TRANSPORT.md](TRANSPORT.md#notifiche-esiti--macchina-a-stati)).

```py
announced = transport.parse_received(verified.json())     # None: la notifica parla d'altro
if announced is not None:
    document = await transport.fetch_received(announced.provider_id)
```

Una lettura periodica serve comunque: una notifica si può perdere.

## Le prove di un invio

`fetch_evidence` restituisce i file da conservare insieme alla fattura. L'elenco è vuoto finché non ce ne sono.

```python
sender = transport_for_provider("aruba", environment="simulator", scenario="delivered")
rendered = get_renderer("fatturapa", transmitter=sender.transmitter).render(bill)
result = asyncio.run(sender.transmit(rendered, bill))

for proof in asyncio.run(sender.fetch_evidence(result.provider_id)):
    receipt = proof.sdi_receipt()                         # letta: tipo, identificativo SdI, errori
    print(proof.kind, receipt.kind, receipt.type.value)   # → receipt RC delivered
```

| `kind` | Che cos'è |
|---|---|
| `receipt` | la ricevuta dell'autorità: SdI, l'UPO di KSeF |
| `original` | la fattura nella forma che vale: firmata dal Ministero in Romania, scritta da chi trasmette in altri casi |
| `delivery` | la prova di consegna sulla rete Peppol |

In Romania il documento da conservare è l'originale firmato, che si scarica da qui e che ANAF tiene sessanta giorni.

## Rispondere a una fattura

```python
buyer = transport_for_provider("sage", environment="simulator")
page = asyncio.run(buyer.list_received())
first = page.documents[0].provider_id
asyncio.run(buyer.send_response(first, "refused", reason="DOUBLON", note="Facture déjà reçue"))
```

| Risposta | Significa |
|---|---|
| `acknowledged`, `in_process` | presa in carico, in lavorazione |
| `under_query` | sospesa: serve un chiarimento |
| `disputed` | contestata |
| `accepted`, `partly_accepted` | approvata, approvata in parte |
| `refused` | rifiutata |
| `paid` | pagamento disposto. `amount` e `on` dicono quanto e quando |
| `collected` | incassata: in Francia la dice chi vende |

- **In Italia** risponde solo una pubblica amministrazione, con `accepted` o `refused`, entro 15 giorni. Fra imprese lo SdI
  non porta risposte.
- **In Francia** il motivo è un codice di un elenco chiuso
  ([TRANSPORT.md](TRANSPORT.md#piattaforme-francesi-saphety-sovos-e-avalara)).
- **Ogni canale porta le parole che ha.** Una risposta che non sa mandare è `NotSupported`; che cosa accompagna le altre è
  nella documentazione del metodo di ogni adattatore.

## Con un hub proprio

Un'API descritta a mano ([TRANSPORT.md](TRANSPORT.md#hub-configurabile)) riceve, scarica le prove e risponde se le si dice
come: `extra["inbox"]`, `extra["evidence"]` ed `extra["responses"]`.

```python
own = transport_for_provider("fiscozen", environment="simulator", api_key="…", extra={
    "inbox": {"path": "/received?page={page}&from={since}", "file_path": "/received/{id}/file",
              "items": "documents", "number_field": "number", "confirm_path": "/received/{id}/read"},
    "evidence": {"path": "/invoices/{id}/receipts", "items": "files", "file_field": "content"},
    "responses": {"path": "/received/{id}/answer", "words": {"accepted": "OK", "refused": "KO"},
                  "body": {"outcome": "{word}", "why": "{reason}"}, "reason_for": ("refused",)},
})
print("receive" in own.operations, "respond" in own.operations)      # → True True
```

I nomi che si possono scrivere, uno per uno, sono in `InboxShape`, `EvidenceShape` e `ResponseShape`
(`einvoice.transport.presets.facts`): uno sbagliato ferma la costruzione. Un motivo, una nota o un importo per cui la forma
non ha un posto è un `ValueError` prima che parta qualcosa: una risposta non perde pezzi in silenzio.
