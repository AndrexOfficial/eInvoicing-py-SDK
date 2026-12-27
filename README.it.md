# einvoice

[English](README.md) · **Italiano**

**Motore di e-invoicing multicanale, standalone e riutilizzabile.** Descrivi la fattura una volta: il pacchetto la
controlla, la scrive nel formato del paese, la trasmette e ne segue l'esito fino alla consegna o allo scarto.

Un dominio fiscale pulito (modello unico + stati + notifiche + audit), separato dai formati nazionali e dai canali di
trasporto. **EN 16931 in entrambe le sintassi** — UBL (Peppol BIS 3.0) e UN/CEFACT CII (Factur-X / ZUGFeRD / Chorus
Pro) — più **FatturaPA/SdI**, **KSeF FA(3)** e **Facturae**, in **scrittura e in lettura**, con **profili paese per
UE-27 + Regno Unito + Svizzera + Stati Uniti** e preset per **81 piattaforme**. Nessuna dipendenza nel core.

**Per chi**: gestionali, casse, e-commerce e piattaforme che emettono documenti fiscali, propri o dei clienti.

- **Scrive e rilegge** cinque famiglie di formati, con le regole di 30 paesi.
- **Controlla prima dell'invio**: partite IVA, totali, aliquote, codici, le regole che SdI applica.
- **Trasmette** a SdI (intermediari, PEC, SdICoop), a Peppol, a KSeF e all'AEAT, e riprende un invio interrotto senza
  creare un doppione.
- **Riceve** le fatture dei fornitori col file originale, conserva le ricevute dell'autorità e risponde a chi ha emesso,
  sui canali che lo permettono.
- **Comanda i registratori telematici** Epson, RCH e Custom: vendita, annullo, reso, chiusura del giorno.
- **Copre ciò che sta intorno**: preventivi, documenti di trasporto, fatture differite, acconti, note di credito,
  scontrini e chiusure, registri IVA, liquidazioni, scadenzario.

## In questa pagina

