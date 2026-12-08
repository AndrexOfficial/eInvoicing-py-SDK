# Renderers (formati / country adapters)

Un renderer trasforma il modello neutro `Invoice` nei byte di uno standard.

```python
from einvoice.formats import get_renderer, available_renderers
available_renderers()   # ['cii', 'facturx', 'fatturapa', 'peppol', 'ubl', 'zugferd']
doc = get_renderer("fatturapa").render(invoice)   # RenderedDocument
doc.standard, doc.mime, doc.filename, doc.content  # 'fatturapa', 'application/xml', 'IT..._00001.xml', b'<?xml...'
```

Quelle sei stringhe bastano a **costruire** un renderer e non bastano a
**sceglierlo**: tre delle sei sono alias della stessa classe, e la differenza
fra le altre tre è la differenza fra un documento accettato e uno respinto
all'ingresso. Per scegliere c'è il catalogo:

```bash
einvoice renderers                 # descrizione, profili nazionali, alias risolti
einvoice renderers --country FR    # solo ciò che un destinatario francese accetta
einvoice renderers cii --lang de   # dettaglio in JSON
```

```python
from einvoice.formats.catalog import renderer_spec, renderers_for_country

renderer_spec("zugferd").standard          # 'cii' — l'alias risolto
renderer_spec("ubl").profiles              # Peppol BIS, XRechnung, NLCIUS, CIUS-RO
[s.key for s in renderers_for_country("FR")]   # ['ubl', 'cii']
```

`renderers_for_country` **esclude** il formato nazionale di un altro paese:
FatturaPA non compare per un cedente francese. Lì non è una scelta peggiore, è
un rifiuto garantito, e un selettore che elenca rifiuti garantiti è un
selettore che verrà usato per farne uno.

Nomi e descrizioni localizzati (31 lingue) in [SETUP.md](SETUP.md);
`einvoice.reference.all_renderer_references(locale, country=...)` li serve già
pronti per JSON.

Interfaccia:

```python
class InvoiceRenderer(ABC):
    standard: str
    def render(self, invoice: Invoice) -> RenderedDocument: ...
```

## Formati inclusi

| Standard | Classe | Uso |
|---|---|---|
| `fatturapa` | `FatturaPARenderer` | Italia / SdI (FatturaPA 1.2). Vedi [FATTURAPA.md](FATTURAPA.md). |
| `ubl` / `peppol` | `UblRenderer` | UBL 2.1 **Peppol BIS Billing 3.0** (EN 16931) + CIUS nazionali. |
| `cii` / `facturx` / `zugferd` | `CiiRenderer` | UN/CEFACT **Cross Industry Invoice** (EN 16931): Factur-X, ZUGFeRD, Chorus Pro. |
| `ksef` | `KsefRenderer` | Polonia / KSeF: schema nazionale **FA(3)** (fuori da EN 16931). Vedi [KSEF.md](KSEF.md). |
| `facturae` | `FacturaeRenderer` | Spagna: **Facturae 3.2.2**, il formato nazionale che legge FACe (firma XAdES con `einvoice.xades`). Vedi [SPAIN.md](SPAIN.md). |
| `verifactu` | `VerifactuRenderer` | Non è una fattura: il messaggio dei registri **VERI*FACTU** per l'AEAT, con la catena delle impronte. Non compare fra i formati di un paese. Vedi [SPAIN.md](SPAIN.md). |

`build_fattura_xml(invoice)`, `build_ubl_xml(invoice)` e `build_cii_xml(invoice)`
sono le funzioni dirette (ritornano `bytes`) se non ti serve l'oggetto
`RenderedDocument`.

### Note di credito: radici diverse, non solo codici diversi

UBL 2.1 ha uno **schema separato** per le note di credito: radice `CreditNote`,
`cac:CreditNoteLine`, `cbc:CreditedQuantity`, e **niente** `cbc:DueDate` a
livello documento. Emettere una radice `Invoice` con `InvoiceTypeCode` 381
produce un documento che nessun destinatario Peppol accetta.

