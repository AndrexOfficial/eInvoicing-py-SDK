# einvoice

**English** · [Italiano](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/README.it.md)

**A standalone, reusable, multi-channel e-invoicing engine.** Describe the invoice once: the package checks it, writes it
in the format the country wants, transmits it and follows it until it is delivered or rejected.

A clean fiscal domain (one model + states + notifications + audit), kept apart from national formats and from transport
channels. **EN 16931 in both syntaxes** — UBL (Peppol BIS 3.0) and UN/CEFACT CII (Factur-X / ZUGFeRD / Chorus Pro) —
plus **FatturaPA/SdI**, **KSeF FA(3)** and **Facturae**, **written and read**, with **country profiles for the EU-27 +
the United Kingdom + Switzerland + the United States** and presets for **81 platforms**. No dependencies in the core.

**Who it is for**: business software, tills, online shops and platforms that issue fiscal documents, their own or their
customers'. The guides under `docs/` and the error messages are in Italian; names in the code are in English.

- **Writes and reads back** five families of formats, with the rules of 30 countries.
- **Checks before sending**: VAT numbers, totals, rates, codes, the rules SdI applies.
- **Transmits** to SdI (intermediaries, PEC, SdICoop), to Peppol, to KSeF and to the AEAT, and resumes an interrupted
  submission without creating a duplicate.
- **Receives** suppliers' invoices with their original file, keeps the authority's receipts and answers the sender, on
  the channels that allow it.
- **Drives telematic tills** made by Epson, RCH and Custom: sale, void, return, daily closing.
- **Covers what surrounds an invoice**: quotes, delivery notes, deferred invoices, advances, credit notes, receipts and
  daily closings, VAT ledgers, VAT settlements, receivables.

## On this page

