# Integrazioni e autofatture del ciclo passivo

Quando il debitore dell'IVA è chi compra, la fattura che arriva non porta
l'imposta. Il cessionario la «integra»: trasmette a SdI un documento suo,
recapitato solo a lui, che porta l'imposta dovuta e — per gli acquisti
dall'estero — vale anche come comunicazione dei dati delle operazioni
transfrontaliere. Il cedente resta il fornitore, il cessionario siamo noi.

`einvoice.integrations` costruisce quei documenti **dalla fattura ricevuta**, già
letta con `parse_invoice`. Come si scaricano le fatture dei fornitori, e come si
leggono anche firmate o dentro un archivio, è in [RECEIVING.md](RECEIVING.md).

```python
from datetime import date
from einvoice import parse_invoice, integration_for, integration_deadline, build_fattura_xml

ricevuta = parse_invoice(xml_del_fornitore)            # UBL, CII o FatturaPA
td17 = integration_for(ricevuta, "TD17", number="INT-7/2026",
                       received_on=date(2026, 3, 4), vat_rate="22",
                       sdi_id="123456789")
integration_deadline(td17)       # date(2026, 4, 15)
xml = build_fattura_xml(td17)    # SoggettoEmittente CC, trasmittente = noi
```

Fonti, rilette l'8 dicembre 2026: Agenzia delle Entrate, *Guida alla
compilazione delle fatture elettroniche e dell'esterometro*, versione 1.10 del
1° aprile 2025 (schede TD16–TD20, TD27); *Specifiche tecniche* FatturaPA 1.9.1,
capitolo 3.2 e Appendice 1.

## Quale documento, quale data

| Tipo | Quando | Cedente | `Data` del documento | Termine |
|---|---|---|---|---|
| TD16 | reverse charge interno (fattura con N6.x) | italiano | ricezione, o un giorno del mese di ricezione | la guida consiglia la fine del mese |
| TD17 | servizi da un fornitore estero | estero | ricezione se UE; effettuazione se extra UE, San Marino, Vaticano | 15 del mese successivo |
| TD18 | beni da un altro paese UE | UE | ricezione | 15 del mese successivo |
| TD19 | beni già in Italia da un fornitore estero (art. 17 c.2) | estero | ricezione se UE o San Marino; effettuazione altrimenti | 15 del mese successivo |
| TD20 | fattura in reverse charge omessa o irregolare | chi doveva fatturare | effettuazione | — |
| TD27 | autoconsumo, cessione gratuita senza rivalsa | sé stesso | effettuazione | — |

`integration_for` chiede `received_on` o `operation_date` secondo la riga della
tabella, e solleva se manca quello giusto: una data sbagliata sposta
l'operazione nel mese sbagliato della liquidazione. `integration_deadline`
restituisce il termine dove le specifiche lo dicono (3.2: «entro il quindicesimo
giorno del mese successivo a quello di ricevimento del documento comprovante
l'operazione … o di effettuazione dell'operazione») e `None` altrove: per il
TD16 c'è solo il consiglio della guida, e un termine inventato è peggio di
nessuno.

## Cosa contiene

- **Le righe della fattura ricevuta**, con quantità, prezzi, sconti di riga e
  periodo, e l'**aliquota italiana** al posto di quella del fornitore:
  `vat_rate` per tutte, oppure la categoria di ogni riga (`LineItem.category`,
  risolta con `rate_for("IT", …)`). Una riga di cui non si sa l'aliquota ferma
  la funzione invece di uscire al 22% per caso.
- **La natura**, se l'acquisto non è imponibile: `nature=VatNature.NOT_TAXABLE_EXPORT_ASSIMILATED`
  (N3.4), `N3.5` per l'esportatore abituale che usa il plafond, `N3.6`, `N4`,
  `N2.2` per un acquisto non rilevante in Italia.
- **Nel TD16 la natura N6 resta accanto all'aliquota**: la guida la chiede, e
  SdI la ammette con un'aliquota solo su questo tipo (00401, 00430).
- **`DatiFattureCollegate`** con numero e data della fattura ricevuta e, con
  `sdi_id`, un secondo riferimento col suo identificativo SdI («indicati
  separatamente», guida, TD16). Un numero di fattura oltre i 20 caratteri di
  `IdDocumento` ferma la funzione: `reference_number` lo sostituisce. Se la
  `Data` del documento precede la fattura ricevuta — un'autofattura datata
  all'operazione — il riferimento esce **senza data**, perché con la data SdI
  scarterebbe con 00418.
