# Registri IVA e liquidazione periodica

Il pacchetto produceva le fatture, i corrispettivi e sapeva rileggere le fatture
ricevute, ma non sapeva dire **quanta IVA si deve versare**. `einvoice.vat_ledger`
fa i conti che un'attività fa coi suoi documenti:

| Domanda | Funzione | Risultato |
|---|---|---|
| Che cosa va nei registri? | `build_ledger(issued=…, received=…, takings=…)` | `VatLedger`: vendite, corrispettivi, acquisti e i movimenti IVA |
| Quanto si versa questo mese (o trimestre)? | `settle(ledger, periodo, …)` | `VatSettlement` nei righi VP2…VP14 della LIPE |
| E per tutto l'anno, coi riporti? | `settle_year(ledger, anno, Frequency.…)` | dodici (o quattro) liquidazioni in catena |
| Quanto è l'acconto di dicembre? | `december_advance(…)`, `analytical_advance(ledger, …)` | `VatAdvance` con metodo e importo |
| I corrispettivi del giorno, al netto di resi e fatture? | `takings_days(scontrini, invoiced=[…])` | `TakingsDay` per giorno e aliquota |

Lo scadenzario, gli incassi e gli interessi di mora stanno in
[PAYMENTS.md](PAYMENTS.md).

## Un documento non è un movimento

Il registro dice **che cosa** è stato emesso o ricevuto. La liquidazione chiede
**quando** ogni euro di imposta conta. Le due date divergono per costruzione:

- una fattura in **IVA per cassa** sta nel registro di marzo, e la sua imposta
  arriva quando il cliente paga, in proporzione, o dopo un anno;
- una fattura in **scissione dei pagamenti** sta nel registro con la sua IVA,
  ma quell'IVA non arriva mai nella liquidazione del fornitore: la versa il
  cliente pubblico;
- un'**integrazione** TD16-TD19 sta in due registri e pesa sia a debito sia a
  credito;
- un acquisto **ricevuto entro il 15** del mese dopo si detrae nel mese
  dell'operazione, anche se arriva nel registro dopo.

Per questo `build_ledger` produce due cose: le righe dei registri
(`RegisterEntry`, quello che si stampa) e i movimenti (`VatMovement`, ognuno
con la sua data e il rigo della LIPE in cui finisce). `settle` somma solo i
movimenti del periodo. Chi vuole sapere perché un importo è finito in aprile
lo legge nel movimento: `reason` dice «incasso», «decorso un anno»,
«integrazione».

```python
from datetime import date
from einvoice import (Frequency, Purchase, Sale, Collection, VatPeriod,
                      build_ledger, settle, settle_year, takings_days)

ledger = build_ledger(
    issued=[fattura_1, nota_di_credito,
            Sale(fattura_per_cassa, collections=[Collection(date(2026, 3, 20), 610)])],
    received=[Purchase(noleggio_auto, received=date(2026, 3, 5), deductible_percent=40)],
    takings=takings_days(scontrini, invoiced=[scontrino_poi_fatturato]),
    cash_accounting=True,                       # opzione IVA per cassa
)
t1 = settle(ledger, VatPeriod.quarter(2026, 1), prior_year_credit=50)
t1.lipe()          # {"VP1": …, "VP2": "4650.00", …, "VP14": {"debit": "243.41", …}}
t1.payable         # 243.41, entro il 16 maggio
```

## I tre registri

**Il protocollo.** Il numero progressivo riparte ogni anno e segue i documenti
passati alla funzione. Chi stampa un mese per volta dice da che numero si continua:

```python
novembre = build_ledger(issued=fatture_di_novembre, received=acquisti_di_novembre,
                        first_protocol={Register.SALES: 213, Register.PURCHASES: 98})
novembre.sales[-1].protocol + 1      # da qui parte dicembre: salvarlo con la stampa
```

`Sale(…, protocol=…)` e `Purchase(…, protocol=…)` tengono invece il numero che la
fattura ha già. I corrispettivi di due anni passati insieme continuano la numerazione:
si passa un anno per volta.

