# Vendite e rimborsi: note che non sforano, caparre, buoni, mance, conti divisi, abbonamenti

Un ristorante e una palestra non vendono «una fattura». Prendono una caparra
per il cenone e la trattengono quando il tavolo resta vuoto, vendono una carta
regalo che verrà spesa fra sei mesi, incassano buoni pasto che poi fatturano a
una società, dividono un conto in quattro con chi ha preso solo l'insalata,
restituiscono metà mese di abbonamento a chi si è trasferito. Ognuna di queste
cose ha un trattamento IVA preciso e un modo preciso di sbagliare i conti di un
centesimo.

| Cosa succede | Funzione | Documento |
|---|---|---|
| Si storna una parte di una fattura già stornata in parte | `credit_note_for(…, already_credited=[note])` | nota di credito che non supera il residuo |
| Quanto resta da stornare | `credit_balance(fattura, note)` | nessuno: un conto |
| Si restituiscono dei soldi | `refund(…)` / `plan_refund(…)` | nota di credito, reso, annullo, o nessuno |
| Si incassa una caparra o un acconto | `collect_deposit(deposito, sale=…)` | nessuno (caparra) · TD02 o scontrino (acconto) |
| Il cliente disdice | `forfeit_deposit(…)` | nessuno (caparra) · storno dell'acconto, se lo si sceglie |
| Si vende un buono | `sell_voucher(…)` / `voucher_invoice(…)` | scontrino o fattura (monouso) · nessuno (multiuso) |
| Si riscatta un buono | `redeem_voucher(…)` | una tranche dello scontrino |
| Si fatturano i buoni pasto | `meal_voucher_invoice(scontrini, …)` | fattura alla società emettitrice |
| Il cliente lascia la mancia | `CommercialDocument(tips=[…])` | nessuno: fuori dal corrispettivo |
| Si divide il conto | `split_bill(conto, 3)` | uno scontrino per parte |
| Si restituisce il non goduto | `prorated_credit_note(…)` | nota di credito sulla riga dell'abbonamento |
| Si cambia piano | `change_plan(…)` | nota di credito + fattura |
| La chiusura del registratore | `daily_takings(scontrini).register` | i dati dei corrispettivi giornalieri |

## Le fonti

Ogni regola qui sotto viene da una fonte primaria, letta l'**8 dicembre 2026**:

- **DPR 633/72** su Normattiva, vigente all'8/12/2026 (in vigore fino al 31
  dicembre 2026): art. 6 c.4 (acconto), artt. 6-bis, 6-ter, 6-quater (buoni
  corrispettivo), art. 13 c.1 e c.5-bis (base imponibile), art. 15 (esclusioni),
  art. 26 c.2, c.3, c.9 (variazioni).
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.del.presidente.della.repubblica:1972-10-26;633
- **Testo unico IVA**, D.Lgs. 19 gennaio 2026 n. 10, che si applica dal **1°
  gennaio 2027** (art. 171) e abroga il DPR 633/72: gli stessi testi sono gli
  artt. 12, 13, 14 (buoni), 24 c.4 (acconto), 27 c.1 e c.6 (base imponibile), 29
  (esclusioni), 92 c.2, c.3, c.9 (variazioni). Ogni modulo cita entrambi i numeri.
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2026-01-19;10
- **L. 29 dicembre 2022 n. 197**, art. 1 c.58: la mancia è una somma destinata
  ai lavoratori «a titolo di liberalità». La **Circolare AdE 26/E del 29 agosto
  2023** ne tratta solo le imposte sui redditi: sull'IVA non dice niente.
- **Risoluzione AdE 197/E del 1° agosto 2007**: caparra confirmatoria contro
  acconto.
  https://www.agenziaentrate.gov.it/portale/documents/20143/306379/Risoluzione+n+197+del+1+agosto+2007_ris_197.pdf
- **Agenzia delle Entrate, specifiche dei corrispettivi telematici**: «Allegato
  – Tipi Dati per i Corrispettivi» v7.1 (gennaio 2023), «Specifiche tecniche RT»
  v11.2 (4 marzo 2026, aggiornate il 21 aprile 2026), «Allegato – Layout
  documento commerciale» v5 (21 febbraio 2023), «Variazioni alle ST
  corrispettivi» (4 marzo 2026), XSD `CorrispettiviTypes` v1.0.
  https://www.agenziaentrate.gov.it/portale/schede/comunicazioni/fatture-e-corrispettivi/fatture-e-corrispettivi-st/st-invio-corrispettivi-registratori-telematici-temp

