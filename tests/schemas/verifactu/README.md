# Schemi ufficiali VERI*FACTU — solo per i test

Copie non modificate degli schemi del servizio web dei registri di
fatturazione (tikeV1.0) e dell'elenco dei codici d'errore. Servono a
`tests/test_verifactu.py`: ogni messaggio che il pacchetto scrive passa
`SuministroLR.xsd`, e le risposte usate nelle prove passano
`RespuestaSuministro.xsd` (una risposta inventata nella forma sbagliata
proverebbe il lettore contro sé stesso).

| File | Fonte | Scaricato |
|---|---|---|
| `SuministroLR.xsd` | AEAT — https://www2.agenciatributaria.gob.es/static_files/common/internet/dep/aplicaciones/es/aeat/tikeV1.0/cont/ws/SuministroLR.xsd | 2026-12-08 |
| `SuministroInformacion.xsd` | AEAT — stesso percorso, `SuministroInformacion.xsd` | 2026-12-08 |
| `RespuestaSuministro.xsd` | AEAT — stesso percorso, `RespuestaSuministro.xsd` | 2026-12-08 |
| `errores.properties` | AEAT — https://prewww2.aeat.es/static_files/common/internet/dep/aplicaciones/es/aeat/tikeV1.0/cont/ws/errores.properties (in Latin-1, citato dal «Documento de validaciones y errores» v1.2.2) | 2026-12-08 |
| `xmldsig-core-schema.xsd` | W3C — https://www.w3.org/TR/xmldsig-core/xmldsig-core-schema.xsd | 2026-12-08 |

Gli schemi di produzione e quelli dell'ambiente di prova
(`prewww2.aeat.es/…/tikeV1.0/…`) sono identici salvo uno spazio in
`SuministroLR.xsd`. `SuministroInformacion.xsd` importa XMLDSig da un URL: i
test lo riscrivono in memoria verso la copia locale.

Gli esempi dell'impronta (SHA-256) non sono file: sono nel documento «Detalle
de las especificaciones técnicas para generación de la huella o hash de los
registros de facturación» v0.1.2 e sono scritti nei test carattere per
carattere.
