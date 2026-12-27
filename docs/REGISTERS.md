# Stampanti fiscali e registratori di cassa

`einvoice.registers` comanda i registratori telematici di **Epson**, **RCH** e **Custom** da un
gestionale: scontrini, annulli, resi, chiusura giornaliera, letture, cassetto. Il pacchetto scrive
i comandi nella lingua di ogni marca, legge le risposte e dice com'è finita. La connessione con
l'apparecchio la apre chi lo usa.

```python
from einvoice.registers import (
    Maker, Operation, RegisterJob, RegisterSale, SaleLine, SimulatedRegister, Tender)

register = SimulatedRegister(Maker.EPSON)       # un registratore che non esiste, per provare

sale = RegisterSale(
    lines=[SaleLine.of("Caffè", "1.20", 2, vat_rate=10),
           SaleLine.of("Vino rosso", "18.00", vat_rate=22, discount="1.00")],
    tenders=[Tender("card", "10.00"), Tender("cash", "20.00")])

job = RegisterJob(register.settings, Operation.sell(sale))
outcome = job.run_sync(register.answer)

print(outcome.document.reference)       # → 0001-0001
print(sale.change)                      # → 10.60
```

Il primo è il numero stampato sullo scontrino, il secondo il resto da dare.

- [Che cosa si può fare](#che-cosa-si-può-fare)
- [I tre esiti di un comando](#i-tre-esiti-di-un-comando)
- [La vendita](#la-vendita)
- [Annullo e reso](#annullo-e-reso)
- [La giornata](#la-giornata)
- [Le impostazioni di un registratore](#le-impostazioni-di-un-registratore)
- [Chi porta i comandi](#chi-porta-i-comandi)
- [Riconoscere l'apparecchio](#riconoscere-lapparecchio)
- [Le marche](#le-marche)
- [Provare](#provare)
- [La prima vendita su un registratore vero](#la-prima-vendita-su-un-registratore-vero)
- [Che cosa resta fuori](#che-cosa-resta-fuori)

## Che cosa si può fare

| Operazione | | Epson | RCH | Custom |
|---|---|:-:|:-:|:-:|
| `Operation.check()` | stato: carta, coperchio, giornata, file da trasmettere | sì | sì | sì |
| `Operation.programming()` | reparti e forme di pagamento programmati | sì | sì | no |
| `Operation.sell(sale)` | documento commerciale di vendita | sì | sì | sì |
| `Operation.void(original, sale)` | documento di annullo | sì | sì | sì |
| `Operation.refund(original, returned)` | documento di reso | sì | sì | sì |
| `Operation.x_report()` | lettura della giornata, senza chiuderla | sì | sì | sì |
| `Operation.z_report()` | chiusura giornaliera | sì | sì | sì |
| `Operation.transmission(closure)` | se una chiusura è arrivata all'Agenzia | sì | sì | no |
| `Operation.open_drawer()` | cassetto | sì | sì | sì |
| `Operation.reprint()` | copia dell'ultimo documento | sì | sì | sì |
| `Operation.cash_in(…)`, `cash_out(…)` | versamento e prelievo | sì | sì | no |
| `Operation.text(lines)` | foglio non fiscale | sì | sì | sì |
| `Operation.cancel_open()` | annulla il documento rimasto a metà | sì | sì | sì |
| `Operation.settle(outcome)` | scopre com'è finito un comando incerto | sì | sì | sì |

`supported(maker)` dà lo stesso elenco a un programma. Un'operazione che la marca non permette a
distanza finisce subito, con `Problem.UNSUPPORTED`, senza toccare l'apparecchio.

## I tre esiti di un comando

Un comando a un registratore è **fatto**, **non fatto**, oppure **non si sa**. Il terzo capita
quando la risposta si perde per strada: lo scontrino può essere uscito, e ristamparlo registra due
volte lo stesso incasso.

```python
outcome.state           # OutcomeState.DONE, NOT_DONE o UNKNOWN
outcome.repeatable      # True solo se è certo che non è successo niente
outcome.message("it")   # che cosa è successo e che cosa fare; vuoto se è andata bene
outcome.message("en")
```

Prima di emettere un documento il pacchetto guarda il registratore e prende un segno: chiusure
fatte e totale della giornata. Se la risposta non arriva torna a guardare, e lo dicono i totali.
Il numero progressivo da solo non basta: su Epson anche uno scontrino annullato a metà consuma il
suo. Quasi sempre l'esito si chiarisce così, da solo:

```python
register.fail("lost_after")                     # stampa, e la risposta si perde
found = RegisterJob(register.settings, Operation.sell(sale)).run_sync(register.answer, sleep=lambda _: None)

print(found.done, found.document.reference)     # → True 0001-0002
```

Resta `UNKNOWN` quando il registratore non risponde più, o quando nel frattempo qualcuno ha battuto
altro. L'esito porta con sé il segno: si salva accanto alla vendita e si chiede più tardi, senza
ripetere il comando.

```py
if outcome.unknown:
    outcome = RegisterJob(settings, Operation.settle(outcome)).run_sync(carrier)
```

Finché l'esito è incerto la vendita va mostrata a parte, «da verificare», con due scelte per chi è
alla cassa: è uscito (e con che numero) o non è uscito.

`outcome.problem` è un codice (`Problem`), con una frase e un consiglio in italiano e in inglese;
`outcome.detail` tiene le parole del costruttore, per l'assistenza. `outcome.warnings` elenca ciò
che è andato a buon fine ma va guardato: la carta quasi finita, un importo diverso da quello atteso,
un documento emesso in modalità di prova.

## La vendita

I prezzi sono **lordi**, come li paga il cliente. L'IVA la calcola il registratore dal reparto, e
il reparto lo sceglie il pacchetto dall'aliquota della riga e dalla sua natura.

| Campo | |
|---|---|
| `SaleLine.of(descrizione, prezzo, quantità, vat_rate=…)` | una riga; per quelle senza IVA basta `nature="N4"`; `discount` per lo sconto, `department` per forzare il reparto |
| `Tender(metodo, importo, count=…, label=…)` | un pagamento, con i nomi di `PosPaymentMethod`; `count` è il numero dei buoni pasto |
| `discount` | sconto sul totale: lo divide il registratore fra le aliquote |
| `lottery_code` **oppure** `customer_tax_id` | sullo stesso documento la norma ne ammette uno solo |
| `header`, `footer` | righe libere sopra gli articoli e in fondo |

- Quantità e prezzo si mandano separati solo se moltiplicati danno l'importo al centesimo;
  altrimenti si batte un pezzo all'importo della riga, con la quantità nella descrizione.
- I contanti vanno per ultimi e sono gli unici a dare il resto. L'arrotondamento ai cinque
  centesimi dei pagamenti tutti in contanti lo fa il registratore.
- I buoni pasto si registrano uno per uno, e insieme non possono superare il totale.
- Una vendita impossibile (pagamento che non copre, codice lotteria insieme al codice fiscale)
  solleva `ValidationError` quando la si costruisce, prima di arrivare all'apparecchio.
- Una riga senza un reparto per la sua aliquota, o un pagamento che quel registratore non ha,
  finisce con `DEPARTMENT_MISSING` o `PAYMENT_NOT_MAPPED`: il pacchetto non ne sceglie uno a caso.

## Annullo e reso

```python
from datetime import date

from einvoice.registers import OriginalReceipt

original = OriginalReceipt.read("0001-0001", register.till.now.date(), register.till.serial)

RegisterJob(register.settings, Operation.refund(original, RegisterSale(
    lines=[SaleLine.of("Caffè", "1.20", vat_rate=10)],
    tenders=[Tender("cash", "1.20")]))).run_sync(register.answer).done      # un articolo che torna
```

Un documento emesso non si corregge: si annulla per intero o si rende, in tutto o in parte, e
l'uno e l'altro sono documenti nuovi con un numero loro. Prima di stampare si chiede al
registratore se si può: se lo scontrino è già stato annullato, o già reso per intero, la risposta
arriva senza consumare carta.

All'annullo conviene dare sempre la vendita di origine: la vuole il registratore che non trova lo
scontrino nella propria memoria. Gli sconti finiscono dentro gli importi delle righe, perché in un
reso non hanno posto. `sale.netted()` dà la vendita così: lo sconto sul totale si divide prima fra le
aliquote e poi fra le righe, come fa il registratore, ed è da lì che si propone quanto rendere. Diviso
riga per riga darebbe a un'aliquota qualche centesimo in più dell'incassato, e il reso sarebbe rifiutato.
RCH annulla solo ciò che ha emesso; gli altri accettano anche lo scontrino di
un altro registratore, con la sua matricola.

## La giornata

```python
closure = RegisterJob(register.settings, Operation.z_report()).run_sync(register.answer).closure
print(closure.number, closure.files_waiting)        # → 1 0
```

La chiusura si stampa e **poi** si trasmette: il registratore manda il file per conto suo, anche ore
dopo, e mai fra le 3 e le 5 di notte. `closure.received` è `True` solo quando l'Agenzia ha
risposto; finché è `None` o `False` la giornata è chiusa ma non risulta trasmessa, e si richiede con
`Operation.transmission(numero)`. Un file va inviato entro dodici giorni.

Su una giornata già chiusa la chiusura torna `NOTHING_TO_CLOSE`: si chiude lo stesso con
`Operation.z_report(even_if_empty=True)`. Se invece ieri non è stata chiusa, le vendite si fermano
con `CLOSURE_NEEDED` finché non la si fa.

## Le impostazioni di un registratore

Reparti e forme di pagamento li programma il tecnico, e due apparecchi uguali possono averli
diversi.

```python
from einvoice.registers import RegisterDepartment, RegisterSettings

settings = RegisterSettings(
    Maker.RCH,
    departments=[RegisterDepartment(1, "Ristorazione", rate=10), RegisterDepartment(2, "Vini", rate=22)],
    payments={"card": "4", "meal_voucher": "5"},    # la riga nella tabella dei pagamenti
    serial="72MU1000001")                           # se risponde un altro apparecchio non si stampa

saved = settings.to_dict()                          # le password solo con secrets=True
print(RegisterSettings.from_dict(saved) == settings)        # → True
```

- Per Epson, senza indicazioni, valgono i reparti di fabbrica (il primo al 22%, il secondo al 10%); per
  RCH e Custom vanno indicati. Su Epson e RCH si leggono dall'apparecchio con `Operation.programming()`,
  e conviene farlo prima della prima vendita: un reparto sbagliato è un'aliquota sbagliata su ogni
  scontrino. `factory_settings(maker)` dà quelli di partenza, da mostrare in una pagina.
- `settings.department_for(aliquota, natura)` dice quale reparto batterebbe una riga, o `None`: così
  un'aliquota scoperta si vede prima di vendere.
- **Senza IVA conta la natura.** Un reparto esente (`N4`) non vale per il fuori campo (`N2`), né il
  contrario; uno a zero che non dice la natura vale per tutte. Un registratore conosce solo i gruppi, da
  `N1` a `N7`: `N2.2` diventa `N2`.
- Un reparto che chiude lo scontrino da solo (`closes_receipt`) non si usa, perché taglierebbe a metà una
  vendita di più righe.
- I pagamenti di fabbrica ci sono per ogni marca. Per RCH e Custom il valore è la riga della loro
  tabella (`"4"`), per Epson il tipo e l'indice (`"2/1"`).
- `training=True` dice che l'apparecchio è in modalità di prova. Senza dirlo un registratore in
  prova viene rifiutato, e dicendolo viene rifiutato uno in servizio: così un documento di prova non
  passa per vero, né il contrario.

## Chi porta i comandi

Il server di un gestionale sta altrove e il registratore sta nella rete del negozio. `RegisterJob`
non apre connessioni: dà una richiesta HTTP già scritta e aspetta la risposta.

```python
job = RegisterJob(register.settings, Operation.check())
while job.pending is not None:
    request = job.pending           # path, headers, body, timeout, pause, acts
    job.sent()                      # sta per partire: è il momento di salvare
    job.answer(register.answer(request))
print(job.outcome.status.ready)     # → True
```

| Chi porta | Quando |
|---|---|
| Il server stesso, con `carry` | è nella rete del negozio |
| Un programma sul computer della cassa | il server sta su Internet: il programma si collega lui al server e chiede che cosa portare |
| L'app sul telefono o sul tablet | è collegata al Wi-Fi del negozio |
| La pagina aperta nel browser | Chrome ed Edge, con i limiti qui sotto |

```py
import httpx
from einvoice.registers import carry

async with httpx.AsyncClient() as client:
    outcome = await job.run(lambda request: carry(request, "http://192.168.1.40", client=client))
```

Chi porta distingue due casi, e nel dubbio dice il secondo:

- **mai partita** (`RegisterAnswer.not_sent()`): connessione rifiutata, indirizzo sbagliato.
  Ripeterla è sicuro;
- **partita senza risposta** (`RegisterAnswer.lost()`): tempo scaduto, connessione caduta a metà.

**Salvare.** `job.to_dict()` tiene l'operazione e le risposte arrivate; `RegisterJob.from_dict(dati,
settings)` riprende dallo stesso punto, anche in un altro processo. Va salvato dopo `sent()` e prima
di portare la richiesta: se il server si ferma in quel momento, alla ripresa l'operazione guarda il
registratore e non ristampa. `job.run(carrier, keep=…)` lo fa da sé.

**Risposte doppie.** Chi porta riceve `job.turn` insieme alla richiesta e lo ripete nella risposta:
`job.answer(answer, turn=n)` ignora quella già arrivata.

**Le attese.** `request.timeout` è quanto aspettare, e una chiusura ne vuole più di sessanta secondi
perché parla con l'Agenzia. `request.pause` è quanto lasciar passare prima di mandarla.

**Uno alla volta.** Un registratore esegue un comando per volta: due operazioni sullo stesso
apparecchio vanno messe in fila da chi le porta.

### Dal browser

Una pagina HTTPS può chiamare un indirizzo `http://192.168.…` solo in Chrome ed Edge, che chiedono
il permesso di accedere ai dispositivi della rete. Firefox, Safari e ogni browser su iPhone e iPad la
bloccano: lì serve un programma sul computer della cassa, o l'app.

```js
async function carry(request, baseUrl) {
  if (request.acts) await letGo(baseUrl);
  try {
    const reply = await fetch(baseUrl + request.path, {
      method: request.method, headers: request.headers, body: request.body,
      signal: AbortSignal.timeout(request.timeout * 1000) });
    return { status: reply.status, body: await reply.text() };
  } catch (error) {
    // Il browser non dice se era partita: per un comando che stampa vale l'ipotesi prudente.
    return { failure: request.acts ? "lost" : "not_sent", detail: error.name };
  }
}

// Lascia andare la connessione rimasta aperta: il comando parte su una nuova.
async function letGo(baseUrl) {
  const giveUp = new AbortController();
  const gone = fetch(baseUrl + "/", { cache: "no-store", signal: giveUp.signal }).catch(() => {});
  giveUp.abort();
  await gone;
  await new Promise((done) => setTimeout(done, 50));
}
```

- **`letGo` evita uno scontrino doppio.** Se il registratore stampa e chiude la connessione senza rispondere,
  Chrome rimanda la richiesta da solo, quando quella connessione era già stata usata. Provato su Chrome 159:
  senza, lo scontrino esce due volte ogni volta; con `letGo`, una. Per lo stesso motivo il comando non ha
  `cache: "no-store"`, che lo farebbe precedere ogni volta da una richiesta di permesso.
- L'indirizzo dev'essere un IP privato o un nome `.local`, e la `Content-Security-Policy` del sito
  deve ammetterlo in `connect-src`.
- La chiamata parte dalla finestra, non da un service worker.
- L'intestazione `text/xml` fa precedere ogni comando da una richiesta `OPTIONS`, a cui
  l'apparecchio deve rispondere: i manuali non lo dicono, e va provato con `Operation.check()` prima
  di vendere.

### Una copia in più

Nessun browser promette di mandare una richiesta una volta sola. `resends=True` dice al pacchetto che chi
porta può averla rimandata: dopo ogni documento rilegge il totale della giornata, e se si è mosso due volte
l'esito elenca le copie. Contano nell'incasso, quindi si annullano.

```python
register.fail("resent")                         # arriva due volte: escono due scontrini
job = RegisterJob(register.settings, Operation.sell(sale), resends=True)
outcome = job.run_sync(register.answer)
print(outcome.done, [problem.value for problem in outcome.warnings])    # → True ['printed_twice']

for copy in outcome.copies:
    extra = OriginalReceipt.read(copy.reference, copy.issued_at.date(), copy.serial)
    print(RegisterJob(register.settings, Operation.void(extra, sale)).run_sync(register.answer).done)  # → True
```

Un'app fa lo stesso con `Connection: close` su ogni richiesta al registratore, lettura compresa: anche Android
rimanda da solo su una connessione già usata, e su una nuova non può. A un browser quell'intestazione è vietata.
`carry` con `httpx` non rimanda niente da sé.

## Riconoscere l'apparecchio

La marca sulla scatola non basta: gli apparecchi venduti come Coris e MCT parlano la lingua di RCH,
quelli Italretail quella di Custom. Lo dice la matricola, oppure lo si chiede all'apparecchio.

```python
from einvoice.registers import family_of

print(family_of("99MEY012345").maker.label)     # → Epson
print(family_of("1BIP3000123").maker.label)     # → Custom
print(family_of("4CIDN000003"))                 # → RegisterFamily(manufacturer='DTR', maker=None)
```

`identify(carrier)` prova una lettura innocua per marca e torna quella che risponde.

## Le marche

| | Epson | RCH | Custom |
|---|---|---|---|
| Indirizzo | `/cgi-bin/fpmate.cgi` | `/service.cgi` | `/xml/printer.htm` |
| Da abilitare | niente; con SSL attivo (SET 34) la porta 80 smette di rispondere e serve `https://` | sulle Print!F con matricola precedente alla 72018101, il web server dal menu | protocollo `CUSTOM` e servizi web dalla programmazione; su K3-F, KUBEX-F, Q3X-F e VKP80III-F serve un aggiornamento del firmware |
| Accesso | facoltativo, con utente e password (digest) | nessuno | facoltativo (basic) |
| Modelli | FP-81II RT, FP-90III RT, e i registratori con lo stesso servizio | stampanti Print! F, Print! RT, PRINT! 3.0 RT; per i registratori con la tastiera chiedi al costruttore | K3-F, K3-N, Q3X-F, KUBEX-F, JSMART, BIG PLUS, VKP80III-F |
| Che cosa è ufficiale | comandi, risposte ed errori: *ePOS Fiscal Print Solution Development Guide*, Rev. U | comandi, risposte ed errori: *Manuale protocollo* di marzo 2019 | errori, tabella dei pagamenti, attivazione |
| Che cosa non lo è | | il comando del codice lotteria, da chi l'ha usato su un apparecchio | la forma dei comandi XML, ricostruita da tre programmi indipendenti che la usano: il manuale (0577100M000056) si chiede al costruttore |

Olivetti, DTR, Ditron, Axon e altri parlano protocolli diversi. `family_of` li riconosce e
`FISCAL_DEVICE_MODELS` in `einvoice.devices` dice dove chiedere la documentazione.

## Provare

`SimulatedRegister` risponde nella lingua della marca, tiene la giornata e il giornale, e rifiuta
ciò che un apparecchio rifiuterebbe. `register.till` si legge e si cambia:

```python
register.till.paper = "out"
stopped = RegisterJob(register.settings, Operation.sell(sale)).run_sync(register.answer)
print(stopped.repeatable, stopped.problem.value)        # → True paper_out
register.till.paper = "ok"
```

I guasti si mettono in fila con `register.fail(…)`: `unreachable`, `lost_before`, `lost_after`,
`unreadable`, `busy`, `paper_halfway`, `resent`. `register.to_dict()` conserva tutta la memoria.

Il simulatore è scritto sugli stessi documenti dei comandi: prova il gestionale, e non sostituisce
la prova su un registratore vero.

## La prima vendita su un registratore vero

Con il tecnico, in quest'ordine:

1. `Operation.check()`: non stampa niente. Matricola, stato e ora devono essere quelli
   dell'apparecchio.
2. `Operation.programming()`, o la tabella dei reparti e dei pagamenti letta dalla programmazione:
   si confrontano con `RegisterSettings`.
3. `Operation.text([...])`: un foglio non fiscale, per le lettere accentate e la larghezza.
4. In modalità di prova, se il tecnico la attiva: vendita con sconto, buoni pasto, resto, codice
   fiscale e lotteria; annullo; reso; chiusura. Su Custom la modalità di prova si attiva solo dopo
   una chiusura, e l'Agenzia riceve una segnalazione.
5. Il cavo staccato a metà di uno scontrino, e la carta finita: l'esito deve dire ciò che è
   successo sulla carta.
6. Il codice lotteria su RCH e, su Custom, l'annullo con e senza le righe.

## Che cosa resta fuori

- **L'attivazione, la verifica periodica e il certificato** dell'apparecchio: li fa un tecnico
  abilitato.
- **Il collegamento fra POS e registratore** obbligatorio dal 2026: è una registrazione su «Fatture e
  Corrispettivi», senza un'interfaccia per i programmi.
- **La connessione**: rete, permessi del browser, coda dei comandi.
- **Il foglio di cortesia e il preconto**: un documento gestionale stampato dal registratore non si
  consegna al cliente. Per quelli c'è una stampante normale, con [`einvoice.receipt`](POS.md).

Le norme sulla cassa e il legame fra scontrino e fattura sono in [POS.md](POS.md); i corrispettivi
della giornata in [SALES.md](SALES.md).