Dove la norma lascia una scelta al contribuente, o non dice niente, la scelta è
un parametro esplicito, senza valore predefinito quando un predefinito
deciderebbe per lui.

## Le note di credito non superano mai la fattura

Fino alla 0.11 la nota per importo diceva «il valore più vicino»: su una fattura
a due aliquote uno storno su quattro usciva di un centesimo diverso, e quando il
centesimo cadeva dalla parte sbagliata sull'ultimo storno la nota superava il
residuo. Chi incorporava il pacchetto lo aggirava ciascuno con una propria
`settle_to`: adesso non serve più.

```python
note = credit_note_for(fattura, number="NC-3", date=oggi, amount="100.00",
                       already_credited=[nc1, nc2])
note.total_document()          # 100.00, sempre: il centesimo va in Arrotondamento

credit_balance(fattura, [nc1, nc2, note])
# CreditBalance(total=…, rates=(RateBalance(10%, taxable, tax, …), …),
#               lines=(LineBalance(0, "Menu", remaining_quantity=2, …), …))
```

Con la storia delle note, la nuova non porta mai la somma oltre la fattura:

- **in soldi** (il totale, che il bollo virtuale non tocca: era dovuto da chi
  emette e non si restituisce; un bollo riaddebitato è una riga e si storna
  come le altre);
- **per aliquota**, sia l'imponibile sia l'imposta;
- **per riga**, nella quantità: la quarta nota «un caffè» su tre caffè è
  rifiutata.

Le note di debito alzano il residuo, per importo. `credit_note_for` senza
importo né righe, dopo storni parziali, storna **il resto**: per righe se tutte
le note precedenti erano per righe, per aliquota altrimenti, ed esattamente il
residuo in soldi.

