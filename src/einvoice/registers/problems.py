"""Che cosa può andare storto a un registratore, con le stesse parole per ogni marca.

Epson risponde «PRINTER ERROR 17», RCH «E93», Custom «54»: per chi sta alla cassa è la
stessa cosa, serve una chiusura. Ogni protocollo traduce i propri codici in un
:class:`Problem`, che è ciò che un prodotto mostra e su cui decide; il codice del
costruttore resta in ``Outcome.detail`` per l'assistenza.

Le frasi sono in italiano e in inglese: il registratore telematico è un apparecchio
italiano, e un prodotto con altre lingue traduce il codice nel proprio catalogo.
"""
from __future__ import annotations

from enum import Enum

__all__ = ["Problem"]


class Problem(str, Enum):
    """Perché un comando non è andato a buon fine, o che cosa tenere d'occhio."""

    # ── arrivare al registratore ─────────────────────────────────────
    NOT_REACHABLE = "not_reachable"
    ANSWER_LOST = "answer_lost"
    INTERRUPTED = "interrupted"
    UNREADABLE_ANSWER = "unreadable_answer"
    WRONG_SERVICE = "wrong_service"
    WRONG_PROTOCOL = "wrong_protocol"
    CREDENTIALS = "credentials"
    WRONG_REGISTER = "wrong_register"
    BUSY = "busy"
    # ── lo stato dell'apparecchio ────────────────────────────────────
    PAPER_OUT = "paper_out"
    PAPER_LOW = "paper_low"
    COVER_OPEN = "cover_open"
    PRINTER_FAULT = "printer_fault"
    DOCUMENT_OPEN = "document_open"
    CONFIRM_ON_DEVICE = "confirm_on_device"
    CLOSURE_NEEDED = "closure_needed"
    NOTHING_TO_CLOSE = "nothing_to_close"
    NOT_IN_SERVICE = "not_in_service"
    TRAINING_MODE = "training_mode"
    LIVE_REGISTER = "live_register"
    JOURNAL_FULL = "journal_full"
    JOURNAL_NEARLY_FULL = "journal_nearly_full"
    CLOCK = "clock"
    TECHNICIAN_NEEDED = "technician_needed"
    CERTIFICATE_EXPIRING = "certificate_expiring"
    CHECKUP_DUE = "checkup_due"
    FILES_WAITING = "files_waiting"
    FILES_REJECTED = "files_rejected"
    # ── ciò che si è chiesto ─────────────────────────────────────────
    DEPARTMENT_MISSING = "department_missing"
    PAYMENT_NOT_MAPPED = "payment_not_mapped"
    PAYMENT_REFUSED = "payment_refused"
    LIMIT_EXCEEDED = "limit_exceeded"
    TAX_ID_REFUSED = "tax_id_refused"
    LOTTERY_REFUSED = "lottery_refused"
    REFERENCE_NOT_FOUND = "reference_not_found"
    REFERENCE_REFUSED = "reference_refused"
    ALREADY_VOIDED = "already_voided"
    ALREADY_REFUNDED = "already_refunded"
    NOT_A_SALE = "not_a_sale"
    REFUND_TOO_HIGH = "refund_too_high"
    CASH_TOO_LOW = "cash_too_low"
    TERMINAL_FAILED = "terminal_failed"
    LOGIN_REFUSED = "login_refused"
    AMOUNT_DIFFERS = "amount_differs"
    PRINTED_TWICE = "printed_twice"
    NOTHING_PRINTED = "nothing_printed"
    UNSUPPORTED = "unsupported"
    COMMAND_REFUSED = "command_refused"

    def text(self, locale: str = "it") -> str:
        """Che cosa è successo, in una frase."""
        return _SENTENCES[self][0 if locale.lower().startswith("it") else 2]

    def advice(self, locale: str = "it") -> str:
        """Che cosa fare, in una frase."""
        return _SENTENCES[self][1 if locale.lower().startswith("it") else 3]


