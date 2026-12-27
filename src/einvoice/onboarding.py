"""Setup instructions for a platform, composed rather than written.

A preset says *what* to send where. It never said **how to get in the door** —
which account to open, which of the five credential fields this vendor actually
wants, whether there is a sandbox, and what will bite you. Both products
embedding this package showed the same five inputs for every provider and no
instructions at all, so "configure FattureInCloud" meant filling a Base URL
that FattureInCloud does not use and leaving a Company ID it cannot work
without.

A prose guide per platform would have solved that in one language. Instead
each preset names an ordered sequence of **step keys** from
:mod:`einvoice.i18n`, and the sequence is mostly *derived* — from the
credentials it declares, from whether its host is knowable, from whether it has
a sandbox. So a platform added as a one-line dict entry arrives with a complete
guide in thirty-one languages, and a guide cannot drift from the preset it
describes, because it is generated from it.

    from einvoice.onboarding import setup_guide

    guide = setup_guide("fattureincloud", "de")
    [s["text"] for s in guide["steps"]]
    [f["label"] for f in guide["credentials"]]     # only the two it needs

**Which test the guide explains.** The text follows how the product builds its
transports. By default it is the «ambiente di prova» switch alone (``sandbox=``): where
the vendor has a test address the switch goes there, elsewhere what is sent is real and
the guide says so. A product that names the environment (``environment=``) passes
``named_environment=True``: there a test that cannot be one stops, and a private test
address has a field of its own. With ``environment="test"``, which always finds a test,
it passes ``named_environment="test"`` and no switch needs a warning.

``environments`` holds the two choices to offer, each with its sentence, and
``test_credentials`` the fields that lead a test to the vendor's own environment instead
of the simulator (:class:`einvoice.transport.account.ProviderAccount` keeps them apart
from the live ones).

What is *not* derived: the vendor-specific warnings (a signed contract, OAuth2,
a qualified certificate, a national syntax this package does not emit). Those
are declared per preset, because no amount of looking at a credentials tuple
reveals that Coupa wants cXML.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .formats.catalog import RENDERER_SPECS
from .i18n import DEFAULT_LOCALE, normalize_locale, translate
from .transport._legacy import switch_moves
from .transport.environment import TEST, Environment
from .transport.providers import PROVIDER_PRESETS, ProviderPreset, preset_for
from .transport.trial import trial_for

__all__ = [
    "SetupStep",
    "SETUP_FLAGS",
    "setup_steps",
    "sandbox_steps",
    "setup_caveats",
    "credential_fields",
    "sandbox_fields",
    "environment_choices",
    "trial_credential_fields",
    "setup_guide",
    "all_setup_guides",
]

#: Vendor facts that no credential tuple reveals, declared on the preset.
SETUP_FLAGS = {
    #: Credentials come with a signed contract, not from a self-service portal.
    "contract",
    #: OAuth2 client registration rather than a static key.
    "oauth2",
    #: A qualified certificate is part of the connection (mTLS, national PKI).
    "certificate",
}

#: Credential key → the i18n stem for its label and hint.
_CREDENTIAL_LABELS = {
    "api_key": "credential.api_key",
    "access_token": "credential.api_key",
    "username": "credential.username",
    "password": "credential.password",
    "company_id": "credential.company_id",
    "base_url": "credential.base_url",
    "smtp_host": "credential.smtp_host",
    "imap_host": "credential.imap_host",
    "client_cert": "credential.client_cert",
    "client_key": "credential.client_key",
    "client_id": "credential.client_id",
    "app_key": "credential.app_key",
    "client_secret": "credential.client_secret",
    "vendor_api_key": "credential.vendor_api_key",
    "country_code": "credential.country_code",
    "country_mandate": "credential.country_mandate",
    "customer_id": "credential.customer_id",
}

#: Credential keys that are not secrets: a name, an identifier, a server, the
#: path of a file. Every other one, even one this module has never seen, must
#: never be echoed back to a client.
_PLAIN_CREDENTIALS = frozenset({"username", "company_id", "client_id", "base_url", "smtp_host",
                                "imap_host", "client_cert", "client_key", "country_code", "country_mandate",
                                "customer_id"})


@dataclass(frozen=True)
class SetupStep:
    """One instruction, before translation.

    Kept as ``(key, params)`` rather than a rendered string so the same step
    list serves every language, and so a client that would rather write its own
    copy can switch on the key.
    """

    key: str
    params: dict[str, str] = field(default_factory=dict)

    def text(self, locale: str | None = DEFAULT_LOCALE) -> str:
        return translate(self.key, locale, **self.params)


def credential_label(key: str, locale: str | None = DEFAULT_LOCALE) -> str:
    """The name of a credential on a form, ``key`` itself for one this catalog does not know."""
    stem = _CREDENTIAL_LABELS.get(key)
    return translate(stem, locale) if stem else key


def _renderer_syntax(renderer: str) -> str:
    """Human name of the format a preset expects — ``FatturaPA 1.2.3 / 1.2.4``.

    The syntax name rather than the registry key: an operator has to recognise
    it in the vendor's own onboarding form, where it will not say ``ubl``.
    """
    spec = RENDERER_SPECS.get((renderer or "").lower())
    return spec.syntax if spec else renderer


def setup_steps(preset: ProviderPreset, *, named_environment: bool | str = False) -> list[SetupStep]:
    """The ordered actions for one platform.

    Order follows the real sequence: get an account, get access, collect what
    the form below needs, point it at the right host, agree on the format, try
    it somewhere harmless, then save. ``named_environment``: the product chooses
    the environment with ``environment=`` (see the module).
    """
    platform = {"platform": preset.name}

    if preset.is_manual:
        # A channel with no API needs none of the sequence below: there is
        # nothing to request, no key to copy, no host to point at and no
        # sandbox to try first. Walking an operator through eight steps that
        # all end in "leave this empty" is how a guide teaches people to stop
        # reading guides.
        manual = [SetupStep("step.render_format",
                            {"format": _renderer_syntax(preset.renderer)})]
        if preset.manual_delivery == "pec":
            manual.append(SetupStep("step.manual_delivery_pec",
                                    {"address": preset.delivery_target or ""}))
        else:
            manual.append(SetupStep("step.manual_delivery", platform))
        if preset.sandbox_status != "unknown":
            # «Every file you upload here is real» is worth one line even on a
            # channel with nothing else to configure.
            manual.extend(sandbox_steps(preset, named_environment=named_environment))
        return manual

    steps = [SetupStep("step.create_account", platform)]

    if "contract" in preset.setup_flags:
        steps.append(SetupStep("step.contract_required", platform))
    elif preset.kind != "national_portal":
        # "Ask them to switch the API on, it is off by default on most plans"
        # is a true sentence about a vendor and a false one about a government
        # channel: a national portal has no plans and nothing to switch on.
        steps.append(SetupStep("step.request_api_access", platform))
    if "certificate" in preset.setup_flags:
        steps.append(SetupStep("step.certificate_required"))
    creds = set(preset.credentials)
    if "oauth2" in preset.setup_flags or "client_secret" in creds:
        steps.append(SetupStep("step.oauth2_required"))
    if creds & {"api_key", "access_token"}:
        steps.append(SetupStep("step.copy_api_key"))
    if "company_id" in creds:
        steps.append(SetupStep("step.copy_company_id"))
    if creds & {"username", "password"}:
        steps.append(SetupStep("step.copy_username_password"))
    if preset.guide_steps:
        # A channel whose way in is its own (KSeF: a token from the taxpayer
        # application): its declared steps replace the generic opening above.
        steps = [SetupStep(key, platform) for key in preset.guide_steps]

    if not preset.has_host:
        # A PEC mailbox has servers, not a base URL: its fields are its own.
        pass
    elif preset.needs_base_url:
        steps.append(SetupStep("step.ask_base_url", platform))
    else:
        steps.append(SetupStep("step.known_base_url", {"base_url": preset.base_url or ""}))

    if not preset.incompatible_national_format:
        # Where the channel refuses what we generate, saying "this platform
        # expects UBL" next to a caveat saying it accepts only FA(2) reads as a
        # contradiction. The caveat is the true statement; it stands alone.
        steps.append(SetupStep("step.render_format",
                               {"format": _renderer_syntax(preset.renderer)}))

    if "receive" in preset.supports:
        steps.append(SetupStep("step.receive_inbound"))

    steps.extend(sandbox_steps(preset, named_environment=named_environment))
    steps.append(SetupStep("step.store_credentials"))
    return steps


def sandbox_steps(preset: ProviderPreset, *, named_environment: bool | str = False) -> list[SetupStep]:
    """How to try this platform before going live — or why you cannot.

    Driven by :attr:`~einvoice.transport.providers.ProviderPreset.sandbox_status`,
    which is read on the vendor's own documentation. It replaced a single
    sentence — «there is no separate sandbox host here, keep the platform's own
    test mode on» — shown for every platform without a ``sandbox_url``: for
    Fatture in Cloud or SdI via PEC that test mode does not exist, and the
    sentence sent the operator looking for it while the first real invoice went
    out. «Issue one document in sandbox» likewise only follows where there is
    one.
    """
    platform = {"platform": preset.name}
    steps: list[SetupStep] = []
    mark = preset.sandbox_credential
    # The mark of a test is in the key, or the package puts it on every request: only
    # when the environment is named, since with the switch alone the document is real.
    marked = preset.sandbox_status == "credentials" and mark is not None and bool(mark.parameter)
    if preset.sandbox_url:
        steps.append(SetupStep("step.sandbox_url", {"sandbox_url": preset.sandbox_url}))
    elif preset.sandbox_status == "none" or (marked and not named_environment):
        steps.append(SetupStep("step.sandbox_none", platform))
        return steps
    elif preset.sandbox_status == "credentials":
        steps.append(SetupStep("step.sandbox_parameter" if marked else "step.sandbox_credentials", platform))
        if mark and mark.confirm:
            steps.append(SetupStep("step.sandbox_test_account", platform))
    elif preset.sandbox_status == "private":
        steps.append(SetupStep("step.sandbox_private_field" if named_environment
                               else "step.sandbox_private", platform))
    else:
        steps.append(SetupStep("step.sandbox_unknown", platform))
        return steps
    if preset.sandbox_access == "signup":
        steps.append(SetupStep("step.sandbox_signup"))
    elif preset.sandbox_access in ("request", "accreditation", "membership"):
        steps.append(SetupStep("step.sandbox_on_request", platform))
    steps.append(SetupStep("step.test_before_live"))
    return steps


def setup_caveats(preset: ProviderPreset, *, named_environment: bool | str = False) -> list[SetupStep]:
    """What will bite you, separated from what to do.

    Kept out of :func:`setup_steps` on purpose: a warning inside a numbered
    checklist reads as a step to tick off, and "this channel will not accept
    what we generate" is not a step, it is a reason to stop.
    """
    caveats: list[SetupStep] = []
    if preset.incompatible_national_format:
        caveats.append(SetupStep("step.national_format_warning",
                                 {"format": preset.incompatible_national_format}))
    if preset.missing_adapter:
        caveats.append(SetupStep("step.missing_adapter", {"platform": preset.name}))
    if preset.is_manual:
        # The one thing a manual channel silently costs you: nothing polls, so
        # "sent" is a state only a person can move the record into.
        caveats.append(SetupStep("step.no_status_tracking"))
        return caveats
    # The products show an «ambiente di prova» switch. Where it is not enough, either
    # the send stops or it goes out for real: better read it here than find out.
    if named_environment == TEST:
        pass  # a test always finds where to go: ``environments`` says where
    elif named_environment:
        if preset.sandbox_needs:
            caveats.append(SetupStep("step.sandbox_switch_stops", {"platform": preset.name}))
    elif not preset.sandbox_switches_host or not switch_moves(preset):
        caveats.append(SetupStep("step.sandbox_switch_inert", {"platform": preset.name}))
    if preset.transport == "pec":
        caveats.append(SetupStep("step.smtp_may_be_blocked"))
    if not preset.endpoints_verified and preset.has_host and not preset.missing_adapter:
        # Only meaningful where there are endpoint paths to get wrong.
        caveats.append(SetupStep("step.confirm_paths", {"platform": preset.name}))
    return caveats


def credential_fields(preset: ProviderPreset, locale: str | None = DEFAULT_LOCALE) -> list[dict[str, Any]]:
    """The inputs this platform's form should show — and only those.

    ``base_url`` is always last and is the one field whose *requiredness*
    varies. Where the host cannot be known in advance the transport cannot be
    built without it; where a default exists, every transport in the package
    still treats a supplied value as an override (``config.base_url or
    _DEFAULT``), and an account moved to a dedicated host is exactly the
    situation that needs one. It is therefore offered as **optional** rather
    than hidden — which is also what makes ``step.known_base_url`` ("leave the
    field empty unless…") an instruction instead of a reference to a control
    that is not on screen.

    ``placeholder`` carries the known host, so an operator can see what the
    empty field will fall back to without being invited to retype it.
    """
    resolved = normalize_locale(locale)
    if preset.is_manual:
        # No API, no account, nothing to store. An empty form is the honest
        # answer; a Base URL box next to "upload it yourself" is not.
        return []
    keys = list(preset.credentials)
    if "base_url" not in keys and preset.has_host:
        keys.append("base_url")

    fields: list[dict[str, Any]] = []
    for key in keys:
        stem = _CREDENTIAL_LABELS.get(key)
        is_base_url = key == "base_url"
        fields.append({
            "key": key,
            "label": credential_label(key, resolved),
            "hint": translate(f"{stem}.hint", resolved) if stem else None,
            "placeholder": preset.base_url if is_base_url else None,
            "secret": key not in _PLAIN_CREDENTIALS,
            "required": preset.needs_base_url if is_base_url else True,
            "optional_label": None if (not is_base_url or preset.needs_base_url)
                              else translate("label.optional", resolved),
        })
    return fields


#: What :attr:`ProviderPreset.sandbox_needs` asks for, when it is a field.
_SANDBOX_FIELDS = {"address": "sandbox_base_url", "confirmation": "confirm_test_credentials"}


def sandbox_fields(preset: ProviderPreset, locale: str | None = DEFAULT_LOCALE) -> list[dict[str, Any]]:
    """The inputs to show next to the «ambiente di prova» switch, when it is on.

    ``key`` is the argument of
    :func:`~einvoice.transport.providers.transport_for_provider`; ``type`` is
    ``url`` or ``checkbox``. Empty where the switch needs nothing more, where a
    test credential goes in the usual field, and where there is nothing to test
    against: :attr:`ProviderPreset.sandbox_needs` says which.
    """
    key = _SANDBOX_FIELDS.get(preset.sandbox_needs or "")
    if key is None:
        return []
    resolved, mark = normalize_locale(locale), preset.sandbox_credential
    # Di prova sono le credenziali, o l'azienda dentro un account qualunque.
    text = "confirm_test_account" if mark and mark.confirm else key
    return [{
        "key": key,
        "label": translate(f"credential.{text}", resolved),
        "hint": translate(f"credential.{text}.hint", resolved),
        "type": "url" if key == "sandbox_base_url" else "checkbox",
        "required": True,
    }]


def trial_credential_fields(preset: ProviderPreset, locale: str | None = DEFAULT_LOCALE) -> list[dict[str, Any]]:
    """The inputs that lead a test to the vendor's own environment. Without them a test
    stays in the simulator, so the group is optional as a whole.

    The same credentials as :func:`credential_fields`, issued for testing, plus the test
    address or the declaration where the vendor needs one. Empty where the vendor has
    no test environment this package can reach.
    """
    if preset.is_manual or preset.sandbox_status == "none" or preset.contract_gap({}):
        return []
    usual = [{**f, "type": "text"} for f in credential_fields(preset, locale) if f["key"] != "base_url"]
    more = [{**f, "secret": False, "placeholder": None, "optional_label": None}
            for f in sandbox_fields(preset, locale)]
    return [f for f in more if f["type"] == "url"] + usual + [f for f in more if f["type"] != "url"]


def environment_choices(preset: ProviderPreset, locale: str | None = DEFAULT_LOCALE) -> list[dict[str, Any]]:
    """The two places a document can go, for the choice on a settings page.

    ``key`` is the ``environment=`` of
    :func:`~einvoice.transport.providers.transport_for_provider`; ``available`` is false
    where this package cannot send to the vendor yet.
    """
    resolved = normalize_locale(locale)

    def say(*keys: str) -> str:
        return " ".join(translate(k, resolved, platform=preset.name) for k in keys)

    trial = trial_for(preset.key)
    where = {
        "none": ("trial.none", "trial.place_simulator"),
        "unknown": ("trial.place_simulator", "trial.unknown"),
        "address": ("trial.place_provider", "trial.address"),
        "adapter": ("trial.adapter",),
        "by_hand": ("trial.by_hand",),
        "process": ("trial.process",),
    }.get(trial.reason, ("trial.place_provider",))
    gap = bool(preset.contract_gap({}))
    live = "step.missing_adapter" if gap else "check.sending_file" if preset.is_manual else (
        "environment.production.hint")
    return [
        {"key": TEST, "label": say("environment.test"), "description": say(*where), "available": True},
        {"key": Environment.PRODUCTION.value, "label": say("environment.production"),
         "description": say(live), "available": not gap},
    ]


def setup_guide(key: str, locale: str | None = DEFAULT_LOCALE, *,
                named_environment: bool | str = False) -> dict[str, Any]:
    """Everything a setup screen needs for one platform, in one language.

    JSON-safe throughout, so a host can serve it straight from an endpoint.
    ``named_environment=True`` is for a product that builds its transports with
    ``environment="sandbox"``, ``"test"`` for one that uses ``environment="test"``: the
    steps, the caveats and the fields next to the switch then say what happens there.

    :raises ProviderConfigError: unknown platform key.
    """
    preset = preset_for(key)
    resolved = normalize_locale(locale)
    return {
        "key": preset.key,
        "name": preset.name,
        "locale": resolved,
        "kind": preset.kind,
        "kind_label": translate(f"kind.{preset.kind}", resolved),
        "countries": list(preset.countries),
        "transport": preset.transport,
        "renderer": preset.renderer,
        "renderer_syntax": _renderer_syntax(preset.renderer),
        "supports": list(preset.supports),
        "capabilities": [
            {"key": cap, "label": translate(f"capability.{cap}", resolved)}
            for cap in preset.supports
        ],
        "credentials": credential_fields(preset, resolved),
        "test_credentials": trial_credential_fields(preset, resolved),
        "environments": environment_choices(preset, resolved),
        "needs_base_url": preset.needs_base_url,
        "base_url": preset.base_url,
        "sandbox_url": preset.sandbox_url,
        # Everything a settings page needs next to its «ambiente di prova»
        # switch: whether one exists, how to get in, what the switch needs to
        # work (``needs``, with its ``fields``), what a test does not do, and
        # where that was read.
        "sandbox": {
            "status": preset.sandbox_status,
            "status_label": translate(f"sandbox_status.{preset.sandbox_status}", resolved),
            "url": preset.sandbox_url,
            "auth_url": preset.sandbox_auth_url,
            "access": preset.sandbox_access,
            "signup_url": preset.sandbox_signup_url or None,
            "switches_host": preset.sandbox_switches_host,
            "needs": preset.sandbox_needs,
            "fields": sandbox_fields(preset, resolved),
            "source": preset.sandbox_source or None,
            "verified_on": preset.sandbox_verified_on,
            "notes": preset.sandbox_notes or None,
            "notes_language": "it" if preset.sandbox_notes else None,
        },
        "docs_url": preset.docs_url,
        "endpoints_verified": preset.endpoints_verified,
        # A manual channel has no endpoints, so neither "verified" nor "to
        # confirm" says anything true about it. ``None`` lets a UI drop the
        # badge instead of showing a warning about paths that do not exist.
        # Nor about a PEC mailbox: no HTTP paths to confirm there either.
        "verification_label": None if (preset.is_manual or not preset.has_host) else translate(
            "label.verified_yes" if preset.endpoints_verified else "label.verified_no", resolved
        ),
        "manual_delivery": preset.manual_delivery,
        "delivery_target": preset.delivery_target,
        "steps": [{"key": s.key, "text": s.text(resolved)}
                  for s in setup_steps(preset, named_environment=named_environment)],
        "caveats": [{"key": s.key, "text": s.text(resolved)}
                    for s in setup_caveats(preset, named_environment=named_environment)],
        # The preset's own free-text note. Authored in Italian and NOT part of
        # the translated catalog — surfaced with its language stated so a client
        # can label it rather than pass it off as the operator's own language.
        "notes": preset.notes or None,
        "notes_language": "it" if preset.notes else None,
        "labels": {
            "setup": translate("label.setup", resolved),
            "credentials": translate("label.credentials", resolved),
            "test_credentials": translate("label.test_credentials", resolved),
            "test_credentials_hint": translate("label.test_credentials.hint", resolved),
            "environment": translate("label.environment", resolved),
            "steps": translate("label.steps", resolved),
            "caveats": translate("label.caveats", resolved),
            "documentation": translate("label.documentation", resolved),
            "markets": translate("label.markets", resolved),
            "category": translate("label.category", resolved),
            "format": translate("label.format", resolved),
            "capabilities": translate("label.capabilities", resolved),
        },
    }


def all_setup_guides(locale: str | None = DEFAULT_LOCALE, *,
                     country: str | None = None,
                     kind: str | None = None,
                     named_environment: bool | str = False) -> list[dict[str, Any]]:
    """Every platform's guide, optionally narrowed the way a picker would.

    Filtering here rather than in the caller keeps the country ordering that
    :func:`~einvoice.transport.providers.providers_for_country` establishes —
    platforms naming the country first, aggregators after.
    """
    if country:
        from .transport.providers import providers_for_country
        presets = providers_for_country(country, kind=kind)
    elif kind:
        from .transport.providers import providers_of_kind
        presets = providers_of_kind(kind)
    else:
        presets = [PROVIDER_PRESETS[k] for k in sorted(PROVIDER_PRESETS)]
    return [setup_guide(p.key, locale, named_environment=named_environment) for p in presets]