- [Tre livelli](#tre-livelli-mix--match) e [cosa è supportato](#cosa-è-supportato)
- [Installazione](#installazione) e [i tre ambienti](#i-tre-ambienti)
- Uso: [solo XML](#uso-1--solo-xml-qualsiasi-sistema) · [profili paese](#uso-2--profili-paese-ue--uk--ch--us) ·
  [CII e Factur-X](#uso-3--cii--factur-x--zugferd-francia-germania) ·
  [fatture ricevute](#uso-4--leggere-una-fattura-ricevuta) ·
  [piattaforme](#uso-5--piattaforme-di-e-invoicing-fiscozen-datev-storecove-) ·
  [motore](#uso-6--motore-render--invio--stato) · [JSON e riga di comando](#uso-7--json-e-riga-di-comando) ·
  [punto cassa](#uso-8--punto-cassa-scontrino-pdf-terminali) ·
  [registri IVA e scadenzario](#uso-9--registri-iva-liquidazioni-e-scadenzario)
- [Firma e conservazione](#firma-cades--conservazione) e [dati di riferimento per una UI](#dati-di-riferimento-per-una-ui)
- [Che cosa è verificato e che cosa no](#che-cosa-è-verificato-e-che-cosa-no),
  [aggiornare da una versione precedente](#aggiornare-da-una-versione-precedente), [documentazione](#documentazione),
  [test](#test), [avvertenze](#avvertenze)

## Tre livelli (mix & match)

```
        ┌──────────────────────── EInvoiceEngine ────────────────────────┐
        │  validate → render → [sign] → transmit → [archive] → state/audit│
        └─────────────────────────────────────────────────────────────────┘
core domain (no deps)        formats / renderers           transport / channels
Invoice + Lifecycle    →     fatturapa                →      file · aruba
+ 30 country profiles        ubl   (Peppol BIS,               fattureincloud[_xml]
+ tax-id checksums            XRechnung/NLCIUS/CIUS-RO)       zucchetti · peppol
+ e-invoicing regimes        cii   (Factur-X, ZUGFeRD,        hub (configurabile)
+ validate() / check()        Chorus Pro)                     pec · sdicoop · ksef
                             ksef · facturae · verifactu      verifactu · mock
                                                              81 preset piattaforma
```

| Livello | Dipendenze | Cosa fa |
|---|---|---|
| **Core** | nessuna | Modello fattura unico (EN 16931-aligned) + **30 profili paese** (UE-27/UK/CH/US: regole, aliquote note, regimi e-invoicing) + **validazione tax-id con check digit** + **macchina a stati** + notifiche normalizzate (esiti SdI/PEPPOL) + audit trail. |
| **Formats** | nessuna | **FatturaPA** (IT/SdI), **UBL** (Peppol BIS 3.0 + CIUS XRechnung/NLCIUS/CIUS-RO, sales tax US), **CII** (EN 16931 UN/CEFACT: Factur-X, ZUGFeRD, Chorus Pro), **KSeF FA(3)** (PL), **Facturae** (ES). Ogni formato si **genera e si legge**. In più i **registri VERI\*FACTU**. |
| **Parsing** | nessuna | `parse_invoice()` riconosce il formato dalla radice e restituisce un `Invoice` neutro; i totali vengono **ricalcolati dalle righe**, non creduti. |
| **Transport** | `httpx` (opz.) | Canali: file export, Aruba, FattureInCloud (dal modello **e** dalla FatturaPA già pronta), Zucchetti, **PEPPOL Access Point**, hub REST configurabile, **PEC verso SdI**, **SdICoop**, **KSeF**, **VERI\*FACTU**, + **81 preset di piattaforma** (Fiscozen, DATEV, Storecove, Chorus Pro, …). |
| **Simulatori** | nessuna per il mock, `httpx` per i fornitori | La **rete** simulata (regole, percorsi e ricevute di 30 paesi) e i **fornitori** simulati: l'adattatore di produzione risponde contro un servizio locale, con gli scarti e i guasti chiesti per nome. |
| **Signing** | `cryptography` (opz.); `lxml` per XAdES | Firma **CAdES `.p7m`** (Baseline B, CMS attached, SHA-256) da certificato PKCS#12, firma **XAdES-EPES** della Facturae con la politica di FACe (extra `[xades]`) + pacchetto di **conservazione** (ZIP + manifest hash + indice IPdA-like). |

### Cosa è supportato

**Italia (FatturaPA 1.2.3 e 1.2.4 / SdI)** — liste codici complete: `TipoDocumento` TD01–TD09 + TD16–TD29 (inclusa la
**TD24 differita** per la ristorazione e la **fattura semplificata** FSM10 per le vendite al banco fino a 400 euro),
`Natura` N1–N7 con i sotto-codici puntati post-2021, `ModalitaPagamento` MP01–MP23, `RegimeFiscale` validato
(RF01–RF20, RF21 nei file per lo schema 1.2.4 trasmessi dall'11/01/2027). Blocchi: ritenuta, bollo, **cassa
previdenziale**, sconto/maggiorazione di documento **e di linea** anche in percentuale, codici articolo (più d'uno per
riga), periodo di competenza, esigibilità I/D/S, arrotondamento, Art73, riferimento normativo nei riepiloghi,
riferimenti (ordine/contratto/DDT/fatture collegate), allegati con formato/descrizione, convenzioni per destinatari
esteri (`XXXXXXX`, CAP `00000`). **Integrazioni e autofatture** TD16–TD20 e TD27 costruite dalla fattura ricevuta. In
lettura: **lotti** (più fatture in un file) e **ricevute SdI** (RC, NS, MC, NE, DT, AT, EC) con i codici d'errore dello
scarto: 69, ognuno con la causa e che cosa fare.

**Europa (EN 16931 / UBL Peppol BIS 3.0)** — root dedicata **CreditNote** per le note di credito,
`BuyerReference`/`OrderReference` sempre presenti (PEPPOL-EN16931-R003), `EndpointID` con schema EAS derivato dalla
P.IVA per paese (tutta l'UE: IT 0211, DE 9930, FR 9957, … + GB 9932; Grecia con prefisso VIES `EL` automatico),
categorie IVA S/Z/E/AE/K/G mappate dalla `Natura` come la tabella dell'Agenzia (Regole tecniche v2.7, Appendice 5.1),
con `TaxExemptionReason` e codice VATEX, allowance/charge di documento e di linea, cassa resa come charge per far
quadrare BR-CO-10/13/15, bollo come il segno a importo zero della CIUS-IT (`SAE`, BR-IT-DC-480),
`PayableRoundingAmount`, `PaymentID` e `PaymentTerms`. **Germania B2G**: CIUS **XRechnung 3.0** via
`renderer_for_country("DE", xrechnung=True)`.

**Francia e Germania (CII / Factur-X / ZUGFeRD)** — EN 16931 ha **due** sintassi ammesse, e un destinatario ne accetta
una sola. Il renderer `cii` produce la seconda: è quella che la riforma francese e ZUGFeRD scambiano davvero.
`renderer_for_country("FR", standard="cii")`, oppure un profilo Factur-X esplicito (`minimum` … `extended`, e
XRechnung-su-CII).

**Profili paese (`einvoice.countries`)** — un `CountryProfile` per i **27 stati UE + UK + Svizzera + US**: standard di
default del venditore, **validazione del tax-id con check digit** dove esiste, **aliquote IVA note**, **regime di
e-invoicing** (rete, obbligo B2G/B2B, CIUS nazionale) e regole di validazione per-paese — i vincoli italiani
(RegimeFiscale, CodiceDestinatario, CAP, Natura) si applicano SOLO ai venditori IT, quindi lo stesso `Invoice` neutro
valida anche per un venditore tedesco, britannico, svizzero o americano.

**Svizzera** — profilo `CH` completo: UID **CHE con check digit**, EAS Peppol **0183** (l'identificativo si usa così
com'è, ha già il suo prefisso `CHE`), CHF, aliquote 8.1 / 3.8 / 2.6. Fuori dall'UE: nessuna cessione
intracomunitaria, e le `Natura` italiane sono rifiutate perché descrivono un regime IVA che in Svizzera non esiste.
B2G obbligatorio sopra CHF 5'000; il **QR-bill è uno standard di pagamento**, non di fatturazione, e resta separato.

**Regno Unito** — fattura UBL EN 16931 con VAT GB **verificata (mod-97)**; oggi nessun obbligo e-invoice (MTD copre i
registri IVA), dal 1° aprile 2029 quello annunciato da HMRC su Peppol; Peppol via EAS 9932.

**Stati Uniti** — fattura UBL/CII in stile EN 16931 con **sales tax** (UN/ECE 5153 `STT`), EIN come identificativo
(prefisso di campus verificato), nessuna Natura IVA ammessa; pronta per l'interscambio DBNAlliance.

**Polonia (KSeF)** — il pacchetto scrive lo schema nazionale **FA(3)**, lo rilegge e lo invia all'API KSeF 2.0 (token,
cifratura AES/RSA, numero KSeF, UPO, codici QR KOD I e KOD II): `renderer_for_country("PL")` e
`get_transport("ksef", ...)`. Vedi [docs/KSEF.md](docs/KSEF.md).

**Spagna (Facturae, FACe, VERI\*FACTU)** — il pacchetto scrive e rilegge **Facturae 3.2.2** (DIR3 per FACe,
rettificative, recargo de equivalencia, IRPF), la firma **XAdES-EPES** con la politica Facturae (`einvoice.xades`,
extra `[xades]`) e costruisce i **registri VERI\*FACTU** con la catena SHA-256, il QR e l'invio all'AEAT
(`einvoice.verifactu`, extra `[verifactu]`): `renderer_for_country("ES", b2g=True)`. Fuori: SII, TicketBAI, Navarra,
il profilo UBL dell'AEAT per il B2B. Vedi [docs/SPAIN.md](docs/SPAIN.md).

**Dove NON basta questo pacchetto** — e lo dice invece di implicarlo: la Croazia vuole EN 16931 con estensioni
nazionali che qui non generiamo (`profile_for("HR").regime.national_format` lo dichiara, e `covered_by_this_package` è
`False`). Ungheria e Grecia hanno adempimenti di *reporting* (NAV RTIR, myDATA) separati dalla fattura. Il
conservatore e il commercialista restano fuori; il documento commerciale lo emette il registratore telematico, e il
pacchetto gli dice solo che cosa stampare. L'elenco intero, area per area, è in
[docs/COVERAGE.md](docs/COVERAGE.md).

## Installazione

Python 3.11 o successivo.

```bash
pip install "einvoice @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"              # core + formati: ZERO dipendenze
pip install "einvoice[providers] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"   # + trasporti di rete (httpx)
pip install "einvoice[signing] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"     # + firma CAdES .p7m (cryptography)
pip install "einvoice[pdf] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"         # + copia leggibile in PDF (reportlab)
pip install "einvoice[xades] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"       # + firma XAdES della Facturae (cryptography, lxml)
pip install "einvoice[verifactu] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"   # + invio VERI*FACTU e QR (httpx, cryptography, segno)
pip install "einvoice[all] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"         # tutto
```

Il repository è **privato**: questi comandi funzionano per chi ha accesso, con le proprie credenziali di git. Ai
prodotti che usano il pacchetto non ne serve nessuna: ognuno tiene il file costruito della versione che ha scelto, e
CI, contenitori e Railway lo trovano lì. `python scripts/vendor.py ../../GymOS/backend` lo consegna, e i passi sono in
[docs/DISTRIBUTION.md](docs/DISTRIBUTION.md).

Su PyPI il nome `einvoice` è di un altro progetto: installato da lì arriva un pacchetto diverso, con un modulo dallo
stesso nome. Si installa dal repository, sempre da un tag, oppure dal file consegnato.

Il core è **stdlib pura**: non tira dentro nulla, e la CI lo verifica installando il pacchetto nudo e generando un XML
con `httpx` e `cryptography` assenti. L'installazione espone anche il comando `einvoice`.

## I tre ambienti

| Ambiente | Dove finisce il documento | Per |
|---|---|---|
| `simulator` | Resta sulla macchina. Risponde un simulatore con le regole e gli errori della rete vera | sviluppo, prove automatiche |
| `sandbox` | Nell'ambiente di prova del fornitore, quando ne ha uno | collaudo con le proprie credenziali |
| `production` | È un documento vero | solo se lo si chiede per nome |

Si sceglie con `environment=`. Un invio chiesto in `sandbox` o in `simulator` non arriva in produzione: dove il
pacchetto non può garantirlo si rifiuta di partire e spiega perché. `environment="test"` è la prova che parte sempre:
nell'ambiente del fornitore quando si può, nel simulatore negli altri casi. `EINVOICE_BLOCK_PRODUCTION=1` ferma la produzione
in un intero processo. Le regole sono in [docs/ENVIRONMENTS.md](docs/ENVIRONMENTS.md); l'esempio è
[più sotto](#uso-6--motore-render--invio--stato).

## Uso 1 — solo XML (qualsiasi sistema)

I blocchi di Python di questa pagina, uno dopo l'altro, sono un programma solo, e la suite lo esegue.
[Otto programmi completi](examples/README.md) mostrano l'invio, le notifiche, le fatture ricevute, i DDT, la cassa e
una piccola API.

```python
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from einvoice import Address, Invoice, LineItem, Party, build_fattura_xml, build_ubl_xml, get_renderer

invoice = Invoice(
    number="2026/0001", date=date.today(),
    seller=Party(name="Trattoria da Mario S.r.l.", vat_number="01234567897",
                 address=Address("Via Roma 1", "20100", "Milano", "MI")),
    buyer=Party(name="ACME S.r.l.", vat_number="09876543217", sdi_code="ABCDEF1",
                address=Address("Via Verdi 9", "00100", "Roma", "RM")),
    lines=[LineItem.from_gross("Cena", 1, Decimal("122.00"), 22)],      # prezzo IVA inclusa
)
invoice.validate()                       # si ferma se la fattura è sbagliata
print(invoice.total_document())          # → 122.00

xml_it = build_fattura_xml(invoice)      # FatturaPA (SdI)
xml_eu = build_ubl_xml(invoice)          # UBL Peppol BIS (EN 16931)
```

Il renderer dà anche il nome che SdI si aspetta. Il progressivo viene da un contatore del tuo database e cambia a ogni
file, anche per la stessa fattura corretta e rimandata:

```python
document = get_renderer("fatturapa", progressivo_invio=1).render(invoice)
Path(document.filename).write_bytes(document.content)       # IT01234567897_00001.xml
```

## Uso 2 — profili paese (UE / UK / CH / US)

```python
from einvoice import profile_for, renderer_for_country, validate_tax_id

print(validate_tax_id("DE", "DE 136 695 976"))         # → True
print(validate_tax_id("DE", "DE136695977"))            # → False
print(validate_tax_id("CH", "CHE-116.281.710 MWST"))   # → True

renderer_for_country("IT")                     # FatturaPA
renderer_for_country("DE", b2g=True)           # UBL con CIUS XRechnung 3.0
renderer_for_country("NL", b2g=True)           # UBL con NLCIUS
renderer_for_country("FR", standard="cii")     # CII / Factur-X per Chorus Pro
renderer_for_country("PL")                     # FA(3) per KSeF
renderer_for_country("ES", b2g=True)           # Facturae per FACe
renderer_for_country("US")                     # UBL con TaxScheme STT

ch = profile_for("CH")
print(ch.tax_id_validation)                    # → checksum
print(ch.vat_rates)                            # → ('8.1', '3.8', '2.6', '0')
print(ch.regime.b2g)                           # → mandatory
print(ch.regime.covered_by_this_package)       # → True
```

Il secondo numero tedesco ha una cifra sbagliata; quello svizzero è nella forma stampata, che va bene.
`tax_id_validation` risponde `"checksum"` oppure `"structural"`: lo dichiara il profilo.

### Aliquote per categoria di prodotto

Un paese non ha «un'aliquota»: quale si applica dipende da cosa vendi.

```python
from einvoice import ProductCategory, rate_for

print(rate_for("IT", ProductCategory.BOOKS))                # → 4
print(rate_for("DE", ProductCategory.BOOKS))                # → 7
print(rate_for("GB", ProductCategory.CHILDRENS_CLOTHING))   # → 0
print(rate_for("BG", ProductCategory.HAIRDRESSING))         # → None
```

`None` vuol dire che non lo sappiamo. Dichiarando `LineItem(..., category=ProductCategory.BOOKS)` — campo opzionale,
che non finisce in nessun XML — `check()` confronta l'aliquota usata con quella del paese e segnala la discrepanza.

Le **regole non-aliquota** stanno in `profile.fiscal_rules`: anni di conservazione, soglia della fattura semplificata,
termine di emissione, reverse charge interno. Dettagli e avvertenze in [docs/TAXES.md](docs/TAXES.md).

`Invoice.validate()` applica le regole del paese del venditore: un venditore US o svizzero valida senza
Nature/RegimeFiscale; un venditore IT resta vincolato a tutte le regole SdI.

### Note di credito e resi

Gli importi di una nota di credito sono **positivi**: il verso lo dà il tipo documento, non il segno. UBL mette le note
di credito su una **radice separata** (`CreditNote`, con `cac:CreditNoteLine`), e il pacchetto la sceglie da sé.

```python
from einvoice import DocumentReference, DocumentType, credit_note_for

goods_back = Invoice(
    number="NC-1/2026", date=date.today(), seller=invoice.seller, buyer=invoice.buyer,
    document_type=DocumentType.CREDIT_NOTE,
    lines=[LineItem("Reso 2 di 10", 2, Decimal("100"), 22)],                # positivi
    references=[DocumentReference("invoice", "FT-9", date(2026, 7, 1))])
goods_back.validate()
```

La nota di credito si può anche **costruire dalla fattura**, con l'IVA ripartita sulle aliquote giuste. Senza `amount` e
`lines` storna tutto:

```python
partial_credit = credit_note_for(invoice, number="NC-2/2026", date=date.today(), amount=Decimal("61.00"))
print(partial_credit.document_type.value, partial_credit.total_document())      # → TD04 61.00
```

Un reso si può anche compensare con una **riga negativa** sulla fattura successiva — forma altrettanto valida, e non è
una rettifica. Dettagli, famiglia semplificata (`TD07`/`TD08`/`TD09`) e i due rilievi che `check()` produce:
[docs/CORRECTIONS.md](docs/CORRECTIONS.md).

### Preventivi, pro forma e DDT

Tre documenti commerciali accanto ai due fiscali, con conversioni esplicite e gli stessi totali per costruzione. Nessun
renderer fiscale li accetta: una pro forma trasmessa per errore **è** una fattura.

```python
from einvoice import Quote, TransportDetails, deferred_invoice, document_pdf

quote = Quote("PR-3/2026", date.today(), invoice.seller, invoice.buyer,
              [LineItem("Armadio su misura", 1, Decimal("1000.00"), 22)],
              valid_until=date.today() + timedelta(days=30))
proforma = quote.to_proforma(number="PF-7/2026", date=date.today())
print(proforma.to_invoice(number="12/2026", date=date.today()).total_document())    # → 1220.00

delivery_note = quote.to_delivery_note(number="DDT-12/2026", date=date.today(),
                                       transport=TransportDetails(packages=6))
deferred = deferred_invoice([delivery_note], number="15/2026", date=date.today())   # quanti DDT servono
print(deferred.document_type.value)                                                 # → TD24

Path("preventivo.pdf").write_bytes(document_pdf(quote))
```

Dettagli — DDT secondo il DPR 472/1996, fattura differita e i suoi termini, stati ammessi, JSON:
[docs/DOCUMENTS.md](docs/DOCUMENTS.md).

### Acconti, saldi, fattura al banco, resi

Ciò che un'attività emette oltre alla fattura semplice, ognuno con le sue regole:

```python
from einvoice import (CommercialDocument, PosPaymentMethod, ReceiptPayment, advance_invoice, balance_invoice,
                      daily_takings, debit_note_for, invoice_from_receipt)

deposit = advance_invoice(quote, number="40/2026", date=date.today(), percent=30)          # TD02
balance = balance_invoice(quote, [deposit], number="51/2026", date=date.today())            # con lo storno
print(deposit.total_document(), balance.total_document())                                   # → 366.00 854.00

receipt = CommercialDocument(number="0412-0001", date=date.today(),
                             lines=[LineItem.from_gross("Olio motore 1 L", 4, Decimal("14.50"), 22)])
receipt.payments.append(ReceiptPayment(PosPaymentMethod.CARD, receipt.total()))
billed = invoice_from_receipt(receipt, seller=invoice.seller, buyer=Party(vat_number="09876543217"),
                              number="52/2026", date=date.today())                          # TD07 se basta
debit_note = debit_note_for(invoice, number="ND-1/2026", date=date.today(), amount="100")   # TD05
returned = receipt.return_document(number="0412-0002", date=date.today(), lines={0: 1})     # reso merce
print(billed.document_type.value, debit_note.document_type.value)                           # → TD07 TD05
print(daily_takings([receipt, returned]).total)                                             # → 43.50
```

L'acconto è ripartito sulle aliquote del documento, il saldo ridà il preventivo imposta per imposta, la fattura dopo lo
scontrino ha il totale dello scontrino al centesimo, gli incassi del giorno sono al netto dei resi. Tutto in
[docs/COMMERCE.md](docs/COMMERCE.md); caparre, buoni, conto diviso, mance e abbonamenti in
[docs/SALES.md](docs/SALES.md).

### Provare senza trasmettere: l'ambiente di mock

```python
from einvoice.mock import MockEnvironment

run = MockEnvironment().simulate(invoice)                   # o get_transport("mock") nel motore
print(run.state.value, [r.kind for r in run.receipts])      # → delivered ['RC']
print(run.findings)                                         # → []
```

Applica le regole della rete del paese (i controlli SdI coi loro codici, EN 16931, Peppol, XRechnung…), segue il suo
percorso e restituisce le ricevute: trenta paesi, dieci percorsi, nessuna dipendenza. [docs/MOCK.md](docs/MOCK.md).

Il mock prova **le regole**. Per provare **il codice che andrà in produzione**, con le richieste vere di Aruba, KSeF o
della PEC e i guasti chiesti per nome, c'è il simulatore dei fornitori: `environment="simulator"`, 81 piattaforme su 81,
nessuna credenziale. [docs/SIMULATOR.md](docs/SIMULATOR.md).

### `validate()` vs `check()`

Due livelli, e la distinzione è deliberata.

```python
def company(name: str, vat_number: str, city: str) -> Party:
    country = vat_number[:2]
    return Party(name=name, vat_number=vat_number, country_code=country,
                 address=Address("Hauptstraße 1", "10115", city, country=country))


intra_eu = Invoice(
    number="7", date=date.today(), lines=[LineItem("Ware", 1, Decimal("100"), 19)],
    seller=company("Muster GmbH", "DE136695976", "Berlin"), buyer=company("Exemple SAS", "FR83404833048", "Paris"))

intra_eu.validate()                      # solleva: il documento è SBAGLIATO
for finding in intra_eu.check():         # non solleva: il documento è SOSPETTO
    print(finding.code)                  # → intra_eu_vat
```

`validate()` blocca ciò che rende il documento invalido. `check()` segnala ciò che merita un occhio umano — un'aliquota
che quel paese non usa (2,2 al posto di 22), una cessione intra-UE con IVA esposta, un'esportazione tassata, un
committente estero senza partita IVA, una scadenza anteriore alla data, una nota di credito con totale negativo o senza
la fattura che rettifica. Rifiutare questi casi bloccherebbe fatture legittime, quindi `check()` non solleva mai e non
impedisce il rendering.

### Validazione dei tax-id: cosa garantiamo davvero

Il **check digit è verificato per 20 paesi** (AT BE CH DE DK EE FI FR GB GR HR HU IE IT LU PL PT SE SI SK): un refuso
viene intercettato. Per gli altri la verifica è **strutturale** e il profilo lo dichiara — `profile.tax_id_validation`
risponde `"checksum"` o `"structural"`. Nessuno dei due livelli prova che il numero *esista*: per quello serve una
lookup VIES / HMRC / registro UID, cioè una chiamata di rete, deliberatamente fuori da questo pacchetto.

Ogni algoritmo è ancorato in `tests/test_taxid.py` a un numero reale e pubblicato: **rifiutare la partita IVA di un
cliente vero è molto peggio che accettare un refuso**, e quattro di questi algoritmi erano sbagliati al primo tentativo
— quei test sono ciò che li ha smascherati.

## Uso 3 — CII / Factur-X / ZUGFeRD (Francia, Germania)

EN 16931 ammette **due** sintassi e un destinatario ne accetta una sola: chi parla solo UBL non può servire Chorus Pro
né ZUGFeRD.

```python
from einvoice import build_cii_xml

xml_fr = build_cii_xml(invoice)                                 # profilo EN 16931 ("COMFORT")
get_renderer("cii", profile="extended").render(invoice)
get_renderer("cii", profile="xrechnung").render(intra_eu)       # XRechnung su CII
get_renderer("zugferd").render(invoice)                         # alias: ZUGFeRD È CII
```

Profili in `FACTURX_PROFILES`: `minimum`, `basicwl`, `basic`, `en16931`, `extended`, `xrechnung`. UBL e CII producono
**gli stessi totali** — è una proprietà verificata su tutti e 30 i paesi in `tests/test_all_countries.py`.

> **Limite dichiarato**: qui si genera l'**XML**. *Factur-X* propriamente detto è quell'XML incorporato in un PDF/A-3;
> l'incapsulamento richiede un toolkit PDF ed è un confine deliberato di questo pacchetto.

## Uso 4 — leggere una fattura ricevuta

Metà di ogni integrazione, e ormai la metà obbligatoria: la Germania impone di **accettare** fatture strutturate dal
2025-01-01, la Francia da tutti nel 2026, l'Italia da anni. Non si è conformi solo emettendo.

```python
from einvoice import compare_declared_totals, detect_standard, parse_invoice

print(detect_standard(xml_eu))               # → ubl
received = parse_invoice(xml_eu)             # un Invoice neutro, qualunque fosse il formato
print(received.seller.vat_number)            # → 01234567897
print(received.total_document())             # → 122.00
```

`detect_standard()` risponde dalla radice: `fatturapa`, `ubl`, `cii`, `ksef`, `facturae`.

**I totali si ricalcolano, non si credono.** Un documento ricevuto dichiara i propri totali; qui si estraggono le
**righe** e si lascia che sia `Invoice` a derivare gli importi, esattamente come per una fattura in uscita. Così una
divergenza fra quello che il fornitore afferma e quello che le sue stesse righe producono si **vede**, invece di entrare
in contabilità come un fatto:

```python
tampered = xml_it.replace(b"<ImportoTotaleDocumento>122.00", b"<ImportoTotaleDocumento>9999.00")
totals = compare_declared_totals(tampered)
if totals["difference"]:                     # da chiedere al fornitore prima di pagare
    print(totals["declared"], totals["computed"])                                   # → 9999.00 122.00
```

```bash
einvoice inspect ricevuta.xml    # chi, quanto, e se torna (exit 1 se non torna)
einvoice parse   ricevuta.xml    # → JSON, riutilizzabile con validate/render
```

**Un file FatturaPA può contenere più fatture.** È il **lotto**: un header solo — stesso cedente, stesso cessionario —
seguito da più `FatturaElettronicaBody`, ed è la forma normale delle forniture ricorrenti.

```python
from einvoice import parse_invoices

for each in parse_invoices(xml_it):          # sempre una lista, per tutti i formati
    print(each.number)                       # → 2026/0001
```

`parse_invoice()` resta la forma singolare e su un lotto **solleva**, dicendo quante fatture ha trovato, invece di
restituire la prima e buttare le altre. Un `.p7m` si apre prima con `unwrap_signed_file(nome, contenuto)`, che non
verifica la firma.

**Le ricevute SdI si leggono.** Il ciclo non finisce con la trasmissione: SdI risponde con file XML, e su uno scarto il
**codice d'errore** è il dato più utile dell'intero flusso.

```python
from einvoice.notifications import parse_sdi_receipt

discarded = MockEnvironment(scenario="rejected:00404").simulate(invoice)    # uno scarto, simulato
answer = parse_sdi_receipt(discarded.receipts[0].content)
print(answer.kind, answer.type.value)        # → NS rejected
print(answer.errors[0])                      # → [00404] Fattura duplicata
```

`lifecycle.apply(answer.to_notification())` porta quella risposta nella storia del documento. Un `00404` (duplicata) non
va ritrasmesso, un `00311` (codice destinatario non valido) va corretto e rimandato: azioni opposte, e distinguerle
richiede il codice. Riconosciute tutte e sette le sigle — RC, NS, MC, NE, DT, AT, EC.

**Cosa sopravvive al viaggio.** Tutto ciò che EN 16931 modella: parti, indirizzi, identificativi fiscali, righe con
quantità e aliquote, sconti, pagamenti, riferimenti, periodi. I blocchi italiani (ritenuta, cassa, bollo, e i
sotto-codici `Natura`) tornano interi solo da **FatturaPA**, che ha elementi dedicati: attraverso UBL e CII la ritenuta
si perde, la cassa arriva come onere generico e il bollo come il segno CIUS-IT, perché è tutto quello che quelle
sintassi conservano. La `Natura` invece torna intera, dall'attributo di riga che la mappatura AgID prevede. Le perdite
sono **dichiarate**, non silenziose, e testate: [docs/PARSING.md](docs/PARSING.md).

Per le fatture in reverse charge o dall'estero, `integration_for` costruisce l'integrazione o l'autofattura (TD16–TD20)
da quella ricevuta: [docs/PASSIVE_CYCLE.md](docs/PASSIVE_CYCLE.md).

## Uso 5 — piattaforme di e-invoicing (Fiscozen, DATEV, Storecove, …)

Un preset raccoglie in un posto solo trasporto, credenziali e formato di una piattaforma:

```python
from einvoice import preset_for, providers_for_country, providers_of_kind, transport_for_provider

fiscozen = transport_for_provider("fiscozen", environment="simulator")
print(preset_for("fiscozen").renderer)                              # → fatturapa
print(preset_for("fiscozen").endpoints_verified)                    # → False
italian = [p.key for p in providers_for_country("IT")]
french_portals = [p.key for p in providers_for_country("FR", kind="national_portal")]
accounting = [p.key for p in providers_of_kind("accounting_platform")]
```

SdI non prende UBL, e il preset lo sa. In produzione la stessa riga porta `environment="production"`, la chiave e, dove
il fornitore ne dà uno a ciascun cliente, l'indirizzo (`api_key="…"`, `base_url="https://…"`).

**81 preset**, in cinque categorie (`einvoice providers --kinds`):

| Categoria | N | Esempi |
|---|---:|---|
| `access_point` | 19 | Storecove, Pagero, Tickstar, Billit, Logiq, Maventa, Qvalia, Conextrade, eBill (CH) |
| `compliance_suite` | 16 | Sovos, Avalara, Vertex, Fonoa, SNI, EDICOM, Esker, Seeburger, Voxel |
| `accounting_platform` | 16 | **DATEV**, Visma, Sage, Cegid, Pennylane, Bexio, Exact, Passepartout, Fatture in Cloud |
| `sdi_intermediary` | 15 | **Fiscozen**, Aruba, Zucchetti, InfoCert, Credemtel, Invoicetronic |
| `national_portal` | 15 | SdI via PEC e SdICoop (IT), Chorus Pro (FR), KSeF (PL), e-Factura (RO), FACe e VERI\*FACTU (ES), e-Rechnung.gv.at (AT), ISDS (CZ), SABIS (LT), Digipoort (NL), Nemhandel (DK) |

Un preset dichiara anche i **mercati** che copre (più d'uno: B2Brouter serve ES *e* IT, e si trova cercando l'uno o
l'altro), cosa **offre** la piattaforma (`supports`) e cosa questo pacchetto **sa farci** (`operations`), il suo
**ambiente di prova** con la pagina in cui è scritto, come firma le notifiche (`verify_webhook()` le controlla) e quante
richieste accetta.

Ogni preset dichiara `endpoints_verified`. **`True`** solo dove il flusso è implementato su contratto pubblico e coperto
dai test. Oggi sono 44: Aruba, Fatture in Cloud, InfoCert, Openapi, Invoicetronic, Fattura Elettronica API, Fattura per
tutti, Storecove, Pagero, Basware, Tradeshift, Banqup, ecosio, B2Brouter, Tickstar, Galaxy Gateway, Qvalia, Billit,
InExchange, Maventa, Apix, DATEV, SAP Business Network, Visma, Exact Online, Sage, Pennylane, bexio, Sovos, Avalara,
Coupa, Esker, Docaposte, Saphety, SmartBill, Chorus Pro, KSeF, e-Factura (ANAF), SABIS, e-Rechnung.gv.at, ISDS, FACe,
FACe (servizio web per integratori) e VERI\*FACTU. Altrimenti la *forma* è giusta — questo trasporto, queste credenziali
— ma i path vanno confermati sulla documentazione del tuo account, ed è per questo che quasi tutti chiedono `base_url`.
Un preset che sembrasse integrato senza essere mai stato chiamato sarebbe peggio di nessun preset. Le schede, una per
una: [docs/PROVIDERS.md](docs/PROVIDERS.md).

Prima del primo invio, `check_provider` dice dove andrebbe un documento e che cosa manca, senza mandare niente:

```python
import asyncio

from einvoice import check_provider

report = asyncio.run(check_provider("aruba", environment="sandbox", access=False))
print(report.ready, report.missing)                                 # → False ('username', 'password')
```

**Provare prima di avere un account.** `ProviderAccount` tiene a parte le credenziali vere e quelle di prova, e quelle
vere non le usa mai per provare. `rehearse` manda un documento d'esempio di chi vende e ne segue l'esito, con ogni
fornitore:

```python
from einvoice import ProviderAccount, rehearse, specimen_invoice, trial_for

print(trial_for("fiscozen").environment, trial_for("aruba").missing)    # → simulator ('username', 'password')
account = ProviderAccount("aruba", credentials={"username": "vera", "password": "segreta"})
rehearsal = asyncio.run(rehearse(account.transport("test"), specimen_invoice(invoice.seller)))
print(rehearsal.environment, rehearsal.status, rehearsal.ok)        # → simulator delivered True
```

Con le credenziali di prova la stessa riga va nell'ambiente di Aruba:
[docs/ENVIRONMENTS.md](docs/ENVIRONMENTS.md#una-prova-con-qualunque-fornitore).

### Ricevere, conservare le prove, rispondere

Lo stesso trasporto porta dentro le fatture dei fornitori col file com'è arrivato, scarica le ricevute da tenere accanto a
una fattura emessa, e a chi ne ha mandata una dice che è stata accettata, contestata o pagata. `operations` dice che cosa
sa fare il canale scelto; ciò che non sa fare solleva `NotSupported`.

```python
async def read_inbox(transport):
    return [document.invoices()[0].seller.name async for document in transport.received()]

aruba = transport_for_provider("aruba", environment="simulator")
print("receive" in aruba.operations)                                # → True
print(set(asyncio.run(read_inbox(aruba))))                          # → {"Fornitore d'esempio"}
```

Nel simulatore arrivano da sole delle fatture d'esempio. Da dove riprendere, come non scaricare due volte e che cosa
conservare: [docs/RECEIVING.md](docs/RECEIVING.md).

## Uso 6 — motore (render + invio + stato)

```python
from einvoice import EInvoiceEngine, TransportConfig, get_transport

engine = EInvoiceEngine(
    renderer=get_renderer("fatturapa"),                 # o "ubl" per PEPPOL
    transport=get_transport("aruba", TransportConfig(   # o "peppol", "file", …
        name="aruba", username="utente", password="segreta",
        environment="simulator")),                      # poi "sandbox", poi "production"
)
result = asyncio.run(engine.process(invoice))
print(result.lifecycle.state.value)                     # → sent
history = result.lifecycle.audit_trail()                # storia immutabile per audit
```

Lo stato è uno fra `sent`, `delivered`, `accepted`, `rejected`… Cambiare formato o canale = cambiare una stringa. Le
notifiche asincrone (esiti) avanzano la stessa macchina a stati: `lifecycle.apply(notification)`.

**Quando la risposta si perde** il documento può essere arrivato o no. Rimandarlo alla cieca farebbe due fatture, quindi
prima si chiede al fornitore:

```python
from einvoice import OutcomeUnknown


async def send(scenario: str) -> str:
    transport = transport_for_provider("aruba", environment="simulator", scenario=scenario)
    try:
        sent = await EInvoiceEngine(get_renderer("fatturapa"), transport).process(invoice)
        return sent.lifecycle.state.value
    except OutcomeUnknown as lost:
        found = await transport.recover(lost.attempt.rendered, invoice, raw=lost.raw)
        return found.state

print(asyncio.run(send("timeout_after")))               # → received
```

`transport.resend(...)` fa lo stesso giro e, se il documento non è mai arrivato, lo manda; se il fornitore lo ha e non
l'ha ancora consegnato, riparte da quello. Come si mette in un'applicazione, con le code e i lavori periodici:
[docs/INTEGRATION.md](docs/INTEGRATION.md).

## Uso 7 — JSON e riga di comando

Il modello è il confine d'integrazione: una piattaforma ci mappa sopra le sue tabelle. `einvoice.serde` dà a quel
modello **una forma JSON portabile**, così una fattura può essere una fixture, un payload di coda o un record di audit —
e la CLI lavora direttamente su quel formato.

```python
from einvoice import invoice_from_json, invoice_to_json

payload = invoice_to_json(invoice)                  # importi come stringhe, enum come codici
print(invoice_from_json(payload) == invoice)        # → True
```

Gli importi viaggiano come **stringhe**, mai float (`0.1 + 0.2` è esattamente l'errore che una fattura non può
contenere), e gli enum come il loro codice di standard: `TD01`, `MP05`, `N2.2`. Gli errori di decodifica indicano il
punto esatto — `lines[1].unit_price` — invece di fallire genericamente.

```bash
einvoice validate fattura.json          # valida + stampa i totali
einvoice check fattura.json             # rilievi non bloccanti (--strict per exit 1)
einvoice inspect ricevuta.xml           # riepiloga un documento RICEVUTO (exit 1 se i conti non tornano)
einvoice parse   ricevuta.xml -o x.json # XML ricevuto → JSON
einvoice totals fattura.json            # riepiloghi IVA calcolati (JSON)
einvoice render fattura.json -o IT.xml  # FatturaPA
einvoice render fattura.json --country DE --xrechnung
einvoice render fattura.json --standard cii -o FR.xml   # Factur-X / Chorus Pro
einvoice normalize fattura.json         # forma canonica, per diffare fixture
einvoice pdf fattura.json -o copia.pdf  # la copia leggibile
einvoice sign IT.xml --p12 cert.p12 --passphrase ...
einvoice countries                      # tutti i paesi: standard, obblighi, forza della verifica
einvoice countries CH --tax-id CHE-116.281.710
einvoice rates IT                       # aliquote per categoria; `rules IT` per gli altri obblighi
einvoice providers --kinds              # le cinque categorie
einvoice providers --country IT         # piattaforme per mercato
einvoice providers --kind national_portal
einvoice providers --sandbox            # l'ambiente di prova di ognuna, con la fonte
einvoice providers fiscozen             # dettaglio: credenziali, renderer, verificato?
einvoice check-provider aruba           # che cosa manca per trasmettere, senza mandare niente
einvoice mock fattura.json              # regole, percorso ed esito nella rete simulata
einvoice simulator --provider aruba     # un fornitore simulato su 127.0.0.1, anche per altri linguaggi
einvoice transports                     # i canali; `renderers` per i formati
```

Serve a controllare la risposta del motore contro le attese di un commercialista **senza tirare su un'applicazione**:
stampa esattamente i byte che un transport spedirebbe. Gli exit code separano *fattura non valida* (`1`) da *comando
sbagliato* (`2`), così in CI un rilievo non si confonde con un typo. Tutti i comandi e il formato JSON:
[docs/CLI.md](docs/CLI.md).

## Uso 8 — punto cassa: scontrino, PDF, terminali

Un registratore telematico e una fattura elettronica descrivono **la stessa vendita** in due vocabolari che non si
somigliano: l'RT ragiona per reparti IVA e indici di pagamento, la FatturaPA per aliquote, `Natura` e
`ModalitaPagamento`. `einvoice.pos` è il punto in cui si toccano — e il campo `exact` dice quando la mappatura è un
compromesso invece di lasciarlo credere.

```python
from einvoice.pdf import PdfBranding, invoice_pdf, needs_unicode_font, receipt_pdf
from einvoice.receipt import receipt_lines

slip = receipt_lines(receipt, width=48, locale="de")       # 48 colonne, in tedesco
print(slip[3])                                             # la prima riga venduta
Path("fattura.pdf").write_bytes(invoice_pdf(invoice, branding=PdfBranding(accent="#0F766E")))   # anche logo="logo.png"
Path("scontrino.pdf").write_bytes(receipt_pdf(receipt))
```

`print_receipt(receipt, printer)` stampa su qualunque oggetto ESC/POS.

Lo scontrino ragiona sui **prezzi lordi** e ricava l'IVA per scorporo, che è come lavora una cassa: sommare righe nette
arrotondate darebbe 46,01 su un incasso di 46,00, e su uno scontrino quella riga è il resto sbagliato.

Il PDF si localizza nella lingua del paese di fatturazione. I font base coprono Latin-1, quindi per gli altri alfabeti
il pacchetto **cerca un font di sistema e lo sceglie per copertura**, non per disponibilità — DejaVu non copre CJK né
thai, e prendere il primo trovato stamperebbe caselle vuote in giapponese. `needs_unicode_font("pl")` risponde alla
domanda in configurazione, invece di scoprirlo quando il cliente chiede la copia:

```python
print(needs_unicode_font("pl"), needs_unicode_font("de"))  # → True False
```

**Il catalogo del ferro** (`einvoice.devices`) elenca stampanti RT, moduli di sicurezza, cassetti e terminali di
pagamento dicendo per ciascuno **per che via ci si parla** (`lan`, `bluetooth`, `usb`, `serial`, `api`, `webhook`,
`printer_port`) e **cosa gli si può comandare** (`start_payment`, `cancel`, `refund`, `status`, `webhook`).

```bash
einvoice pos --integrable      # chi si può davvero pilotare, e chi no
einvoice pos --channel lan
einvoice devices IT            # il regime di cassa di un paese
```

Serve a non pianificare integrazioni che non esistono: un sistema chiuso non espone nessun canale anche se sta nel
cloud, e un cassetto portavalori non si integra affatto — è una serratura che scatta a 24 V sulla porta della stampante.
Il catalogo lo **dice**, invece di ometterli e farli ricercare alla prossima domanda. Quale scegliere, con pro e contro:
[docs/CHOOSING.md](docs/CHOOSING.md). Scontrini, reparti e chiusure: [docs/POS.md](docs/POS.md).

### Comandare un registratore telematico

`einvoice.registers` scrive i comandi dei registratori Epson, RCH e Custom e ne legge le risposte. Non apre connessioni: le
richieste le porta chi sta nella rete del negozio — il server, un programma sul computer della cassa, un'app, la pagina in
Chrome. Una risposta persa è un esito a sé, quindi uno scontrino non si ristampa mai alla cieca.

```python
from einvoice.registers import Maker, Operation, RegisterJob, RegisterSale, SaleLine, SimulatedRegister, Tender

register = SimulatedRegister(Maker.EPSON)
sale = RegisterSale(lines=[SaleLine.of("Caffè", "1.20", 2, vat_rate=10)], tenders=[Tender("cash", "5.00")])
outcome = RegisterJob(register.settings, Operation.sell(sale)).run_sync(register.answer)
print(outcome.done, outcome.document.reference, sale.change)        # → True 0001-0001 2.60
```

Quali comandi poggiano sui documenti dei costruttori, e che cosa provare su un apparecchio vero prima di aprire il negozio:
[docs/REGISTERS.md](docs/REGISTERS.md).

## Uso 9 — registri IVA, liquidazioni e scadenzario

Dai documenti emessi, ricevuti e battuti in cassa escono i tre registri e quanto si versa, nei righi della LIPE:

```python
from einvoice import VatPeriod, build_ledger, settle, takings_days

ledger = build_ledger(issued=[invoice, partial_credit], received=[], takings=takings_days([receipt, returned]))
month = settle(ledger, VatPeriod.month(date.today().year, date.today().month))
print(month.vp14_debit)                                    # → 18.85
```

Fino a 100 euro il debito passa al mese dopo: `month.payable` dice quanto si versa davvero, `month.payment_due` entro
quando. Il registro conosce IVA per cassa, scissione dei pagamenti, integrazioni, detraibilità parziale e l'acconto di
dicembre: [docs/LEDGER.md](docs/LEDGER.md). Per l'altra metà, chi ha pagato e chi no, c'è lo scadenzario: rate che
sommano al centesimo, bonifici abbinati alle fatture, interessi di mora per tratti.

```python
from einvoice import Collection, invoice_balance

state = invoice_balance(invoice, [Collection(date.today(), Decimal("22.00"))], as_of=date.today())
print(state.outstanding)                                   # → 100.00
```

Le regole, con le fonti: [docs/PAYMENTS.md](docs/PAYMENTS.md).

## Firma CAdES + conservazione

```py
from einvoice import build_conservation_package, sign_cades

p7m = sign_cades(xml_it, p12_bytes, passphrase)                 # .p7m attached, SHA-256, CAdES Baseline B
package = build_conservation_package(records, "conservazione")  # ZIP + manifest + pdd_index
```

`records` è un elenco di dizionari, uno per documento, con almeno `filename` e `content`.

### Controllare il certificato **prima** di usarlo

Un certificato scaduto si apre benissimo, e il documento firmato con quello viene rifiutato a valle: `sign_cades` si
rifiuta di usarlo. `inspect_p12()` legge l'archivio senza firmare nulla, così una configurazione sbagliata è un errore di
form e non una fattura respinta settimane dopo:

```py
from einvoice import SigningUnavailable, inspect_p12

try:
    cert = inspect_p12(p12_bytes, passphrase)
except SigningUnavailable:
    ...                      # qui non possiamo controllare: manca l'extra
except ValueError:
    ...                      # l'archivio o la passphrase sono sbagliati

cert.subject                 # "CN=Studio Rossi,C=IT"
cert.valid_until             # date(2027, 3, 14)
cert.is_expired()            # False
cert.expires_within(30)      # True → è ora di rinnovarlo
```

`SigningUnavailable` esiste per una ragione precisa: distingue «non posso controllare» da «questo certificato è rotto».
Chi le collassa in un solo `except Exception` finisce per salvare come valido un archivio che non lo è. Il resto —
quando serve la firma, i `.p7m` ricevuti, che cosa consegnare al conservatore — è in
[docs/SIGNING.md](docs/SIGNING.md).

## Dati di riferimento per una UI

Una piattaforma che espone il setup fiscale ha bisogno degli stessi dati in JSON. `einvoice.reference` li serve già
pronti — nessun `Decimal`, nessuna `date`, niente `float`:

```python
from einvoice.reference import all_country_references, country_reference

print(country_reference("DE")["tax_id_label"])             # → USt-IdNr.
print(len(all_country_references()))                       # → 30
```

A differenza di `profile_for()`, che è permissivo apposta perché il rendering non deve mai fermarsi,
`country_reference()` è **stretto**: un paese non supportato solleva `KeyError`. Una schermata di setup sta *chiedendo*
quali sono le regole, e un profilo generico spacciato per quelle del Portogallo è una risposta sbagliata con la bandiera
giusta.

### Fornitori, formati e istruzioni — in 31 lingue

Lo stesso vale un livello sopra. Un elenco di fornitori scritto a mano nel frontend mostra chiavi di registro grezze
(`wolters_kluwer`) e gli stessi cinque campi credenziali per tutti, quindi «configura Fatture in Cloud» significa
compilare un *Base URL* che non usa e lasciare vuoto il *Company ID* senza cui non funziona.

```python
from einvoice.reference import all_provider_references, all_renderer_references

guide = all_provider_references("pl", country="PL")[0]
fields = [f["key"] for f in guide["credentials"]]          # solo i campi che quel fornitore usa
steps = [s["text"] for s in guide["steps"]]                # istruzioni di setup, in polacco
warnings = guide["caveats"]                                # e cosa ti morderà, separato

print([r["key"] for r in all_renderer_references("de", country="DE")])      # → ['ubl', 'cii']
```

```bash
einvoice providers fattureincloud --setup --lang de
einvoice renderers --country FR --lang fr
einvoice locales
```

Le guide sono **composte** dai preset, non scritte: una piattaforma aggiunta come voce di dizionario arriva con le
istruzioni complete in tutte le lingue, e non possono divergere dal preset che descrivono. Le lingue sono quelle
ufficiali dei trenta paesi profilati più le locale d'interfaccia dei prodotti ospitanti — un paese di cui dichiariamo le
regole, in una lingua che i suoi contribuenti non leggono, è supportato a metà. Dettagli in
[docs/SETUP.md](docs/SETUP.md).

## Che cosa è verificato e che cosa no

| Parte | Controllato con | Non controllato |
|---|---|---|
| FatturaPA, semplificata, ricevute SdI | Schemi XSD ufficiali e codici dell'elenco controlli, a ogni modifica | Nessun file è stato mandato a SdI da questo progetto |
| UBL e CII | Regole ufficiali EN 16931, Peppol BIS e Factur-X su 400 documenti, il 25/12/2026 | Le regole nazionali in più (XRechnung, NLCIUS, CIUS-RO) |
| KSeF, Facturae, VERI\*FACTU | Schemi ed esempi ufficiali, a ogni modifica | Nessuna chiamata ai servizi delle autorità |
| Fornitori | Documentazione pubblica, con pagina e data scritte nei dati | Nessuna chiamata vera. Percorsi e campi sono confermati per i fornitori segnati «pronto»: gli altri dicono che cosa manca |
| Registratori telematici | I manuali di Epson e RCH; per l'XML di Custom, tre programmi indipendenti che lo usano | Nessun apparecchio vero |
| Firme CAdES e XAdES | OpenSSL, un esempio firmato di FACe | Il valore legale dipende dal certificato di chi firma |

Il dettaglio per area, con i limiti noti, è in [docs/COVERAGE.md](docs/COVERAGE.md); lo stato di ogni fornitore in
[docs/PROVIDERS.md](docs/PROVIDERS.md). Chi emette resta responsabile dei propri documenti:
[docs/PRODUCTION.md](docs/PRODUCTION.md) dice che cosa sistemare prima di accendere la produzione.

## Aggiornare da una versione precedente

Una versione nuova aggiunge e migliora: il codice scritto per la 0.12 gira sulla 0.13 com'è. Nomi, firme, campi, codici,
indirizzi e credenziali sono confrontati a ogni modifica con quelli misurati sulla 0.12.1
(`tests/test_upgrade_from_0_12.py`).

Le regole nuove sugli ambienti valgono per chi le chiede con `environment=`. Con il vecchio `sandbox=True` un fornitore
senza ambiente di prova trasmette ancora per davvero, come prima, e un avviso di Python (`SandboxNotApplied`) lo dice.
Le correzioni di norma e di calcolo valgono per tutti, e sono elencate nel [registro delle modifiche](CHANGELOG.md). Le
regole di compatibilità: [docs/STABILITY.md](docs/STABILITY.md).

## Documentazione

**Cominciare**

- [docs/QUICKSTART.md](docs/QUICKSTART.md) — dall'installazione a una fattura consegnata nel simulatore
- [examples/README.md](examples/README.md) — otto programmi completi, eseguiti dalla suite
- [docs/CLI.md](docs/CLI.md) — riga di comando e formato JSON (riferimento campi)
- [docs/SIMULATOR.md](docs/SIMULATOR.md) — il simulatore dei fornitori: scenari, guasti, uso da altri linguaggi
- [docs/MOCK.md](docs/MOCK.md) — l'ambiente di mock: regole e percorsi di ogni paese, ricevute, registratore di cassa
  simulato

**Andare in produzione**

- [docs/PRODUCTION.md](docs/PRODUCTION.md) — che cosa sistemare prima di accendere
- [docs/ENVIRONMENTS.md](docs/ENVIRONMENTS.md) — simulatore, sandbox, produzione: che cosa ferma una richiesta
- [docs/INTEGRATION.md](docs/INTEGRATION.md) — integrazione in una piattaforma
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) — gli errori più probabili e i codici di SdI
- [docs/PERFORMANCE.md](docs/PERFORMANCE.md) — tempi e memoria, thread e processi

**Formati e paesi**

- [docs/COVERAGE.md](docs/COVERAGE.md) — che cosa è coperto, come è stato controllato, dove si ferma
- [docs/FATTURAPA.md](docs/FATTURAPA.md) — mappatura IT, campi, codici
- [docs/RENDERERS.md](docs/RENDERERS.md) — formati (FatturaPA, UBL/EN16931), come aggiungerne
- [docs/COUNTRIES.md](docs/COUNTRIES.md) — matrice paese per paese: formati, obblighi, tax-id
- [docs/KSEF.md](docs/KSEF.md) — Polonia: fattura FA(3), lettura, invio a KSeF 2.0, codici QR, stato delle regole
- [docs/SPAIN.md](docs/SPAIN.md) — Spagna: Facturae e FACe, firma XAdES, VERI\*FACTU (registri, impronta, QR, invio),
  date in vigore
- [docs/TAXES.md](docs/TAXES.md) — aliquote IVA **per categoria di prodotto** e regole fiscali (conservazione, soglie,
  termini)
- [docs/PARSING.md](docs/PARSING.md) — leggere una fattura ricevuta: cosa sopravvive e cosa no

**Canali**

- [docs/TRANSPORT.md](docs/TRANSPORT.md) — canali, firma, conservazione, notifiche
- [docs/PROVIDERS.md](docs/PROVIDERS.md) — le 81 piattaforme, che cosa si può fare con ognuna e come collegarne una nuova
- [docs/RECEIVING.md](docs/RECEIVING.md) — ricevere le fatture, conservare le prove, rispondere a chi ha emesso
- [docs/SDI.md](docs/SDI.md) — SdI senza intermediario: PEC e SdICoop
- [docs/SETUP.md](docs/SETUP.md) — istruzioni di configurazione per ogni piattaforma e formato, in 31 lingue
- [docs/SIGNING.md](docs/SIGNING.md) — firma CAdES, certificati, scadenze, conservazione

**Vendite e contabilità**

- [docs/DOCUMENTS.md](docs/DOCUMENTS.md) — preventivi, pro forma, DDT, fattura differita, nota di credito dalla fattura
- [docs/COMMERCE.md](docs/COMMERCE.md) — acconti e saldi, fattura semplificata, fattura dopo lo scontrino, note di
  debito, resi e annulli, numerazione, incassi di giornata
- [docs/CORRECTIONS.md](docs/CORRECTIONS.md) — note di credito, note di debito e resi
- [docs/SALES.md](docs/SALES.md) — caparre, buoni, mance, conto diviso, abbonamenti
- [docs/POS.md](docs/POS.md) — punto cassa: scontrino, PDF con logo, RT, reparti IVA, terminali, regimi di cassa per
  paese
- [docs/REGISTERS.md](docs/REGISTERS.md) — comandare i registratori telematici Epson, RCH e Custom, da un server, da un'app
  o dal browser
- [docs/CHOOSING.md](docs/CHOOSING.md) — quale terminale e quale stampante scegliere: pro e contro, uno per uno
- [docs/PASSIVE_CYCLE.md](docs/PASSIVE_CYCLE.md) — integrazioni e autofatture dalle fatture ricevute
- [docs/LEDGER.md](docs/LEDGER.md) — registri IVA, liquidazioni, acconto di dicembre
- [docs/PAYMENTS.md](docs/PAYMENTS.md) — scadenzario, incassi, interessi di mora

**Il progetto**

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — i 3 livelli, engine, stati, matrice EU, roadmap
- [docs/STABILITY.md](docs/STABILITY.md) — che cosa resta fermo fra una versione e l'altra
- [CONTRIBUTING.md](CONTRIBUTING.md) — regole di progetto (core senza dipendenze, Decimal, profili paese)
- [SECURITY.md](SECURITY.md) — segnalare una vulnerabilità
- [docs/RELEASING.md](docs/RELEASING.md) — come esce una versione
- [docs/DISTRIBUTION.md](docs/DISTRIBUTION.md) — un repository privato, e i prodotti che lo usano
- [CHANGELOG.md](CHANGELOG.md) — cronologia versioni

## Test

```bash
git clone https://github.com/AndrexOfficial/eInvoicing-py-SDK && cd eInvoicing-py-SDK
pip install -e ".[dev]"
pytest -q          # oltre 21.000 test, qualche minuto — inclusi gli schemi XSD ufficiali (fattura, semplificata, ricevute)
mypy               # pulito, ed è imposto in CI
ruff check .
```

## Avvertenze

- **Firma CAdES** `.p7m`: `sign_cades(...)` produce una busta CMS *attached* SHA-256 da un PKCS#12 di **firma
  qualificata**, al livello Baseline B: dalla 0.13 porta anche l'attributo ETSI `signing-certificate-v2`, che prima
  mancava. Non c'è marca temporale, e molti certificati qualificati vivono in una smart card o in un servizio remoto: lì
  si firma con quello, o con un servizio di firma accreditato (vedi `einvoice/signer.py`).
- **Conservazione a norma**: `build_conservation_package(...)` genera lo ZIP di export (file + `manifest.json` con hash +
  `pdd_index.xml` IPdA-like) da consegnare a un **conservatore accreditato**; `WebhookConservationProvider` lo POSTa a
  un URL configurato. `FileArchive` resta un default dev/audit, NON conservazione certificata.
- I tax-id sono controllati **nella forma**: 20 paesi su 30 con la cifra di controllo, gli altri sul pattern (formato
  VIES/EIN). Nessuno dei due dice che il numero esiste: per quello serve una lookup VIES / IRS.
- I path API dei provider vanno **confermati sul tuo account** dove il preset non è `endpoints_verified=True`. Quasi
  tutti girano sul `GenericHubTransport`, configurabile (`upload_path`, `content_field`, `auth_scheme`, …), perché sono
  tutti la stessa forma REST con nomi diversi e la configurazione batte un modulo scritto contro un contratto non
  testabile.
- **La Spagna è coperta** (Facturae, firma XAdES, VERI\*FACTU), con i limiti scritti in [docs/SPAIN.md](docs/SPAIN.md):
  la firma si verifica ma non si valida la catena di fiducia del certificato, VERI\*FACTU solo in modalità
  «VERI\*FACTU». La Polonia anche: FA(3) e KSeF 2.0, con i limiti scritti in [docs/KSEF.md](docs/KSEF.md) (niente
  fattura di saldo `ROZ`, niente autenticazione XAdES).
- I **dati normativi** (obblighi, scadenze, reti) sono datati da `MANDATES_VERIFIED_AS_OF` e sono **guida operativa, non
  consulenza legale**: le regole si muovono, verificare presso l'autorità fiscale nazionale. Le parti meccaniche (tax-id,
  aliquote, CIUS, regole di rendering) non invecchiano allo stesso modo.
- Le **aliquote IVA note** servono solo a `check()` come avviso: un'aliquota fuori elenco non blocca nulla, perché regimi
  speciali e transitori esistono.
- **PDF e alfabeti**: 14 delle 31 lingue si stampano coi font base di ReportLab; le altre chiedono un TrueType Unicode,
  che il pacchetto cerca fra quelli di sistema (su Debian `fonts-dejavu-core`, più `fonts-noto-core` per il thai e
  `fonts-noto-cjk` per giapponese e cinese). Se non ne trova uno che copra il documento **solleva**, invece di stampare
  punti interrogativi al posto del nome del cliente. L'**arabo** ha i glifi ma non la resa: ReportLab non fa shaping né
  bidirezionale, quindi le lettere escono isolate e da sinistra a destra — numeri giusti, testo non leggibile.
- *Factur-X* completo = XML **dentro** un PDF/A-3. Qui si genera l'XML; l'incapsulamento in PDF è fuori perimetro.

Licenza [MIT](LICENSE).