**Fatture emesse** (art. 23 DPR 633/72; dal 2027 art. 86 del testo unico).
Fatture, parcelle, acconti, differite, autoconsumo, e le **note di credito con
importi negativi**: è l'«annotazione in rettifica» nel registro delle vendite
che la circolare 15/E del 2015 descrive, e che riduce operazioni attive e IVA
esigibile del periodo della nota. Le note di debito sommano. Ogni riga porta
numero, data, cliente, imponibile e imposta per aliquota, natura e riferimento
normativo per ciò che non ha imposta. L'annotazione è riferita al **mese di
effettuazione**: per una fattura differita TD24 è il mese dei DDT, che il
pacchetto legge dai riferimenti (`Sale(operation_date=…)` lo cambia).

**Corrispettivi** (art. 24; dal 2027 art. 87). Il lordo di ogni giorno per
aliquota, al netto di resi e annulli. Con il registratore telematico la
trasmissione **sostituisce** l'annotazione (art. 2 c.1 D.Lgs. 127/2015; dal 2027
art. 82 c.1 del testo unico), ma la liquidazione resta fatta su quei numeri: il
registro qui è il riepilogo su cui si calcola. La trasmissione ha un termine di
dodici giorni dall'operazione (`takings_transmission_deadline`). Se una vendita battuta allo scontrino viene poi fatturata, il suo
lordo **si toglie dal giorno** e l'incasso entra con la fattura: «l'ammontare
dei corrispettivi oggetto di fatturazione andrà scorporato dal totale dei
corrispettivi giornalieri» (FAQ n. 45 dell'Agenzia sulla fatturazione
elettronica; risposta n. 7 del 2019). `takings_days(…, invoiced=[…])` lo fa, e
`build_ledger` segnala (`ledger_receipt_counted_twice`) una fattura che cita uno
scontrino ancora presente nei corrispettivi di quel giorno, sia nella causale
(come la scrive `link_receipt`) sia in `AltriDatiGestionali` con TipoDato
«N.DOC.COMM», identificativo, progressivo e data, che è la forma chiesta dalla
stessa FAQ. Chi ha già la
chiusura del giorno da `daily_takings` la passa così com'è:
`TakingsDay.from_takings(giorno, daily_takings(scontrini), invoiced=[…])`; le
mance restano fuori, come nel corrispettivo. Chi ha solo i totali del
registratore costruisce `TakingsDay(giorno, {(aliquota, natura): lordo})`.

**Acquisti** (art. 25; dal 2027 art. 88). Le fatture ricevute, lette con
`parse_invoice`, con la data di ricezione e quanto se ne detrae:

```python
Purchase(fattura, received=date(2026, 4, 10))                      # detraibile al 100%
Purchase(auto, received=…, deductible_percent=40)                 # art. 19-bis1
Purchase(mista, received=…, line_deductible={2: 0, 3: 50})         # riga per riga
Purchase(fattura, received=…, deduct_on=date(2026, 9, 30))        # detrazione rinviata
Purchase(fattura, received=…, operation_date=date(2026, 9, 28))   # operazione prima della data in fattura
```

Con percentuali diverse per riga, imponibile e imposta di ogni aliquota si
dividono fra le percentuali in proporzione ai totali di riga, al centesimo:
l'imposta in fattura esiste per aliquota, non per riga.

## Quando l'imposta conta

| `EsigibilitaIVA` | `Chargeability` | Debito (VP4) | Fonte |
|---|---|---|---|
| I | `IMMEDIATE` | nel periodo dell'operazione | art. 6 c.5 DPR 633/72 |
| D, con `cash_accounting=True` | `CASH_ACCOUNTING` | all'incasso, in proporzione; il resto dopo un anno | art. 32-bis DL 83/2012 |
| D, senza l'opzione | `DEFERRED` | all'incasso, senza limite di tempo | art. 6 c.5 secondo periodo |
| S | `SPLIT_PAYMENT` | mai: la versa il cliente | art. 17-ter; art. 2 c.2 DM 23/01/2015 |
| TD16-TD19 | `REVERSE_CHARGE` | sì, e la stessa imposta a credito | art. 17 c.5; art. 47 DL 331/1993 |

