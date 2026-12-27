# Scadenzario, incassi e interessi di mora

Il pacchetto sapeva scrivere che una fattura si paga in tre rate, ma non sapeva
dire se è stata pagata. `einvoice.payments` risponde alle domande che vengono
dopo l'emissione:

| Domanda | Funzione | Risultato |
|---|---|---|
| Come divido il totale in rate? | `installment_plan(fattura, scadenze)` | `Payment` con TP01, che sommano al centesimo |
| Quali scadenze per «30/60/90 giorni»? | `due_dates(data, days=(30, 60, 90))` | le date |
| Quanto mi deve il cliente per questa fattura? | `amount_due(fattura)` | totale meno ritenuta e IVA in scissione |
| È pagata? scaduta? quanto manca? | `invoice_balance(fattura, incassi, notes=[…], as_of=…)` | `InvoiceBalance` con stato e rate |
| A quali fatture va questo bonifico? | `reconcile(partite, incassi)` | `Reconciliation` con la regola di ogni imputazione |
| Quanti interessi di mora? | `late_interest(…)`, `balance.late_interest()` | `LateInterest` tratto per tratto |
| Come li addebito? | `late_interest_note(fattura, interessi, …)` | nota di debito TD05 fuori campo IVA |

I conti dell'IVA (registri, liquidazione, acconto) stanno in
[LEDGER.md](LEDGER.md).

## Ciò che il cliente deve non è il totale del documento

```python
amount_due(fattura)        # total_document() − ritenute − IVA se in scissione
```

Con la **ritenuta d'acconto** il cliente trattiene una parte del prezzo e la
versa all'Erario. Con la **scissione dei pagamenti** l'IVA la versa il cliente
pubblico (art. 17-ter DPR 633/72; dal 2027 art. 65 del testo unico IVA), e al
fornitore arriva solo l'imponibile. Una fattura da 1.000 + 220 in scissione è
saldata da un bonifico di 1.000: chi la confrontasse col totale la vedrebbe
aperta per sempre. Tutto il modulo misura su `amount_due`, ed è l'unico punto in
cui la sottrazione si fa.

## Il piano a rate

```python
from einvoice import due_dates, installment_plan

fattura.payments = installment_plan(
    fattura, due_dates(fattura.date, days=(30, 60, 90), end_of_month=True))
```

Le rate **sommano all'importo al centesimo**: tre rate su 1.220,00 sono 406,67 +
406,67 + 406,66, col centesimo che avanza alla rata che viene prima. `weights`
cambia le proporzioni (`(30, 70)`). Più di una rata porta
`CondizioniPagamento` **TP01** («pagamento a rate»), una sola **TP02**
(«pagamento completo»): sono i codici dello schema FatturaPA 1.2.3
(`CondizioniPagamentoType`), e la fattura a rate passa lo schema ufficiale nelle
prove.

`due_dates(…, end_of_month=True)` porta ogni scadenza all'ultimo giorno del suo
mese, che è il modo in cui si legge di solito «fine mese». È una convenzione
commerciale, non una regola di legge: se il contratto dice altro, si passano le
date.

## Lo stato di una fattura

```python
from decimal import Decimal
from einvoice import Collection, invoice_balance

posizione = invoice_balance(fattura, [Collection(date(2026, 2, 5), Decimal("406.67"))],
                            notes=[nota_di_credito], as_of=date.today())
posizione.status            # PaymentStatus.OVERDUE
posizione.outstanding       # quanto manca (negativo: il cliente ha versato di più)
posizione.overdue_amount    # quanto di scaduto
posizione.days_overdue      # dalla prima rata scaduta
posizione.status.label("it")   # «Scaduta», in 31 lingue
```

| Stato | Quando |
|---|---|
| `open` | niente incassato, niente scaduto |
| `partial` | incassata in parte, nessuna rata scaduta |
| `overdue` | una rata è scaduta e non è stata pagata (anche se altre sì) |
| `paid` | incassato quanto dovuto |
| `overpaid` | incassato di più: il resto è un credito del cliente |
| `cancelled` | stornata per intero da note di credito, niente incassato |