- [Three levels](#three-levels-mix--match) and [what is supported](#what-is-supported)
- [Installation](#installation) and [the three environments](#the-three-environments)
- Usage: [XML only](#usage-1--xml-only-any-system) · [country profiles](#usage-2--country-profiles-eu--uk--ch--us) ·
  [CII and Factur-X](#usage-3--cii--factur-x--zugferd-france-germany) ·
  [received invoices](#usage-4--reading-a-received-invoice) ·
  [platforms](#usage-5--e-invoicing-platforms-fiscozen-datev-storecove-) ·
  [engine](#usage-6--engine-render--send--state) · [JSON and command line](#usage-7--json-and-command-line) ·
  [point of sale](#usage-8--point-of-sale-receipt-pdf-terminals) ·
  [VAT ledgers and receivables](#usage-9--vat-ledgers-settlements-and-receivables)
- [Signing and archiving](#cades-signature--legal-archiving) and [reference data for a UI](#reference-data-for-a-ui)
- [What is verified and what is not](#what-is-verified-and-what-is-not),
  [upgrading from an earlier version](#upgrading-from-an-earlier-version), [documentation](#documentation),
  [tests](#tests), [caveats](#caveats)

## Three levels (mix & match)

```
        ┌──────────────────────── EInvoiceEngine ────────────────────────┐
        │  validate → render → [sign] → transmit → [archive] → state/audit│
        └─────────────────────────────────────────────────────────────────┘
core domain (no deps)        formats / renderers           transport / channels
Invoice + Lifecycle    →     fatturapa                →      file · aruba
+ 30 country profiles        ubl   (Peppol BIS,               fattureincloud[_xml]
+ tax-id checksums            XRechnung/NLCIUS/CIUS-RO)       zucchetti · peppol
+ e-invoicing regimes        cii   (Factur-X, ZUGFeRD,        hub (configurable)
+ validate() / check()        Chorus Pro)                     pec · sdicoop · ksef
                             ksef · facturae · verifactu      verifactu · mock
                                                              81 platform presets
```

| Level | Dependencies | What it does |
|---|---|---|
| **Core** | none | One invoice model (EN 16931-aligned) + **30 country profiles** (EU-27/UK/CH/US: rules, known rates, e-invoicing regimes) + **tax-id validation with check digits** + a **state machine** + normalised notifications (SdI/PEPPOL outcomes) + audit trail. |
| **Formats** | none | **FatturaPA** (IT/SdI), **UBL** (Peppol BIS 3.0 + the XRechnung/NLCIUS/CIUS-RO CIUSes, US sales tax), **CII** (EN 16931 UN/CEFACT: Factur-X, ZUGFeRD, Chorus Pro), **KSeF FA(3)** (PL), **Facturae** (ES). Every format is **written and read**. Plus the **VERI\*FACTU records**. |
| **Parsing** | none | `parse_invoice()` recognises the format from the root element and returns a neutral `Invoice`; totals are **recomputed from the lines**, not taken on trust. |
| **Transport** | `httpx` (opt.) | Channels: file export, Aruba, FattureInCloud (from the model **and** from a ready-made FatturaPA), Zucchetti, **PEPPOL Access Point**, a configurable REST hub, **PEC to SdI**, **SdICoop**, **KSeF**, **VERI\*FACTU**, + **81 platform presets** (Fiscozen, DATEV, Storecove, Chorus Pro, …). |
| **Simulators** | none for the mock, `httpx` for the providers | The simulated **network** (rules, routes and receipts of 30 countries) and the simulated **providers**: the production adapter gets its answers from a local service, with the rejections and the faults you ask for by name. |
| **Signing** | `cryptography` (opt.); `lxml` for XAdES | **CAdES `.p7m`** signature (Baseline B, attached CMS, SHA-256) from a PKCS#12 certificate, **XAdES-EPES** signature of Facturae with the FACe policy (`[xades]` extra) + the **archiving package** (ZIP + hash manifest + IPdA-like index). |

### What is supported

**Italy (FatturaPA 1.2.3 and 1.2.4 / SdI)** — complete code lists: `TipoDocumento` TD01–TD09 + TD16–TD29 (including the
**TD24 deferred invoice** used by restaurants and the **simplified invoice** FSM10 for counter sales up to 400 euros),
`Natura` N1–N7 with the dotted sub-codes introduced in 2021, `ModalitaPagamento` MP01–MP23, validated `RegimeFiscale`
(RF01–RF20, RF21 in files for schema 1.2.4 transmitted from 11/01/2027). Blocks: withholding tax, stamp duty, **social
security fund contribution**, document **and line** allowances/charges, also as a percentage, article codes (more than
one per line), service period, VAT chargeability I/D/S, rounding, Art73, the legal reference in the VAT summaries,
references (order/contract/delivery note/linked invoices), attachments with format/description, the conventions for
foreign recipients (`XXXXXXX`, postcode `00000`). **Reverse-charge integrations and self-billed invoices** TD16–TD20 and
TD27 built from the received invoice. When reading: **batches** (several invoices in one file) and **SdI receipts** (RC,
NS, MC, NE, DT, AT, EC) with the rejection codes: 69, each with its cause and what to do about it.

**Europe (EN 16931 / UBL Peppol BIS 3.0)** — a dedicated **CreditNote** root for credit notes,
`BuyerReference`/`OrderReference` always present (PEPPOL-EN16931-R003), `EndpointID` with the EAS scheme derived from the
VAT number of each country (the whole EU: IT 0211, DE 9930, FR 9957, … + GB 9932; Greece gets its VIES prefix `EL`
automatically), VAT categories S/Z/E/AE/K/G mapped from `Natura` as in the Italian Revenue Agency's table (Technical
rules v2.7, Appendix 5.1), with `TaxExemptionReason` and VATEX code, document and line allowances/charges, the social
security contribution rendered as a charge so that BR-CO-10/13/15 add up, stamp duty as the zero-amount marker of
CIUS-IT (`SAE`, BR-IT-DC-480), `PayableRoundingAmount`, `PaymentID` and `PaymentTerms`. **German B2G**: the **XRechnung
3.0** CIUS via `renderer_for_country("DE", xrechnung=True)`.

**France and Germany (CII / Factur-X / ZUGFeRD)** — EN 16931 allows **two** syntaxes, and a recipient accepts only one
of them. The `cii` renderer produces the second: the one the French reform and ZUGFeRD actually exchange.
`renderer_for_country("FR", standard="cii")`, or an explicit Factur-X profile (`minimum` … `extended`, and
XRechnung-on-CII).

**Country profiles (`einvoice.countries`)** — a `CountryProfile` for the **27 EU states + the UK + Switzerland + the
US**: the seller's default standard, **tax-id validation with a check digit** where there is one, **known VAT rates**,
the **e-invoicing regime** (network, B2G/B2B mandate, national CIUS) and per-country validation rules — the Italian
constraints (RegimeFiscale, CodiceDestinatario, postcode, Natura) apply ONLY to IT sellers, so the same neutral `Invoice`
is also valid for a German, British, Swiss or American seller.

**Switzerland** — a complete `CH` profile: **CHE UID with check digit**, Peppol EAS **0183** (the identifier is used as it
is, it already carries its `CHE` prefix), CHF, rates 8.1 / 3.8 / 2.6. Outside the EU: no intra-Community supply, and the
Italian `Natura` codes are refused because they describe a VAT regime that does not exist in Switzerland. B2G is
mandatory above CHF 5'000; the **QR-bill is a payment standard**, not an invoicing one, and stays separate.

**United Kingdom** — an EN 16931 UBL invoice with a **verified (mod-97)** GB VAT number; no e-invoicing mandate today
(MTD covers the VAT records), and from 1 April 2029 the one announced by HMRC, on Peppol; Peppol through EAS 9932.

**United States** — an EN 16931-style UBL/CII invoice with **sales tax** (UN/ECE 5153 `STT`), the EIN as identifier
(campus prefix verified), no VAT exemption code allowed; ready for the DBNAlliance interchange.

**Poland (KSeF)** — the package writes the national **FA(3)** schema, reads it back and sends it to the KSeF 2.0 API
(token, AES/RSA encryption, KSeF number, UPO, KOD I and KOD II QR codes): `renderer_for_country("PL")` and
`get_transport("ksef", ...)`. See [docs/KSEF.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/KSEF.md).

**Spain (Facturae, FACe, VERI\*FACTU)** — the package writes and reads **Facturae 3.2.2** (DIR3 for FACe, corrective
invoices, *recargo de equivalencia*, IRPF), makes the **XAdES-EPES** signature with the Facturae policy
(`einvoice.xades`, `[xades]` extra) and builds the **VERI\*FACTU records** with their SHA-256 chain, the QR code and the
submission to the AEAT (`einvoice.verifactu`, `[verifactu]` extra): `renderer_for_country("ES", b2g=True)`. Out of
scope: SII, TicketBAI, Navarre, the AEAT's UBL profile for B2B. See [docs/SPAIN.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SPAIN.md).

**Where this package is NOT enough** — and it says so instead of implying otherwise: Croatia wants EN 16931 with
national extensions that are not generated here (`profile_for("HR").regime.national_format` declares it, and
`covered_by_this_package` is `False`). Hungary and Greece have *reporting* duties (NAV RTIR, myDATA) separate from the
invoice. The accredited archiving provider and the accountant stay outside; the telematic till issues its own document,
and the package only tells it what to print. The whole list, area by area, is in [docs/COVERAGE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/COVERAGE.md).

## Installation

Python 3.11 or later.

```bash
pip install "einvoice @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"              # core + formats: ZERO dependencies
pip install "einvoice[providers] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"   # + network transports (httpx)
pip install "einvoice[signing] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"     # + CAdES .p7m signature (cryptography)
pip install "einvoice[pdf] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"         # + human-readable PDF copy (reportlab)
pip install "einvoice[xades] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"       # + XAdES signature of Facturae (cryptography, lxml)
pip install "einvoice[verifactu] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"   # + VERI*FACTU submission and QR (httpx, cryptography, segno)
pip install "einvoice[all] @ git+https://github.com/AndrexOfficial/eInvoicing-py-SDK@0.13.0"         # everything
```

The repository is **private**: these commands work for whoever has access to it, with their own git credentials. The
products that use the package need none: each one keeps the built file of the version it chose, and CI, containers and
Railway find it there. `python scripts/vendor.py ../../GymOS/backend` delivers it, and
[docs/DISTRIBUTION.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/DISTRIBUTION.md) has the steps.

On PyPI the name `einvoice` belongs to another project: installing from there brings a different package, with a module
of the same name. Install from the repository, always from a tag, or from the delivered file.

The core is **pure stdlib**: it pulls in nothing, and CI verifies it by installing the bare package and generating an
XML file with `httpx` and `cryptography` absent. The installation also provides the `einvoice` command.

## The three environments

| Environment | Where the document ends up | For |
|---|---|---|
| `simulator` | It stays on the machine. A simulator answers with the rules and the errors of the real network | development, automated tests |
| `sandbox` | In the provider's test environment, when there is one | trials with your own credentials |
| `production` | It is a real document | only when asked for by name |

Choose it with `environment=`. A submission asked for in `sandbox` or in `simulator` does not reach production: where the
package cannot guarantee it, it refuses to start and explains why. `environment="test"` is the trial that always starts:
in the provider's own environment when possible, in the simulator otherwise. `EINVOICE_BLOCK_PRODUCTION=1` stops production in a
whole process. The rules are in [docs/ENVIRONMENTS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/ENVIRONMENTS.md); the example is
[further down](#usage-6--engine-render--send--state).

## Usage 1 — XML only (any system)

The Python blocks of this page, one after another, are a single program, and the test suite runs it.
[Eight complete programs](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/examples/README.md) show submission, notifications, received invoices, delivery notes, the till
and a small API.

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
    lines=[LineItem.from_gross("Dinner", 1, Decimal("122.00"), 22)],    # price including VAT
)
invoice.validate()                       # stops if the invoice is wrong
print(invoice.total_document())          # → 122.00

xml_it = build_fattura_xml(invoice)      # FatturaPA (SdI)
xml_eu = build_ubl_xml(invoice)          # UBL Peppol BIS (EN 16931)
```

The renderer also gives the file name SdI expects. The progressive number comes from a counter in your database and
changes with every file, even for the same invoice corrected and sent again:

```python
document = get_renderer("fatturapa", progressivo_invio=1).render(invoice)
Path(document.filename).write_bytes(document.content)       # IT01234567897_00001.xml
```

## Usage 2 — country profiles (EU / UK / CH / US)

```python
from einvoice import profile_for, renderer_for_country, validate_tax_id

print(validate_tax_id("DE", "DE 136 695 976"))         # → True
print(validate_tax_id("DE", "DE136695977"))            # → False
print(validate_tax_id("CH", "CHE-116.281.710 MWST"))   # → True

renderer_for_country("IT")                     # FatturaPA
renderer_for_country("DE", b2g=True)           # UBL with the XRechnung 3.0 CIUS
renderer_for_country("NL", b2g=True)           # UBL with NLCIUS
renderer_for_country("FR", standard="cii")     # CII / Factur-X for Chorus Pro
renderer_for_country("PL")                     # FA(3) for KSeF
renderer_for_country("ES", b2g=True)           # Facturae for FACe
renderer_for_country("US")                     # UBL with TaxScheme STT

ch = profile_for("CH")
print(ch.tax_id_validation)                    # → checksum
print(ch.vat_rates)                            # → ('8.1', '3.8', '2.6', '0')
print(ch.regime.b2g)                           # → mandatory
print(ch.regime.covered_by_this_package)       # → True
```

The second German number has one wrong digit; the Swiss one is in its printed form, which is fine. `tax_id_validation`
answers `"checksum"` or `"structural"`: the profile declares which.

### Rates by product category

A country does not have "a rate": which one applies depends on what you sell.

```python
from einvoice import ProductCategory, rate_for

print(rate_for("IT", ProductCategory.BOOKS))                # → 4
print(rate_for("DE", ProductCategory.BOOKS))                # → 7
print(rate_for("GB", ProductCategory.CHILDRENS_CLOTHING))   # → 0
print(rate_for("BG", ProductCategory.HAIRDRESSING))         # → None
```

`None` means that we do not know. When you declare `LineItem(..., category=ProductCategory.BOOKS)` — an optional field
that ends up in no XML — `check()` compares the rate used with the country's own and reports the mismatch.

The **rules that are not rates** live in `profile.fiscal_rules`: years of retention, simplified-invoice threshold, time
limit for issuing, domestic reverse charge. Details and caveats in [docs/TAXES.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/TAXES.md).

`Invoice.validate()` applies the rules of the seller's country: a US or Swiss seller validates without
Natura/RegimeFiscale; an IT seller stays bound by all the SdI rules.

### Credit notes and returns

The amounts of a credit note are **positive**: the direction comes from the document type, not from the sign. UBL puts
credit notes under a **separate root** (`CreditNote`, with `cac:CreditNoteLine`), and the package picks it by itself.

```python
from einvoice import DocumentReference, DocumentType, credit_note_for

goods_back = Invoice(
    number="NC-1/2026", date=date.today(), seller=invoice.seller, buyer=invoice.buyer,
    document_type=DocumentType.CREDIT_NOTE,
    lines=[LineItem("2 of 10 returned", 2, Decimal("100"), 22)],            # positive
    references=[DocumentReference("invoice", "FT-9", date(2026, 7, 1))])
goods_back.validate()
```

A credit note can also be **built from the invoice**, with VAT spread over the right rates. Without `amount` and `lines`
it cancels everything:

```python
partial_credit = credit_note_for(invoice, number="NC-2/2026", date=date.today(), amount=Decimal("61.00"))
print(partial_credit.document_type.value, partial_credit.total_document())      # → TD04 61.00
```

A return can also be offset with a **negative line** on the next invoice — an equally valid form, which is not a
correction. Details, the simplified family (`TD07`/`TD08`/`TD09`) and the two findings `check()` produces:
[docs/CORRECTIONS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/CORRECTIONS.md).

### Quotes, pro formas and delivery notes

Three commercial documents beside the two fiscal ones, with explicit conversions and the same totals by construction. No
fiscal renderer accepts them: a pro forma transmitted by mistake **is** an invoice.

```python
from einvoice import Quote, TransportDetails, deferred_invoice, document_pdf

quote = Quote("PR-3/2026", date.today(), invoice.seller, invoice.buyer,
              [LineItem("Fitted wardrobe", 1, Decimal("1000.00"), 22)],
              valid_until=date.today() + timedelta(days=30))
proforma = quote.to_proforma(number="PF-7/2026", date=date.today())
print(proforma.to_invoice(number="12/2026", date=date.today()).total_document())    # → 1220.00

delivery_note = quote.to_delivery_note(number="DDT-12/2026", date=date.today(),
                                       transport=TransportDetails(packages=6))
deferred = deferred_invoice([delivery_note], number="15/2026", date=date.today())   # as many notes as you need
print(deferred.document_type.value)                                                 # → TD24

Path("quote.pdf").write_bytes(document_pdf(quote))
```

Details — delivery notes under DPR 472/1996, the deferred invoice and its time limits, allowed states, JSON:
[docs/DOCUMENTS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/DOCUMENTS.md).

### Advances, balances, counter invoices, returned goods

What a business issues besides the plain invoice, each with its own rules:

```python
from einvoice import (CommercialDocument, PosPaymentMethod, ReceiptPayment, advance_invoice, balance_invoice,
                      daily_takings, debit_note_for, invoice_from_receipt)

deposit = advance_invoice(quote, number="40/2026", date=date.today(), percent=30)          # TD02
balance = balance_invoice(quote, [deposit], number="51/2026", date=date.today())            # deducts the advance
print(deposit.total_document(), balance.total_document())                                   # → 366.00 854.00

receipt = CommercialDocument(number="0412-0001", date=date.today(),
                             lines=[LineItem.from_gross("Motor oil 1 L", 4, Decimal("14.50"), 22)])
receipt.payments.append(ReceiptPayment(PosPaymentMethod.CARD, receipt.total()))
billed = invoice_from_receipt(receipt, seller=invoice.seller, buyer=Party(vat_number="09876543217"),
                              number="52/2026", date=date.today())                          # TD07 when enough
debit_note = debit_note_for(invoice, number="ND-1/2026", date=date.today(), amount="100")   # TD05
returned = receipt.return_document(number="0412-0002", date=date.today(), lines={0: 1})     # goods returned
print(billed.document_type.value, debit_note.document_type.value)                           # → TD07 TD05
print(daily_takings([receipt, returned]).total)                                             # → 43.50
```

The advance is spread over the document's rates, the balance adds up to the quote tax by tax, the invoice issued after a
receipt has the receipt's total to the cent, and the day's takings are net of returns. All of it in
[docs/COMMERCE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/COMMERCE.md); security deposits, vouchers, split bills, tips and subscriptions in
[docs/SALES.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SALES.md).

### Trying without transmitting: the mock environment

```python
from einvoice.mock import MockEnvironment

run = MockEnvironment().simulate(invoice)                   # or get_transport("mock") in the engine
print(run.state.value, [r.kind for r in run.receipts])      # → delivered ['RC']
print(run.findings)                                         # → []
```

It applies the rules of the country's network (the SdI checks with their codes, EN 16931, Peppol, XRechnung…), follows
its route and returns the receipts: thirty countries, ten routes, no dependencies. [docs/MOCK.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/MOCK.md).

The mock tests **the rules**. To test **the code that will run in production**, with the real requests of Aruba, KSeF or
PEC and the faults you ask for by name, there is the provider simulator: `environment="simulator"`, 81 platforms out of
81, no credentials. [docs/SIMULATOR.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SIMULATOR.md).

### `validate()` vs `check()`

Two levels, and the distinction is deliberate.

```python
def company(name: str, vat_number: str, city: str) -> Party:
    country = vat_number[:2]
    return Party(name=name, vat_number=vat_number, country_code=country,
                 address=Address("Hauptstraße 1", "10115", city, country=country))


intra_eu = Invoice(
    number="7", date=date.today(), lines=[LineItem("Ware", 1, Decimal("100"), 19)],
    seller=company("Muster GmbH", "DE136695976", "Berlin"), buyer=company("Exemple SAS", "FR83404833048", "Paris"))

intra_eu.validate()                      # raises: the document is WRONG
for finding in intra_eu.check():         # does not raise: the document is SUSPICIOUS
    print(finding.code)                  # → intra_eu_vat
```

`validate()` blocks what makes the document invalid. `check()` reports what deserves a human eye — a rate that country
does not use (2.2 instead of 22), an intra-EU supply with VAT charged, a taxed export, a foreign customer without a VAT
number, a due date earlier than the document, a credit note with a negative total or without the invoice it corrects.
Refusing these cases would block legitimate invoices, so `check()` never raises and does not prevent rendering.

### Tax-id validation: what is really guaranteed

The **check digit is verified for 20 countries** (AT BE CH DE DK EE FI FR GB GR HR HU IE IT LU PL PT SE SI SK): a typo is
caught. For the others the check is **structural** and the profile declares it — `profile.tax_id_validation` answers
`"checksum"` or `"structural"`. Neither level proves that the number *exists*: that takes a VIES / HMRC / UID register
lookup, a network call deliberately left out of this package.

Every algorithm is anchored in `tests/test_taxid.py` to a real, published number: **refusing a real customer's VAT number
is much worse than accepting a typo**, and four of these algorithms were wrong at the first attempt — those tests are
what exposed them.

## Usage 3 — CII / Factur-X / ZUGFeRD (France, Germany)

EN 16931 allows **two** syntaxes and a recipient accepts only one: software that speaks only UBL can serve neither Chorus
Pro nor ZUGFeRD.

```python
from einvoice import build_cii_xml

xml_fr = build_cii_xml(invoice)                                 # EN 16931 profile ("COMFORT")
get_renderer("cii", profile="extended").render(invoice)
get_renderer("cii", profile="xrechnung").render(intra_eu)       # XRechnung on CII
get_renderer("zugferd").render(invoice)                         # alias: ZUGFeRD IS CII
```

Profiles in `FACTURX_PROFILES`: `minimum`, `basicwl`, `basic`, `en16931`, `extended`, `xrechnung`. UBL and CII produce
**the same totals** — a property verified on all 30 countries in `tests/test_all_countries.py`.

> **Declared limit**: this generates the **XML**. *Factur-X* proper is that XML embedded in a PDF/A-3; wrapping it takes
> a PDF toolkit and is a deliberate boundary of this package.

## Usage 4 — reading a received invoice

Half of every integration, and by now the mandatory half: Germany has required businesses to **accept** structured
invoices since 2025-01-01, France requires it of everyone in 2026, Italy has for years. Issuing alone does not make you
compliant.

```python
from einvoice import compare_declared_totals, detect_standard, parse_invoice

print(detect_standard(xml_eu))               # → ubl
received = parse_invoice(xml_eu)             # a neutral Invoice, whatever the format was
print(received.seller.vat_number)            # → 01234567897
print(received.total_document())             # → 122.00
```

`detect_standard()` answers from the root element: `fatturapa`, `ubl`, `cii`, `ksef`, `facturae`.

**Totals are recomputed, not believed.** A received document declares its own totals; here only the **lines** are
extracted and `Invoice` derives the amounts, exactly as for an outgoing invoice. A difference between what the supplier
states and what the supplier's own lines add up to is then **visible**, instead of entering the books as a fact:

```python
tampered = xml_it.replace(b"<ImportoTotaleDocumento>122.00", b"<ImportoTotaleDocumento>9999.00")
totals = compare_declared_totals(tampered)
if totals["difference"]:                     # ask the supplier before paying
    print(totals["declared"], totals["computed"])                                   # → 9999.00 122.00
```

```bash
einvoice inspect received.xml    # who, how much, and whether it adds up (exit 1 if it does not)
einvoice parse   received.xml    # → JSON, reusable with validate/render
```

**A FatturaPA file can hold several invoices.** It is the **batch** (*lotto*): a single header — same seller, same buyer —
followed by several `FatturaElettronicaBody` blocks, and it is the normal form for recurring supplies.

```python
from einvoice import parse_invoices

for each in parse_invoices(xml_it):          # always a list, for every format
    print(each.number)                       # → 2026/0001
```

`parse_invoice()` stays the singular form and **raises** on a batch, saying how many invoices it found, instead of
returning the first and dropping the others. A `.p7m` is opened first with `unwrap_signed_file(name, content)`, which
does not verify the signature.

**SdI receipts can be read.** The cycle does not end with the transmission: SdI answers with XML files, and on a rejection
the **error code** is the most useful piece of data of the whole flow.

```python
from einvoice.notifications import parse_sdi_receipt

discarded = MockEnvironment(scenario="rejected:00404").simulate(invoice)    # a rejection, simulated
answer = parse_sdi_receipt(discarded.receipts[0].content)
print(answer.kind, answer.type.value)        # → NS rejected
print(answer.errors[0])                      # → [00404] Fattura duplicata
```

`lifecycle.apply(answer.to_notification())` brings that answer into the document's history. A `00404` (duplicate) must
not be sent again, a `00311` (invalid recipient code) must be corrected and sent again: opposite actions, and telling
them apart takes the code. All seven kinds are recognised — RC, NS, MC, NE, DT, AT, EC.

**What survives the journey.** Everything EN 16931 models: parties, addresses, tax identifiers, lines with quantities and
rates, discounts, payments, references, periods. The Italian blocks (withholding tax, social security contribution, stamp
duty, and the `Natura` sub-codes) come back whole only from **FatturaPA**, which has dedicated elements: through UBL and
CII the withholding is lost, the contribution arrives as a generic charge and the stamp duty as the CIUS-IT marker,
because that is all those syntaxes keep. `Natura`, on the other hand, comes back whole, from the line attribute the AgID
mapping provides for. The losses are **declared**, not silent, and tested: [docs/PARSING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PARSING.md).

For reverse-charge invoices or invoices from abroad, `integration_for` builds the integration document or the self-billed
invoice (TD16–TD20) from the one received: [docs/PASSIVE_CYCLE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PASSIVE_CYCLE.md).

## Usage 5 — e-invoicing platforms (Fiscozen, DATEV, Storecove, …)

A preset gathers a platform's transport, credentials and format in one place:

```python
from einvoice import preset_for, providers_for_country, providers_of_kind, transport_for_provider

fiscozen = transport_for_provider("fiscozen", environment="simulator")
print(preset_for("fiscozen").renderer)                              # → fatturapa
print(preset_for("fiscozen").endpoints_verified)                    # → False
italian = [p.key for p in providers_for_country("IT")]
french_portals = [p.key for p in providers_for_country("FR", kind="national_portal")]
accounting = [p.key for p in providers_of_kind("accounting_platform")]
```

SdI does not take UBL, and the preset knows. In production the same line carries `environment="production"`, the key and,
where the provider gives each customer its own, the address (`api_key="…"`, `base_url="https://…"`).

**81 presets**, in five categories (`einvoice providers --kinds`):

| Category | N | Examples |
|---|---:|---|
| `access_point` | 19 | Storecove, Pagero, Tickstar, Billit, Logiq, Maventa, Qvalia, Conextrade, eBill (CH) |
| `compliance_suite` | 16 | Sovos, Avalara, Vertex, Fonoa, SNI, EDICOM, Esker, Seeburger, Voxel |
| `accounting_platform` | 16 | **DATEV**, Visma, Sage, Cegid, Pennylane, Bexio, Exact, Passepartout, Fatture in Cloud |
| `sdi_intermediary` | 15 | **Fiscozen**, Aruba, Zucchetti, InfoCert, Credemtel, Invoicetronic |
| `national_portal` | 15 | SdI via PEC and SdICoop (IT), Chorus Pro (FR), KSeF (PL), e-Factura (RO), FACe and VERI\*FACTU (ES), e-Rechnung.gv.at (AT), ISDS (CZ), SABIS (LT), Digipoort (NL), Nemhandel (DK) |

A preset also declares the **markets** it covers (more than one: B2Brouter serves ES *and* IT, and is found by looking
for either), what the platform **offers** (`supports`) and what this package **can do** with it (`operations`), its
**test environment** with the page where that is written, how it signs its notifications (`verify_webhook()` checks them)
and how many requests it accepts.

Every preset declares `endpoints_verified`. It is **`True`** only where the flow is implemented on a public contract and
covered by tests. Today they are 44: Aruba, Fatture in Cloud, InfoCert, Openapi, Invoicetronic, Fattura Elettronica API,
Fattura per tutti, Storecove, Pagero, Basware, Tradeshift, Banqup, ecosio, B2Brouter, Tickstar, Galaxy Gateway, Qvalia,
Billit, InExchange, Maventa, Apix, DATEV, SAP Business Network, Visma, Exact Online, Sage, Pennylane, bexio, Sovos,
Avalara, Coupa, Esker, Docaposte, Saphety, SmartBill, Chorus Pro, KSeF, e-Factura (ANAF), SABIS, e-Rechnung.gv.at, ISDS,
FACe, FACe (web service for integrators) and VERI\*FACTU. Otherwise the *shape* is right — this transport, these
credentials — but the paths must be confirmed on your account's documentation, which is why almost all of them ask for
`base_url`. A preset that looked integrated without ever having been called would be worse than no preset. The sheets,
one by one: [docs/PROVIDERS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PROVIDERS.md).

Before the first submission, `check_provider` says where a document would go and what is missing, without sending
anything:

```python
import asyncio

from einvoice import check_provider

report = asyncio.run(check_provider("aruba", environment="sandbox", access=False))
print(report.ready, report.missing)                                 # → False ('username', 'password')
```

**Trying before you have an account.** `ProviderAccount` keeps the live credentials apart from the test ones, and never
uses the live ones for a trial. `rehearse` sends a specimen document of the seller and follows its outcome, with every
provider:

```python
from einvoice import ProviderAccount, rehearse, specimen_invoice, trial_for

print(trial_for("fiscozen").environment, trial_for("aruba").missing)    # → simulator ('username', 'password')
account = ProviderAccount("aruba", credentials={"username": "live", "password": "secret"})
rehearsal = asyncio.run(rehearse(account.transport("test"), specimen_invoice(invoice.seller)))
print(rehearsal.environment, rehearsal.status, rehearsal.ok)        # → simulator delivered True
```

With the test credentials the same line goes to Aruba's own environment:
[docs/ENVIRONMENTS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/ENVIRONMENTS.md#una-prova-con-qualunque-fornitore).

### Receiving, keeping the evidence, answering

The same transport brings in suppliers' invoices with the file as it arrived, downloads the receipts to keep next to an
issued invoice, and tells the sender of a received one that it was accepted, disputed or paid. `operations` says what the
chosen channel can do; what it cannot raises `NotSupported`.

```python
async def read_inbox(transport):
    return [document.invoices()[0].seller.name async for document in transport.received()]

aruba = transport_for_provider("aruba", environment="simulator")
print("receive" in aruba.operations)                                # → True
print(set(asyncio.run(read_inbox(aruba))))                          # → {"Fornitore d'esempio"}
```

In the simulator sample invoices arrive on their own. Where to resume from, how not to download twice and what to keep:
[docs/RECEIVING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/RECEIVING.md).

## Usage 6 — engine (render + send + state)

```python
from einvoice import EInvoiceEngine, TransportConfig, get_transport

engine = EInvoiceEngine(
    renderer=get_renderer("fatturapa"),                 # or "ubl" for PEPPOL
    transport=get_transport("aruba", TransportConfig(   # or "peppol", "file", …
        name="aruba", username="user", password="secret",
        environment="simulator")),                      # then "sandbox", then "production"
)
result = asyncio.run(engine.process(invoice))
print(result.lifecycle.state.value)                     # → sent
history = result.lifecycle.audit_trail()                # immutable history for the audit
```

The state is one of `sent`, `delivered`, `accepted`, `rejected`… Changing format or channel = changing a string.
Asynchronous notifications (outcomes) move the same state machine forward: `lifecycle.apply(notification)`.

**When the answer is lost**, the document may or may not have arrived. Sending it again blindly would make two invoices,
so the provider is asked first:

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

`transport.resend(...)` does the same and, if the document never arrived, sends it; if the provider holds it and has not
handed it over yet, it picks up from there. How this fits in an application, with queues and scheduled jobs:
[docs/INTEGRATION.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/INTEGRATION.md).

## Usage 7 — JSON and command line

The model is the integration boundary: a platform maps its own tables onto it. `einvoice.serde` gives that model **one
portable JSON shape**, so an invoice can be a fixture, a queue payload or an audit record — and the CLI works directly on
that format.

```python
from einvoice import invoice_from_json, invoice_to_json

payload = invoice_to_json(invoice)                  # amounts as strings, enums as codes
print(invoice_from_json(payload) == invoice)        # → True
```

Amounts travel as **strings**, never as floats (`0.1 + 0.2` is exactly the error an invoice cannot contain), and enums as
their standard code: `TD01`, `MP05`, `N2.2`. Decoding errors point at the exact place — `lines[1].unit_price` — instead of
failing generically.

```bash
einvoice validate invoice.json          # validates + prints the totals
einvoice check invoice.json             # non-blocking findings (--strict for exit 1)
einvoice inspect received.xml           # summarises a RECEIVED document (exit 1 if it does not add up)
einvoice parse   received.xml -o x.json # received XML → JSON
einvoice totals invoice.json            # computed VAT summaries (JSON)
einvoice render invoice.json -o IT.xml  # FatturaPA
einvoice render invoice.json --country DE --xrechnung
einvoice render invoice.json --standard cii -o FR.xml   # Factur-X / Chorus Pro
einvoice normalize invoice.json         # canonical form, to diff fixtures
einvoice pdf invoice.json -o copy.pdf   # the human-readable copy
einvoice sign IT.xml --p12 cert.p12 --passphrase ...
einvoice countries                      # every country: standard, mandates, strength of the check
einvoice countries CH --tax-id CHE-116.281.710
einvoice rates IT                       # rates by category; `rules IT` for the other duties
einvoice providers --kinds              # the five categories
einvoice providers --country IT         # platforms by market
einvoice providers --kind national_portal
einvoice providers --sandbox            # the test environment of each, with its source
einvoice providers fiscozen             # details: credentials, renderer, verified?
einvoice check-provider aruba           # what is missing to transmit, without sending anything
einvoice mock invoice.json              # rules, route and outcome in the simulated network
einvoice simulator --provider aruba     # a simulated provider on 127.0.0.1, for other languages too
einvoice transports                     # the channels; `renderers` for the formats
```

It lets you check the engine's answer against an accountant's expectations **without starting an application**: it prints
exactly the bytes a transport would send. Exit codes keep *invalid invoice* (`1`) apart from *wrong command* (`2`), so in
CI a finding is not mistaken for a typo. Every command and the JSON format: [docs/CLI.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/CLI.md).

## Usage 8 — point of sale: receipt, PDF, terminals

A telematic till and an electronic invoice describe **the same sale** in two vocabularies that do not look alike: the till
(RT) thinks in VAT departments and payment indexes, FatturaPA in rates, `Natura` and `ModalitaPagamento`. `einvoice.pos`
is where they meet — and the `exact` field says when the mapping is a compromise, instead of letting you believe
otherwise.

```python
from einvoice.pdf import PdfBranding, invoice_pdf, needs_unicode_font, receipt_pdf
from einvoice.receipt import receipt_lines

slip = receipt_lines(receipt, width=48, locale="de")       # 48 columns, in German
print(slip[3])                                             # the first line sold
Path("invoice.pdf").write_bytes(invoice_pdf(invoice, branding=PdfBranding(accent="#0F766E")))   # also logo="logo.png"
Path("receipt.pdf").write_bytes(receipt_pdf(receipt))
```

`print_receipt(receipt, printer)` prints on any ESC/POS object.

A receipt thinks in **gross prices** and derives VAT from them, which is how a till works: adding up rounded net lines
would give 46.01 on takings of 46.00, and on a receipt that line is the wrong change.

The PDF is localised in the language of the billing country. The base fonts cover Latin-1, so for other alphabets the
package **looks for a system font and picks it by coverage**, not by availability — DejaVu covers neither CJK nor Thai,
and taking the first font found would print empty boxes in Japanese. `needs_unicode_font("pl")` answers the question at
configuration time, instead of finding out when the customer asks for the copy:

```python
print(needs_unicode_font("pl"), needs_unicode_font("de"))  # → True False
```

**The hardware catalogue** (`einvoice.devices`) lists RT printers, security modules, cash drawers and payment terminals,
saying for each **which way to talk to it** (`lan`, `bluetooth`, `usb`, `serial`, `api`, `webhook`, `printer_port`) and
**what it can be told to do** (`start_payment`, `cancel`, `refund`, `status`, `webhook`).

```bash
einvoice pos --integrable      # what can really be driven, and what cannot
einvoice pos --channel lan
einvoice devices IT            # a country's till regime
```

It keeps you from planning integrations that do not exist: a closed system exposes no channel even when it lives in the
cloud, and a cash drawer is not integrated at all — it is a lock that opens at 24 V on the printer's port. The catalogue
**says so**, instead of leaving those entries out and having them researched again at the next question. Which one to
choose, with pros and cons: [docs/CHOOSING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/CHOOSING.md). Receipts, departments and closings:
[docs/POS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/POS.md).

### Driving a telematic till

`einvoice.registers` writes the commands of Epson, RCH and Custom tills and reads their answers. It opens no connection:
the requests are carried by whoever is on the shop's network — the server, a program on the till's computer, an app, the
page in Chrome. A lost answer is an outcome of its own, so a receipt is never printed again blindly.

```python
from einvoice.registers import Maker, Operation, RegisterJob, RegisterSale, SaleLine, SimulatedRegister, Tender

register = SimulatedRegister(Maker.EPSON)
sale = RegisterSale(lines=[SaleLine.of("Coffee", "1.20", 2, vat_rate=10)], tenders=[Tender("cash", "5.00")])
outcome = RegisterJob(register.settings, Operation.sell(sale)).run_sync(register.answer)
print(outcome.done, outcome.document.reference, sale.change)        # → True 0001-0001 2.60
```

Which commands rest on the makers' own documents, and what to try on a real device before opening the shop:
[docs/REGISTERS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/REGISTERS.md).

## Usage 9 — VAT ledgers, settlements and receivables

From the documents issued, received and rung up at the till come the three Italian VAT ledgers and the amount to pay, in
the lines of the LIPE return:

```python
from einvoice import VatPeriod, build_ledger, settle, takings_days

ledger = build_ledger(issued=[invoice, partial_credit], received=[], takings=takings_days([receipt, returned]))
month = settle(ledger, VatPeriod.month(date.today().year, date.today().month))
print(month.vp14_debit)                                    # → 18.85
```

Up to 100 euros the debt moves to the following month: `month.payable` says how much is really paid, `month.payment_due`
by when. The ledger knows cash accounting, split payment, reverse-charge integrations, partial deductibility and the
December advance: [docs/LEDGER.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/LEDGER.md). For the other half, who has paid and who has not, there are the
receivables: instalments that add up to the cent, bank transfers matched to invoices, late-payment interest by period.

```python
from einvoice import Collection, invoice_balance

state = invoice_balance(invoice, [Collection(date.today(), Decimal("22.00"))], as_of=date.today())
print(state.outstanding)                                   # → 100.00
```

The rules, with their sources: [docs/PAYMENTS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PAYMENTS.md).

## CAdES signature + legal archiving

```py
from einvoice import build_conservation_package, sign_cades

p7m = sign_cades(xml_it, p12_bytes, passphrase)                 # attached .p7m, SHA-256, CAdES Baseline B
package = build_conservation_package(records, "archive")        # ZIP + manifest + pdd_index
```

`records` is a list of dictionaries, one per document, with at least `filename` and `content`.

### Checking the certificate **before** using it

An expired certificate opens perfectly well, and the document signed with it is refused downstream: `sign_cades` refuses
to use it. `inspect_p12()` reads the archive without signing anything, so a wrong configuration is a form error and not an
invoice rejected weeks later:

```py
from einvoice import SigningUnavailable, inspect_p12

try:
    cert = inspect_p12(p12_bytes, passphrase)
except SigningUnavailable:
    ...                      # it cannot be checked here: the extra is missing
except ValueError:
    ...                      # the archive or the passphrase is wrong

cert.subject                 # "CN=Studio Rossi,C=IT"
cert.valid_until             # date(2027, 3, 14)
cert.is_expired()            # False
cert.expires_within(30)      # True → time to renew it
```

`SigningUnavailable` exists for a precise reason: it tells "I cannot check" apart from "this certificate is broken".
Collapsing the two into a single `except Exception` ends up saving as valid an archive that is not. The rest — when a
signature is needed, received `.p7m` files, what to hand to the archiving provider — is in
[docs/SIGNING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SIGNING.md).

## Reference data for a UI

A platform that exposes the fiscal setup needs the same data as JSON. `einvoice.reference` serves them ready to use — no
`Decimal`, no `date`, no `float`:

```python
from einvoice.reference import all_country_references, country_reference

print(country_reference("DE")["tax_id_label"])             # → USt-IdNr.
print(len(all_country_references()))                       # → 30
```

Unlike `profile_for()`, which is lenient on purpose because rendering must never stop, `country_reference()` is
**strict**: an unsupported country raises `KeyError`. A setup screen is *asking* what the rules are, and a generic profile
passed off as Portugal's is a wrong answer with the right flag.

### Providers, formats and instructions — in 31 languages

The same holds one level up. A provider list written by hand in the frontend shows raw registry keys (`wolters_kluwer`)
and the same five credential fields for everyone, so "set up Fatture in Cloud" means filling in a *Base URL* it does not
use and leaving empty the *Company ID* without which it does not work.

```python
from einvoice.reference import all_provider_references, all_renderer_references

guide = all_provider_references("pl", country="PL")[0]
fields = [f["key"] for f in guide["credentials"]]          # only the fields that provider uses
steps = [s["text"] for s in guide["steps"]]                # setup instructions, in Polish
warnings = guide["caveats"]                                # and what will bite you, kept apart

print([r["key"] for r in all_renderer_references("de", country="DE")])      # → ['ubl', 'cii']
```

```bash
einvoice providers fattureincloud --setup --lang de
einvoice renderers --country FR --lang fr
einvoice locales
```

The guides are **composed** from the presets, not written: a platform added as a dictionary entry comes with complete
instructions in every language, and they cannot drift away from the preset they describe. The languages are the official
ones of the thirty profiled countries plus the interface locales of the host products — a country whose rules we declare,
in a language its taxpayers do not read, is half supported. Details in [docs/SETUP.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SETUP.md).

## What is verified and what is not

| Part | Checked with | Not checked |
|---|---|---|
| FatturaPA, simplified invoice, SdI receipts | Official XSD schemas and the codes of the published check list, at every change | No file has been sent to SdI by this project |
| UBL and CII | Official EN 16931, Peppol BIS and Factur-X rules on 400 documents, on 25/12/2026 | The additional national rules (XRechnung, NLCIUS, CIUS-RO) |
| KSeF, Facturae, VERI\*FACTU | Official schemas and examples, at every change | No call to the authorities' services |
| Providers | Public documentation, with page and date recorded in the data | No real call. Paths and fields are confirmed for the providers marked "ready" (*pronto*): the others say what is missing |
| Telematic tills | The manuals of Epson and RCH; for Custom's XML, three independent programs that use it | No real device |
| CAdES and XAdES signatures | OpenSSL, a signed example from FACe | The legal value depends on the signer's certificate |

The detail by area, with the known limits, is in [docs/COVERAGE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/COVERAGE.md); the status of each provider in
[docs/PROVIDERS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PROVIDERS.md). Whoever issues documents remains responsible for them:
[docs/PRODUCTION.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PRODUCTION.md) says what to settle before switching production on.

## Upgrading from an earlier version

A new version adds and improves: code written for 0.12 runs on 0.13 as it is. Names, signatures, fields, codes, addresses
and credentials are compared at every change with those measured on 0.12.1 (`tests/test_upgrade_from_0_12.py`).

The new rules on environments apply to whoever asks for them with `environment=`. With the old `sandbox=True`, a provider
without a test environment still transmits for real, as before, and a Python warning (`SandboxNotApplied`) says so. The
corrections of law and of arithmetic apply to everyone, and are listed in the [changelog](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/CHANGELOG.md). The compatibility
rules: [docs/STABILITY.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/STABILITY.md).

## Documentation

The guides are in Italian.

**Getting started**

- [docs/QUICKSTART.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/QUICKSTART.md) — from the installation to an invoice delivered in the simulator
- [examples/README.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/examples/README.md) — eight complete programs, run by the test suite
- [docs/CLI.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/CLI.md) — command line and JSON format (field reference)
- [docs/SIMULATOR.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SIMULATOR.md) — the provider simulator: scenarios, faults, use from other languages
- [docs/MOCK.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/MOCK.md) — the mock environment: rules and routes of each country, receipts, a simulated till

**Going live**

- [docs/PRODUCTION.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PRODUCTION.md) — what to settle before switching it on
- [docs/ENVIRONMENTS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/ENVIRONMENTS.md) — simulator, sandbox, production: what stops a request
- [docs/INTEGRATION.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/INTEGRATION.md) — integration in a platform
- [docs/TROUBLESHOOTING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/TROUBLESHOOTING.md) — the most likely errors and the SdI codes
- [docs/PERFORMANCE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PERFORMANCE.md) — times and memory, threads and processes

**Formats and countries**

- [docs/COVERAGE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/COVERAGE.md) — what is covered, how it was checked, where it stops
- [docs/FATTURAPA.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/FATTURAPA.md) — IT mapping, fields, codes
- [docs/RENDERERS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/RENDERERS.md) — formats (FatturaPA, UBL/EN16931), how to add one
- [docs/COUNTRIES.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/COUNTRIES.md) — country-by-country matrix: formats, mandates, tax-ids
- [docs/KSEF.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/KSEF.md) — Poland: FA(3) invoice, reading, submission to KSeF 2.0, QR codes, state of the rules
- [docs/SPAIN.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SPAIN.md) — Spain: Facturae and FACe, XAdES signature, VERI\*FACTU (records, fingerprint, QR,
  submission), dates in force
- [docs/TAXES.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/TAXES.md) — VAT rates **by product category** and fiscal rules (retention, thresholds, time
  limits)
- [docs/PARSING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PARSING.md) — reading a received invoice: what survives and what does not

**Channels**

- [docs/TRANSPORT.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/TRANSPORT.md) — channels, signature, archiving, notifications
- [docs/PROVIDERS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PROVIDERS.md) — the 81 platforms, what can be done with each and how to connect a new one
- [docs/RECEIVING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/RECEIVING.md) — receiving invoices, keeping the evidence, answering the sender
- [docs/SDI.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SDI.md) — SdI without an intermediary: PEC and SdICoop
- [docs/SETUP.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SETUP.md) — setup instructions for every platform and format, in 31 languages
- [docs/SIGNING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SIGNING.md) — CAdES signature, certificates, expiry dates, archiving

**Sales and accounting**

- [docs/DOCUMENTS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/DOCUMENTS.md) — quotes, pro formas, delivery notes, deferred invoice, credit note from the
  invoice
- [docs/COMMERCE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/COMMERCE.md) — advances and balances, simplified invoice, invoice after the receipt, debit
  notes, returns and voids, numbering, daily takings
- [docs/CORRECTIONS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/CORRECTIONS.md) — credit notes, debit notes and returns
- [docs/SALES.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SALES.md) — security deposits, vouchers, tips, split bills, subscriptions
- [docs/POS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/POS.md) — point of sale: receipt, PDF with logo, RT, VAT departments, terminals, till regimes by
  country
- [docs/REGISTERS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/REGISTERS.md) — driving Epson, RCH and Custom telematic tills, from a server, an app or a browser
- [docs/CHOOSING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/CHOOSING.md) — which terminal and which printer to choose: pros and cons, one by one
- [docs/PASSIVE_CYCLE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PASSIVE_CYCLE.md) — integrations and self-billed invoices from received invoices
- [docs/LEDGER.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/LEDGER.md) — VAT ledgers, settlements, December advance
- [docs/PAYMENTS.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/PAYMENTS.md) — receivables, collections, late-payment interest

**The project**

- [docs/ARCHITECTURE.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/ARCHITECTURE.md) — the 3 levels, engine, states, EU matrix, roadmap
- [docs/STABILITY.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/STABILITY.md) — what stays put from one version to the next
- [CONTRIBUTING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/CONTRIBUTING.md) — project rules (dependency-free core, Decimal, country profiles)
- [SECURITY.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/SECURITY.md) — reporting a vulnerability
- [docs/RELEASING.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/RELEASING.md) — how a version is released
- [docs/DISTRIBUTION.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/DISTRIBUTION.md) — a private repository, and the products that use it
- [CHANGELOG.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/CHANGELOG.md) — version history

## Tests

```bash
git clone https://github.com/AndrexOfficial/eInvoicing-py-SDK && cd eInvoicing-py-SDK
pip install -e ".[dev]"
pytest -q          # over 21,000 tests, a few minutes — official XSD schemas included (invoice, simplified, receipts)
mypy               # clean, and enforced in CI
ruff check .
```

## Caveats

- **CAdES `.p7m` signature**: `sign_cades(...)` produces an *attached* SHA-256 CMS envelope from a **qualified signature**
  PKCS#12, at Baseline B level: since 0.13 it also carries the ETSI `signing-certificate-v2` attribute, which was missing
  before. There is no timestamp, and many qualified certificates live in a smart card or in a remote service: there you
  sign with that, or with an accredited signing service (see `einvoice/signer.py`).
- **Legal archiving**: `build_conservation_package(...)` generates the export ZIP (files + `manifest.json` with hashes +
  an IPdA-like `pdd_index.xml`) to hand to an **accredited archiving provider**; `WebhookConservationProvider` POSTs it to
  a configured URL. `FileArchive` remains a dev/audit default, NOT certified archiving.
- Tax-ids are checked **in their form**: 20 countries out of 30 with the check digit, the others on the pattern (VIES/EIN
  format). Neither says that the number exists: that takes a VIES / IRS lookup.
- The providers' API paths must be **confirmed on your account** where the preset is not `endpoints_verified=True`. Almost
  all of them run on `GenericHubTransport`, which is configurable (`upload_path`, `content_field`, `auth_scheme`, …),
  because they are all the same REST shape with different names, and configuration beats a module written against a
  contract that cannot be tested.
- **Spain is covered** (Facturae, XAdES signature, VERI\*FACTU), with the limits written in
  [docs/SPAIN.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/SPAIN.md): the signature is verified but the certificate's chain of trust is not validated,
  VERI\*FACTU only in "VERI\*FACTU" mode. So is Poland: FA(3) and KSeF 2.0, with the limits written in
  [docs/KSEF.md](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/docs/KSEF.md) (no `ROZ` settlement invoice, no XAdES authentication).
- The **regulatory data** (mandates, deadlines, networks) are dated by `MANDATES_VERIFIED_AS_OF` and are **operational
  guidance, not legal advice**: rules move, check with the national tax authority. The mechanical parts (tax-ids, rates,
  CIUSes, rendering rules) do not age the same way.
- The **known VAT rates** only serve `check()` as a warning: a rate outside the list blocks nothing, because special and
  transitional regimes exist.
- **PDF and alphabets**: 14 of the 31 languages print with ReportLab's base fonts; the others need a Unicode TrueType
  font, which the package looks for among the system ones (on Debian `fonts-dejavu-core`, plus `fonts-noto-core` for Thai
  and `fonts-noto-cjk` for Japanese and Chinese). If it finds none that covers the document it **raises**, instead of
  printing question marks in place of the customer's name. **Arabic** has the glyphs but not the rendering: ReportLab does
  neither shaping nor bidirectional text, so letters come out isolated and left to right — correct numbers, unreadable
  text.
- Complete *Factur-X* = XML **inside** a PDF/A-3. The XML is generated here; wrapping it in a PDF is out of scope.

License: [MIT](https://github.com/AndrexOfficial/eInvoicing-py-SDK/blob/main/LICENSE).