**IVA per cassa.** «In caso di incasso parziale … versare la relativa imposta
in proporzione al rapporto tra la somma incassata e il corrispettivo totale»
(pieghevole dell'Agenzia sul regime): il rapporto si misura su ciò che il
cliente deve (`amount_due`, al netto della ritenuta), quindi un saldo completo
rende esigibile tutta l'imposta. Il limite di un anno decorre dall'operazione
e scade nello stesso giorno dell'anno dopo (art. 2963 c.c., calendario comune;
il 29 febbraio diventa il 28); non vale se il cliente è entrato in una
procedura concorsuale prima (`Sale(no_time_limit=True)`). L'IVA per cassa vale
solo verso chi agisce nell'esercizio d'impresa: una fattura per cassa a un
consumatore è segnalata (`ledger_cash_accounting_consumer`).

Chi è in IVA per cassa **detrae quando paga** (art. 32-bis c.1, secondo
periodo): `Purchase(payments=[…])`, in proporzione, e comunque dopo un anno.
Chi **compra** da un fornitore per cassa detrae invece all'operazione («in ogni
caso, il diritto alla detrazione … in capo al cessionario … sorge al momento di
effettuazione dell'operazione»): una fattura ricevuta con D è letta così, con un
rilievo (`ledger_deferred_purchase`) perché la D dell'art. 6 c.5 (per esempio un
autotrasportatore) aspetta invece il pagamento, e lì serve `deduct_on`.

**Note di variazione su fatture per cassa.** Una nota che cita una fattura ad
esigibilità differita entra nella sua **posizione**: imposta e dovuto si
sommano col segno, e a ogni evento (incasso, nota, scadenza dell'anno)
l'imposta esigibile in totale è quella della posizione per la quota incassata.
Il movimento è la differenza con ciò che era già esigibile: niente si corregge
all'indietro. Questa è **una scelta del pacchetto**, non una regola trovata
scritta: è segnalata con `ledger_deferred_notes_netted` e va confermata col
consulente. Una nota di credito differita senza la sua fattura fra i documenti
è stornata subito, con `ledger_deferred_note_unlinked`.

**Scissione dei pagamenti.** «I soggetti passivi … operano la registrazione
delle fatture emesse … senza computare l'imposta ivi indicata nella liquidazione
periodica» (art. 2 c.2 DM 23/01/2015, citato dalla circolare 15/E del
13/04/2015). La riga c'è, con l'imposta, `in_settlement=False`; l'imponibile
conta fra le operazioni attive (VP2). Le note di credito su quelle fatture
seguono la stessa strada: rettifica nel registro, nessun effetto sulla
liquidazione (stessa circolare). Una fattura **ricevuta** in scissione non si
detrae (`ledger_split_payment_purchase`): l'IVA la versa all'Erario il
cessionario pubblico, che non è chi usa questo pacchetto.

**Integrazioni e autofatture TD16-TD19.** La fattura integrata va «annotata nel
registro di cui agli articoli 23 o 24 … con riferimento al relativo mese; lo
stesso documento, ai fini della detrazione, è annotato anche nel registro di
cui all'articolo 25» (art. 17 c.5 DPR 633/72; per gli acquisti intracomunitari
art. 47 c.1 DL 331/1993). Nel registro delle vendite la controparte è il
fornitore (art. 23 c.2). Nella LIPE l'imposta sta in VP4 e, detraibile, in VP5
(istruzioni, «ATTENZIONE» sotto VP3); l'imponibile è un acquisto (VP3), non
un'operazione attiva. Si può passare l'integrazione fra le emesse, fra le
ricevute o in tutte e due (SdI la consegna anche a chi la emette): conta una
volta. La fattura del fornitore in inversione contabile che l'integrazione cita
resta nel registro ma non pesa due volte negli acquisti; se l'integrazione
manca, `ledger_reverse_charge_not_integrated` lo dice.

