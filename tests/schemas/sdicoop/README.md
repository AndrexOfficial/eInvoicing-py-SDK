# Servizi SdICoop: WSDL e XSD ufficiali — solo per i test

Copie non modificate dei file con cui il Sistema di Interscambio descrive i
servizi web del canale SdICoop. Servono a `tests/test_sdicoop.py`: il client e i
gestori di `einvoice.transport.sdicoop` non si possono provare contro SdI senza
accreditamento, quindi si provano contro la descrizione ufficiale. Ogni messaggio
che il pacchetto scrive (richiesta a SdIRiceviFile e a SdIRiceviNotifica,
risposta a RiceviFatture) e ogni richiesta di SdI che il pacchetto legge viene
validato contro questi schemi, e i `soapAction` del modulo vengono confrontati
con quelli dei WSDL.

Fonte: Agenzia delle Entrate, *Documentazione Sistema di Interscambio*,
https://www.fatturapa.gov.it/it/norme-e-regole/DocumentazioneSDI/ — sezione
«Servizio SDICoop». Scaricati l'08/12/2026.

| File | URL | SHA-256 |
|---|---|---|
| `SdIRiceviFile_v1.0.wsdl` | https://www.fatturapa.gov.it/export/documenti/ws/trasmissione/v1.0/SdIRiceviFile_v1.0.wsdl | `cfe2c728…f1a36` |
| `TrasmissioneFatture_v1.1.wsdl` | https://www.fatturapa.gov.it/export/documenti/ws/trasmissione/v1.0/TrasmissioneFatture_v1.1.wsdl | `da80f404…dc125` |
| `TrasmissioneTypes_v1.0.xsd` | https://www.fatturapa.gov.it/export/documenti/ws/trasmissione/v1.0/TrasmissioneTypes_v1.0.xsd | `d9c6bbda…6d685` |
| `TrasmissioneTypes_v1.1.xsd` | https://www.fatturapa.gov.it/export/documenti/ws/trasmissione/v1.0/TrasmissioneTypes_v1.1.xsd | `e72fbcc9…7e5da` |
| `SdIRiceviNotifica_v1.0.wsdl` | https://www.fatturapa.gov.it/export/documenti/ws/ricezione/v1.0/SdIRiceviNotifica_v1.0.wsdl | `c7e36def…0971a3` |
| `RicezioneFatture_v1.0.wsdl` | https://www.fatturapa.gov.it/export/documenti/ws/ricezione/v1.0/RicezioneFatture_v1.0.wsdl | `78c1c919…23843` |
| `RicezioneTypes_v1.0.xsd` | https://www.fatturapa.gov.it/export/documenti/ws/ricezione/v1.0/RicezioneTypes_v1.0.xsd | `1c480c93…960de` |

Impronte complete (`shasum -a 256`):

```
78c1c91957a151f9c9606dbc42a51dbaac08ac5dc823468b58ed46f926723843  RicezioneFatture_v1.0.wsdl
1c480c930403cecc92d1cd67d21ac7a1ade2c5d595ce1fdc4e7000174f2960de  RicezioneTypes_v1.0.xsd
cfe2c728b29f30d73c581e53b1b8ee3f226de7c94482e6f2b26ddfcfa52f1a36  SdIRiceviFile_v1.0.wsdl
c7e36def75c5e59af78fab5405607dab758832ceb5603b58e22d4c0cfc0971a3  SdIRiceviNotifica_v1.0.wsdl
da80f4044754c923ed9df07c1d02112f1cf69393ea4472525482da089addc125  TrasmissioneFatture_v1.1.wsdl
d9c6bbdabf73aa5a1df8a5d3fde3c0030e742c59c71b2f180330806d20c6d685  TrasmissioneTypes_v1.0.xsd
e72fbcc91eae4dc497fb5ea662f2f2407187766dae72d39cacd5a5a9f877e5da  TrasmissioneTypes_v1.1.xsd
```

Due cose che i file dicono e che vale la pena sapere:

- `SdIRiceviFile_v1.0.wsdl` importa `TrasmissioneTypes_v1.0.xsd`, mentre
  `TrasmissioneFatture_v1.1.wsdl` importa la 1.1. Le due versioni differiscono in
  un solo elemento: `notificaFileNonRecapitabile` (1.0) è diventato
  `attestazioneTrasmissioneFattura` (1.1).
- Gli indirizzi `soap:address` dei WSDL (`http://servizi.fatturapa.it/…`) sono
  quelli di produzione e usano `http://`, mentre le specifiche tecniche SdI 1.8.4
  §3.1.2 impongono HTTPS su TLS 1.2: gli indirizzi veri arrivano con l'accordo di
  servizio, e il pacchetto non li usa come predefiniti.

Quando esce una nuova versione: sostituire il file, aggiornare la tabella e far
girare `pytest tests/test_sdicoop.py`.