#: Per ogni problema: che cosa è successo e che cosa fare, in italiano e in inglese.
_SENTENCES: dict[Problem, tuple[str, str, str, str]] = {
    Problem.NOT_REACHABLE: (
        "Il registratore non risponde.",
        "Controlla che sia acceso e collegato alla rete locale, poi riprova.",
        "The register does not answer.",
        "Check that it is switched on and connected to the local network, then try again."),
    Problem.ANSWER_LOST: (
        "Il comando è partito ma la risposta non è arrivata.",
        "Guarda se il documento è uscito prima di ripetere il comando.",
        "The command was sent but the answer never came back.",
        "Check whether the document was printed before repeating the command."),
    Problem.INTERRUPTED: (
        "Il collegamento è caduto prima che il documento uscisse.",
        "Non è stato registrato niente: puoi riprovare.",
        "The connection dropped before the document was printed.",
        "Nothing was recorded: you can try again."),
    Problem.UNREADABLE_ANSWER: (
        "Il registratore ha risposto in un modo che non si riesce a leggere.",
        "Controlla che marca e indirizzo siano quelli giusti.",
        "The register sent an answer that cannot be read.",
        "Check that the make and the address are the right ones."),
    Problem.WRONG_SERVICE: (
        "A questo indirizzo non c'è il servizio web del registratore.",
        "Controlla l'indirizzo e che il servizio web sia attivo sull'apparecchio.",
        "The register's web service was not found at this address.",
        "Check the address and that the web service is enabled on the device."),
    Problem.WRONG_PROTOCOL: (
        "Il registratore non è impostato per ricevere comandi dal gestionale.",
        "Sull'apparecchio vanno scelti il protocollo e il modo indicati nella guida di collegamento.",
        "The register is not set to take commands from the management software.",
        "Select on the device the protocol and the mode given in the connection guide."),
    Problem.CREDENTIALS: (
        "Il registratore chiede un utente e una password, o rifiuta quelli indicati.",
        "Correggi l'accesso nelle impostazioni del registratore.",
        "The register asks for a user name and password, or refuses the ones given.",
        "Correct the access details in the register's settings."),
    Problem.WRONG_REGISTER: (
        "A questo indirizzo risponde un registratore con un'altra matricola.",
        "Controlla l'indirizzo: probabilmente due apparecchi se lo sono scambiato.",
        "A register with another serial number answers at this address.",
        "Check the address: two devices may have swapped theirs."),
    Problem.BUSY: (
        "Il registratore è impegnato in un'altra operazione.",
        "Aspetta che finisca e riprova.",
        "The register is busy with another operation.",
        "Wait for it to finish and try again."),
    Problem.PAPER_OUT: (
        "La carta è finita.",
        "Metti un rotolo nuovo, chiudi il coperchio e riprova.",
        "The paper has run out.",
        "Load a new roll, close the cover and try again."),
    Problem.PAPER_LOW: (
        "La carta sta per finire.",
        "Tieni pronto un rotolo.",
        "The paper is running low.",
        "Have a new roll ready."),
    Problem.COVER_OPEN: (
        "Il coperchio è aperto.",
        "Chiudilo e riprova.",
        "The cover is open.",
        "Close it and try again."),
    Problem.PRINTER_FAULT: (
        "La stampante segnala un guasto.",
        "Spegni e riaccendi l'apparecchio. Se continua, chiama l'assistenza.",
        "The printer reports a fault.",
        "Switch the device off and on. If it persists, call the technician."),
    Problem.DOCUMENT_OPEN: (
        "Sul registratore è rimasto aperto un altro documento.",
        "Chiudilo o annullalo dalla tastiera, poi riprova.",
        "Another document is still open on the register.",
        "Close or cancel it from the keyboard, then try again."),
    Problem.CONFIRM_ON_DEVICE: (
        "Il registratore aspetta una conferma sull'apparecchio.",
        "Leggi il messaggio sul display e rispondi dalla tastiera.",
        "The register is waiting for a confirmation on the device.",
        "Read the message on its display and answer from the keyboard."),
    Problem.CLOSURE_NEEDED: (
        "Prima serve una chiusura giornaliera.",
        "Fai la chiusura, poi ripeti l'operazione.",
        "A daily closure is needed first.",
        "Make the closure, then repeat the operation."),
    Problem.NOTHING_TO_CLOSE: (
        "La giornata è già chiusa.",
        "Non ci sono incassi da chiudere.",
        "The day is already closed.",
        "There are no takings to close."),
    Problem.NOT_IN_SERVICE: (
        "Il registratore non è in servizio come registratore telematico.",
        "I documenti non avrebbero valore fiscale: lo mette in servizio il tecnico.",
        "The register is not in service as a telematic register.",
        "Its documents would have no fiscal value: the technician must put it into service."),
    Problem.TRAINING_MODE: (
        "Il registratore è in modalità di prova.",
        "I documenti non hanno valore fiscale finché non si esce dalla prova sull'apparecchio.",
        "The register is in training mode.",
        "Documents have no fiscal value until training is ended on the device."),
    Problem.LIVE_REGISTER: (
        "Il registratore è in servizio: i documenti sarebbero veri.",
        "Per una prova mettilo prima in modalità di prova, dall'apparecchio.",
        "The register is in service: its documents would be real.",
        "To run a trial, put it in training mode first, on the device."),
    Problem.JOURNAL_FULL: (
        "La memoria del giornale è piena o assente.",
        "Va sostituita prima di emettere altri documenti.",
        "The journal memory is full or missing.",
        "It must be replaced before issuing more documents."),
    Problem.JOURNAL_NEARLY_FULL: (
        "La memoria del giornale è quasi piena.",
        "Chiedi una scheda nuova al tecnico.",
        "The journal memory is nearly full.",
        "Ask the technician for a new card."),
    Problem.CLOCK: (
        "Data e ora del registratore non sono corrette.",
        "Vanno sistemate sull'apparecchio, a giornata chiusa.",
        "The register's date and time are wrong.",
        "They must be set on the device, with the day closed."),
    Problem.TECHNICIAN_NEEDED: (
        "Il registratore è bloccato e chiede il tecnico.",
        "Chiama l'assistenza e intanto usa il registro di emergenza.",
        "The register is blocked and asks for a technician.",
        "Call the technician and write the takings in the emergency log in the meantime."),
    Problem.CERTIFICATE_EXPIRING: (
        "Il certificato del registratore è scaduto o sta per scadere.",
        "Prenota il rinnovo con il tecnico.",
        "The register's certificate has expired or is about to.",
        "Book its renewal with the technician."),
    Problem.CHECKUP_DUE: (
        "La verifica periodica del registratore è scaduta o sta per scadere.",
        "Prenotala con il tecnico.",
        "The register's periodic check has expired or is about to.",
        "Book it with the technician."),
    Problem.FILES_WAITING: (
        "Ci sono chiusure non ancora trasmesse all'Agenzia delle Entrate.",
        "Controlla il collegamento a Internet del registratore.",
        "Some closures have not reached the tax agency yet.",
        "Check the register's Internet connection."),
    Problem.FILES_REJECTED: (
        "L'Agenzia delle Entrate ha scartato una trasmissione.",
        "Avvisa il tecnico: ci sono pochi giorni per rimandarla.",
        "The tax agency rejected a transmission.",
        "Tell the technician: there are only a few days to send it again."),
    Problem.DEPARTMENT_MISSING: (
        "Manca un reparto per l'IVA di un articolo.",
        "Indicalo nelle impostazioni del registratore, uguale a quello programmato sull'apparecchio.",
        "There is no department for the VAT of an item.",
        "Set it in the register's settings, matching the one programmed on the device."),
    Problem.PAYMENT_NOT_MAPPED: (
        "Il modo di pagamento scelto non è collegato a questo registratore.",
        "Indica nelle impostazioni a quale pagamento dell'apparecchio corrisponde.",
        "The chosen payment method is not linked to this register.",
        "Set in the register's settings which of the device's payments it matches."),
    Problem.PAYMENT_REFUSED: (
        "Il registratore non accetta questo pagamento.",
        "Controlla importo e modo di pagamento, poi riprova.",
        "The register does not accept this payment.",
        "Check the amount and the payment method, then try again."),
    Problem.LIMIT_EXCEEDED: (
        "Un importo supera il limite impostato sul registratore.",
        "Dividi la vendita, oppure fai modificare il limite al tecnico.",
        "An amount exceeds the limit set on the register.",
        "Split the sale, or have the technician change the limit."),
    Problem.TAX_ID_REFUSED: (
        "Il codice fiscale o la partita IVA non sono validi.",
        "Correggi il codice, oppure emetti il documento senza.",
        "The tax code or VAT number is not valid.",
        "Correct it, or issue the document without it."),
    Problem.LOTTERY_REFUSED: (
        "Il codice lotteria non è valido.",
        "Rileggi il codice dal telefono del cliente, oppure emetti il documento senza.",
        "The lottery code is not valid.",
        "Read the code again from the customer's phone, or issue the document without it."),
    Problem.REFERENCE_NOT_FOUND: (
        "Il registratore non trova lo scontrino di origine.",
        "Controlla numero, data e matricola dello scontrino.",
        "The register cannot find the original receipt.",
        "Check the number, the date and the serial number on the receipt."),
    Problem.REFERENCE_REFUSED: (
        "Il registratore non permette di rettificare questo scontrino.",
        "Controlla numero e data. Se sono giusti, chiedi all'assistenza.",
        "The register does not allow this receipt to be reversed.",
        "Check the number and the date. If they are right, ask the technician."),
    Problem.ALREADY_VOIDED: (
        "Questo scontrino è già stato annullato.",
        "Non serve altro.",
        "This receipt has already been voided.",
        "Nothing else is needed."),
    Problem.ALREADY_REFUNDED: (
        "Questo scontrino è già stato reso per intero.",
        "Non serve altro.",
        "This receipt has already been refunded in full.",
        "Nothing else is needed."),
    Problem.NOT_A_SALE: (
        "Il numero indicato è di un reso o di un annullo, non di una vendita.",
        "Usa il numero dello scontrino di vendita.",
        "The number given belongs to a refund or a void, not to a sale.",
        "Use the number of the sales receipt."),
    Problem.REFUND_TOO_HIGH: (
        "Il reso supera quanto resta da rendere su questo scontrino.",
        "Controlla gli articoli già resi e riduci l'importo.",
        "The refund exceeds what is left to refund on this receipt.",
        "Check the items already returned and reduce the amount."),
    Problem.CASH_TOO_LOW: (
        "Nel cassetto risultano meno contanti di quelli da prelevare.",
        "Riduci l'importo, oppure registra prima il versamento mancante.",
        "The drawer holds less cash than the amount to take out.",
        "Reduce the amount, or record the missing deposit first."),
    Problem.TERMINAL_FAILED: (
        "Il pagamento sul terminale collegato non è riuscito.",
        "Controlla sul terminale se la carta è stata addebitata prima di riprovare.",
        "The payment on the linked terminal failed.",
        "Check on the terminal whether the card was charged before trying again."),
    Problem.LOGIN_REFUSED: (
        "Il registratore chiede una password per questa funzione e rifiuta quella indicata.",
        "Correggi la password del registratore nelle impostazioni.",
        "The register asks for a password for this function and refuses the one given.",
        "Correct the register's password in the settings."),
    Problem.AMOUNT_DIFFERS: (
        "Il totale stampato è diverso da quello della vendita.",
        "Confronta i due importi: può essere l'arrotondamento dei contanti.",
        "The printed total differs from the sale's.",
        "Compare the two amounts: it may be the cash rounding."),
    Problem.PRINTED_TWICE: (
        "Lo stesso documento è uscito due volte.",
        "Annulla la copia in più, altrimenti l'incasso della giornata risulta doppio.",
        "The same document was printed twice.",
        "Void the extra copy, or the day's takings will count it twice."),
    Problem.NOTHING_PRINTED: (
        "Il registratore ha accettato il comando ma non ha stampato niente.",
        "Riprova. Se succede ancora, fai l'operazione dalla tastiera dell'apparecchio.",
        "The register accepted the command but printed nothing.",
        "Try again. If it happens again, do it from the device's keyboard."),
    Problem.UNSUPPORTED: (
        "Questo registratore non permette l'operazione a distanza.",
        "Falla dalla tastiera dell'apparecchio.",
        "This register does not allow the operation remotely.",
        "Do it from the device's keyboard."),
    Problem.COMMAND_REFUSED: (
        "Il registratore ha rifiutato il comando.",
        "Riprova. Se succede ancora, chiama l'assistenza con il codice indicato.",
        "The register refused the command.",
        "Try again. If it happens again, call the technician with the code shown."),
}