**Tipi che il pacchetto non sa collocare.** TD20 e TD21 (imposta versata con
F24 a parte), TD22 e TD23 (depositi IVA), TD28 (San Marino) e TD29 (una
comunicazione, non una fattura) restano fuori con `ledger_type_not_modelled`:
meglio un buco dichiarato che un numero sbagliato in una dichiarazione. Una
TD25 è contata alla data del documento con `ledger_td25_month`: la sua imposta
è esigibile nel mese dopo la cessione (art. 6 c.5), che il documento non dice.

**Documenti passati due volte.** La stessa fattura due volte fra gli emessi, o due
volte fra i ricevuti (arrivata da due canali, per esempio), raddoppia l'imposta:
`ledger_duplicate_document` dice quale. Il confronto è su tipo, numero, data e
cedente; i registri non vengono corretti da soli.

## Quando si detrae un acquisto

«Entro il medesimo termine … può essere esercitato il diritto alla detrazione
dell'imposta relativa ai documenti di acquisto ricevuti e annotati entro il 15
del mese successivo a quello di effettuazione dell'operazione, fatta eccezione
per i documenti di acquisto relativi ad operazioni effettuate nell'anno
precedente» (art. 1 c.1 DPR 100/1998). Vale anche per chi liquida a trimestre
(circolare 14/E del 17/06/2019, § 3.4). Il pacchetto prende **il periodo più vicino
che la legge consente**:

- fattura del 20 marzo ricevuta il 10 aprile → detrazione in marzo;
- ricevuta il 16 aprile → in aprile;
- differita del 10 novembre per consegne di ottobre, ricevuta il 12 e annotata il 14
  → in ottobre;
- fattura del 20 dicembre ricevuta il 10 gennaio → in gennaio, mai a dicembre;
- differita del 10 gennaio per consegne di dicembre → in gennaio.

Conta il giorno dell'**operazione**, che non è sempre la data della fattura. Per una
differita TD24 è quello delle consegne, e il pacchetto lo legge dai DDT citati nel file;
negli altri casi lo dice `Purchase(operation_date=…)`.

Una `deduct_on` prima dell'operazione, o nell'anno prima di quello in cui il documento è
arrivato, è un `ValidationError`. Una detrazione portata a un periodo prima
dell'annotazione senza le condizioni di legge è segnalata nella liquidazione
(`settlement_early_deduction`): lì si sa se si liquida a mese o a trimestre.

Quando la detrazione torna al mese dell'operazione, anche l'imponibile (VP3) è
riferito a quel mese, come l'annotazione. Il diritto si può esercitare più
tardi, «al più tardi con la dichiarazione relativa al secondo anno successivo»
(art. 19 c.1 DPR 633/72): è una scelta, e `deduct_on` la esprime. Una nota di
credito ricevuta riduce gli acquisti dal giorno in cui è annotata.

## La liquidazione e i righi della LIPE

Gli importi seguono le istruzioni della comunicazione delle liquidazioni
periodiche (modello in vigore, «IVA period_2024»): **in centesimi**, arrotondati
al secondo decimale per eccesso dal 5.

| Rigo | Che cosa | Da dove |
|---|---|---|
| VP2 | operazioni attive, imponibile | vendite del periodo (con quelle differite e in scissione), più i corrispettivi scorporati; non gli esclusi art. 15 (N1) e i non soggetti «altri casi» (N2.2) |
| VP3 | operazioni passive, imponibile | acquisti annotati nel periodo, anche indetraibili; non le somme N1 |
| VP4 | IVA esigibile | movimenti a debito del periodo, più l'imposta dei corrispettivi |
| VP5 | IVA detratta | movimenti a credito del periodo |
| VP6 | dovuta o a credito | VP4 − VP5 |
| VP7 | debito precedente fino a 100 euro | dal periodo prima (`previous=`) |
| VP8 | credito del periodo precedente | dal periodo prima, **solo nello stesso anno** |
| VP9 | credito dell'anno precedente usato | `prior_year_credit=`, scelta del contribuente |
| VP10, VP11 | versamenti auto UE, crediti d'imposta | dal chiamante |
| VP12 | interessi trimestrali | 1% del saldo del trimestre |
| VP13 | acconto | `advance=`, solo dicembre o quarto trimestre |
| VP14 | da versare o a credito | `(VP6c1 + VP7 + VP12) − (VP6c2 + VP8 + VP9 + VP10 + VP11 + VP13)` |

