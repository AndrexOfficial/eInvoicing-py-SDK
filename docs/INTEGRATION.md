# Integrazione in una piattaforma

Il lavoro lato piattaforma è **mappare i tuoi dati su `Invoice`**, scegliere
formato e canale, e **persistere `provider_id` + stato** del ciclo di vita.

## 1. Installazione

Vedi [QUICKSTART.md](QUICKSTART.md#installazione). A chi trasmette serve l'extra `providers`.

## 2. Mappatura (il pattern)

```python
from einvoice import Invoice, Party, Address, LineItem, Payment, PaymentMeans

def to_invoice(order, customer, company) -> Invoice:
    return Invoice(
        number=order.invoice_number, date=order.date,
        seller=Party(name=company.name, vat_number=company.vat, tax_code=company.tax_code,
                     address=Address(company.street, company.cap, company.city, company.province),
                     tax_regime="RF01"),
        buyer=Party(name=customer.legal_name, vat_number=customer.vat, tax_code=customer.tax_code,
                    address=Address(customer.street, customer.cap, customer.city, customer.province),
                    sdi_code=customer.sdi, pec=customer.pec),
        lines=[LineItem.from_gross(li.name, li.qty, li.gross_unit_price, li.vat_rate)
               for li in order.items],     # from_gross = scorporo IVA da prezzo lordo (POS)
        payments=[Payment(means=PaymentMeans.CARD)],
    )
```

## 3. Emettere: prima si salva, poi si trasmette

Un processo può fermarsi in qualunque punto, e una fattura mandata due volte è una fattura in più. L'ordine che regge è
questo: numero e file in una transazione, invio dopo, esito quando arriva. Ogni documento ha due campi: `todo`, che cosa
deve fare il lavoro in coda, e `state`, a che punto è la fattura.

```python
from datetime import date

from einvoice import (
    InvoiceState,
    Lifecycle,
    OutcomeUnknown,
    ProviderError,
    RenderedDocument,
    get_renderer,
    transport_for_provider,
)


def prepare(order, issuer, store) -> int:
    """Nella stessa transazione dell'ordine: o c'è tutto o non c'è niente."""
    invoice = to_invoice(order, order.customer, issuer)
    invoice.number = store.next_number(issuer, series="FT", year=date.today().year)
    invoice.validate()
    rendered = get_renderer("fatturapa", progressivo_invio=store.next_file(issuer)).render(invoice)
    return store.add(invoice=invoice, filename=rendered.filename, content=rendered.content,
                     state="queued", todo="send")


async def send(document, issuer, store) -> None:
    """Il lavoro in coda, per i documenti con ``todo="send"``."""
    transport = transport_for_provider(issuer.provider, environment=issuer.environment, **issuer.credentials)
    rendered = RenderedDocument("fatturapa", document.content, "application/xml", document.filename)
    store.update(document, todo="check")             # se il processo muore durante l'invio, si riparte da qui
    try:
        result = await transport.transmit(rendered, document.invoice)
    except OutcomeUnknown as exc:
        store.update(document, raw=exc.raw)          # resta «check»: si chiede con transport.recover
    except ProviderError as exc:
        store.update(document, todo="send" if exc.retryable else "fix", error=str(exc), wait=exc.retry_after)
    else:
        lifecycle = Lifecycle(InvoiceState.SENT).apply_status(result.status, result.message)
        store.update(document, todo="", state=lifecycle.state.value, provider_id=result.provider_id,
                     environment=result.environment)
```

- **Due contatori, non uno.** Il numero della fattura segue la tua serie. Il progressivo del file conta i file mandati a
  SdI da quella partita IVA e non riparte: una fattura scartata e corretta prende un progressivo nuovo.
- **Il file si salva com'è.** Dopo un esito sconosciuto `recover` lo riconosce dal nome e dal contenuto, e scriverlo di
  nuovo può dare byte diversi (la data di creazione del KSeF, un aggiornamento del pacchetto).
- **Un documento rimasto su `check` non si rimanda**: prima si chiede con `recover`
  ([TRANSPORT.md](TRANSPORT.md#riprendere-un-invio-dallesito-sconosciuto)).
- **Si conserva il file partito.** È quello consegnato, tranne dove il fornitore ne scrive uno suo: Fatture in Cloud
  l'XML, Exact l'XML o un PDF, bexio e SmartBill un PDF. Allora è in `result.transmitted`.
Un programma intero, con FastAPI e le notifiche firmate, è in
[`examples/fastapi_service.py`](../examples/fastapi_service.py).

### Con il motore, in un passo

`EInvoiceEngine.process` fa tutto insieme: convalida, scrive il file, lo manda e lo mette in archivio. Va bene dove una
persona guarda l'esito; chi emette per altri usa lo schema qui sopra.

```python
from einvoice import EInvoiceEngine, FileArchive, InvoiceState, Lifecycle, get_renderer, transport_for_provider


def build_engine(cfg) -> EInvoiceEngine:
    return EInvoiceEngine(
        renderer=get_renderer(cfg["format"]),                 # "fatturapa", "ubl", "cii"…
        transport=transport_for_provider(cfg["provider"], environment=cfg["environment"], **cfg["credentials"]),
        archive=FileArchive(cfg["archive_dir"]) if cfg.get("archive_dir") else None,
    )


async def submit(order, cfg, store):
    invoice = to_invoice(order, order.customer, order.company)
    state = InvoiceState(store.get_state(order.id)) if store.has(order.id) else InvoiceState.DRAFT
    result = await build_engine(cfg).process(invoice, lifecycle=Lifecycle(state))
    store.save(order.id, provider_id=result.submission.provider_id, state=result.lifecycle.state.value,
               filename=result.document.filename, audit=result.lifecycle.audit_trail())
    return result
```

Il file partito è in `result.document` o, dopo un esito sconosciuto, in `exc.attempt.document`. Per un canale che non è un
fornitore (`file`, `mock`, `ksef`…) il trasporto si prende con `get_transport(nome, TransportConfig(...))`, e chi lo
costruiva così con la 0.12 non cambia niente.

## 4. Seguire gli esiti

Le notifiche del fornitore e un lavoro periodico muovono la stessa macchina a stati.

```python
def receive(payload, transport, store) -> None:
    """Dopo aver verificato la firma del webhook (TRANSPORT.md)."""
    notification = transport.parse_notification(payload)
    if notification is None:
        return
    document = store.find(provider_id=notification.provider_id, sdi_id=notification.sdi_id)
    save(document, Lifecycle(InvoiceState(document.state)).apply(notification), store)


async def follow(document, transport, store) -> None:
    """Per i documenti ancora aperti, dove le notifiche non arrivano o si perdono."""
    answer = await transport.fetch_status(document.provider_id)
    save(document, Lifecycle(InvoiceState(document.state)).apply_status(answer.status, answer.message), store)


def save(document, lifecycle, store) -> None:
    steps = lifecycle.audit_trail()[1:]                  # la prima riga è lo stato da cui si è ripartiti
    store.update(document, state=lifecycle.state.value, add_steps=steps)
```

`apply` e `apply_status` non tornano indietro: un doppione, un ritardo o una risposta già nota lasciano il documento
dov'è.

Le colonne che servono, per ogni documento: emittente, serie, numero, data, formato, nome del file, contenuto (o dove
sta), fornitore, ambiente, `provider_id`, `sdi_id`, stato, passi (JSON), ultimo errore, data di creazione. Il numero è
unico per emittente, serie e anno; il nome del file è unico. Se la fattura elettronica si aggiunge a documenti che ci sono
già, sta bene in una tabella sua, una riga per documento: `einvoice_submissions(fiscal_document_id, format, channel,
provider_id, sdi_id, state, filename, audit, created_at)`.

Con molti emittenti ognuno ha le sue credenziali: si costruisce un trasporto per emittente, e nessuno resta in una
variabile globale. Che cosa si può condividere fra thread è in [PRODUCTION.md](PRODUCTION.md#processi-e-thread).

## 5. Un esempio: il conto di un ristorante

In un gestionale di cassa la fattura elettronica riguarda solo i conti per cui il cliente la chiede. Lo scontrino del
registratore telematico non è una FatturaPA: si trasmette da sé, con la chiusura del giorno
([REGISTERS.md](REGISTERS.md)).

```python
# mapping.py
from decimal import Decimal

from einvoice import Address, Invoice, LineItem, Party, Payment
from einvoice.pos import payment_means_for

METHODS = {"cash": "cash", "card_pos": "card", "satispay": "card", "meal_voucher": "meal_voucher"}


def bill_to_invoice(restaurant, bill, rows, *, number: str) -> Invoice:
    """``rows``: (nome, quantità, prezzo ivato, aliquota), con le stesse aliquote dello scontrino."""
    customer = bill.customer_fiscal_data
    means = payment_means_for(METHODS[bill.payment_method]).code if bill.payment_method in METHODS else None
    return Invoice(
        number=number, date=bill.closed_on,
        seller=Party(name=restaurant.name, vat_number=restaurant.vat_number, tax_regime=restaurant.tax_regime,
                     address=Address(restaurant.address, restaurant.zip, restaurant.city, restaurant.province)),
        buyer=Party(name=customer["legal_name"], vat_number=customer.get("vat_number"),
                    tax_code=customer.get("fiscal_code"),
                    address=Address(customer["address"], customer["zip"], customer["city"], customer.get("province")),
                    sdi_code=customer.get("sdi_code"), pec=customer.get("pec")),
        lines=[LineItem.from_gross(name, quantity, Decimal(str(gross)), Decimal(str(rate)))
               for name, quantity, gross, rate in rows],
        payments=[Payment(means=means)] if means else [],       # un conto diviso non ha un solo metodo
        causale="Servizio di ristorazione",
    )
```

```py
# router.py
@router.post("/fiscal/documents/{document_id}/einvoice")
async def emit_einvoice(document_id: UUID, restaurant=Depends(current_restaurant), db=Depends(get_db)):
    document = await load_owned_document(db, restaurant, document_id)
    bill = await load_bill(db, document.bill_id)
    if bill.document_type not in ("invoice", "simplified_invoice"):
        raise HTTPException(409, "Lo scontrino non genera fattura elettronica")
    invoice = bill_to_invoice(restaurant, bill, await einvoice_rows(db, bill),
                              number=f"{document.year}/{document.progressive_number:04d}")
    result = await build_engine(restaurant.einvoice).process(invoice)
    # qui la riga di einvoice_submissions: provider_id, stato, nome del file, passi
    return {"state": result.lifecycle.state.value, "provider_id": result.submission.provider_id,
            "filename": result.document.filename}
```

- **Le righe devono dare ciò che il cliente paga.** Un conto scontato o diviso si fattura per la sua parte, con lo sconto
  già nelle righe.
- **Indirizzo e CAP si chiedono al cliente**: `invoice.validate()` dice che cosa manca, prima di prendere un numero.
- **Se lo scontrino è già uscito** la fattura lo cita con `link_receipt`
  ([POS.md](POS.md#2-la-fattura-non-citava-il-documento-commerciale)), altrimenti lo stesso incasso conta due volte.
- **I buoni pasto non hanno un codice loro** in FatturaPA: `payment_means_for` dà il più vicino, e dice con `exact` che non
  è quello giusto.

## 6. La schermata di setup

La parte che le integrazioni sbagliano quasi sempre non è il rendering: è il
form. Un elenco di chiavi grezze (`wolters_kluwer`) e gli **stessi cinque campi**
per ogni fornitore fanno compilare un *Base URL* che Fatture in Cloud non usa e
lasciare vuoto il *Company ID* senza cui non funziona.

Il pacchetto conosce la forma delle credenziali di ogni preset e ne spedisce le
istruzioni in 31 lingue, quindi la schermata si costruisce da qui:

```python
from einvoice.reference import (
    all_provider_references,   # elenco + guide, filtrabile per paese/categoria
    provider_reference,        # una piattaforma
    provider_kind_reference,   # le categorie, etichettate
    all_renderer_references,   # i formati, alias collassati
    locale_reference,          # lingue disponibili + default per paese
)

@router.get("/fiscal/providers")
async def providers(locale: str | None = None):
    return {"providers": [provider_reference(k, locale) for k in SUPPORTED],
            "kinds": provider_kind_reference(locale)}
```

Ogni voce porta con sé `credentials` (label, hint, `secret`), `steps`,
`caveats`, `capabilities` e `labels` per la cornice — quindi il frontend
**itera**, non decide. Due regole che valgono la pena di rispettare:

- Offri solo ciò che il tuo storage accetta davvero. Se `provider_kind` è un
  enum del database, una voce in più nel picker è una voce che fallisce al
  salvataggio.
- Non ripiegare sul «primo della lista» quando il valore salvato non c'è più:
  il form mostrerebbe i campi di un fornitore mentre lo stato ne dichiara un
  altro, e salverebbe le credenziali dell'uno sotto il nome dell'altro.

Dettagli, ordine dei passi e garanzie di traduzione: [SETUP.md](SETUP.md).

## Da controllare alla fine

- [ ] `to_invoice(...)` copre i casi veri: sconti, esenzioni con la loro natura, ritenute, clienti senza partita IVA
- [ ] formato e fornitore vengono dalla configurazione dell'emittente, le credenziali da un archivio di segreti
- [ ] numero e progressivo del file sono contatori del database, avanzati in una transazione
- [ ] il file è salvato prima dell'invio, l'esito sconosciuto si riprende con `recover`
- [ ] le notifiche sono verificate e applicate con `Lifecycle.apply`; dove non arrivano c'è `fetch_status` con `Lifecycle.apply_status`
- [ ] la firma è decisa: la mette il fornitore, o un `Signer` vostro ([SIGNING.md](SIGNING.md))
- [ ] la conservazione è decisa: un `ArchiveStore` vostro, e chi conserva a norma ([PRODUCTION.md](PRODUCTION.md#conservazione))
- [ ] nel simulatore sono passati una consegna, uno scarto, un limite di frequenza e un esito sconosciuto
- [ ] col fornitore scelto è passata una prova vera, dove ne ha ([ENVIRONMENTS.md](ENVIRONMENTS.md))
- [ ] la schermata di configurazione è costruita da `einvoice.reference`
- [ ] prima della produzione, [PRODUCTION.md](PRODUCTION.md)