CII invece ha una radice sola e cambia solo il `TypeCode`. FatturaPA usa
`TipoDocumento`. In tutti e tre i casi la scelta la fa
`DocumentType.is_credit_note` — che copre `TD04` **e** `TD08`. Dettagli in
[CORRECTIONS.md](CORRECTIONS.md).

### Perché due sintassi EN 16931

EN 16931 è un modello **semantico**, e ammette due sintassi: UBL e CII. Portano
lo stesso significato ma non sono intercambiabili sul filo — un destinatario ne
accetta una sola. La Francia e ZUGFeRD scambiano CII; il grosso di Peppol
scambia UBL. Coprire solo UBL avrebbe lasciato fuori Chorus Pro e ZUGFeRD.

I due renderer producono **gli stessi totali**: è una proprietà verificata su
tutti e 30 i paesi in `tests/test_all_countries.py`, e una divergenza fra loro
è sempre un bug.

## UBL / EN 16931 (Peppol BIS 3.0)

`UblRenderer` emette un documento UBL 2.1 con `CustomizationID` Peppol BIS
3.0. È la base EN 16931 da cui derivano i CIUS nazionali.

- **Nota di credito**: se `document_type.is_credit_note` la root è
  `CreditNote-2` con `cbc:CreditNoteTypeCode` (381) e righe
  `cac:CreditNoteLine`/`cbc:CreditedQuantity`; altrimenti `Invoice-2`.
- **BuyerReference** (BT-10, PEPPOL-EN16931-R003): mai assente —
  `Invoice.buyer_reference`, altrimenti `cac:OrderReference` da una reference
  `kind=="order"`, altrimenti fallback al numero fattura.
- **EndpointID**: da `Party.peppol_endpoint()` — endpoint espliciti
  (`endpoint_scheme`/`endpoint_id`) oppure derivati dalla P.IVA col mapping
  EAS per paese (`PEPPOL_EAS_BY_COUNTRY`: IT → `0211`, DE → `9930`,
  FR → `9957`, NL → `9944`, BE → `9925`, ES → `9920`, AT → `9914`,
  SE → `0007`, NO → `0192`, DK → `0184`, FI → `0216`); per paesi non mappati
  l'elemento è omesso.
- **Categorie IVA** (UNCL 5305, da `VatNature.en16931_category`), con il codice
  di esenzione VATEX (BT-121, `VatNature.vatex_code`), come le mappa l'Agenzia
  delle Entrate («Regole tecniche relative alla gestione delle fatture europee»
  v2.7 del 20/11/2026, Appendice 5.1, fatture domestiche; dalla 0.12.1):

  | Natura | Categoria EN 16931 | BT-121 |
  |---|---|---|
  | aliquota > 0 | `S` | — |
  | aliquota 0 senza natura | `Z` | — |
  | `N1` | `Z` | — (BR-Z-10: niente motivo) |
  | `N2.1`, `N2.2`, `N4`, `N5` | `E` | `VATEX-EU-132` |
  | `N3.1`, `N3.3`, `N3.4`, `N3.5` | `G` | `VATEX-EU-G` |
  | `N3.2`, `N3.6` | `K` | `VATEX-EU-IC` |
  | `N6.1`–`N6.9` | `AE` | `VATEX-EU-AE` |
  | `N7` | `K` | `VATEX-EU-151` |

  Nessuna natura è `O`: la CIUS-IT non accetta quella categoria («I valori
  accettati sono esclusivamente AE E S G K Z B») e EN 16931 la riserva a chi non
  ha identificativo IVA (BR-O-02). Fino alla 0.12.0 N1, N2.x e N7 uscivano `O` e
  N3.3–N3.6 `E`. Per le categorie ≠ `S`/`Z` il `TaxSubtotal/cac:TaxCategory`
  porta `cbc:TaxExemptionReason` (BT-120) nella forma della mappatura AgID,
  «Natura riferimento» («N4 Esente art. 10 DPR 633/72», Appendice 4.2, campo
  32.2.3.4), con il riferimento di `LineItem.exemption_reason` o il predefinito
  della natura, e `cbc:TaxExemptionReasonCode` (BT-121).
