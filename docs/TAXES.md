# Aliquote IVA e regole fiscali per paese

Un paese non ha «un'aliquota IVA». Ha un'aliquota ordinaria e qualche aliquota
ridotta, e quale si applica dipende da **cosa** si vende: in Italia un libro è al
4%, una notte d'albergo al 10%, un portatile al 22%. Sapere che il 4% esiste non
serve a niente; serve sapere che il libro ci va.

```python
from einvoice import ProductCategory, rate_for, profile_for

rate_for("IT", ProductCategory.BOOKS)                  # Decimal("4")
rate_for("DE", ProductCategory.BOOKS)                  # Decimal("7")
rate_for("GB", ProductCategory.CHILDRENS_CLOTHING)     # Decimal("0")
profile_for("CH").rate_for(ProductCategory.ACCOMMODATION)   # Decimal("3.8")
```

```bash
einvoice rates IT                    # tutte le aliquote e cosa coprono
einvoice rates DE --category books
einvoice rules IT                    # conservazione, soglie, termini
```

---

## Fin dove fidarsi

Questa è la parte del pacchetto che invecchia. Le **aliquote** sono quelle pubblicate, e
ogni anno in qualche paese cambiano; la **mappatura per categoria** è più incerta, perché
le leggi hanno eccezioni, soglie e regimi transitori che dipendono da dettagli che la
fattura non porta (il libro è scolastico? il pasto è consumato sul posto?).

Le tabelle sono state rilette il **26 dicembre 2026**: i 27 paesi dell'Unione su
[TEDB](https://ec.europa.eu/taxation_customs/tedb/), la banca dati IVA della Commissione
europea, e sulla legge del paese dove TEDB tace; la Svizzera sul sito dell'ESTV, il Regno
Unito su gov.uk. Il confronto si rifà con un comando, e gira ogni settimana in CI:

```bash
python scripts/vat_rates.py                 # rosso se un'aliquota è cambiata
python scripts/vat_rates.py --categories    # le voci che TEDB tassa in un altro modo
```

Regole del pacchetto:

- tutto è datato da `RATES_VERIFIED_AS_OF` e `MANDATES_VERIFIED_AS_OF`, e la CI
  fallisce se quelle date superano l'anno;
- la copertura è **parziale di proposito**: una categoria che il pacchetto non
  sa dichiarare con certezza semplicemente non c'è, e `rate_for()` restituisce
  `None` invece di un'ipotesi;
- **niente di tutto questo rifiuta una fattura.** Alimenta `check()`, mai
  `validate()`.

È la risposta di un collega competente, prima di sentire il commercialista. L'aliquota di un
prodotto la decide chi emette, con il suo commercialista.

## I tipi di aliquota

`RateKind` usa il vocabolario della direttiva IVA, perché il tipo conta
indipendentemente dal numero:

| Tipo | Cosa significa |
|---|---|
| `standard` | L'aliquota ordinaria. Si applica a tutto ciò che non rientra altrove. |
| `reduced` | Aliquota ridotta, applicabile all'elenco dell'Allegato III. |
| `super_reduced` | Sotto il 5%. Dal 2022 ogni Stato può averne una, su sette voci dell'Allegato III al massimo (direttiva 2006/112/CE, art. 98 par. 2, dopo la 2022/542). |
| `parking` | Aliquota transitoria mantenuta da alcuni Stati per beni fuori Allegato III. |
| `zero` | Operazione **imponibile allo 0%**. Non è un'esenzione. |

### Zero non è esente

Distinzione che costa cara: entrambe mostrano 0 in fattura, ma

- **aliquota zero** = imponibile allo 0%: il venditore **detrae** l'IVA sugli
  acquisti;
- **esente** = fuori dal campo di applicazione: il diritto alla detrazione si
  **perde**.

Regno Unito e Irlanda applicano l'aliquota zero a un elenco ampio (alimentari,
libri, abbigliamento per bambini). `COMMONLY_EXEMPT` elenca invece le categorie
tipicamente esenti in UE — cure mediche, istruzione, servizi finanziari,
assicurazioni — e per quelle `rate_for()` restituisce `None` di proposito: non
hanno un'aliquota.