Su VP2: le istruzioni vogliono le operazioni «rilevanti agli effetti dell'IVA
(imponibili, non imponibili, esenti, ecc.)» e nominano **anche** le non soggette
per territorialità con fattura obbligatoria (N2.1) e quelle in cui l'imposta la
deve il cessionario (N6). Gli esclusi dalla base imponibile (art. 15, N1) e i
non soggetti «altri casi» (N2.2) non sono operazioni rilevanti, e il pacchetto li
lascia fuori: è la sua lettura, dichiarata qui.

**I corrispettivi si scorporano sul totale del periodo**, per aliquota, non
giorno per giorno: «quota imponibile ottenuta dividendo i corrispettivi stessi
per 122 …, moltiplicando il quoziente per cento ed arrotondando il prodotto … al
centesimo», con l'imposta «calcolata su» quella quota (art. 27 DPR 633/72; dal
2027 art. 109 c.2). `scorporo(lordo, aliquota)` lo fa così: su 100,01 euro al 22%
l'imponibile è 81,98 e l'imposta 18,04 (81,98 × 22%), non 18,03 (lordo meno
imponibile). Tre giorni da 100,01 euro fanno 54,10 di imposta sul mese e 54,12
sommando i giorni: il registro mostra lo scorporo del giorno, la liquidazione
usa quello del mese.

### Fino a 100 euro non si versa

«Se l'importo dovuto non supera il limite di euro 100, il versamento è
effettuato insieme a quello relativo al mese successivo e comunque entro il 16
dicembre dello stesso anno» (art. 1 c.4 DPR 100/1998, così dall'art. 9 D.Lgs.
1/2024, per le liquidazioni dal 2024: prima la soglia era 25,82 euro). Per i
trimestrali «comunque entro il 16 novembre» (art. 7 c.1 lett. a DPR 542/1999). La
circolare 9/E del 2 maggio 2024 lo spiega con un esempio: 60, 10, 20 e 40 euro
da gennaio ad aprile si versano tutti il 16 maggio.

Quindi:

```python
gen, feb, mar, *_ = settle_year(ledger, 2026)
gen.payable, gen.carried_debit    # 0.00, 55.00
feb.vp7, feb.carried_debit         # 55.00, 99.00
mar.payable                        # 101.20: superata la soglia, si versa tutto
```

Novembre (scadenza 16 dicembre) e dicembre (16 gennaio) si versano **sempre**;
per i trimestrali il terzo trimestre (16 novembre) e il quarto (col saldo
annuale). Il debito che passa porta con sé i suoi interessi trimestrali.

### Trimestrali

L'opzione per la liquidazione trimestrale (art. 7 DPR 542/1999) costa l'**1%**
di interessi sulle somme da versare (c.3). Il pacchetto lo calcola sul saldo del
trimestre al netto dei crediti (VP6 − VP8 − VP9 − VP10 − VP11), come dicono le
istruzioni di VP12: «calcolati sugli importi da versare … relativamente alla
liquidazione del trimestre». Il debito riportato da un trimestre prima (VP7) ha
già pagato i suoi e non li ripaga.

Il **quarto trimestre** si versa col saldo della dichiarazione annuale, entro il
16 marzo (art. 7 c.1 lett. b); nella LIPE il trimestre è «5» e non si compilano
VP11, VP12 e VP14 (istruzioni, «Contribuenti con liquidazioni trimestrali»).
`settle` lo sa (`with_annual_return`) e calcola comunque l'importo con l'1%; la
dichiarazione annuale resta il conto che vale.