Le regole, dichiarate:

- **Le note appartengono alla fattura.** Una nota di credito o di debito è
  contata solo se cita la fattura (`DatiFattureCollegate`); una che non la cita è
  rifiutata, perché non si può dire che la rettifichi.
- **La nota di credito riduce le rate dall'ultima all'indietro**: il cliente deve
  meno alla fine, non prima. La nota di debito aggiunge le sue rate, con le sue
  scadenze.
- **Gli incassi pagano le rate dalla scadenza più vecchia** (art. 1193 c.c.:
  prima il debito scaduto, poi il più antico).
- **Una rata è scaduta dal giorno dopo la scadenza**: la mora decorre «dal giorno
  successivo alla scadenza del termine per il pagamento» (art. 4 c.1 D.Lgs.
  231/2002).
- **Le rate che non tornano** con ciò che il cliente deve (una fattura in
  scissione con le rate scritte al lordo) sono corrette sull'ultima, con il
  rilievo `schedule_mismatch`.
- **Senza scadenza**, una fattura non è mai «scaduta». Fra imprese la legge fissa
  trenta giorni dal ricevimento della fattura (art. 4 c.2 lett. a D.Lgs.
  231/2002): `default_term_days=30` li applica dalla data del documento.

## A quale fattura va un incasso

Un cliente paga 250 euro e ha tre fatture aperte. Il codice civile dice dove
vanno, e `reconcile` lo applica nell'ordine:

1. dove **chi paga ha detto**: «chi ha più debiti della medesima specie verso la
   stessa persona può dichiarare, quando paga, quale debito intende soddisfare»
   (art. 1193 c.1). La dichiarazione è il numero nella causale del bonifico, e
   `declared_documents(causale, numeri)` lo trova
   ([sotto](#il-numero-nella-causale));
2. poi i **debiti scaduti**, dal più vecchio: «il pagamento deve essere imputato
   al debito scaduto; tra più debiti scaduti, a quello meno garantito; tra più
   debiti ugualmente garantiti, al più oneroso per il debitore; tra più debiti
   ugualmente onerosi, al più antico» (art. 1193 c.2). Garanzie e onerosità il
   pacchetto non le conosce: le considera uguali, e decide la scadenza;
3. poi quelli **non ancora scaduti**, dal più vecchio: qui il codice non fissa un
   ordine, ed è una scelta del pacchetto;
4. a parità di tutto, **in proporzione**: «se tali criteri non soccorrono,
   l'imputazione è fatta proporzionalmente ai vari debiti».

In ogni passo, gli **interessi prima del capitale**: «il debitore non può
imputare il pagamento al capitale, piuttosto che agli interessi e alle spese,
senza il consenso del creditore» (art. 1194 c.c.). Una partita di interessi si
lega al suo documento con `OpenItem(interest_for="1/2026")`.

```python
from einvoice import open_items, reconcile

partite = open_items([posizione_1, posizione_2, posizione_3])
esito = reconcile(partite, [Collection(date(2026, 3, 5), 250, declared=("2/2026",))])
esito.allocations     # (incasso, documento, importo, regola) per ogni imputazione
esito.unallocated     # ciò che avanza: un anticipo, o da restituire
```

Ciò che avanza resta in `unallocated`: non sparisce e non diventa uno sconto.

### Il numero nella causale

```python
from einvoice import declared_documents

aperte = ["FT-2026-0009", "FT-2026-0010"]          # le fatture aperte di chi ha pagato
declared_documents("Saldo fatt. 9/2026", aperte)   # ('FT-2026-0009',)
```

Un numero scritto identico si trova sempre, intero («12/2026» non è dentro
«112/2026»). Un numero scritto in un altro modo si riconosce solo quando il testo lo
chiama fattura (`fatt.`, `ft`, `fattura n.`, `invoice`…) o usa la sigla del documento
(`NC 9/2026`), e numero, anno e sezionale coincidono:

| Nella causale | Con `FT-2026-0009` e `FT-2026-0010` aperte |
|---|---|
| `fatt. 9/2026`, `FT2026 0009`, `ft-2026-9`, `fatt. 9/26` | la 9 |
| `fattura n. 9 del 10/03/2026` | la 9: l'anno è quello della data |
| `fatt. 9/2026 e 10/2026`, `fatture nn. 9 e 10/2026` | la 9 e la 10 |
| `canone 9/2026`, `saldo fatture 9/2026` | niente: può essere settembre |
| `fatt. 9` | niente: manca l'anno |
| `fatt. 9/2026/B` | niente: è un altro sezionale |
| `fatt. 9-12/2026` | niente: può essere «dalla 9 alla 12» |

Due candidati che si leggono uguali (`FT-2026-0009` e `FT-9/2026`) non danno
risultato. Restano due cose a chi chiama:

- passare **solo i documenti aperti di chi ha pagato**: con quelli di tutti i clienti,
  anche un numero esatto può essere di un altro;
- mostrare l'abbinamento a una persona quando gli importi non tornano. Un risultato
  vuoto vuol dire «non lo so», e allora `reconcile` applica i criteri di legge.

## Interessi di mora

| | Fra imprese, o impresa e PA | Altri casi (consumatori…) |
|---|---|---|
| Legge | D.Lgs. 231/2002 | art. 1284 c.c. |
| Tasso | riferimento BCE del semestre + **8 punti** | saggio legale dell'anno |
| Cambia | 1° gennaio e 1° luglio | 1° gennaio |
| `basis` | `InterestBasis.COMMERCIAL` | `InterestBasis.LEGAL` |

«Interessi semplici di mora su base giornaliera ad un tasso che è pari al tasso di
riferimento maggiorato di otto punti percentuali» (art. 2 c.1 lett. e); il tasso
di riferimento è quello in vigore il 1° gennaio per il primo semestre e il 1°
luglio per il secondo (art. 5 c.2), pubblicato dal Ministero dell'economia in
Gazzetta Ufficiale (art. 5 c.3).

```python
from einvoice import late_interest

interessi = late_interest(1000, due=date(2026, 6, 20), until=date(2026, 7, 10))
interessi.periods   # 21-30/06 al 10,15% → 2,78 · 1-10/07 al 10,40% → 2,85
interessi.total     # 5,63
```

- La mora parte **dal giorno dopo la scadenza**; il giorno del pagamento conta
  ancora (scaduta il 31 gennaio, pagata il 10 febbraio: dieci giorni).
- Ogni tratto usa **il tasso del suo semestre** (o anno).
- I `payments` tolgono capitale **dal giorno dopo** ciascuno; ciò che è pagato
  entro la scadenza non è mai stato in ritardo.
- Su un piano a rate, gli interessi corrono **solo sugli importi scaduti**, rata
  per rata (art. 4 c.7): `posizione.late_interest()` lo fa con gli incassi già
  attribuiti.
- `rate=` è un tasso **concordato** fra le parti (art. 5 c.1, nei limiti
  dell'art. 7): vale per tutto il periodo.
- Il divisore è **365** per convenzione: la norma dice «su base giornaliera» e non
  fissa il divisore. `days_in_year=None` usa i giorni effettivi dell'anno (366
  nei bisestili).
- Il totale è la **somma dei tratti già arrotondati**, perché è ciò che si
  stampa in una nota che li elenca: al più mezzo centesimo per tratto di
  differenza con l'arrotondamento del solo totale.

### Le tabelle dei tassi

Solo valori letti in Gazzetta Ufficiale, con la fonte accanto (`RATE_SOURCES`) e
la data di verifica (`PAYMENTS_VERIFIED_AS_OF`). Un semestre o un anno che manca
**non si indovina**: `late_interest` e `late_payment_rate(giorno)`, che dà il tasso di un
giorno solo, sollevano e dicono che cosa manca e che cosa si può fare
([sotto](#quando-il-tasso-non-è-ancora-uscito)). `rate=` resta la via per un tasso
concordato.

| Semestre | Tasso BCE | Mora (+8) | Comunicato MEF |
|---|---|---|---|
| 1° 2024 | 4,50% | 12,50% | GU n. 12 del 16/01/2024 (24A00193) |
| 2° 2024 | 4,25% | 12,25% | GU n. 176 del 29/07/2024 (24A03951) |
| 1° 2025 | 3,15% | 11,15% | GU n. 63 del 17/03/2025 (25A01696) |
| 2° 2025 | 2,15% | 10,15% | GU n. 161 del 14/07/2025 (25A03971) |
| 1° 2026 | 2,15% | 10,15% | GU n. 15 del 20/01/2026 (26A00172) |
| 2° 2026 | 2,40% | 10,40% | GU n. 163 del 16/07/2026 (26A03514) |

| Anno | Saggio legale | Decreto |
|---|---|---|
| 2024 | 2,50% | DM 29/11/2023, GU n. 288 dell'11/12/2023 (citato nel DM 10/12/2024) |
| 2025 | 2,00% | DM 10/12/2024, GU n. 294 del 16/12/2024 (24A06721) |
| 2026 | 1,60% | DM 10/12/2025, GU n. 289 del 13/12/2025 (25A06705) |
| 2027 | 3,40% | DM 14/12/2026, GU n. 291 del 15/12/2026 (26A06595) |

Il saggio legale del 2028 esce entro il 15 dicembre 2027 (se non esce resta quello in
vigore, art. 1284 c.1 c.c.). `interest_rates_reference()` dà le due tabelle in JSON,
con le fonti; `rates_known_until()` dice fino a che giorno bastano.

#### Quando il tasso non è ancora uscito

Il comunicato del MEF esce a semestre iniziato: il 16 gennaio nel 2024, il 17 marzo nel
2025, il 20 gennaio nel 2026. Quello del **primo semestre 2027 non è in tabella**: fino
al n. 299 del 24 dicembre 2026 in Gazzetta non c'era. Chi non può aspettare la prossima
versione del pacchetto ha due strade, tutte e due dichiarate:

```python
from einvoice import late_interest, rates_known_until

# 1. Il tasso è uscito: si passa, con la chiave di RATE_SOURCES e senza gli 8 punti.
interessi = late_interest(1000, due=date(2026, 12, 1), until=date(2027, 1, 20),
                          published_rates={"ecb:2027-1": "2.90"})

# 2. Non è uscito: il conto si ferma all'ultimo giorno noto, e lo dice.
interessi = late_interest(1000, due=date(2026, 12, 1), until=date(2027, 1, 20),
                          stop_at_last_rate=True)
interessi.end            # 31/12/2026, lo stesso giorno di rates_known_until()
interessi.missing_from   # 01/01/2027: da qui gli interessi non ci sono
```

- `published_rates` vale per il suo semestre soltanto. `rate=` invece è un tasso per
  tutto il periodo: a cavallo di due semestri darebbe un conto sbagliato.
- `{"legal:2028": "…"}` è il saggio legale di un anno.
- Un valore diverso da quello in tabella è un errore, così un refuso rimasto in
  configurazione non vince sulla Gazzetta. Un tasso BCE dall'8 per cento in su è
  rifiutato perché di sicuro comprende già la maggiorazione: dal 1999 il massimo è
  stato 4,75.
- Il resto di un conto fermato si chiede dopo, con `due=interessi.end` e il capitale
  rimasto: la somma è quella che si sarebbe avuta in una volta sola. Nella lettera va
  scritto fino a che giorno arriva il conto; la nota di debito lo scrive da sé.
- Prima dell'inizio della tabella (2024) il conto non si ferma e solleva: quei tassi
  sono usciti da anni e si passano.

La pagina della BCE dà 2,90 per cento dal 23 dicembre 2026: è il tasso in vigore il 1°
gennaio 2027 se nessuna decisione lo cambia prima, e il comunicato del MEF dovrebbe
riportarlo. Finché non esce resta una previsione, e il pacchetto non la mette in tabella.

Per le transazioni concluse prima del 2013 la maggiorazione era di sette punti,
e per i prodotti agricoli e alimentari deperibili valgono regole proprie: in
quei casi il tasso si passa con `rate=`.

### La nota di debito degli interessi

```python
from einvoice import late_interest_note

nota = late_interest_note(fattura, posizione.late_interest(), number="ND-12",
                          date=date(2026, 7, 15))
```

Gli interessi moratori **non concorrono alla base imponibile**: «non concorrono a
formare la base imponibile: 1) le somme dovute a titolo di interessi moratori»
(art. 15 c.1 n.1 DPR 633/72; dal 1° gennaio 2027 art. 29 c.1 lett. a D.Lgs.
10/2026, il testo unico IVA). La nota è una **TD05** (nasce da `debit_note_for`,
quindi cita la fattura e ne eredita destinatario e formato) con una riga ad
aliquota zero, natura **N1** e il riferimento normativo in vigore alla data della
nota. La scissione dei pagamenti non passa: su un importo senza IVA non c'è
niente da scindere. La nota passa lo schema FatturaPA ufficiale nelle prove.

- `extra_lines` aggiunge altro alla stessa nota, per esempio i **40 euro**
  forfettari di risarcimento delle spese di recupero (art. 6 c.2 D.Lgs. 231/2002,
  `RECOVERY_COSTS_FLAT`). La natura IVA di quel risarcimento la sceglie chi
  addebita: il pacchetto non la fissa.
- L'**imposta di bollo** su un documento senza IVA sopra 77,47 euro non è decisa
  qui: la nota si passa a `apply_stamp_duty`, che la valuta.

## Fonti

Tassi verificati il **25 dicembre 2026** (`PAYMENTS_VERIFIED_AS_OF`), la pagina della
BCE il 26 dicembre 2026, le altre fonti l'8 dicembre 2026:

- D.Lgs. 231/2002, artt. 2, 3, 4, 5 e 6:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2002-10-09;231
- Codice civile, artt. 1193, 1194, 1284 e 2963:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:regio.decreto:1942-03-16;262:2~art1193
- Comunicati MEF sul tasso di riferimento (Gazzetta Ufficiale, serie generale), per
  esempio il secondo semestre 2026:
  https://www.gazzettaufficiale.it/atto/serie_generale/caricaDettaglioAtto/originario?atto.dataPubblicazioneGazzetta=2026-07-16&atto.codiceRedazionale=26A03514
- Tassi della BCE con la data da cui valgono:
  https://www.ecb.europa.eu/stats/policy_and_exchange_rates/key_ecb_interest_rates/html/index.en.html
- Decreti MEF sul saggio degli interessi legali, per esempio quello per il 2027:
  https://www.gazzettaufficiale.it/atto/serie_generale/caricaDettaglioAtto/originario?atto.dataPubblicazioneGazzetta=2026-12-15&atto.codiceRedazionale=26A06595
  e quello per il 2026:
  https://www.gazzettaufficiale.it/atto/serie_generale/caricaDettaglioAtto/originario?atto.dataPubblicazioneGazzetta=2025-12-13&atto.codiceRedazionale=25A06705
- DPR 633/72, artt. 15 e 17-ter; testo unico IVA, D.Lgs. 10/2026, artt. 29 e 65
  (GU n. 24 del 30/01/2026, S.O. n. 4/L):
  https://www.gazzettaufficiale.it/eli/gu/2026/01/30/24/so/4/sg/pdf
- Schema FatturaPA 1.2.3, `CondizioniPagamentoType` (TP01, TP02, TP03):
  `tests/schemas/fatturapa/Schema_VFPR12_v1.2.3.xsd`