## Le categorie

`ProductCategory` prende il vocabolario dall'**Allegato III** della direttiva
IVA (come modificato dalla 2022/542), cioè l'elenco da cui gli Stati membri
possono scegliere. Una categoria esiste qui quando la fattura può plausibilmente
conoscerla: «abbigliamento per bambini» sì, «libro di natura educativa approvato
dal ministero» no.

Tre gruppi:

| Gruppo | Comportamento di `rate_for()` |
|---|---|
| Mappate in un paese | L'aliquota di quel paese |
| `ALWAYS_STANDARD_RATED` (alcolici, servizi digitali) | L'aliquota ordinaria |
| `COMMONLY_EXEMPT` (cure mediche, istruzione, finanza, assicurazioni) | `None` — sono esenti, non ridotte |

Nessuna categoria è «morta»: c'è un test che pretende che ognuna sia
raggiungibile in uno di questi tre modi. Una voce di vocabolario che non dà mai
una risposta sembra copertura e si comporta come un buco.

### Quando un paese spacca una categoria

Il Belgio applica lo 0% ai quotidiani e il 6% agli altri periodici — una
distinzione che la fattura non porta. In casi così la mappatura dà il **caso
generale** (6%) e l'eccezione sta scritta nella `note` dell'aliquota. Una
categoria non punta mai a due aliquote, altrimenti la risposta dipenderebbe
dall'ordine della tabella.

## Dall'attività all'aliquota

`business_profile()` parte dal tipo di attività e dice quali aliquote applica in un paese.
Le prende dalla tabella qui sopra:

```python
from einvoice import business_profile

for supply in business_profile("restaurant", "DE")["supplies"]:
    print(supply["category"], supply["rate"])
# → restaurant 7
# → beverages_alcoholic 19
# → foodstuffs 7
```

Quattro attività non seguono l'aliquota della loro categoria, e il profilo ne tiene conto:

| Attività | Dove | Aliquota |
|---|---|---|
| Officina | ovunque, tranne l'Irlanda | ordinaria: la ridotta delle riparazioni vale per biciclette, scarpe e vestiti |
| Palestra e società sportiva | Austria, Francia, Croazia | ordinaria: la ridotta è dell'ingresso alle gare |
| Campeggio | Paesi Bassi | ridotta, mentre gli alberghi dal 2026 sono all'ordinaria |

## Controllare una riga contro la sua categoria

`LineItem` ha un campo `category` **opzionale**. Non finisce in nessun XML —
nessuno standard di e-invoicing lo trasporta — e serve solo a far confrontare a
`check()` l'aliquota che hai usato con quella che il paese applica a quel tipo
di cessione:

```python
LineItem("Manuale di storia", 1, Decimal("30"), Decimal("22"),
         category=ProductCategory.BOOKS)

invoice.check()
# [rate_category] Riga 'Manuale di storia': aliquota 22% per 'books', ma IT
# applica di norma 4% a questa categoria. Verificare…
```

Se non dichiari la categoria non succede niente: il campo non costa nulla a chi
non lo usa. Se la categoria non è mappata per quel paese, silenzio — non un
reclamo.

## Le regole non-aliquota

`FiscalRules` raccoglie le domande che arrivano una volta che l'XML è corretto:

```python
rules = profile_for("IT").fiscal_rules
rules.retention_years                 # 10
rules.simplified_invoice_threshold    # Decimal("400")
rules.issue_deadline_days             # 12
rules.domestic_reverse_charge         # True
rules.notes                           # il contesto in parole
```

| Campo | Cosa risponde |
|---|---|
| `retention_years` | Per quanti anni va conservata la fattura |
| `simplified_invoice_threshold` | Sotto quale importo si può emettere una fattura semplificata (`TD07`/`TD08`/`TD09`) |
| `issue_deadline_days` | Entro quanti giorni dall'operazione va emessa |
| `domestic_reverse_charge` | Se esiste un'inversione contabile interna per settori specifici |
| `notes` | Ciò che un integratore deve sapere prima di fatturare lì |

`EU_OSS_THRESHOLD` sta a parte perché **non è per paese**: i 10.000 € delle
vendite a distanza sono un fatturato *complessivo* su tutti gli Stati membri, ed
è esattamente la parte che si sbaglia.