**L'IVA non si storna mai oltre quella addebitata.** Ogni documento calcola la
sua IVA sul suo imponibile. Tre note da un pezzo su «3 × 10,00 meno 1,00 di
sconto» al 22% hanno imponibili 9,67 + 9,66 + 9,67 = 29,00 e imposte 2,13 × 3 =
6,39, contro i 6,38 della fattura. L'ultima nota allora scende di due centesimi
d'imponibile (uno sconto di riga) finché l'imposta sta nel residuo, e i soldi
restano esatti grazie all'arrotondamento: si restituiscono 35,38 euro, come
diceva la fattura, e si recuperano 6,38 di IVA, non uno di più. Alle aliquote
basse il passo è più lungo (al 4% un centesimo d'imposta vale venticinque
centesimi d'imponibile), ma la regola è la stessa.

Altre cose cambiate:

- la nota **intera** copia anche l'arrotondamento della fattura: quella fatta da
  uno scontrino (`invoice_from_receipt`) porta lì il centesimo della cassa, e la
  nota che non lo copiava restituiva un centesimo in più;
- il tipo predefinito segue la famiglia della fattura: TD08 per una semplificata,
  TD04 altrimenti (passare `document_type` resta possibile);
- `balance_invoice(…, advance_credits=[note])` deduce solo ciò che resta di un
  acconto rimborsato in parte, e non cita quello rimborsato per intero.

Le note passate come storia devono essere note, citare la fattura (numero e
data) e comparire una volta sola: una nota di un'altra fattura abbasserebbe il
residuo di questa, e il rimborso giusto verrebbe rifiutato.

## Rimborsi

```python
plan = plan_refund(fattura, number="NC-4", date=oggi, amount="60",
                   already_refunded=[nc1], method="bank_transfer", paid="300")
plan.document    # la nota di credito (il mezzo non ci va: è uno storno, non un incasso)
plan.method      # PosPaymentMethod.BANK_TRANSFER, per la cassa e la contabilità
refund(scontrino, number="0012-0005", date=oggi, lines={1: 2}, method="cash")
refund(caparra, number="R-1", date=oggi, doubled=True)       # DepositRefund, nessun documento fiscale
```

| Si rimborsa | Documento |
|---|---|
| Fattura, anche d'acconto (TD02/TD03) o semplificata | nota di credito TD04 (TD08) |
| Scontrino | documento commerciale di reso, o di annullo con `void=True` |
| Caparra confirmatoria | nessuno: `DepositRefund`, ricevuta non fiscale |
| Acconto | attraverso il suo documento: la fattura d'acconto o lo scontrino |

I rimborsi ripetuti non superano mai la vendita (residuo per la fattura, quantità
per lo scontrino) né, con `paid=`, ciò che il cliente ha davvero versato. Uno
scontrino già reso in parte non si annulla: si rende il resto.

## Caparra e acconto

La Risoluzione 197/E del 2007 distingue due cose che al banco hanno la stessa
forma:

- la **caparra confirmatoria** (art. 1385 c.c.) garantisce il contratto e ha
  funzione risarcitoria: «non costituisce il corrispettivo di una prestazione di
  servizi o di una cessione di beni» ed è **fuori campo IVA**. Con il contratto
  definitivo è imputata al prezzo e diventa base imponibile;
- l'**acconto** è il prezzo pagato prima: l'operazione si considera effettuata
  per quell'importo alla data del pagamento (art. 6 c.4), con l'IVA;
- la caparra che le parti dichiarano **anche** acconto è tassata al pagamento.

Nel dubbio la somma è un acconto (la Risoluzione cita Cass. 3833/1977): per
questo `Deposit` non ha un tipo predefinito.

```python
caparra = Deposit("C-1", oggi, "300", DepositKind.CONFIRMATORY, method="card",
                  refers_to="Cenone 31/12")
collect_deposit(caparra, sale=preconto, number="…")    # None: nessun documento fiscale
deposit_lines(caparra)                                   # la ricevuta, «non valido ai fini fiscali»
saldo = CommercialDocument(…, payments=[deposit_payment(caparra), ReceiptPayment("card", resto)])

acconto = Deposit("A-1", oggi, "250", DepositKind.ADVANCE, method="card")
scontrino = collect_deposit(acconto, sale=preconto, number="0001-0002")   # con l'IVA, per aliquota
saldo = balance_receipt(preconto, [scontrino], number="0001-0050", date=evento)
fattura = collect_deposit(acconto, sale=preventivo, number="40/2026")      # TD02 a un'azienda
```

| | Incasso | Saldo | Disdetta, somma trattenuta | Restituzione |
|---|---|---|---|---|
| Caparra confirmatoria | nessun documento | prezzo intero con IVA; la caparra è un pagamento | fuori campo, nessun documento | `DepositRefund`, anche al doppio |
| Acconto | TD02 o scontrino, con IVA | `balance_invoice` / `balance_receipt` deducono l'acconto | **scelta esplicita** (sotto) | nota di credito o reso dell'acconto |

**Acconto trattenuto.** La Risoluzione parla della caparra; per un anticipo del
prezzo già tassato la legge non dice se trattenerlo lo trasformi in penale. Il
pacchetto chiede la scelta: `forfeit_deposit(…, treatment="keep_taxed")` lo
lascia corrispettivo, nessun documento; `treatment="penalty"` storna l'acconto
(art. 26 c.2: l'operazione è venuta meno) con una nota di credito o un reso
**senza pagamenti**, e la somma resta come penale, fuori dalla base imponibile
(art. 15 c.1 n.1). Da decidere con il commercialista.

## Buoni corrispettivo

```python
voucher_kind([(10, None)])                   # MONOUSO: una sola disciplina IVA nota
voucher_kind([(10, None), (22, None)])       # MULTIUSO

cena = Voucher("GC-1", VoucherKind.SINGLE_PURPOSE, "50", oggi, vat_rate=10,
               expires_on=date(2027, 12, 31))
sell_voucher(cena, number="0001-0001", date=oggi, payments=[...])   # scontrino al 10%, adesso
redeem_voucher(cena, "20", on=riscatto)                             # tranche SINGLE_PURPOSE_VOUCHER

carta = Voucher("MP-1", VoucherKind.MULTI_PURPOSE, "100", oggi)
sell_voucher(carta, number="…", date=oggi)                          # None: non è un'operazione
redeem_voucher(carta, "40")                                         # tranche MULTI_PURPOSE_VOUCHER
```

- **Monouso** (art. 6-ter): l'IVA si applica quando si vende il buono, all'aliquota
  di ciò che compra. Al riscatto non si tassa di nuovo: sul registratore la parte
  pagata col buono va nei **beni in sospeso** (Tipi dati 7.1, campo 4.1.9).
  `voucher_invoice` fattura i buoni a un'azienda che li compra.
- **Multiuso** (art. 6-quater): venderlo non è un'operazione, nessun documento.
  L'IVA si applica al riscatto, sulla vendita intera: sul registratore il buono è
  uno **sconto a pagare** (campo 4.2.4), che non tocca l'imponibile.
- Un buono non paga mai più del suo valore (`already_redeemed`, `voucher_balance`).
- Un buono multiuso venduto sotto il valore (50 venduto a 45): la base imponibile
  al riscatto è il corrispettivo pagato (art. 13 c.5-bis), mentre il registratore
  mette il buono nello sconto a pagare senza toccare l'imponibile. `Voucher.check()`
  lo segnala; come documentare la differenza resta al commercialista.
- **Scaduto e mai usato**: per il monouso l'IVA è stata applicata alla vendita e la
  norma non la fa tornare indietro; per il multiuso non è mai nata. La norma non
  dice altro, il pacchetto non emette niente e `Voucher.check(oggi)` lo segnala.

## Buoni pasto

Non sono buoni che il ristorante emette: li riceve, e li fattura alla società
emettitrice. Le specifiche RT v11.2 dicono come vanno sullo scontrino:

- è un corrispettivo **non riscosso**, con un'IVA «puramente figurativa»
  all'aliquota della somministrazione (§2.1);
- con l'**opzione per i buoni pasto** del registratore (§2.7.1) i buoni si accettano
  solo su operazioni al 10% e il loro valore netto va nel `NonRiscossoServizi` del
  10%, con `RifNormativo` «TICKET»;
- i totali trasmettono `PagatoTicket` e `NumeroTicket` (Tipi dati 4.2.5).

```python
ReceiptPayment("meal_voucher", "16.00", count=2)        # quanti buoni: NumeroTicket
daily_takings(scontrini, meal_voucher_option=True)        # come il registratore con l'opzione
meal_voucher_invoice(scontrini_del_mese, seller=locale, issuer=edenred,
                     number="70/2026", date=fine_mese, meal_voucher_option=True)
```

La fattura alla società emettitrice ha una riga per scontrino (e per aliquota)
che **cita il documento commerciale**, il valore facciale **scorporato**
all'aliquota a cui lo scontrino ha attribuito il buono (letta dagli scontrini,
non presunta) e il totale uguale alla somma dei valori facciali, al centesimo.
Il collegamento è ciò che impedisce allo stesso incasso di risultare due volte.
Gli scontrini annullati non si fatturano. La commissione che l'emettitrice
trattiene è una fattura sua, e non è qui.

## Mance

```python
CommercialDocument(…, payments=[ReceiptPayment("card", "55.00")],
                   tips=[ReceiptPayment("card", "5.00")])
```

La base imponibile è ciò che è **dovuto secondo il contratto** (art. 13 c.1 DPR
633/72) e la legge chiama la mancia una **liberalità** destinata ai lavoratori
(L. 197/2022, art. 1 c.58): la mancia volontaria sta fuori dal totale, dall'imponibile
e dall'IVA dello scontrino e della fattura, e fuori dai dati del registratore. Ma
**sono soldi entrati**: `daily_takings` le somma al loro mezzo di pagamento (la
carta ha addebitato 60,00) e le riporta in `Takings.tips`, così il cassetto e
l'estratto del POS tornano. Un coperto o un «servizio» che il cliente **deve**
pagare non è una mancia: è una riga, con la sua IVA. Lo scontrino stampa la
mancia sotto i pagamenti, fuori dal totale.

## Conto diviso

```python
split_bill(conto, 3)                                   # alla romana
split_bill(conto, 3, remainder="first")                # il centesimo alla prima parte
split_bill(conto, [SplitPart(items={0: 1, 1: 1}),      # i suoi piatti
                   SplitPart(items={0: "0.5"}),        # mezza pizza
                   SplitPart(amount="20"),             # un importo
                   SplitPart(), SplitPart()])          # il resto, in parti uguali
parte.to_receipt(number=…, date=…, template=conto, payments=[...])
split.payments(["card", "cash", "card"])               # oppure: uno scontrino, più tranche
```

- la somma delle parti è il conto **aliquota per aliquota**, al centesimo;
- ogni parte è uno scontrino che quadra con il **suo** scorporo;
- i centesimi della divisione in parti uguali vanno alla prima o all'ultima di
  chi divide il resto (`remainder`, `BillSplit.remainder_share`);
- le IVA delle parti, sommate, possono scostarsi di un centesimo da quella del
  conto intero: ai corrispettivi va la somma degli scontrini emessi, e
  `BillSplit.tax_drift` dice di quanto, invece di lasciarlo scoprire alla chiusura.

Un piatto assegnato oltre la quantità ordinata, importi che superano il conto o
un resto che nessuno paga sono rifiutati: un centesimo non si perde.

## Abbonamenti e pacchetti

```python
billing_period(date(2026, 1, 15))          # (15/01, 14/02)
DayCount()                                 # giorni di calendario, estremi inclusi
prorated_credit_note(fattura, line=0, from_day=date(2026, 11, 16),
                     number="NC-5", date=oggi, already_credited=[...])
change_plan(fattura, line=0, change_on=date(2026, 11, 16), new_line=premium,
            credit_number="NC-6", invoice_number="FT-7", date=oggi)
suspend(inizio, fine, dal, al)             # Suspension(days, period_end): si allunga il periodo
unused_entries_credit_note(fattura, line=0, used=4, entries=10, number=…, date=…)
```

Il rimborso pro rata è una **quantità frazionaria della stessa riga** (otto
decimali, troncati: una quantità arrotondata per eccesso storna un centesimo di
troppo), con le date del periodo restituito in `DataInizioPeriodo` /
`DataFinePeriodo`: il residuo della riga la conta, e due rimborsi non superano
mai l'abbonamento. Per i contratti a esecuzione periodica risolti per
inadempimento la variazione non si estende alle prestazioni già eseguite da
entrambe le parti (art. 26 c.9): si storna la parte non goduta, ed è ciò che
questa funzione fa. Se il contratto fissa il rimborso in euro, `amount=` fa dire
alla nota quella cifra (scarto massimo cinque centesimi, in arrotondamento).

**Il conto dei giorni è dichiarato.** La legge non lo fissa: lo fa il contratto
col socio. `DayCount(include_start, include_end)` lo rende esplicito; il
predefinito conta i giorni di calendario con gli estremi, come si legge un
abbonamento «dal 1° al 30 novembre».

## Gli incassi di giornata come li vede il registratore

`daily_takings(…).register` riepiloga gli stessi scontrini nei campi dei
corrispettivi giornalieri («Tipi Dati per i Corrispettivi» 7.1):

| Tranche (`PosPaymentMethod`) | Campo | Effetto sull'imponibile del giorno |
|---|---|---|
| `CASH` | `PagatoContanti` (meno il resto) | nessuno |
| `CARD`, `DIRECT_DEBIT`, `PAGOPA`, `BANK_TRANSFER` | `PagatoElettronico` | nessuno |
| `MEAL_VOUCHER` | `PagatoTicket`, `NumeroTicket` | con l'opzione: escono dal 10% (`NonRiscossoServizi`, «TICKET») |
| `NOT_COLLECTED` (beni consegnati) | nessuno: resta in `ImportoParziale` | restano (campo 4.1.6) |
| `NOT_COLLECTED_SERVICES` | `NonRiscossoServizi` | escono |
| `NOT_COLLECTED_INVOICED` | `NonRiscossoFatture` | escono: l'IVA la porta la fattura |
| `GIFT` (omaggio) | `NonRiscossoOmaggio` | **restano**: l'omaggio si tassa |
| `DISCOUNT_AT_PAYMENT`, `MULTI_PURPOSE_VOUCHER` | `ScontoApagare` | nessuno: il corrispettivo resta intero |
| `SINGLE_PURPOSE_VOUCHER`, `ADVANCE_PAID` | `BeniInSospeso` | escono: già tassati |
| `CHEQUE`, `BANKERS_DRAFT` | nessuno nel file XML (il documento di chiusura stampa «Totale Assegni») | nessuno |

Gli importi per aliquota sono al netto dell'IVA, come il tracciato li vuole;
`Imposta` è calcolata su `ImportoParziale`, come dice il campo 4.1.1.2, e può
scostarsi di qualche centesimo dalla somma degli scorpori stampati
(`Takings.vat`). Una tranche che non dice a quale aliquota appartiene
(`ReceiptPayment(vat_rate=…)`) è ripartita sulle aliquote dello scontrino in
proporzione, al centesimo. `Takings.collected` e `Takings.uncollected` separano i
soldi del giorno da ciò che ha chiuso il conto senza un incasso.

## Cosa non c'è

- **`TotaleDaFattureRT` e `NonRiscossoDCRaSSN`**: il pacchetto non emette fatture
  dal registratore né distinte per il SSN, quindi sono sempre zero.
- **I rimborsi nei totali del tracciato**: come il registratore conti i soldi
  restituiti con un reso le specifiche non lo dicono; i rimborsi stanno in
  `Takings.payments`.
- **L'arrotondamento dei pagamenti in contanti** (art. 13-quater DL 50/2017, che il
  Layout v5 stampa come «Sconto a pagare»): resta al registratore.
- **La caparra penitenziale** (art. 1386 c.c.), i **servizi di distribuzione** dei
  buoni multiuso fra intermediari (art. 6-quater c.4), la **commissione**
  dell'emettitrice dei buoni pasto.
- **I termini dell'art. 26** (un anno per il sopravvenuto accordo): sono i rilievi
  di `einvoice.variations`, sul motivo della nota.