- **Un riepilogo per categoria**: EN 16931 ne vuole esattamente uno per ogni
  categoria esente (BR-E-01, BR-G-01, BR-IC-01, BR-AE-01, BR-Z-01), con tutte le
  righe di quella categoria (BR-E-08…). I riepiloghi FatturaPA a aliquota zero
  della stessa categoria diventano uno: il motivo elenca le nature («N2.2 …; N4
  …») e il codice VATEX si scrive solo se le nature lo condividono (N3.2 e N7
  sono entrambe `K`, con codici diversi).
- **La natura della riga** va nell'attributo di riga BG-32 «Natura» (BT-160,
  BT-161 = il codice), prima degli `AltriDatiGestionali`: è il canale della
  mappatura AgID (campo 2.2.1.14), e l'unico che distingue N2.2 da N4 dentro `E`.
- **Limite noto**: `K` vuole la data di consegna o il periodo di fatturazione
  (BT-72/BG-14) e il paese di consegna (BT-80) (BR-IC-11, BR-IC-12), che il
  modello non porta. Vale per N3.2 da prima, e ora anche per N3.6 e N7, che la
  tabella dell'Agenzia mette in `K`.
- **Quadratura (BR-CO-10/13/15)**: `LineExtensionAmount = Σ totali riga`
  (`lines_total()`), `AllowanceTotalAmount`/`ChargeTotalAmount` dagli
  allowance/charge di documento; la **cassa previdenziale** è resa come charge
  nella sua categoria, così
  `TaxExclusive = lines − allowances + charges` e
  `TaxInclusive = TaxExclusive + IVA` tornano sempre.
- **Bollo virtuale (dalla 0.12.1)**: non è un importo a carico del compratore e
  non entra in nessun totale. Si scrive come lo segna la CIUS-IT (Regole tecniche
  dell'Agenzia per la fatturazione europea, v2.7, regola BR-IT-DC-480): una
  maggiorazione di documento di importo **zero** con `AllowanceChargeReasonCode`
  `SAE`, motivo `BOLLO` e categoria `Z` (con un riepilogo `Z` a zero, BR-Z-01, e
  `ChargeTotalAmount` 0.00, BR-CO-12); nella nota di credito uno sconto di
  documento a zero con codice `95`, come lo rilegge la mappatura AgID. Sempre in
  `Z`: nessuna natura è in `O` (sopra). Lo stesso in CII (`ram:ReasonCode`). Fino alla 0.12.0 era una charge di 2,00
  in `O`, compresa in ogni totale. Il bollo **riaddebitato** al cliente è una
  riga, con la natura scelta dal chiamante.
  `PayableRoundingAmount` ← `Invoice.rounding`;
  `PayableAmount = TaxInclusive + rounding` (le ritenute non riducono il
  payable: EN 16931 non le modella).
- **Pagamenti**: `cbc:PaymentID` (numero fattura come remittance info),
  `cac:PaymentTerms/cbc:Note` ← `payment_terms_note`.
- **Righe**: `cac:AllowanceCharge` di riga da `LineItem.discounts`;
  `InvoicedQuantity/@unitCode` passa `unit_of_measure` così com'è (default
  `C62`) — per output Peppol valido deve essere un codice UNECE Rec. 20.
