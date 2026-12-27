# Istruzioni di configurazione

`setup_guide` prepara ciò che serve a una schermata di configurazione: i campi da chiedere, i passi da
seguire, l'ambiente di prova e le avvertenze di un fornitore, in 31 lingue.

Un preset dice che cosa mandare e dove. Chi configura ha altre domande: quale account aprire, quali credenziali quel
fornitore vuole davvero, se ha un ambiente di prova, che cosa può andare storto. Una schermata con gli stessi cinque campi
per tutti fa compilare un *Base URL* che Fatture in Cloud non usa e lasciare vuoto il *Company ID* senza cui non funziona.

```python
from einvoice import setup_guide

guide = setup_guide("fattureincloud", "de")
[field["key"] for field in guide["credentials"]]     # ['api_key', 'company_id', 'base_url']
[step["text"] for step in guide["steps"]]            # in tedesco, in ordine
guide["sandbox"]["fields"]                           # che cosa chiedere per la prova
guide["caveats"]                                     # che cosa può fermare un invio
```

```bash
einvoice providers aruba --setup --lang de           # la stessa guida, da leggere
einvoice providers aruba --setup --json              # e in JSON
einvoice locales
```

La guida si compone dal preset: le credenziali che dichiara, l'indirizzo, l'ambiente di prova. Ogni preset porta una
sequenza di chiavi di passo (`einvoice.i18n`), non un testo. Ne seguono due cose:

- un fornitore aggiunto al catalogo ha subito la guida completa in tutte le lingue, senza che nessuno traduca niente;
- la guida non può dire altro dal preset: quando cambiano le credenziali cambiano anche le istruzioni.

## I campi

`guide["credentials"]` elenca i campi da mostrare, e solo quelli.

| Chiave | Che cosa dice |
|---|---|
| `key` | il nome dell'argomento di `transport_for_provider` |
| `label`, `hint` | i testi, già tradotti |
| `secret` | se il valore va nascosto e non va mai rimandato al browser |
| `required`, `optional_label` | se il campo è obbligatorio, e la parola da scrivere accanto quando non lo è |
| `placeholder` | l'indirizzo che si usa lasciando vuoto il campo |

`base_url` è sempre l'ultimo, ed è il solo campo la cui obbligatorietà cambia:

| L'indirizzo | `required` | `optional_label` | `placeholder` |
|---|---|---|---|
| cambia da un account all'altro (Zucchetti, Fiscozen) | `True` | `None` | `None` |
| è noto (Aruba, Fatture in Cloud, InfoCert) | `False` | «facoltativo», tradotto | l'indirizzo che si usa |

Dove è noto serve solo a chi ha avuto un host suo: ogni trasporto legge prima il valore scritto e poi il proprio. Il campo
si mostra lo stesso, perché il passo `step.known_base_url` dice di lasciarlo vuoto, e un'istruzione su un campo che non c'è
non porta da nessuna parte. Una prova tiene insieme le due cose
(`test_the_guide_never_points_at_a_field_the_form_does_not_render`).

`base_url` manca dove non c'è un host HTTP (`preset.has_host` falso): la PEC chiede i server SMTP e IMAP, un canale manuale
non chiede niente.

## In prova, o documenti veri

Chi configura ha due scelte, e `guide["environments"]` le porta tradotte:

| Chiave | Che cosa dice |
|---|---|
| `key` | `test` o `production`: è l'argomento `environment` di `transport_for_provider` |
| `label`, `description` | il nome da mostrare, e dove finiscono i documenti con quel fornitore |
| `available` | falso dove il pacchetto non può ancora trasmettere documenti veri. La prova c'è sempre |

`guide["test_credentials"]` sono i campi di un gruppo a parte, facoltativo: con quelli la prova si fa
nell'ambiente del fornitore, senza si fa nel simulatore. Hanno le chiavi di `guide["credentials"]` e
`type` (`text`, `url`, `checkbox`). L'elenco è vuoto dove il fornitore non ha prove. I titoli sono in
`guide["labels"]`: `environment`, `test_credentials`, `test_credentials_hint`.

```python
from einvoice import ProviderAccount, setup_guide

guide = setup_guide("aruba", "it", named_environment="test")
account = ProviderAccount("aruba", environment=form["environment"],
                          credentials=form["credentials"], test_credentials=form["test_credentials"])
```

