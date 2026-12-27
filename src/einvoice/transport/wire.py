"""Chi apre le connessioni dei trasporti.

Ogni adattatore parla col mondo da un punto solo: il «filo» della sua
configurazione (``TransportConfig.wire``). ``None`` è la rete vera
(:data:`NETWORK`). Un altro oggetto con gli stessi tre metodi può essere il
simulatore di un fornitore, un proxy aziendale o un insieme di connessioni
riusate: l'adattatore fa le stesse richieste, cambia solo dove arrivano.

**Per chi scrive un filo.**

``http(timeout=…, verify=…)``
    Un oggetto usato come ``httpx.AsyncClient``: ``async with``,
    ``await client.request(metodo, url, headers=…, json=…, data=…,
    content=…, params=…)``, ``await client.post(url, content=…, headers=…)``,
    ``await client.aclose()``. Le risposte sono ``httpx.Response``, i guasti le
    eccezioni di ``httpx``: ``ConnectError`` vuol dire che niente è partito,
    ``ReadTimeout`` che la richiesta potrebbe essere arrivata. ``verify`` porta
    il contesto TLS col certificato del cliente (SdICoop, VERI*FACTU); un filo
    simulato lo ignora, e gli adattatori non lo costruiscono neppure.
``smtp(host, port, timeout=…, security=…, context=…)``
    Un collegamento come ``smtplib.SMTP`` **già cifrato**: con ``security``
    ``"ssl"`` dal primo byte, con ``"starttls"`` dopo il comando. L'adattatore
    chiama ``login``, ``mail``, ``rcpt``, ``data``, ``quit``, ``close``. I
    guasti sono ``TimeoutError``, ``OSError`` e ``smtplib.SMTPException``.
``imap(host, port, timeout=…, security=…, context=…)``
    Un collegamento come ``imaplib.IMAP4``, già cifrato allo stesso modo.
    L'adattatore chiama ``login``, ``select(cartella, readonly=True)``,
    ``uid("SEARCH", …)``, ``uid("FETCH", …)``, ``logout``. I guasti sono
    ``OSError`` e ``imaplib.IMAP4.error``.

``smtp`` e ``imap`` sono sincroni e chiamati da un thread a parte.

``simulated = True`` è una promessa: niente di ciò che passa da questo filo
esce dalla macchina. L'ambiente ``simulator`` accetta solo fili così.

**Come viene chiamato il simulatore.** Con ``environment="simulator"`` e
nessun ``wire`` nella configurazione, il trasporto chiama una volta sola, alla
costruzione, ``einvoice.simulator.simulated_wire(preset, scenario=…)``:

* ``preset`` è il :class:`~einvoice.transport.providers.ProviderPreset` del
  fornitore, con ``extra`` già unito a quello della configurazione: i nomi dei
  campi di un hub sono quelli usati davvero. Un trasporto costruito senza
  preset (``hub``, ``peppol``, ``sdi``) ne riceve uno fatto al volo, con la
  chiave del trasporto;
* ``scenario`` è ``extra["scenario"]``, di norma ``"auto"``;
* gli indirizzi sono quelli di produzione con l'host spostato sotto
  ``.simulator.invalid``
  (``https://ws.fatturazioneelettronica.aruba.it.simulator.invalid/auth/signin``),
  o ``https://<chiave>.simulator.invalid`` quando l'host non è pubblico. Il
  dominio ``.invalid`` non esiste per definizione (RFC 6761): anche una
  connessione aperta per sbaglio non arriva a nessuno. Chi simula guarda il
  percorso, mai l'host;
* le credenziali che mancano sono riempite con valori di comodo: provare non
  chiede un account.
"""
from __future__ import annotations

import imaplib
import smtplib
from typing import Any, Protocol, runtime_checkable

__all__ = ["Wire", "NetworkWire", "NETWORK"]


@runtime_checkable
class Wire(Protocol):
    """Chi apre le connessioni di un trasporto (vedi la testa del modulo)."""

    #: ``True`` quando niente esce dalla macchina.
    simulated: bool

    def http(self, *, timeout: float, verify: Any = True) -> Any:
        """Un client HTTP come ``httpx.AsyncClient``, senza redirect."""
        ...

    def smtp(self, host: str, port: int, *, timeout: float, security: str, context: Any) -> Any:
        """Un collegamento SMTP già cifrato, pronto per ``login``."""
        ...

    def imap(self, host: str, port: int, *, timeout: float, security: str, context: Any) -> Any:
        """Un collegamento IMAP già cifrato, pronto per ``login``."""
        ...


class NetworkWire:
    """La rete vera: ``httpx``, ``smtplib``, ``imaplib``."""

    simulated = False

    def http(self, *, timeout: float, verify: Any = True) -> Any:
        from . import _http

        # Mai redirect: un 30x porterebbe le credenziali su un host che
        # nessuno ha configurato.
        return _http._import_httpx().AsyncClient(timeout=timeout, verify=verify,
                                                 follow_redirects=False)

    def smtp(self, host: str, port: int, *, timeout: float, security: str, context: Any) -> Any:
        if security == "ssl":
            return smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
        _known_security(security)
        smtp = smtplib.SMTP(host, port, timeout=timeout)
        try:
            smtp.starttls(context=context)
        except BaseException:
            smtp.close()
            raise
        return smtp

    def imap(self, host: str, port: int, *, timeout: float, security: str, context: Any) -> Any:
        if security == "ssl":
            return imaplib.IMAP4_SSL(host, port, ssl_context=context, timeout=timeout)
        _known_security(security)
        imap = imaplib.IMAP4(host, port, timeout=timeout)
        try:
            imap.starttls(ssl_context=context)
        except BaseException:
            imap.shutdown()
            raise
        return imap


def _known_security(security: str) -> None:
    """Mai una connessione di posta in chiaro: la password viaggerebbe leggibile."""
    if security != "starttls":
        raise ValueError(f"sicurezza {security!r} non ammessa: 'ssl' o 'starttls'")


#: Il filo di chi non ne dichiara uno.
NETWORK = NetworkWire()