Come per le aliquote, un valore che il pacchetto non sa dichiarare è `None` e
non un numero plausibile: `profile_for("US").fiscal_rules.retention_years` è
`None` perché negli Stati Uniti la regola è statale.

## Italia: bollo, dichiarazione d'intento, note di variazione (0.12.0)

Tre regole italiane che stanno **dentro** il documento e che SdI non controlla
(salvo l'invalidazione di una dichiarazione d'intento): sbagliarle produce un
file accettato e un problema che si scopre dopo, a un controllo o in un elenco
dell'Agenzia. Per questo diventano rilievi di `check()` con un codice proprio,
mai errori di `validate()`.

### L'imposta di bollo (`einvoice.stamp_duty`)

Due euro sulle fatture senza IVA oltre 77,47 euro. Il modulo applica alla
lettera i criteri con cui l'Agenzia compone ogni trimestre l'**elenco B**, le
fatture che secondo lei dovevano portare il bollo e non lo portano (guida
«L'imposta di bollo sulle fatture elettroniche», giugno 2026, riletta l'8
dicembre 2026):

| Condizione | Valore |
|---|---|
| Somma dei `PrezzoTotale` (o degli `Importo` nella semplificata) | oltre 77,47 € |
| Almeno una riga con natura | N2.1, N2.2, N3.5, N3.6, N4 |
| Nessuna riga con `TipoDato` | NB1, NB2, NB3 |
| Tipo documento escluso | TD16, TD17, TD18, TD19, TD28 |
| Regime del cedente escluso | RF05–RF11 |
| Codice destinatario escluso | XXXXXXX |

```python
from einvoice import assess_stamp_duty, apply_stamp_duty, VatNature

verdict = assess_stamp_duty(invoice)
verdict.due          # True / False / None
verdict.reason       # "due", "below_threshold", "mixed_below_threshold", …
invoice = apply_stamp_duty(invoice)                       # DatiBollo, se dovuto
invoice = apply_stamp_duty(invoice, recharge_nature=VatNature.EXCLUDED)
```

