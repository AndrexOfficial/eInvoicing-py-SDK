# L'ambiente di mock

Una rete di fatturazione elettronica finta che si comporta come quelle vere:
applica le regole del paese, segue il percorso della sua rete, restituisce le
ricevute. Serve a provare un'integrazione — o a far provare un prodotto ai suoi
utenti — senza un intermediario, senza credenziali e senza che niente arrivi al
fisco.

Nessuna dipendenza e nessuna connessione: sta nel core.

```python
from einvoice.mock import MockEnvironment

env = MockEnvironment()
run = env.simulate(invoice)

run.state                                 # InvoiceState.DELIVERED
[e.native_status for e in run.events]     # ['Ricevuto dal SdI', 'Ricevuta di consegna']
run.findings                              # le regole non rispettate (qui nessuna)
run.receipts                              # le ricevute, nella forma dello schema SdI
run.lifecycle.audit_trail()               # lo storico, come in produzione
```

## Mock, simulatore o ambiente di prova del fornitore?

Sono tre prove diverse.

| Che cosa | Che cosa prova | Che cosa serve |
|---|---|---|
| il mock, in questa pagina | **le regole**: percorso, ricevute ed esiti di una rete fiscale | niente |
| il [simulatore](SIMULATOR.md) | **il codice che andrà in produzione**: l'adattatore di Aruba, KSeF o della PEC con le sue richieste, i suoi errori e i guasti chiesti per nome | l'extra `[providers]` |
| la sandbox del fornitore ([ENVIRONMENTS.md](ENVIRONMENTS.md)) | **il collegamento**: credenziali, indirizzi, il formato che quel fornitore accetta davvero | un account di prova |

Il trasporto `mock` prende il posto dell'adattatore; il simulatore sta dietro
l'adattatore e usa questo ambiente per decidere l'esito. Non tutti i fornitori
hanno una sandbox (SdI via PEC no, Fatture in Cloud no), e ogni preset lo
dichiara con la fonte in `preset.sandbox_status`. Dove manca, mock e simulatore
sono le sole prove che non mandano una fattura vera.

## Cosa fa che un trasporto «sempre consegnata» non fa

**Applica le regole.** Prima di decidere cosa succede rilegge il *file* — non il
modello — con le regole della rete a cui è destinato. Un documento sbagliato
viene scartato col codice che la rete vera userebbe:

| Rete | Regole | Codici |
|---|---|---|
| SdI | i controlli dell'Appendice 1 delle specifiche tecniche 1.9 | `00404`, `00422`, … |
| EN 16931 (UBL, CII) | presenza e calcolo: BR-01…BR-16, BR-CO-10…BR-CO-26, regole per categoria IVA | `BR-CO-15`, `BR-S-08`, … |
| Peppol BIS | le regole che ogni access point applica | `PEPPOL-EN16931-R010`, … |
| XRechnung | i dati che la Germania chiede in più | `BR-DE-5`, `BR-DE-15`, … |
| NLCIUS | numero KvK/OIN, indirizzo | `BR-NL-1`, `BR-NL-3` |
| CIUS-RO | specifica dichiarata, județ, settore di Bucarest | `MOCK-RO-…` |

I codici sono quelli ufficiali dove la regola ne ha uno. Dove la regola è vera
ma il suo identificativo ufficiale non è fra quelli che il pacchetto può citare
con certezza, il codice comincia con `MOCK-`: un codice dichiaratamente nostro
invece di uno ufficiale inventato.