`named_environment` dice alla guida come il prodotto costruisce i suoi trasporti, perché da quello
dipende che cosa succede in prova:

| `named_environment` | Il prodotto scrive | Le avvertenze |
|---|---|---|
| `False` (predefinito) | il solo `sandbox=`, come nella 0.12 | dove l'interruttore non basta il documento è vero |
| `True` | `environment="sandbox"` | dove non basta la prova si ferma |
| `"test"` | `environment="test"` | nessuna: una prova trova sempre dove andare |

Le regole, il salvataggio delle credenziali e un pulsante «Prova adesso» sono in
[ENVIRONMENTS.md](ENVIRONMENTS.md#una-prova-con-qualunque-fornitore).

## L'ambiente di prova del fornitore

`guide["sandbox"]` serve accanto a un interruttore «ambiente di prova». Le regole sono in
[ENVIRONMENTS.md](ENVIRONMENTS.md#che-cosa-succede-in-prova).

| Chiave | Che cosa dice |
|---|---|
| `status`, `status_label` | che cosa offre il fornitore, col testo tradotto |
| `needs`, `fields` | che cosa serve perché una prova parta, e i campi da chiedere |
| `access`, `signup_url` | come si ottiene l'accesso (`open`, `signup`, `request`, `accreditation`, `membership`) e la pagina |
| `url`, `auth_url`, `switches_host` | gli indirizzi di prova, quando sono pubblici |
| `source`, `verified_on` | la pagina ufficiale dove è scritto e il giorno in cui è stata letta |
| `notes`, `notes_language` | i limiti della prova, in italiano |

| `needs` | Che cosa mostrare |
|---|---|
| `None` | niente: basta l'interruttore |
| `test_credential` | niente in più: la chiave di prova va nel campo di sempre, e si riconosce |
| `confirmation` | la casella `confirm_test_credentials` |
| `address` | il campo `sandbox_base_url` |
| `simulator` | il fornitore non ha prove: si propone il simulatore |

Ogni campo ha `key`, `label`, `hint`, `required` e `type` (`url` o `checkbox`). La chiave è l'argomento di
`transport_for_provider`:

```python
from einvoice import setup_guide, transport_for_provider

guide = setup_guide("storecove", "it")
fields = guide["sandbox"]["fields"]                  # confirm_test_credentials, una casella
values = {field["key"]: form[field["key"]] for field in fields}
transport = transport_for_provider("storecove", environment="sandbox", api_key="…", company_id="100000",
                                   **values)
```

Prima di salvare, `check_provider` dice che cosa farebbe un invio con quei valori, senza mandare niente
([TRANSPORT.md](TRANSPORT.md), [CLI.md](CLI.md#controllare-un-fornitore)).

## I passi

`guide["steps"]` porta `key` e `text`. Quelli che non servono non compaiono.

| Passo | Quando |
|---|---|
| `step.create_account` | sempre |
| `step.contract_required`, oppure `step.request_api_access` | con il flag `contract`; il secondo negli altri casi, esclusi i portali nazionali |
| `step.certificate_required`, `step.oauth2_required` | con i flag omonimi |
| `step.copy_api_key`, `step.copy_company_id`, `step.copy_username_password` | secondo le credenziali |
| `step.ask_base_url`, oppure `step.known_base_url` | secondo `needs_base_url` |
| `step.render_format` | dove il pacchetto scrive il formato che il canale accetta |
| `step.receive_inbound` | il fornitore consegna anche le fatture ricevute |
| `step.sandbox_url`, `step.sandbox_parameter`, `step.sandbox_credentials`, `step.sandbox_private`, `step.sandbox_unknown`, `step.sandbox_none` | uno solo, secondo l'ambiente di prova |
| `step.sandbox_test_account` | la prova resta nell'account: serve un'azienda di prova |
| `step.sandbox_signup`, oppure `step.sandbox_on_request` | come si ottiene l'accesso di prova |
| `step.test_before_live` | dove una prova c'è |
| `step.store_credentials` | sempre |

La PEC, SdICoop, KSeF, VERI*FACTU e FACe hanno un inizio loro, al posto delle prime quattro righe. Un canale
manuale ha solo il formato, il modo di consegnare il file e ciò che si sa della prova.

## Le avvertenze

Stanno fuori dai passi perché non sono cose da fare: sono motivi per fermarsi prima. Dentro un elenco numerato un avviso
si legge come una riga da spuntare.

| Avvertenza | Quando |
|---|---|
| `step.missing_adapter` | il pacchetto non sa ancora inviare a questo fornitore: ogni invio si ferma |
| `step.national_format_warning` | il canale accetta solo un formato che il pacchetto non scrive |
| `step.sandbox_switch_inert` | con il solo `sandbox=`: l'interruttore non sposta niente, e il documento è vero |
| `step.sandbox_switch_stops` | con `named_environment=True`: senza ciò che dice `sandbox.needs` la prova si ferma |
| `step.confirm_paths` | gli indirizzi delle chiamate non sono verificati ([PROVIDERS.md](PROVIDERS.md#come-si-leggono-le-tabelle)) |
| `step.smtp_may_be_blocked` | l'invio via PEC: qualche hosting blocca la posta in uscita |
| `step.no_status_tracking` | un canale manuale: gli esiti si registrano a mano |

`step.national_format_warning` viene dal campo `incompatible_national_format` del preset, che dice anche quale formato
manca. È un campo, e non una riga di `notes`, perché decide se il fornitore si può usare, e `notes` si legge solo in
italiano. Oggi riguarda eBill (Svizzera); KSeF e FACe ne sono usciti quando il pacchetto ha cominciato a scrivere FA(3) e
Facturae.

## I flag

Tre fatti che le credenziali non dicono, dichiarati nel preset (`setup_flags`):

| Flag | Significa |
|---|---|
| `contract` | le credenziali arrivano con un contratto, dal referente commerciale e non dal portale per sviluppatori |
| `oauth2` | si registra un'applicazione e si conservano le credenziali del client |
| `certificate` | la connessione vuole un certificato qualificato, da procurarsi prima del resto |

## Le lingue

Ventiquattro sono le lingue ufficiali dei paesi che il pacchetto profila (UE, Regno Unito, Svizzera, Stati Uniti): un
paese di cui si dichiarano le regole, in una lingua che i suoi contribuenti non leggono, è coperto a metà. Le altre sette,
`ar`, `fil`, `id`, `ja`, `ru`, `th` e `zh`, sono quelle in cui i prodotti che usano il pacchetto mostrano le loro pagine.

```python
from einvoice import available_locales, locale_for_country, normalize_locale

len(available_locales())     # 31
locale_for_country("BE")     # 'nl', la prima lingua ufficiale
normalize_locale("pt-BR")    # 'pt'
normalize_locale("klingon")  # 'en'
```

Una lingua sconosciuta diventa l'inglese: sta dietro un parametro dell'indirizzo, e una pagina di impostazioni si apre lo
stesso. `normalize_locale` legge anche un'intestazione `Accept-Language` intera.

**Non si traducono** i nomi delle piattaforme (`Chorus Pro`), dei formati (`XRechnung`) e delle credenziali
(`api_key`): chi configura deve ritrovare quella parola nella console del fornitore. Le note del preset
sono in italiano, e `notes_language` lo dice.

`tests/test_i18n.py` controlla che ogni chiave esista in ogni lingua, con gli stessi segnaposto. Sono i due modi di rompere
un catalogo che a occhio non si vedono: una lingua mancante ripiega sull'inglese, e la schermata sembra a posto a chi la
prova; un `{base_url}` perso lascia una frase che si legge bene e non dice più l'indirizzo.

## Servirle da una piattaforma

`einvoice.reference` raccoglie ciò che serve a una schermata di configurazione:

```python
from einvoice.reference import (
    all_provider_references,   # le guide, filtrabili per paese
    provider_reference,        # una sola
    provider_kind_reference,   # le categorie, etichettate
    all_renderer_references,   # i formati
    locale_reference,          # le lingue e quella predefinita di ogni paese
)

all_provider_references("pl", country="PL")
all_renderer_references("de", country="DE")
```

Il risultato passa da `json.dumps` così com'è: gli importi sono testo, le date sono ISO.