- **Attributi della riga (BG-32, 0.12.0)**: `LineItem.management_data` — gli
  `AltriDatiGestionali` di FatturaPA — diventa `cac:Item/cac:AdditionalItemProperty`
  dopo `cac:ClassifiedTaxCategory`, un attributo per riferimento: `cbc:Name` è il
  `TipoDato`, `cbc:Value` il testo, il numero o la data ISO. Un blocco con il
  solo `TipoDato` ripete il nome come valore (BR-54 vuole entrambi). Cosa torna
  indietro e cosa no: [PARSING.md](PARSING.md).

## CII / Factur-X / ZUGFeRD

`CiiRenderer` emette `rsm:CrossIndustryInvoice` (D16B). Il **profilo** dichiara
quale insieme di regole il documento segue:

```python
get_renderer("cii")                          # en16931 ("COMFORT") — default
get_renderer("cii", profile="extended")
get_renderer("cii", profile="xrechnung")     # XRechnung su sintassi CII
get_renderer("cii", guideline="urn:…")       # identificativo esplicito
```

Profili in `FACTURX_PROFILES`: `minimum`, `basicwl`, `basic`, `en16931`,
`extended`, `xrechnung`.

Due cose su cui è facile sbagliare, e che qui sono gestite:

- **L'ordine degli elementi è vincolante.** Lo schema CII è una sequenza:
  emettere `ram:Name` prima di `ram:ID` produce un documento semanticamente
  giusto e **non valido**. È il motivo per cui il modulo è scritto in linea
  retta invece che con helper che "aggiungono un campo dove capita".
- **Le date sono incapsulate**: `<ram:IssueDateTime><udt:DateTimeString
  format="102">20260824</udt:DateTimeString></ram:IssueDateTime>`, mai una
  stringa ISO nuda. Idem il booleano di `ram:ChargeIndicator`, che vive in un
  `udt:Indicator` annidato.

Gli `AltriDatiGestionali` di una riga escono come in UBL, in
`ram:SpecifiedTradeProduct/ram:ApplicableProductCharacteristic` (`ram:Description`
il nome, `ram:Value` il valore) dopo `ram:Name`, preceduti dalla «Natura» della
riga; nel profilo `basic`, che non ha attributi, non si scrivono. Categorie,
motivi e codici VATEX dei riepiloghi sono quelli di UBL (sopra), con
`ram:ExemptionReasonCode` dopo `ram:CategoryCode` come vuole lo schema.

**I totali (dalla 0.12.1).** `ram:GrandTotalAmount` è imponibile più imposta
(BT-112 = BT-109 + BT-110, BR-CO-15); l'arrotondamento sta in
`ram:RoundingAmount` ed entra in `ram:DuePayableAmount` (BT-115 = BT-112 − BT-113
+ BT-114, BR-CO-16), che è il totale del documento. Fino alla 0.12.0 il totale
generale portava dentro anche l'arrotondamento: un documento la cui aritmetica
non tornava, su ogni fattura con `Invoice.rounding`.

**Fuori perimetro**: qui si genera l'XML. *Factur-X* propriamente detto è
quell'XML incorporato in un **PDF/A-3**; l'incapsulamento richiede un toolkit
PDF ed è un confine deliberato.

## Facturae (Spagna)

`build_facturae_xml(invoice, details)` scrive una Facturae 3.2.2 con una
fattura per file (`Modality` I: FACe rifiuta i lotti). Quel che serve solo in
Spagna — serie, codici DIR3, dati della rettifica, recargo de equivalencia,
imposta IVA/IPSI/IGIC, base dell'IRPF — sta in `FacturaeDetails`, non nel
modello. Le cose che non si vedono dal codice:

- **Ordine e lunghezze** sono quelli dello schema ufficiale, provato su una
  matrice di casi in `tests/test_facturae.py`; un testo troppo lungo è un
  errore, non un troncamento.
- **L'aritmetica è di Facturae**: il recargo entra in `TotalTaxOutputs`, la
  ritenuta esce da `InvoiceTotal`. `facturae_totals()` dà i totali del file.