**Riconosce un doppione come lo riconosce SdI.** Un nome di file già usato è
scartato con `00002`, anche quando il primo file era stato scartato: una
fattura corretta parte con un nome nuovo
([FAQ «Errori frequenti»](https://www.fatturapa.gov.it/it/faq/FAQ-Errori-frequenti/)).
Il numero di una fattura già emessa è scartato con `00404`; torna libero se la
fattura era stata scartata o rifiutata dalla PA (specifiche SdI 1.8.5, 5.1.1).

**Segue il percorso del paese.** Trenta paesi, dieci percorsi:

| Percorso | Paesi | Modello |
|---|---|---|
| `sdi.b2b` | Italia, fra privati | convalida: T0 → RC, NS o MC |
| `sdi.pa` | Italia, pubblica amministrazione | T0 → RC → NE (EC01/EC02) o DT a 15 giorni; MC → AT |
| `peppol` | la maggior parte d'Europa, UK, CH, US | quattro angoli; Message Level Response e Invoice Response |
| `ksef` | Polonia | convalida: numero KSeF e UPO |
| `fr.pdp` | Francia, fra imprese | piattaforme agréées, ciclo di vita 200–213 |
| `chorus` | Francia, pubblica amministrazione | Chorus Pro |
| `face` | Spagna, pubblica amministrazione | FACe |
| `efactura` | Romania | ANAF: «în prelucrare» → «ok» / «nok» |
| `mydata` | Grecia | trasmissione dati: MARK e UID |
| `rtir` | Ungheria | NAV Online Számla: RECEIVED → DONE / ABORTED |

`einvoice mock --workflows` stampa la tabella; `workflow_for("FR", b2g=True)`
restituisce il percorso coi suoi passi, i nomi che la rete dà a ciascuno e i
tempi nominali.

**Non ha bisogno di ricordare.** L'identificativo che restituisce contiene il
percorso, lo scenario e l'istante di partenza: lo stato di un documento si
ricalcola da quello e dall'ora, in qualunque processo. Un'applicazione con più
worker, o riavviata fra l'invio e il controllo, ottiene la stessa risposta. Sta
in 120 caratteri.

## Cosa è simulato e cosa no

- I **nomi degli stati** e l'**ordine dei passi** sono quelli pubblicati da
  ciascuna rete. Ogni percorso dichiara in `verified_on` il giorno in cui è
  stato confrontato con la fonte: SdI (specifiche 1.9), Peppol (liste di codici
  OpenPeppol) e il reporting ungherese (schema del NAV) lo sono stati; gli
  altri sono scritti dalla documentazione pubblica e **non riconfrontati**:
  `verified_on` vale `None`, e i nomi vanno controllati prima di farci
  affidamento.
- Le **ricevute SdI** sono nella forma degli schemi ufficiali
  (`MessaggiFatturaTypes_v1.0` fra privati, `MessaggiTypes_v1.1` verso la PA) e
  i test le validano contro quegli XSD. La firma che gli schemi pretendono c'è,
  ha la struttura giusta e **non vale niente**: lo dicono il suo `Id`
  (`MOCK-NON-VALIDA`) e il campo `Note`.
- I **formati di filo no.** Il mock non riproduce le API di KSeF, di Chorus
  Pro o dell'ANAF: per quei passi restituisce un riepilogo JSON che si dichiara
  tale. Le richieste e le risposte dei fornitori le fa il
  [simulatore](SIMULATOR.md).
- Dove la rete vera pretende un **formato nazionale** che il pacchetto non
  produce (KSeF FA(3), Facturae, myDATA, il reporting ungherese, le estensioni
  croate) il mock accetta il documento EN 16931 al suo posto e lo scrive come
  avviso `MOCK-NATIONAL-FORMAT`. Con `strict_formats=True` lo rifiuta, che è
  ciò che farebbe la rete.
- **Non è uno Schematron.** Le regole EN 16931 sono centinaia: un documento che
  passa di qui può ancora essere rifiutato da un validatore completo. Vale il
  contrario: ciò che viene fermato qui sarebbe fermato anche là.
- I controlli SdI sulla **firma** (001xx) e sull'**anagrafe tributaria** (003xx)
  guardano cose che un file non dice. Il mock verifica ciò che si può sapere —
  la cifra di controllo di una partita IVA o di un codice fiscale — e lascia a
  `env.registry` l'elenco di ciò che deve risultare inesistente.

## Scenari

Di norma (`"auto"`) succede ciò che la rete farebbe con quel documento: una
fattura a un consumatore senza PEC riceve una ricevuta di impossibilità di
recapito, una alla PA una decorrenza dei termini. Per provare gli altri esiti
si sceglie lo scenario, con lo stesso nome su ogni rete:

`delivered` · `accepted` · `refused` · `rejected` · `not_delivered` ·
`late_delivery` · `deadline_passed` · `paid` · `cancelled` · `duplicate` ·
`unknown_recipient` · `stuck` · `error` · `timeout`

```python
env.simulate(invoice, scenario="refused")            # EC02 dalla PA
env.simulate(invoice, scenario="rejected:00404")     # scarto con quel codice
env.next_scenario("not_delivered", "delivered")      # i prossimi due invii
env.scenarios_for(invoice)                           # tutti quelli della sua rete
```

Una rete che non prevede uno scenario lo riporta al più vicino — un esito del
cliente non esiste dove il cliente non risponde — oppure solleva con
`strict_scenarios=True`. Le regole vincono sullo scenario: un documento
sbagliato viene scartato anche se si era chiesto «consegnata»
(`enforce_rules=False` per il contrario).

Chi trasmette un file già reso e non controlla la configurazione del canale può
scrivere lo scenario nel documento: `[mock:not_delivered]` nella causale.

## Il tempo

```python
MockEnvironment()                          # tutto subito: l'invio dà già l'esito finale
MockEnvironment(step=5)                    # un passo ogni 5 secondi dell'orologio vero
MockEnvironment(step=None)                 # i tempi nominali della rete
MockEnvironment(clock=MockClock(), step=None)   # il tempo lo fa scorrere chi prova
```

```python
env = MockEnvironment(clock=MockClock(), step=None)
submission = env.submit(rendered)
env.advance(days=15, hours=2)
env.status(submission.provider_id).sdi_status      # "DT": decorrenza dei termini
```

## Dietro l'interfaccia di ogni canale

```python
from einvoice import EInvoiceEngine, TransportConfig, get_transport, renderer_for_country

transport = get_transport("mock", TransportConfig(name="mock", extra={
    "scenario": "auto",        # facoltativo
    "step_seconds": 5,         # facoltativo; "nominal" per i tempi della rete
}))
engine = EInvoiceEngine(renderer_for_country("IT"), transport)
result = await engine.process(invoice)
status = await transport.fetch_status(result.submission.provider_id)
```

Il codice di un'applicazione si prova senza cambiarlo, scegliendo il canale per
nome. Così però l'adattatore del fornitore non lavora: per provare anche quello
serve il [simulatore](SIMULATOR.md).

`fetch_status` risponde anche in un altro processo; `raw` porta gli eventi, i
rilievi e il nome che la rete dà all'identificativo (`IdentificativoSdI`,
`Numer KSeF`, `MARK`…).

## Il registratore di cassa

```python
from einvoice.mock import MockRegister

rt = MockRegister(country="IT", merchant="Trattoria Da Mario")
scontrino = rt.sale(lines, payments=[ReceiptPayment("card", "24.00")])
reso = rt.return_goods(scontrino, lines={0: 1})
chiusura = rt.close_day()         # corrispettivi, ed esito della trasmissione
```

Numera come un registratore (`NNNN-NNNN`), rifiuta ciò che un registratore
rifiuta — un reso oltre il venduto, l'annullo di un documento già annullato — e
sa guastarsi a comando (`rt.fail("paper_out")`, `"offline"`,
`"transmission_failed"`), perché è sul guasto che si vede se un'applicazione
perde uno scontrino. Segue il regime del paese (`einvoice.devices`): conferma
per documento dove la trasmissione è in tempo reale, chiusura dove è
giornaliera. Non riproduce il protocollo di nessun dispositivo.

## Il verificatore da solo

```python
from einvoice.mock import check_sdi_file

esito = check_sdi_file(xml, filename="IT01234567890_00001.xml")
[str(f) for f in esito.findings]    # ['[00422] Imponibile non calcolato …']
```

È ciò che ha trovato i difetti corretti nella 0.11.0: rifatto sul file, il
controllo 00422 non contava lo sconto di documento che il renderer scriveva.
Dalla riga di comando: `einvoice mock fattura.xml --xml`.

## Riga di comando

```bash
einvoice mock fattura.json                       # percorso ed esito
einvoice mock fattura.json --all                 # ogni scenario della sua rete
einvoice mock fattura.json --scenario rejected:00404 --receipts ./ricevute
einvoice mock fattura.xml --xml                  # solo le regole, su un file già reso
einvoice mock --workflows                        # il percorso di ogni paese
einvoice mock --workflows --country FR --b2g     # il dettaglio di uno
einvoice mock --code 00422                       # cosa vuol dire uno scarto
```

Esce con `1` quando il documento è scartato o non parte: in una pipeline è un
controllo come un altro.

## Il ciclo passivo

`env.inbound(invoice)` restituisce una fattura *ricevuta* come arriva a chi la
deve registrare: per SdI il file e la notifica dei metadati (`MT`) che lo
accompagna.
