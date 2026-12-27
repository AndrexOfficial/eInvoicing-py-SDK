"""Dal simulatore alla sandbox e alla produzione, cambiando solo la configurazione.

    python sandbox_to_production.py      # serve l'extra [providers]

Legge le impostazioni dalle variabili d'ambiente e dice che cosa farebbe un invio. Non
trasmette documenti. Per l'ambiente di prova di un fornitore:

    export APP_INVOICE_PROVIDER=aruba APP_INVOICE_ENVIRONMENT=sandbox
    export APP_INVOICE_USERNAME=... APP_INVOICE_PASSWORD=...
    python sandbox_to_production.py

In sandbox e in produzione prova anche l'accesso, con una chiamata di sola lettura.
"""
import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from einvoice import (
    Environment,
    ProductionBlocked,
    Transport,
    check_provider,
    preset_for,
    transport_for_provider,
)

PREFIX = "APP_INVOICE_"


@dataclass(frozen=True)
class Settings:
    """Le impostazioni dell'applicazione. Il codice che emette è lo stesso nei tre ambienti."""

    provider: str
    environment: Environment
    credentials: dict[str, str] = field(default_factory=dict, repr=False)  # fuori dai log

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> "Settings":
        provider = environ.get(PREFIX + "PROVIDER", "aruba")
        names = (*preset_for(provider).credentials, "base_url", "sandbox_base_url")
        found = {name: environ[PREFIX + name.upper()] for name in names if environ.get(PREFIX + name.upper())}
        # Senza un valore si resta nel simulatore: la produzione si chiede per nome.
        return cls(provider, Environment(environ.get(PREFIX + "ENVIRONMENT", "simulator")), found)

    def transport(self) -> Transport:
        return transport_for_provider(self.provider, environment=self.environment, **self.credentials)


async def describe(settings: Settings) -> bool:
    report = await check_provider(settings.provider, environment=settings.environment, **settings.credentials)
    print(f"{report.name}, ambiente {report.environment}")
    for sentence in report.sentences():
        print(f"  {sentence}")
    return report.ready


def staging_never_reaches_production(settings: Settings) -> None:
    """La rete di sicurezza di staging e CI: ferma la produzione anche se la configurazione la chiede."""
    os.environ["EINVOICE_BLOCK_PRODUCTION"] = "1"
    try:
        Settings(settings.provider, Environment.PRODUCTION, settings.credentials).transport()
    except ProductionBlocked as exc:
        print(f"produzione ferma: {exc}")


def main() -> None:
    settings = Settings.from_environ(os.environ)
    ready = asyncio.run(describe(settings))
    print("pronto" if ready else "da sistemare prima di mandare")
    staging_never_reaches_production(settings)


if __name__ == "__main__":
    main()