`due is None` vuol dire che la fonte non basta a decidere e decide il chiamante:
la fattura verso un estero (`XXXXXXX`, che l'Agenzia non integra) e la fattura
**mista**, dove tutte le righe insieme superano la soglia e le sole righe senza
IVA no (l'Agenzia la mette in elenco B, e chi ritiene il bollo non dovuto la
toglie). Le nature fuori dall'elenco (N1, N3.1–N3.4, N5, N6, N7) non fanno
scattare nulla. La nota di credito si valuta come la fattura: i criteri non la
escludono.

Il **riaddebito** del bollo al cliente è una riga di 2 euro ad aliquota 0 con la
natura che sceglie il chiamante: nessuna fonte primaria riletta qui la fissa, e
il pacchetto non la indovina.

#### Il bollo non è nel totale (0.12.1)

`stamp_duty` **dichiara** il bollo (`DatiBollo`) e non cambia i totali. Il bollo
lo versa chi emette: l'Agenzia mette nell'elenco A ogni fattura con
`BolloVirtuale` e conta 2 euro qualunque sia `ImportoBollo` (guida di giugno
2026), e `ImportoTotaleDocumento` è il totale «comprensivo di imposta a debito del
cessionario/committente» (specifiche tecniche 1.10, Allegato A). Il cliente lo
paga solo se glielo si riaddebita, e allora è la riga qui sopra, contata una
volta:

```python
fattura = apply_stamp_duty(esente_100)                                   # 100,00
fattura = apply_stamp_duty(esente_100, recharge_nature=VatNature.EXEMPT)  # 102,00
```

Vale per tutto ciò che legge il totale: `ImportoTotaleDocumento` e
`ImportoPagamento`, `PayableAmount` di UBL e `DuePayableAmount` di CII, il PDF
(che scrive il bollo sotto i totali, non fra le voci che li compongono),
`amount_due` e `invoice_balance`, le note di credito (`credit_note_for` non
restituisce un bollo che il cliente non ha pagato; una riga di riaddebito la
storna come le altre), acconti e saldo, preventivi e pro forma. **Fino alla
0.12.0** il totale sommava `stamp_duty` sempre: 102,00 su una fattura da 100
senza riaddebito, 104,00 con la riga.

Non c'è un modo di riaddebitarlo **senza** riga, ed è una scelta. In EN 16931
ciò che il compratore paga è una riga o una maggiorazione di documento con la sua
categoria IVA, e la CIUS-IT vuole che la maggiorazione che segna il bollo valga
zero (BR-IT-DC-480, sotto); in FatturaPA sarebbe un importo nel totale che
nessun riepilogo spiega. Due strade per lo stesso riaddebito avrebbero reso
possibile sommarlo due volte, che è il difetto corretto qui. Chi finora impostava
`stamp_duty` aspettandosi di trovarlo nel totale lo ottiene con la riga:
`apply_stamp_duty(fattura_senza_bollo, recharge_nature=...)`, oppure aggiungendo
la riga di 2 euro accanto a `stamp_duty`. Chi lo riceve così da un altro
programma lo vede dichiarato da `compare_declared_totals` (`stamp_duty_recharged`,
vedi [PARSING.md](PARSING.md)).

**In UBL e CII** il bollo è il segno che prevede la CIUS-IT: una maggiorazione di
documento di importo zero con codice `SAE` (UNCL 7161), motivo `BOLLO` e categoria
`Z`; sulla nota di credito uno sconto a zero con codice `95`, che la mappatura
AgID rilegge come `BolloVirtuale` (Agenzia delle Entrate, «Regole tecniche
relative alla gestione delle fatture europee» v2.7 del 20 novembre 2026, regola
BR-IT-DC-480 e campi 2.1.1.6.1–2.1.1.6.2 dell'Appendice 4, lette l'8 dicembre
2026:
https://www.agenziaentrate.gov.it/portale/schede/comunicazioni/fatture-e-corrispettivi/fatture-e-corrispettivi-st/st_fatturazione-elettronica-europea).
Il dettaglio è in [RENDERERS.md](RENDERERS.md).

Rilievi: `stamp_duty_missing` (dovuto e assente: l'Agenzia lo aggiunge
d'ufficio), `stamp_duty_listed_by_agency` (caso misto), `stamp_duty_not_due`
(dichiarato senza motivo: finisce nell'elenco A, che non si modifica, e si
pagano 2 euro), `stamp_duty_amount` (importo diverso da 2 euro, che l'Agenzia
conta comunque). I codici NB si scrivono come `ManagementData(StampDutyExemption.THIRD_SECTOR.value)`
— e solo nella fattura ordinaria, perché la semplificata non ha il blocco.

### La dichiarazione d'intento (`einvoice.intent`)

L'esportatore abituale compra senza IVA (N3.5) dichiarandolo all'Agenzia, e il
fornitore deve citare in fattura il protocollo della ricevuta (art. 1 c.1 lett.
c DL 746/1983; dal 2027 art. 46 c.1 lett. b del testo unico IVA). Dal 2022 la
forma è fissata dalle specifiche tecniche (1.9.1, campo 2.2.1.16):
`AltriDatiGestionali` della riga, `TipoDato` `INTENTO`, protocollo e
progressivo separati da «-» o «/» in `RiferimentoTesto`, data della ricevuta in
`RiferimentoData`. Se la dichiarazione è stata invalidata SdI scarta con
**00477**.

```python
from einvoice import IntentDeclaration, attach_intent, intent_usage

di = IntentDeclaration("08060120341234567-000001", date(2026, 1, 12),
                       amount=Decimal("50000"), year=2026)
invoice = attach_intent(invoice, di)        # le righe N3.5 citano la dichiarazione
usage = intent_usage(di, fatture_emesse)    # imponibile usato, note di credito sottratte
usage.remaining, usage.exceeded, usage.before_receipt, usage.other_year
```

La dichiarazione riguarda «una sola operazione» con il suo importo o «una o più
operazioni fino a concorrenza» di un importo, per un anno (istruzioni del
modello DI, 2020): `single_operation`, `amount`, `year`. Rilievi di `check()`:
`intent_missing`, `intent_protocol_format`, `intent_no_date`,
`intent_after_invoice`, `intent_not_n35`, `intent_simplified`. L'anno non è un
rilievo della singola fattura — una dichiarazione per il 2027 si presenta spesso
a dicembre — ma `intent_usage` lo confronta, perché conosce la dichiarazione.

### Le note di variazione (`einvoice.variations`)

L'art. 26 DPR 633/72 — dal 1° gennaio 2027 l'art. 92 del testo unico IVA
(D.Lgs. 10/2026, art. 171), stesso testo — distingue i motivi, e i motivi hanno
conseguenze diverse sull'IVA. Il motivo diventa un dato facoltativo della nota:

```python
from einvoice import VariationReason

note.variation = VariationReason.LATER_AGREEMENT
note.variation_event_date = None            # la data della procedura, per i mancati pagamenti
```

| Motivo | Comma (art. 26 / art. 92 TU) | Conseguenza codificata |
|---|---|---|
| nullità, annullamento, revoca, risoluzione, rescissione | c.2 / c.2 | detrazione dell'IVA stornata |
| abbuoni e sconti previsti dal contratto | c.2 / c.2 | idem |
| sopravvenuto accordo; inesattezza della fatturazione | c.3 / c.3 | **non oltre un anno** dall'operazione |
| mancato pagamento: procedura concorsuale | c.3-bis a / c.4 a | dalla data della procedura; il cessionario non registra (c.5) |
| mancato pagamento: esecuzione infruttuosa | c.3-bis b / c.4 b | dalla data in cui è infruttuosa |
| variazione in aumento | c.1 / c.1 | sempre, con nota di debito |

Rilievi: `variation_after_one_year` (nota di credito con IVA per accordo o
inesattezza oltre un anno dalla fattura collegata più recente: il termine si
misura dalla fattura, quindi il rilievo può tacere su un caso al limite ma non
scatta mai su una nota ancora nei termini), `variation_before_event`,
`variation_direction`, `variation_not_a_correction`. Non codificato: il termine
ultimo per la detrazione (che dipende dalla dichiarazione annuale dell'anno
dell'evento) e cosa scrivere su una nota oltre l'anno. Le etichette dei motivi,
per una tendina, sono nel catalogo (`variation_reason.<valore>`, 31 lingue).

### Dal 1° gennaio 2027

Tre testi unici prendono il posto delle leggi citate nelle fatture:

| Fino al 31/12/2026 | Dal 1° gennaio 2027 |
|---|---|
| DPR 633/1972, DL 331/1993, DL 41/1995 (IVA) | D.Lgs. 19 gennaio 2026, n. 10 (artt. 170 e 171) |
| DPR 642/1972 (bollo) | D.Lgs. 1 agosto 2025, n. 123 (artt. 204 e 205) |
| L. 190/2014, art. 1 commi 54-89 (forfettari) | D.Lgs. 19 giugno 2026, n. 117, artt. 232-243 (artt. 376 e 377) |

Normattiva, letto il 26 dicembre 2026. Le regole di questi moduli restano le stesse:
l'art. 92 del testo unico IVA riprende l'art. 26, e le specifiche tecniche 1.10
(utilizzabili dall'11 gennaio 2027, schema 1.2.4) cambiano solo le descrizioni e
aggiungono il regime RF21. Cambia il testo dei riferimenti normativi scritti nei
documenti, che segue la data del documento:

```python
from datetime import date
from einvoice import VatNature, TESTO_UNICO_IVA_FROM   # date(2027, 1, 1)

VatNature.EXEMPT.exemption_reason_on(date(2026, 12, 31))  # "Esente art. 10 DPR 633/72"
VatNature.EXEMPT.exemption_reason_on(date(2027, 1, 1))    # "Esente art. 37 D.Lgs. 10/2026"
VatNature.NOT_TAXABLE_DECLARATION_INTENT.testo_unico_reason
# "Non imponibile - dichiarazione d'intento art. 45 c.1 lett. d D.Lgs. 10/2026"
```

La tabella completa natura per natura, con l'articolo del testo unico e la norma
che riprende (l'intestazione di ogni articolo del D.Lgs. 10/2026 la dichiara), è
in [FATTURAPA.md](FATTURAPA.md#riferimenti-normativi-dal-1-gennaio-2027). Per
il bollo: il pagamento in modo virtuale (art. 15 DPR 642/72) è l'**art. 150**
del D.Lgs. 123/2025, il bollo sulle fatture elettroniche (art. 12-novies DL
34/2019) l'**art. 152**, la tariffa è l'allegato 3 (art. 139); i DPR sono
abrogati dall'art. 204 e il testo unico si applica dal 1° gennaio 2027 (art.
205). Normattiva, letto l'8 dicembre 2026. Il renderer FatturaPA non scrive
testi sul bollo (`DatiBollo` ha solo `BolloVirtuale` e l'importo), quindi lì non
c'è niente da spostare.

Un testo salvato da un prodotto che cita ancora una delle leggi della prima colonna su un
documento del 2027 è scritto com'è: `check()` lo segnala con `legal_reference_repealed`.
Per un forfettario è il caso più comune, perché la citazione della L. 190/2014 sta spesso
nella configurazione.

**Reverse charge a tempo.** Per cellulari (N6.5), console, tablet, portatili e processori
(N6.6), quote di emissione, certificati, gas ed energia ai rivenditori (N6.8) l'inversione
contabile vale solo per le operazioni effettuate **fino al 31 dicembre 2026** (art. 64 c.8
del testo unico IVA). Una proroga di un anno è nel
decreto milleproroghe approvato dal Consiglio dei ministri il 22 dicembre 2026, che al 24
dicembre non era in Gazzetta. Prima di emettere queste fatture a gennaio si controlla la
pubblicazione: senza proroga si applica l'IVA. Il pacchetto non lo segnala.

## Gli Stati Uniti sono un caso a parte

Non c'è IVA federale. La sales tax è statale e locale, varia per giurisdizione e
per prodotto, e la determina il motore fiscale del venditore riga per riga.
`rates_for("US")` è vuoto e `NO_NATIONAL_VAT["US"]` spiega perché — invece di
inventare uno 0%, che avrebbe fatto sembrare un'anomalia ogni sales tax reale.

Di conseguenza `is_known_vat_rate()` accetta qualunque aliquota per gli USA: in
quella giurisdizione l'aliquota viene legittimamente da un posto che questo
pacchetto non modella.

## Riferimento rapido

```python
from einvoice import (
    ProductCategory, RateKind, rates_for, rate_for, standard_rate,
    categories_for, COMMONLY_EXEMPT, ALWAYS_STANDARD_RATED,
    NO_NATIONAL_VAT, RATES_VERIFIED_AS_OF, EU_OSS_THRESHOLD, profile_for,
)

standard_rate("HU")                     # Decimal("27") — la più alta in UE
standard_rate("LU")                     # Decimal("17") — la più bassa
rates_for("CH")                         # tutte le aliquote svizzere, con le categorie
categories_for("IE")                    # ogni categoria mappata per l'Irlanda
profile_for("PT").fiscal_rules.notes    # ATCUD, QR code, SAF-T
```

## Come si chiama l'identificativo fiscale

Ogni profilo porta il nome che il paese usa davvero — `USt-IdNr.` in Germania,
`NIP` in Polonia, `ΑΦΜ` in Grecia, `P.IVA` in Italia — perché un campo
etichettato «VAT» ovunque non è tanto sbagliato quanto inutile: chi cerca dove
inserire la propria partita IVA non dovrebbe doverlo indovinare.

```python
profile_for("DE").tax_id_label      # "USt-IdNr."
profile_for("US").tax_id_label      # "EIN" — non è affatto un'IVA
```

Serve anche nei messaggi di errore: la validazione nomina il campo come lo
nomina il paese, non come lo nomina questo pacchetto.

Per una UI, `einvoice.reference` restituisce lo stesso dato già in JSON —
vedi [ARCHITECTURE.md](ARCHITECTURE.md#dati-di-riferimento-per-una-ui).

Vedi anche [COUNTRIES.md](COUNTRIES.md) per la matrice paese per paese di
formati, obblighi e validazione dei tax-id.