- **In valuta**: senza `exchange_rate` il documento resta nella valuta della
  fattura; con `exchange_rate` prezzi, sconti e maggiorazioni sono convertiti in
  euro. Il cambio lo sceglie il chiamante.

Le parti si copiano: il cessionario può essere sostituito (`buyer=`), di solito
per metterci il nostro codice destinatario. Il cedente estero deve avere un
identificativo in `vat_number`: `IdFiscaleIVA` è obbligatorio, e per un
fornitore senza partita IVA va bene un suo identificativo, che SdI non verifica.

## Cosa la funzione rifiuta

| Caso | Perché |
|---|---|
| TD16 con un cedente estero, TD17–TD19 con un cedente italiano | il tipo non corrisponde al paese: 00473 |
| TD18 da fuori UE | «beni intracomunitari» |
| cessionario senza partita IVA italiana | 00475 |
| fattura ricevuta con cassa previdenziale | concorre all'imponibile e non ha una riga da copiare: va composta a mano |
| sconti di documento su righe che finiscono a più aliquote | non si sa su quale aliquota cadono: ripartirli sulle righe |
| TD16 da una fattura senza righe N6 | non è un reverse charge |

## TD20 e TD27

```python
from einvoice import regularization_self_invoice, self_consumption_invoice

td20 = regularization_self_invoice(
    subappaltatore, noi, righe, number="AR-1/2026",
    operation_date=date(2026, 2, 10),
    nature=VatNature.REVERSE_CHARGE_CONSTRUCTION_SUB)
td16 = integration_for(td20, "TD16", number="INT-4/2026",
                       received_on=date(2026, 6, 5), vat_rate=22)

td27 = self_consumption_invoice(noi, omaggi, number="27/2026",
                                operation_date=date(2026, 12, 1))
```

Il **TD20** è l'autofattura del cessionario per un'operazione in reverse charge
non fatturata o fatturata male, nelle due ipotesi della guida: l'art. 6 c.9-bis
D.Lgs. 471/97 (cedente italiano, natura N6.x, poi un TD16 con l'imposta) e
l'art. 46 c.5 DL 331/93 (cedente UE, natura N2.1 o N3.2, poi un TD17, TD18 o
TD19). Le righe escono ad aliquota 0 con la natura; il documento con l'imposta
si costruisce con `integration_for` partendo dal TD20. Il riferimento alla
fattura va solo se una fattura irregolare c'è (`irregular_invoice`). Per
l'omessa fatturazione di un cedente italiano senza reverse charge il documento,
dal 1° aprile 2025, è un altro: la comunicazione **TD29**.

Il **TD27** ha cedente e cessionario uguali (00472), la numerazione delle
fatture emesse e la data dell'operazione. Una cessione gratuita **con** rivalsa
è una fattura ordinaria (TD01, o TD24 col DDT).

## Chi emette

Per tutti i tipi che emette il cessionario (`BUYER_ISSUED_TYPES`: TD16–TD20,
TD22, TD23, TD28, TD29) il documento sa di essere suo:

- `Invoice.issuer()` è il cessionario, e `validate()`/`check()` usano il **suo**
  profilo paese: un TD17 con un cedente tedesco si controlla con le regole
  italiane;
- il renderer FatturaPA scrive `SoggettoEmittente` = `CC`, prende il
  cessionario come trasmittente predefinito e dà al file il suo nome
  (`IT<partita IVA del cessionario>_<progressivo>.xml`);
- il rilievo «cessione intracomunitaria con IVA esposta» non scatta: in un TD18
  l'IVA italiana è lo scopo del documento.

Rilievi di `check()` per questi tipi: `td16_nature` (natura non N6 su un TD16),
`td16_no_vat` (TD16 ad aliquota 0), `integration_no_reference` (TD16–TD19 e TD28
senza gli estremi della fattura ricevuta).

## Rettifiche

La guida (schede TD04 e TD05) dice come si rettifica un'integrazione: con un
documento **dello stesso tipo**, con importi negativi (in diminuzione) o
positivi (in aumento), che vale come nota di variazione, e in
`DatiFattureCollegate` gli estremi della nota ricevuta. Il pacchetto lo permette
— le righe possono avere prezzi negativi, e `Invoice.variation` accetta un
motivo anche su questi tipi — ma non offre una funzione dedicata: si costruisce
con `integration_for` dalla nota di credito ricevuta, che ha importi positivi,
cambiando il segno dei prezzi.
