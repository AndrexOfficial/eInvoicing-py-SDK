# Ambienti

Un documento trasmesso finisce in uno di tre posti, e si sceglie per nome.

| Ambiente | Dove finisce il documento | Si ottiene |
|---|---|---|
| `production` | dal fornitore, ed è vero | `environment="production"` |
| `sandbox` | nell'ambiente di prova del fornitore | `environment="sandbox"` |
| `simulator` | resta sulla macchina: risponde il pacchetto ([SIMULATOR.md](SIMULATOR.md)) | `environment="simulator"` |

A chi basta «una prova» c'è un quarto nome, `environment="test"`: funziona con ogni fornitore, va nel
suo ambiente di prova quando si può e nel simulatore negli altri casi
([più sotto](#una-prova-con-qualunque-fornitore)).

```python
from einvoice import transport_for_provider

prova = transport_for_provider("aruba", environment="sandbox", username="…", password="…")
simulata = transport_for_provider("aruba", environment="simulator")
vera = transport_for_provider("aruba", environment="production", username="…", password="…")
```

Un invio chiesto per nome in `sandbox`, `simulator` o `test` non arriva in produzione. Dove il pacchetto
non può garantirlo il trasporto non parte, e l'errore dice perché e che cosa fare. Chi scrive ancora
il solo `sandbox=` della 0.12 ritrova la 0.12, compresi i fornitori con cui quella «prova» è un
documento vero: la differenza è [più sotto](#con-sandbox-come-nella-012).

## Chiedere un ambiente

| Si scrive | Si ottiene |
|---|---|
| `environment="sandbox"` | `sandbox`, o un `SandboxUnavailable` che dice che cosa manca |
| `environment="simulator"` | `simulator` |
| `environment="test"` | `sandbox` quando si può garantire, altrimenti `simulator` |
| `environment="production"` | `production` |
| `environment="sandbox", sandbox=False` | `ProviderConfigError`: si contraddicono |
| `environment="prod"` | `ProviderConfigError`: nome sconosciuto |
| `enviroment="simulator"` | `ProviderConfigError`: un argomento scritto male non si ignora |
| niente, o solo `sandbox=` | la forma della 0.12, nella sezione qui sotto |

Un trasporto costruito a mano con `TransportConfig(environment=…)` segue le stesse regole.

## Una prova con qualunque fornitore

`environment="sandbox"` si ferma dove il fornitore non ha un ambiente di prova, o dove manca ciò che
serve per usarlo. Un prodotto con un interruttore «In prova» davanti a decine di fornitori vuole
invece una prova che parta sempre, e che non diventi mai un documento vero:

```python
transport = transport_for_provider("aruba", environment="test", username="…", password="…")
print(transport.environment)                    # → sandbox

transport = transport_for_provider("fiscozen", environment="test")
print(transport.environment)                    # → simulator
print(transport.trial.reason)                   # → unknown
print("\n".join(transport.trial.sentences("it")))
```

- Nell'**ambiente di prova del fornitore** ci va solo quando ciò che è stato passato lo garantisce:
  l'indirizzo è documentato o dichiarato, le credenziali ci sono e sono di prova.
- Negli altri casi va nel **simulatore**, con lo stesso adattatore: scrive le stesse richieste, legge
  le stesse risposte, e niente esce dalla macchina.

Ciò che manca non è un errore: lo dice `transport.trial`, in trentuno lingue. Resta un errore ciò che
si contraddice, come l'indirizzo della produzione passato in `sandbox_base_url`.

`trial_for` risponde prima di costruire qualcosa, per la pagina in cui si scelgono le credenziali:

```python
from einvoice import trial_for

trial = trial_for("aruba")
print(trial.environment, trial.reason, trial.missing)       # → simulator credentials ('username', 'password')
```

| `trial.reason` | Perché la prova si fa lì |
|---|---|
| `documented` | nell'ambiente di prova del fornitore |
| `credentials` | mancano le credenziali di prova: `trial.missing` dice quali |
| `address` | l'ambiente di prova ha un indirizzo che il fornitore consegna, e non è stato passato |
| `confirmation` | l'indirizzo è uno solo, e nessuno ha dichiarato che le credenziali siano di prova |
| `live_credentials` | le credenziali passate sono quelle vere |
| `none` · `unknown` | il fornitore non ha un ambiente di prova, o non lo documenta |
| `adapter` | il pacchetto non sa ancora parlare con questo fornitore |
| `by_hand` | il file lo consegna una persona: qui lo consegna il simulatore |
| `scenario` | è stato chiesto uno `scenario`, e solo il simulatore lo segue |
| `process` | il processo usa solo il simulatore ([le variabili](#linterruttore-per-staging-e-ci)) |
| `simulated` | il canale è già simulato (`mock`, un filo simulato) |

## Tenere a parte le credenziali di prova

Con un gruppo solo di credenziali chi prova usa quelle vere, e chi va in produzione dimentica quelle di
prova. `ProviderAccount` tiene i due gruppi, e quelle vere non le usa mai per provare:

```python
from einvoice import ProviderAccount

account = ProviderAccount("aruba", environment="test",
                          credentials={"username": "…", "password": "…"},
                          test_credentials={"username": "…", "password": "…"})
transport = account.transport()                 # l'ambiente di prova di Aruba
transport = account.transport("production")     # documenti veri, credenziali vere
```

- Senza `test_credentials` la prova si fa nel simulatore. `account.trial()` lo dice.
- In `test_credentials`, `base_url` è l'indirizzo di prova.
- Dove prova e produzione hanno lo stesso indirizzo, le stesse credenziali in tutti e due i gruppi sono
  un errore: il documento sarebbe vero. Con Fatture in Cloud basta che sia la stessa azienda
  (`company_id`), perché la prova ci lascerebbe un documento col suo numero.
- Un indirizzo di prova che porta dove porta quello vero è un `SandboxUnavailable`, anche se cambiano
  solo `http` e `https`.
- `confirm_test_credentials` può arrivare dal testo di un modulo: vale con `true`, `1`, `yes` e `on`, e
  `"false"` non conferma niente.
- Fra le credenziali vanno solo le credenziali. `environment`, `sandbox`, `scenario` e gli altri nomi che
  decidono dove va un documento sono rifiutati: da una pagina di impostazioni scavalcherebbero la scelta
  dell'account.
- `scenario="rejected:00404"` decide che cosa succede alle prove, e non tocca la produzione.
- `account.to_dict()` e `ProviderAccount.from_dict()` servono a salvarlo. **Contiene le credenziali**: va
  cifrato. Stampato (`repr`) non le mostra.

**Un documento resta dove è nato.** Accanto a ogni documento si salva `result.environment`, e lo stato
si chiede lì, anche se nel frattempo il cliente è andato in produzione:

```python
account.transport(document.environment).fetch_status(document.provider_id)
```

Se ci si dimentica, un trasporto vero che riceve l'identificativo di un documento simulato non chiama
nessuno: risponde `unknown` e lo spiega.

## La prova generale

È ciò che sta dietro un pulsante «Prova adesso»: un documento d'esempio di chi vende, dal file
all'esito.

```python
import asyncio

from einvoice import rehearse, specimen_invoice

rehearsal = asyncio.run(rehearse(account.transport("test"), specimen_invoice(seller)))
print(rehearsal.ok, rehearsal.status)           # → True delivered
for step in rehearsal.steps:                    # scritto, inviato, e ogni passo della rete
    print(step.key, step.status, step.message)
```

- `specimen_invoice(seller)` è una riga da 10,00 con l'aliquota ordinaria del paese, a un cliente che non
  esiste. `recipient="consumer"` e `"public_administration"` (Italia) cambiano la strada del documento.
- Il renderer è quello del fornitore, con le regole nazionali di chi emette (`renderer_for_provider`). Fra due
  imprese francesi il documento ha anche il «cadre de facturation» e le note della riforma, con testi d'esempio.
  Il SIREN di chi vende (`registration_number`) e il suo indirizzo (`endpoint_id`, con `endpoint_scheme="0225"`)
  li mette chi chiama: sono dati suoi.
- Ciò che ferma la prova, un dato di chi vende o una risposta del fornitore, sta in `rehearsal.problem`;
  le regole non rispettate in `rehearsal.findings`. Nessuno dei due è un'eccezione. Se SdI scarta, i
  suoi codici sono lì, letti dalla ricevuta dove il fornitore la consegna.
- In produzione si rifiuta, e anche dove non si sa che cosa c'è dietro l'indirizzo.
- Nell'ambiente di un fornitore vero il documento arriva davvero lì, e lo stato si chiede poche volte
  (`polls`, `pause`): `rehearsal.final` dice se è l'ultima parola.

## Che cosa mostrare a chi configura

Una pagina di impostazioni ha bisogno di due scelte, non di tre ambienti. `setup_guide` le porta già
tradotte ([SETUP.md](SETUP.md)):

```python
from einvoice import setup_guide

guide = setup_guide("aruba", "it", named_environment="test")
for choice in guide["environments"]:            # test, production
    print(choice["label"], "·", choice["description"], choice["available"])
fields = guide["test_credentials"]              # i campi del gruppo di prova, facoltativo
```

`available` è falso dove il pacchetto non può ancora trasmettere a quel fornitore: la prova si offre
lo stesso.

## Con `sandbox=`, come nella 0.12

Fino alla 0.12 c'era solo questo interruttore, acceso di serie. Chi non scrive `environment=` ritrova gli
stessi indirizzi, le stesse credenziali, gli stessi stati e nessun rifiuto in più.

| Si scrive | Dove va il documento |
|---|---|
| niente, o `sandbox=True` | all'indirizzo di prova, per chi ne pubblica uno (Aruba, KSeF…). Per gli altri il documento è **vero** (la PEC, Fatture in Cloud…), o dipende dalla credenziale (Storecove) o dall'indirizzo passato in `base_url` |
| `sandbox=False`, o `0` | in produzione |
| `sandbox=None` | in produzione: un campo lasciato vuoto vale «spento» |

Di nuovo c'è un avviso di Python. Quando `sandbox=True` non sposta niente e il documento è vero, o quando
`sandbox=False` usa un indirizzo di prova, la costruzione emette `SandboxNotApplied`. Per fermarsi invece di
leggerlo in un log:

```python
import warnings

from einvoice import SandboxNotApplied

warnings.simplefilter("error", SandboxNotApplied)
```

Un trasporto si costruisce anche per mostrare una pagina o leggere una notifica, quindi con questa forma la
costruzione non rifiuta ciò che la 0.12 accettava: una configurazione che non può funzionare lo dice alla
prima chiamata, con un `ProviderError`.

Le regole di questa pagina, con i loro rifiuti, valgono invece per chi sceglie l'ambiente per nome, per chi
passa `sandbox_base_url` o `confirm_test_credentials`, e per ogni trasporto di un processo che ha
[una delle due variabili](#linterruttore-per-staging-e-ci).

## Che cosa succede in prova

Dipende da che cosa offre il fornitore. `einvoice providers --sandbox` lo dice per ognuno, con la
pagina ufficiale e il giorno in cui è stata letta; le tabelle sono in [PROVIDERS.md](PROVIDERS.md).

| Il fornitore | `sandbox_status` | Che cosa serve | Per esempio |
|---|---|---|---|
| pubblica un indirizzo di prova | `public` | niente: la prova va lì, accesso compreso | Aruba, KSeF |
| usa un indirizzo solo, e la chiave di prova si riconosce | `credentials` | una chiave di prova | Invoicetronic, B2Brouter |
| usa un indirizzo solo, e la prova è un campo della richiesta | `credentials` | niente: il campo lo aggiunge il pacchetto | Pagero |
| come sopra, ma il documento resta nell'account | `credentials` | un'azienda di prova e `confirm_test_credentials=True` | Fatture in Cloud |
| usa un indirizzo solo, e la chiave di prova non si riconosce | `credentials` | credenziali di prova e `confirm_test_credentials=True` | Storecove |
| consegna l'indirizzo con l'account o l'accreditamento | `private` | `sandbox_base_url="https://…"` | Zucchetti, SdICoop |
| non documenta niente | `unknown` | `sandbox_base_url`, se ne ha dato uno | Notartel |
| non ha un ambiente di prova | `none` | il simulatore | Fattura24, la PEC |

Quando manca ciò che serve, la prova si ferma con `SandboxUnavailable`. Una schermata di
configurazione lo può chiedere prima: `preset.sandbox_needs` dice che cosa serve e
`setup_guide(…)["sandbox"]["fields"]` porta i campi già tradotti ([SETUP.md](SETUP.md)).

```python
# L'indirizzo di prova avuto dal fornitore
transport_for_provider("edicom", environment="sandbox", api_key="…",
                       sandbox_base_url="https://collaudo.fornitore.example/api")

# Un indirizzo solo: che le credenziali siano di prova lo dichiara chi le ha
transport_for_provider("storecove", environment="sandbox", api_key="…", company_id="100000",
                       confirm_test_credentials=True)
```

Quattro casi a parte:

- **la PEC** (`sdi_pec`) non ha un ambiente di prova: ogni messaggio a SdI è vero, e nemmeno
  `sandbox_base_url` serve;
- **i canali a mano** (`agenzia_entrate`, `sdipec`, `danea`…) scrivono un file e non trasmettono
  niente. Nel simulatore il file non si scrive nemmeno, perché una fattura valida accanto a quelle vere
  prima o poi qualcuno la consegna: la consegna la fa il simulatore, e l'esito si legge;
- **i contratti che il pacchetto non sa ancora parlare** si fermano anche in produzione, con il
  motivo. Il simulatore funziona, e con la forma della 0.12 funziona ancora un servizio proprio, raggiunto
  con il suo `base_url`;
- **`mock`** ha solo l'ambiente `simulator` ([MOCK.md](MOCK.md)). Il suo `transport.environment` è
  il servizio simulato; `result.environment` dice `simulator` come per gli altri.

## Che cosa ferma una richiesta

I controlli sono due: quando si costruisce il trasporto e a ogni richiesta che parte. Il secondo
guarda l'indirizzo, la credenziale e il campo che sceglie la prova, quindi vale anche per una
configurazione cambiata dopo, per un `extra` e per un client HTTP passato da fuori. I redirect non
si seguono.

Un percorso diverso sull'host della produzione può essere la prova (`/test` accanto a `/prod`) o
un'altra versione dell'API vera. Il pacchetto non lo può sapere, quindi lo chiede.

| Caso | Errore |
|---|---|
| in prova, `base_url` non è un indirizzo di prova documentato, o è la produzione di un altro fornitore | `SandboxUnavailable` |
| `sandbox_base_url` è la produzione di un fornitore conosciuto, o è uguale a `base_url` | `SandboxUnavailable` |
| `sandbox_base_url` è sull'host della produzione, a un altro percorso o porta, senza `confirm_test_credentials=True` | `SandboxUnavailable` |
| in prova, la credenziale è quella vera, o manca il campo che sceglie la prova | `SandboxUnavailable` |
| in prova, la richiesta va altrove, accesso compreso, o porta un'intestazione `Host` diversa dall'indirizzo | `SandboxUnavailable` |
| in produzione, l'indirizzo o la credenziale sono di prova | `ProviderConfigError` |
| in produzione, c'è `confirm_test_credentials=True` | `ProviderConfigError` |
| in produzione, `base_url` non si legge in un modo solo: manca lo schema o l'host, o ci sono dentro utente e password | `ProviderConfigError` |
| una credenziale andrebbe a un indirizzo senza TLS, che non sia la macchina stessa | `ProviderConfigError` |
| in produzione, il processo non può usarla | `ProductionBlocked` |
| nel simulatore, il filo o il client aprono connessioni vere | `ProviderConfigError` |

`SandboxUnavailable` e `ProductionBlocked` sono anche `ProviderConfigError`. Del primo si leggono
`provider`, `sandbox_status` e `source`, la pagina dove è scritto. In produzione `sandbox_base_url`
non si usa e può restare nella configurazione.

## Sapere dove si è

```python
transport.environment            # Environment.SANDBOX, che è uguale a "sandbox"
result.environment               # "sandbox": c'è in ogni SubmissionResult e TransportStatus
result.real                      # False: il documento non è vero. None se non si sa
```

`result.environment` va salvato con il documento: lo stato di una prova si chiede allo stesso
ambiente, e una prova non entra nei registri.

Con la forma della 0.12 può non essere noto. Allora `transport.environment` è `"unknown"` e
`result.environment` è `None`. Succede quando:

- l'indirizzo è di chi chiama (`base_url`), e il pacchetto non lo conosce;
- decide la credenziale, e non si riconosce se è di prova (Storecove);
- è un file da consegnare a mano, costruito con `sandbox=True`: dove lo porterà la persona non si sa.

Non vuol dire «di prova»: un'applicazione tratta quel documento come vero, o chiede l'ambiente per nome.
`result.environment` è `None` anche quando un adattatore scritto fuori dal pacchetto ha aperto le
connessioni da sé. Se le apre da `self.wire` ha gli stessi controlli degli altri
([TRANSPORT.md](TRANSPORT.md#aggiungere-un-canale)).

KSeF e SdICoop, sempre con quella forma, rispondono in `transport.environment` con le parole di allora:
`test`, `demo` e `prod` il primo; `test`, `production` o `unknown` il secondo, secondo ciò che si scrive in
`extra["environment"]`.

## Controllare prima di inviare

`check_provider` dice in che ambiente si andrebbe, verso quali indirizzi e che cosa manca. Dove il
fornitore documenta una chiamata di sola lettura prova anche l'accesso. Nessun documento parte.

```python
import asyncio

from einvoice import check_provider

report = asyncio.run(check_provider("aruba", environment="sandbox", username="…", password="…"))
print(report.ready, report.sending, report.addresses)
print("\n".join(report.sentences("it")))
```

| Campo | Che cosa dice |
|---|---|
| `ready` | niente di noto impedisce un invio |
| `sending` | che cosa farebbe un invio: `real`, `test`, `simulated`, `file`, `nothing` |
| `addresses` | dove andrebbero le richieste |
| `missing` | le credenziali che mancano |
| `problem` | perché il trasporto non parte |
| `access` | com'è andato l'accesso: `accepted`, `refused`, `failed`, `not_documented`, `not_tried` |
| `sandbox_notes`, `sandbox_source` | che cosa non fa la prova di quel fornitore, e dove è scritto |
| `trial` | con `environment="test"`, dove si fa la prova e perché lì |

Accetta gli stessi argomenti di `transport_for_provider`, più `access=False` per non aprire
connessioni. Di un trasporto già costruito è `await transport.check()`. Dalla riga di comando è
`einvoice check-provider` ([CLI.md](CLI.md#controllare-un-fornitore)).

## Dalla prova alla produzione

- [ ] **Nel simulatore** l'applicazione gestisce una consegna, uno scarto, un limite di frequenza e
      un esito sconosciuto: `delivered`, `rejected:00404`, `rate_limited:30`, `timeout_after`.
- [ ] **Nella sandbox** una fattura e una nota di credito hanno avuto il loro esito, e l'applicazione
      lo ha registrato. Se quella sandbox non ne dà, lo dicono le sue note
      (`einvoice providers <chiave> --sandbox`).
- [ ] Le credenziali di produzione stanno in un posto diverso da quelle di prova, e solo lì.
- [ ] `einvoice check-provider <chiave> --environment production` esce con 0.
- [ ] Le notifiche arrivano all'indirizzo di produzione, e la firma si verifica con il segreto di
      produzione ([TRANSPORT.md](TRANSPORT.md#notifiche-esiti--macchina-a-stati)).
- [ ] I numeri usati nelle prove non fanno parte della serie vera, e il progressivo dei file è un
      contatore che non riparte: SdI scarta un nome già usato.
- [ ] `environment="production"` sta solo nella configurazione di produzione. Staging, CI e portatili
      hanno una delle variabili qui sotto.
- [ ] Il primo documento è uno solo, vero e concordato con chi lo riceve. Gli altri aspettano il suo
      esito.

## L'interruttore per staging e CI

Due variabili d'ambiente limitano un intero processo, qualunque cosa chieda il codice. Si leggono a
ogni costruzione e a ogni richiesta. Nessuna delle due accende la produzione.

```bash
EINVOICE_ENVIRONMENT=simulator      # CI: niente esce dalla macchina
EINVOICE_ENVIRONMENT=sandbox        # staging: al massimo gli ambienti di prova
EINVOICE_BLOCK_PRODUCTION=1         # ferma solo la produzione
```

| Variabile | Chi chiede la produzione | Chi chiede una prova |
|---|---|---|
| nessuna, o `EINVOICE_ENVIRONMENT=production` | la ottiene | la ottiene |
| `EINVOICE_ENVIRONMENT=sandbox`, o `test` | `ProductionBlocked` | la ottiene |
| `EINVOICE_ENVIRONMENT=simulator` | `ProductionBlocked` | con `environment="test"`, con `sandbox=True` o senza chiedere niente ha il simulatore; con `environment="sandbox"` ha `SandboxUnavailable` |
| `EINVOICE_ENVIRONMENT` con un altro valore | `ProviderConfigError` | `ProviderConfigError` |
| `EINVOICE_BLOCK_PRODUCTION=1` | `ProductionBlocked` | la ottiene |

Con una delle due variabili le regole per nome valgono per tutti, anche per chi scrive solo `sandbox=True`:
dove il fornitore non ha una prova il trasporto si ferma con `SandboxUnavailable`, invece di mandare un
documento vero. È il modo più semplice di avere questi controlli in un'applicazione scritta per la 0.12.

`EINVOICE_BLOCK_PRODUCTION` vale con qualunque testo; la spengono `0`, `false`, `no` e `off`. Nelle
prove automatiche basta una riga nel `conftest.py`:

```python
import os

os.environ.setdefault("EINVOICE_ENVIRONMENT", "simulator")
```

## Chi aggiorna dalla 0.12

Non c'è niente da cambiare: `sandbox=` fa ciò che faceva. Vale però la pena di passare a `environment=`,
perché l'interruttore di prima prometteva una prova anche dove il fornitore non ne ha una.

```python
# Come nella 0.12 manda una fattura vera, perché la PEC non ha un ambiente di prova.
# Dalla 0.13 un avviso (SandboxNotApplied) lo dice.
transport_for_provider("sdi_pec", username="…", password="…", smtp_host="…", imap_host="…")

# Per nome si ottiene ciò che è scritto, o un rifiuto:
transport_for_provider("sdi_pec", environment="production",
                       username="…", password="…", smtp_host="…", imap_host="…")
transport_for_provider("sdi_pec", environment="simulator")
```

**Prima di cambiare i clienti già configurati** si guarda che cosa stanno facendo oggi. Un
`sandbox=True` salvato mesi fa con uno di questi fornitori emette documenti veri: tradurlo in
`environment="sandbox"` li fermerebbe, e in `"test"` li manderebbe nel simulatore. Per loro il nome giusto
è `production`, dopo averlo confermato con chi usa quel collegamento. `from_switch` lo dice per ognuno:

```python
account = ProviderAccount.from_switch("aruba", {"username": "…", "password": "…"}, sandbox=True)
account.is_live                                 # False: lì l'interruttore portava davvero a una prova
ProviderAccount.from_switch("sdi_pec", saved, sandbox=True).is_live     # True: erano documenti veri
```

Restituisce `None` quando l'indirizzo è di chi l'ha scritto e nessuno può sapere che cosa c'è dietro: lì
decide una persona. Finché non ha deciso, il collegamento si può lasciare com'è, con il suo `sandbox=`.

Chi in prova passava l'indirizzo di prova come `base_url` gli può dare il suo nome:

```python
transport_for_provider("edicom", environment="sandbox", api_key="…",
                       base_url="https://azienda.fornitore.example",              # la produzione
                       sandbox_base_url="https://collaudo.fornitore.example")
```

`sandbox=False` resta la produzione. Le altre differenze sono nel [CHANGELOG](../CHANGELOG.md), le
regole di compatibilità in [STABILITY.md](STABILITY.md).