Chi liquida a trimestre **per legge** (art. 74 c.4 DPR 633/72: autotrasportatori,
distributori di carburante…) non paga gli interessi e versa il quarto trimestre
entro il 16 febbraio; lo stesso vale per le associazioni sportive in regime L.
398/1991 (art. 9 c.3 DPR 544/1999, richiamato nell'appendice delle istruzioni IVA
2026). `quarterly_interest=0` e `q4_with_annual_return=False`.

Chi può scegliere il trimestre lo decide il volume d'affari (art. 7 DPR 542/1999,
con i limiti della contabilità semplificata richiamati dall'art. 14 c.11 L.
183/2011): il pacchetto non lo giudica, `Frequency` è un parametro.

### Le scadenze

`period.payment_due()` dà la scadenza **nominale**: il 16 del mese dopo, il 16
del secondo mese dopo il trimestre, il 16 marzo per il quarto (16 febbraio per i
trimestrali per legge). Un termine di sabato o festivo slitta al primo giorno
lavorativo (art. 18 c.1 D.Lgs. 241/1997; dal 2027 art. 8 c.1 D.Lgs. 33/2025), e
quelli dall'1 al 20 agosto vanno al 20 senza maggiorazioni (art. 37 c.11-bis DL
223/2006, richiamato dalla circolare 9/E del 2024, nota 21; dal 2027 art. 11 D.Lgs.
33/2025). Il calendario dei festivi lo conosce chi incorpora il pacchetto.

La **comunicazione LIPE** si presenta entro l'ultimo giorno del secondo mese dopo ogni
trimestre. Fanno eccezione il secondo trimestre, entro il 30 settembre, e il quarto,
che si può comunicare con la dichiarazione annuale se la si presenta entro febbraio
(art. 21-bis DL 78/2010; dal 2027 art. 51 D.Lgs. 141/2026). Se il termine cade di sabato
o in un festivo passa al primo giorno feriale dopo (istruzioni del modello).

## L'acconto di dicembre

Entro il **27 dicembre** (art. 6 c.2 L. 405/1990; dal 2027 art. 111 D.Lgs.
10/2026). Il metodo lo sceglie il contribuente, e il codice è quello della
casella «Metodo» di VP13:

| Metodo | Codice | Base | Misura |
|---|---|---|---|
| storico | 1 | versamento di dicembre (o del saldo annuale per i trimestrali) dell'anno prima | 88% |
| previsionale | 2 | versamento previsto per dicembre | 88% |
| analitico | 3 | IVA delle operazioni dall'1 al 20 dicembre (dal 1° ottobre per i trimestrali) | 100% |
| settori speciali | 4 | media dei versamenti trimestrali dell'anno | 97% |