- **Una nota di credito per differenze ha importi negativi** (quantità,
  sconti, basi, imposte): il modello li tiene positivi, il formato vuole le
  differenze col segno.
- **Solo dove serve, il prefisso del paese**: il NIF va nudo, preceduto dal
  codice del paese solo in un'operazione intracomunitaria.
- **Indirizzi**: `AddressInSpain` vuole provincia e CAP di cinque cifre;
  all'estero CAP e località sono un campo solo, e la provincia obbligatoria
  diventa la località dove il paese non ne ha.
- **Gli istituti italiani** senza elemento (bollo, cassa, arrotondamento,
  split payment) sono rifiutati invece che persi.

Il file non è firmato: `einvoice.xades.sign_facturae` aggiunge la firma
XAdES-EPES che FACe vuole. Tutto in [SPAIN.md](SPAIN.md).

## Profili paese (`einvoice.countries`) — UE-27 + UK + CH + US

Il modulo `countries` collega paese del venditore → formato, regole e obblighi.
La matrice completa è in [COUNTRIES.md](COUNTRIES.md).

- `profile_for("CH")` → `CountryProfile` con `default_standard`, `tax_scheme`
  ("VAT" UE/UK/CH, **"STT"** US), `vat_rates` note, `currency_hint`,
  `tax_id_validation` (`"checksum"` o `"structural"`) e `regime`
  (:class:`EInvoicingRegime`: rete, obbligo B2G/B2B, CIUS, formato nazionale).
- `validate_tax_id("DE", "DE 136 695 976")` — **cifra di controllo verificata**
  per 20 paesi, strutturale per gli altri, con le forme stampate normalizzate.
- `renderer_for_country(code, b2g=True)` — il renderer giusto **e il CIUS
  giusto**: XRechnung (DE), NLCIUS (NL), CIUS-RO (RO); per la Polonia FA(3); per la PA spagnola
  Facturae (`regime.b2g_standard`). Mandare Peppol BIS liscio
  a chi si aspetta un CIUS è uno scarto, non un avviso. `standard="cii"` forza
  la sintassi CII; per gli US imposta `tax_scheme="STT"` da sé.
- `Invoice.validate()` delega al profilo del **venditore**: le regole italiane
  valgono solo per venditori IT; i profili US e CH **rifiutano** le Nature IVA
  italiane; ogni profilo valida il tax-id del venditore.
- `Invoice.check()` restituisce rilievi **non bloccanti** (aliquota implausibile,
  cessione intra-UE con IVA, esportazione tassata, scadenza anteriore…).
- `PEPPOL_EAS_BY_COUNTRY` copre UE + GB (9932) + **CH (0183)**. La Grecia usa il
  prefisso VIES `EL`; la Svizzera **non** viene prefissata, perché l'UID porta
  già il suo `CHE`.

`UblRenderer(tax_scheme=...)` e `CiiRenderer(tax_scheme=...)` propagano lo
schema d'imposta a tutti i blocchi fiscali.

## Aggiungere un formato (es. XRechnung / CII)

```python
from einvoice.formats import InvoiceRenderer, RenderedDocument, register_renderer
from einvoice.formats.ubl import build_ubl_xml

class XRechnungRenderer(InvoiceRenderer):
    standard = "xrechnung"
    _CIUS = "urn:cen.eu:en16931:2017#compliant#urn:xeinkauf.de:kosit:xrechnung_3.0"
    def render(self, invoice):
        xml = build_ubl_xml(invoice, customization=self._CIUS)
        return RenderedDocument("xrechnung", xml, "application/xml", f"{invoice.number}-xrechnung.xml")

register_renderer("xrechnung", XRechnungRenderer)
```

**CII è ora incluso** (`einvoice.formats.cii`) — l'esempio sopra resta valido
per un CIUS su UBL. Per Factur-X/ZUGFeRD completi manca solo l'embedding
dell'XML in un PDF/A-3, che richiede un toolkit PDF.
