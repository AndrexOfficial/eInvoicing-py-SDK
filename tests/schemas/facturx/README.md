# Che cosa ammette ogni profilo Factur-X — solo per i test

`elements.json` dice, per i profili MINIMUM, BASIC WL, BASIC ed EN 16931, quali
elementi stanno dentro ogni elemento e in quale ordine. Serve a
`tests/test_facturx_profiles.py`: un file con un elemento che il suo profilo non ha
è respinto per intero.

È un estratto, non una copia: letto dai quattro schemi `FACTUR-X_*.xsd` di
**Factur-X 1.10.0** (ZUGFeRD 2.6, pubblicata l'8 dicembre 2026, in vigore dal 4
gennaio 2027), come distribuiti nel repository `phax/phive-rules`
(`phive-rules-zugferd/src/main/resources/external/schemas`), il 25 dicembre 2026. Dagli
schemi sono stati presi i nomi dei figli di ogni tipo, nell'ordine della sequenza; le
cardinalità e i formati dei valori restano negli originali.