L'88% viene dall'art. 15 c.1 DL 155/1993 («del 65 e 70 per cento è unificata ed
elevata all'88 per cento»); il metodo analitico dall'art. 6 c.3-bis; il 97%
dall'art. 1 c.471 L. 311/2004. **Sotto 103,29 euro l'acconto non si versa**
(art. 6 c.4, «lire 200.000»; istruzioni di VP13).

```python
base = historical_advance_base(dicembre_2025)        # VP14 + VP13 di allora
acconto = december_advance(2026, AdvanceMethod.HISTORICAL, base)
acconto.amount, acconto.due_date                       # 264.00, 2026-12-27
dicembre = settle(ledger, VatPeriod.month(2026, 12), previous=novembre, advance=acconto)

analitico = analytical_advance(ledger, 2026)           # dai registri, al 100%
```

La base storica è il versamento di dicembre **prima** di togliere l'acconto di
allora: l'acconto è un anticipo di quel versamento, non una sua riduzione. Con
un cambio di cadenza fra un anno e l'altro la base è un'altra (art. 6 c.3: un
terzo del saldo annuale, o i versamenti degli ultimi tre mesi), e la passa il
chiamante. Il metodo analitico conta le operazioni annotate o da annotare nella
finestra: quelle effettuate dal 1° novembre e non ancora fatturate vanno
aggiunte fra le emesse.

## Credito e debito da un anno all'altro

Il credito passa da un periodo al successivo **nello stesso anno** (VP8: «dalla
liquidazione precedente dello stesso anno solare»). Quello di dicembre o del
quarto trimestre va alla dichiarazione annuale (`annual_credit`); l'anno dopo se
ne usa quanto si vuole come VP9 (`prior_year_credit`), nei limiti delle
compensazioni che il pacchetto non conosce.

## Cosa resta fuori, e perché

- **Pro rata, rettifiche della detrazione, regimi speciali** (agricoltura,
  margine, agenzie di viaggio, forfait L. 398/1991): cambiano il calcolo di VP4 e
  VP5 con regole che stanno nella dichiarazione annuale. Una percentuale di
  detraibilità fissa si passa con `deductible_percent`; il resto no.
- **Liquidazione IVA di gruppo e contabilità separate.**
- **Il file telematico della LIPE.** `lipe()` dà i righi del quadro VP coi loro
  importi; il tracciato XML della comunicazione e il frontespizio non sono qui.
- **La dichiarazione annuale.**

## Dal 2027: i testi unici

Dal **1° gennaio 2027** le regole usate qui cambiano numero, non contenuto.

| Regola | Fino al 2026 | Dal 2027 |
|---|---|---|
| Effettuazione ed esigibilità | art. 6 DPR 633/72 | art. 24 D.Lgs. 10/2026 |
| Detrazione | art. 19 DPR 633/72 | art. 56 D.Lgs. 10/2026 |
| Detraibilità limitata (auto, telefoni…) | art. 19-bis1 DPR 633/72 | art. 58 D.Lgs. 10/2026 |
| Inversione contabile | art. 17 DPR 633/72 | art. 64 D.Lgs. 10/2026 |
| Scissione dei pagamenti | art. 17-ter DPR 633/72 | art. 65 D.Lgs. 10/2026 |
| Corrispettivi telematici | art. 2 D.Lgs. 127/2015 | art. 82 D.Lgs. 10/2026 |
| Registri: fatture, corrispettivi, acquisti | artt. 23, 24, 25 DPR 633/72 | artt. 86, 87, 88 D.Lgs. 10/2026 |
| Scorporo dei corrispettivi | art. 27 DPR 633/72 | art. 109 c.2 D.Lgs. 10/2026 |
| Acconto di dicembre (88%, 103,29 euro, analitico) | art. 6 L. 405/1990 | art. 111 D.Lgs. 10/2026 |
| IVA per cassa | art. 32-bis DL 83/2012 | art. 132 D.Lgs. 10/2026 |
| Comunicazione LIPE | art. 21-bis DL 78/2010 | art. 51 D.Lgs. 141/2026 |
| Termini di sabato o festivi | art. 18 D.Lgs. 241/1997 | art. 8 c.1 D.Lgs. 33/2025 |
| Termini dall'1 al 20 agosto | art. 37 c.11-bis DL 223/2006 | art. 11 D.Lgs. 33/2025 |
| Liquidazioni, soglia di 100 euro | art. 1 DPR 100/1998, art. 7 DPR 542/1999 | gli stessi: i due regolamenti restano |

I tre testi unici sono quello dell'IVA (D.Lgs. 19 gennaio 2026 n. 10, GU n. 24 del
30/01/2026, S.O. n. 4/L), quello degli adempimenti e dell'accertamento (D.Lgs. 5 agosto
2026 n. 141) e quello dei versamenti e della riscossione (D.Lgs. 24 marzo 2025 n. 33).
Cambiano anche prima di entrare in applicazione: il primo è già stato modificato dal
D.Lgs. 18 novembre 2026 n. 227, in vigore dal 22 dicembre.

## Fonti

Verificate il **26 dicembre 2026** (`LEDGER_VERIFIED_AS_OF`):

- Istruzioni della Comunicazione liquidazioni periodiche IVA, modello in vigore:
  https://www.agenziaentrate.gov.it/portale/documents/20143/5986193/IVA+period_2024.pdf
  (pagina del modello:
  https://www.agenziaentrate.gov.it/portale/schede/comunicazioni/liquidazioni-periodiche-iva/modello-e-istruzioni-_comunicaz-liquidaz-per-iva)
- DPR 100/1998, art. 1 (testo vigente dal 6/8/2024):
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:presidente.repubblica:decreto:1998-03-23;100
- DPR 542/1999, art. 7 (testo vigente dal 6/8/2024):
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:presidente.repubblica:decreto:1999-10-14;542~art7
- Circolare 14/E del 17 giugno 2019, § 3.4 (detrazione, anche per i trimestrali):
  https://www.agenziaentrate.gov.it/portale/documents/20143/1547896/Circolare+n.+14_17062019.pdf/5ca1cc20-cd57-c9d3-8c71-9747c430d6f6
- Circolare 9/E del 2 maggio 2024 (D.Lgs. 1/2024, art. 9, soglia di 100 euro):
  https://www.agenziaentrate.gov.it/portale/documents/20143/6101200/Circolare+n.+9_02_05_2024.pdf
- L. 405/1990, art. 6, e DL 155/1993, art. 15 c.1 (nell'aggiornamento all'articolo):
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:legge:1990-12-29;405~art6!vig=2026-12-08
- DPR 633/72, artt. 6, 15, 17, 17-ter, 19, 21, 23, 25, 27:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:presidente.repubblica:decreto:1972-10-26;633
- DL 83/2012, art. 32-bis:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legge:2012-06-22;83~art32bis
- Agenzia delle Entrate, pieghevole «Iva per cassa» (incassi parziali, un anno):
  https://www.agenziaentrate.gov.it/portale/documents/20143/233505/Depliant_Iva_per_cassa.pdf
- Circolare 15/E del 13 aprile 2015 (scissione dei pagamenti, DM 23/01/2015 art. 2 c.2):
  https://www.agenziaentrate.gov.it/portale/documents/20143/298621/Circolare+15E+del+13+aprile+2015_circolare+15_E+del+13+apr+2015.pdf
- DL 331/1993, art. 47:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legge:1993-08-30;331~art47
- D.Lgs. 127/2015, art. 2:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2015-08-05;127~art2
- FAQ sulla fatturazione elettronica (n. 45, scorporo dei corrispettivi fatturati):
  https://www.agenziaentrate.gov.it/portale/documents/20143/287582/18+Tutte+le+faq+(aggiornate+al+22-12-22).pdf
- Risposta a interpello n. 7 del 2019:
  https://www.agenziaentrate.gov.it/portale/documents/20143/307208/Interpello+7+2019_Risposta+n.+7_2019.pdf
- Istruzioni della dichiarazione IVA 2026 (interessi trimestrali, acconto, L. 398/1991):
  https://www.agenziaentrate.gov.it/portale/documents/20143/9602686/IVA_ANNUALE_2026_istr.pdf
- Testo unico IVA, D.Lgs. 10/2026 (GU n. 24 del 30/01/2026, S.O. n. 4/L):
  https://www.gazzettaufficiale.it/eli/gu/2026/01/30/24/so/4/sg/pdf, testo aggiornato:
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2026-01-19;10
- D.Lgs. 141/2026, art. 51 (LIPE):
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2026-08-05;141
- D.Lgs. 33/2025, artt. 8 e 11 (termini di versamento):
  https://www.normattiva.it/uri-res/N2Ls?urn:nir:stato:decreto.legislativo:2025-03-24;33

Questa è guida al calcolo, non consulenza: le scelte che la legge lascia al
contribuente restano parametri, e un commercialista le conosce meglio di un
pacchetto.
