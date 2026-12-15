"""One configuration surface for v2.

Every tunable the supervisor, the adapters and the trace store need lives here,
with a ``MAS_`` prefix and ``__`` for nesting::

    MAS_GATEWAY__BASE_URL=https://gateway.example/v1
    MAS_BUDGETS__RUN_DEADLINE_S=600
    MAS_ROLES='{"write": [{"provider": "gateway"}, {"provider": "ollama"}]}'

The gateway also resolves from the legacy names that already exist on the
maintainer's machine, so nothing has to be edited to run there::

    KEYPOOL_BASE_URL, KEYPOOL_API_KEY, KEYPOOL_MODEL

Precedence is field by field: an explicit constructor argument wins, then
``MAS_*``, then the legacy name. ``load_settings`` is the supported entry
point; it merges ``.env`` with the process environment once and hands the
result to pydantic-settings, so a test or an eval can run with an empty
environment and be sure of it.

The API key is a :class:`~pydantic.SecretStr`. It is never logged, never
traced and never rendered: ``repr(settings)`` shows ``**********`` and
``settings.masked_api_key`` shows the first four characters plus ``****``.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

ENV_FILE: Final = ".env"
_ENV_PREFIX: Final = "MAS_"
_ENV_DELIMITER: Final = "__"

log = logging.getLogger("mas.settings")

ENV_ALIASES: Final[dict[str, tuple[str, str]]] = {
    "KEYPOOL_BASE_URL": ("gateway", "base_url"),
    "KEYPOOL_API_KEY": ("gateway", "api_key"),
    "KEYPOOL_MODEL": ("gateway", "model"),
    # The flat spelling of the switch, alongside MAS_OLLAMA__ENABLED.
    "MAS_OLLAMA_ENABLED": ("ollama", "enabled"),
    # The old cursor switch, kept because it is documented in the CLI help.
    "MAS_CURSOR": ("computer", "cursor"),
}

GATEWAY_PRIMARY: Final = "pooled-model"
GATEWAY_FAST: Final = "pooled-deepseek"

COMPUTER_ROLE: Final = "computer"
"""The model role every desktop step is decided under."""

COMPUTER_DEFAULT_MAX_ACTIONS: Final = 40
"""Actions one computer run may perform by default.

A desktop task is a sequence of small steps: focus the window, click a field,
type, press a key, scroll, then look again to verify. The phase-41 walk through
the real graph spent fifteen actions; forty is that walk plus room to retry a
step and still verify, and it stays below the hard cap of 50. Twelve stopped
ordinary tasks mid-way.
"""

COMPUTER_MAX_ACTIONS_CAP: Final = 50
"""The hard ceiling for an action budget: no configuration raises it."""


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def normalise_gateway_base_url(value: str) -> str:
    """One gateway base URL shape, because the adapter appends the chat path.

    Accepts ``http://host:port``, ``http://host:port/v1`` and either with a
    trailing slash, and returns the ``/v1`` form. A bare host used to produce
    ``http://host:port/chat/completions``, which answers 404 for every call and
    looks like an auth failure; the live phase-12 run lost an attempt to it.

    The function is deliberately total for anything that already looks like an
    OpenAI-compatible base: a path ending in ``/v1`` is kept, a different path
    gets ``/v1`` appended. A *full* endpoint (``.../v1/chat/completions``) is not
    accepted: this is a base URL, not a request URL. Values with no scheme or
    host are returned stripped and are left for the HTTP client to reject.
    """
    text = (value or "").strip().rstrip("/")
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if not parts.scheme or not parts.netloc:
        return text
    path = parts.path.rstrip("/")
    if not path.casefold().endswith("/v1"):
        path = f"{path}/v1"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


class GatewaySettings(_Frozen):
    """A non-streaming Chat Completions endpoint (the hosted gateway)."""

    base_url: str = "https://api.openai.com/v1"
    api_key: SecretStr = SecretStr("")
    model: str = "pooled-model"
    timeout_s: float = Field(default=90.0, gt=0)
    max_concurrent: int = Field(default=4, ge=1)
    cost_per_1k_input: float | None = None
    cost_per_1k_output: float | None = None

    @field_validator("base_url", mode="after")
    @classmethod
    def _normalise_base_url(cls, value: str) -> str:
        """Normalise once, wherever the value came from: env, .env or a caller."""
        return normalise_gateway_base_url(value)


class OllamaSettings(_Frozen):
    """A local ``/api/chat`` endpoint, disabled by default.

    The product route is the hosted gateway only; Ollama stays in the tree
    because it is cheap and may come back, but nothing reaches it unless
    ``MAS_OLLAMA_ENABLED=true`` and a role chain names it.
    """

    enabled: bool = False
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3.5:2b"
    keep_alive: str = "5m"
    num_ctx: int = Field(default=8192, ge=512)
    timeout_s: float = Field(default=120.0, gt=0)
    max_concurrent: int = Field(default=1, ge=1)
    cost_per_1k_input: float | None = 0.0
    cost_per_1k_output: float | None = 0.0


class StubSettings(_Frozen):
    """The scripted provider's knobs (``MAS_PROVIDER=stub``).

    A stub run never reaches the network: the model answers are fixed, and the
    research graph's search and fetch tools are served from the same fixture
    corpus (``mas.providers.stub``). It exists so the dashboard can be tested and
    demoed on a machine with no gateway, and so a run's shape can be exercised
    end to end without spending a call.
    """

    model: str = "stub-scripted"
    delay_s: float = Field(default=0.0, ge=0, le=30)
    """Pause before every scripted answer, so a live run can be watched or cancelled."""


ProviderMode = Literal["gateway", "stub"]
"""Where model calls go. ``gateway`` is the real route; ``stub`` is scripted."""


class BudgetSettings(_Frozen):
    """The wall clock and attempt caps one run shares across every call.

    ``write_reserve_s`` is the writer's guaranteed slice (phase 29). Round 4's
    Q1 answer took 82 s and its period repair was left 2.5 s, so the floor is
    two attempts at the default per-attempt timeout: one answer call and one
    repair call, 180 s. The runtime caps it at a third of the run's deadline and
    at half of what is left when the hold is taken, so a short or resumed run
    keeps a workable share for the phases before the write.
    """

    run_deadline_s: float = Field(default=600.0, gt=0)
    attempt_timeout_s: float = Field(default=90.0, gt=0)
    write_reserve_s: float = Field(default=180.0, gt=0)
    max_attempts_per_link: int = Field(default=3, ge=1)
    max_attempts_per_run: int = Field(default=24, ge=1)
    backoff_base_s: float = Field(default=0.5, ge=0)
    backoff_jitter: float = Field(default=0.25, ge=0, le=1)

    def to_budget(self) -> Any:
        """Build the supervisor's :class:`~mas.supervisor.RunBudget`."""
        from mas.supervisor import RunBudget

        return RunBudget.from_settings(self)


class BreadthSettings(_Frozen):
    """The bounded second look at an uncorroborated figure (phase 11).

    ``enabled`` is the phase's one switch. With it off the research graph does
    not contain the ``breadth`` node at all, so the run is the pre-phase run:
    same nodes, same trace, same state, same answer.

    ``max_seconds`` and ``min_remaining_s`` are the wall-clock ceiling: the node
    starts only when the run has more than ``min_remaining_s`` left, and stops
    issuing queries or fetches once it has spent ``max_seconds``. The two-claim
    and two-fetch caps are constants in ``mas.runtime.breadth``; they are not
    configuration, because raising them would change what the phase promises.
    """

    enabled: bool = True
    max_seconds: float = Field(default=45.0, gt=0)
    min_remaining_s: float = Field(default=30.0, ge=0)


DEEP_SOURCE_CEILING: Final = 100
"""The hard source ceiling for a deep run. Not configuration: a cap above this
is refused rather than clamped, so nobody believes a 150-source run happened."""


class DeepSettings(_Frozen):
    """Deep research: the one mode that spends an hour on breadth (phase 38).

    ``default_sources`` is what a deep run captures when the caller names no cap;
    it can never exceed :data:`DEEP_SOURCE_CEILING`. ``max_seconds`` is the
    deep run's own time budget: the run stops capturing and analysing when it
    is spent, writes its answer from what it validated, and says what it cut. It
    is the wall clock, not a promise that 100 sources finish — a 100-source run
    at the defaults is the hour this mode exists for.

    The per-site ceilings are constants in ``mas.runtime.breadth`` (3, then 6,
    then none, round-robin); they are not configuration because lowering or
    raising them would change what the mode promises about breadth.
    """

    default_sources: int = Field(default=40, ge=1, le=DEEP_SOURCE_CEILING)
    max_seconds: float = Field(default=3_600.0, gt=0)


class CacheSettings(_Frozen):
    """The source cache's one policy: may a capture be reused, and for how long.

    ``max_age_s`` is the window measured from the capture, not from the first run
    that used it; a capture just inside the window is reused and its real age is
    shown on the source and in its claims, so an answer never implies a freshness
    it does not have. ``enabled`` is the switch: with it off every fetch goes to
    the network as it did before phase 15, while the index is still written, so
    turning it back on finds the runs that happened while it was off.

    ``--fresh`` and ``{"fresh": true}`` are the per-run override and are not
    settings: a run either bypasses the cache or it does not, and the run's own
    state records which.
    """

    enabled: bool = True
    max_age_s: float = Field(default=604_800.0, ge=0)
    """Seven days. Zero means "reuse only a capture from this same second"."""


class SearchSettings(_Frozen):
    """The provider chain's memory across runs (phase 20).

    ``health_enabled`` is the switch: with it off every chain pass is the
    phase-18 order and no file is read or written, which is what a test or a
    script wants. ``health_cooldown_s`` is how long a challenge keeps a provider
    at the back of the chain: ten minutes by default, long enough to skip a
    sticky challenge and short enough that a recovered address is used again
    without a human. The file lives in ``state_dir`` and holds no query text.
    """

    health_enabled: bool = True
    health_cooldown_s: float = Field(default=600.0, gt=0)


class AnalysisSettings(_Frozen):
    """The per-source analysis reservation (phase 13).

    ``reserve_per_source_s`` is the floor one captured source's analysis is
    guaranteed before a fetch may spend the run's remaining time. The default is
    the default per-attempt timeout: the phase-12 live extract spent exactly
    90 s on a timed-out attempt, so one attempt is the honest floor. The runtime
    caps the floor at an equal share of the run deadline (``deadline /
    max_sources``), which keeps a deliberately short run from fetching nothing;
    this setting is the intent, the equal share is the ceiling on it.
    """

    reserve_per_source_s: float = Field(default=90.0, gt=0)


class BreakerSettings(_Frozen):
    """Per (provider, model) circuit breaker."""

    threshold: int = Field(default=3, ge=1)
    cooldown_s: float = Field(default=60.0, gt=0)


class ConcurrencySettings(_Frozen):
    """How many calls a provider may run at once.

    The local model is capped at one by default: it shares the one PC's VRAM.
    """

    default: int = Field(default=4, ge=1)
    per_provider: dict[str, int] = Field(default_factory=lambda: {"gateway": 4, "ollama": 1})

    def for_provider(self, provider: str) -> int:
        return self.per_provider.get(provider, self.default)


class ComputerSettings(_Frozen):
    """How computer use looks, thinks and how far it may go on this machine.

    Every field defaults to the safe, quiet choice: the real backend only when a
    run explicitly allows computer use, the cursor overlay on when the CLI is
    run interactively, forty actions per run. ``MAS_COMPUTER__BACKEND=fake`` is
    the offline backend the tests and evals use; ``auto`` selects it too when
    ``MAS_PROVIDER=stub``, so a demo never touches the desktop by accident.

    ``enabled`` is the product switch (phase 37): with it off neither the API
    nor the CLI starts a computer run, even when a caller asks for one. The
    run-level permission stays a separate, explicit gate.

    ``model`` is the per-mode override for the decisions a desktop run makes.
    A computer step is a small, fast choice over a written observation, so it
    defaults to the fast gateway model rather than the reasoning model research
    runs use. A role chain configured with ``MAS_ROLES`` still supplies the
    fallback links; this field names the model that decides.
    """

    enabled: bool = True
    """``MAS_COMPUTER__ENABLED=false`` closes computer use at the product edge."""
    backend: Literal["auto", "fake"] = "auto"
    """``auto``: the real desktop, except that stub mode uses the fake one."""
    cursor: bool = True
    """``--no-cursor`` / ``MAS_CURSOR=0`` disables the overlay; nothing is built."""
    model: str = Field(default=GATEWAY_FAST, min_length=1)
    """``MAS_COMPUTER__MODEL``: the model that decides each desktop step."""
    max_actions: int = Field(
        default=COMPUTER_DEFAULT_MAX_ACTIONS, ge=1, le=COMPUTER_MAX_ACTIONS_CAP
    )
    """``MAS_COMPUTER__MAX_ACTIONS``: actions one run may perform; the cap is 50."""
    capture_dir: Path = Path(".mas/captures")
    """One subdirectory per run holds that run's PNGs."""
    glide_ms: int = Field(default=200, ge=0, le=5_000)
    settle_ms: int = Field(default=80, ge=0, le=5_000)
    """How long the overlay has to reach the target before the action fires."""


class VoiceSettings(_Frozen):
    """The optional local voice endpoints (``pip install -e '.[voice]'``).

    Both dependencies are guarded imports: the API starts and answers 501 with
    a clear message when they are absent, and nothing here is a core dependency.
    """

    whisper_model: str = "base"
    language: str = ""
    device: str = "auto"
    compute: str = "auto"
    max_audio_bytes: int = Field(default=25 * 1024 * 1024, ge=1)
    max_speak_chars: int = Field(default=4_000, ge=1)


class RoleLink(_Frozen):
    """One ``(provider, model)`` link in a role's ordered chain."""

    provider: str = Field(min_length=1)
    model: str | None = None


def _chain(*links: tuple[str, str | None]) -> list[RoleLink]:
    return [RoleLink(provider=provider, model=model) for provider, model in links]


def _default_roles() -> dict[str, list[RoleLink]]:
    """Both links are the gateway: ``pooled-model`` first, ``pooled-deepseek`` second.

    ``pooled-model`` is the bigger model; ``pooled-deepseek`` is faster and is
    the first link for repair, classify and computer, where latency matters
    more than depth. No local model is in any default chain.

    ``extract`` and ``validate`` are deliberately opposite families:

    * extraction runs on ``pooled-model`` (a large third-party model), because
      finding the claim and its supporting sentence is a reading task;
    * validation runs on ``pooled-deepseek``, a different family, because the
      two failures that decide whether this system can be trusted are "invented
      support" and "missed contradiction". Shared weights share blind spots, and
      an extractor grading its own output is not a check.

    ``validate`` therefore leads with ``pooled-deepseek`` even though it is the
    smaller model; that is the trade this phase makes on purpose.

    A computer run is a loop of small decisions, each made after a fresh
    observation, so it leads with the fast model too: waiting on the reasoning
    model between two clicks is latency a person feels. ``ComputerSettings.model``
    is the per-mode override and is applied first in :meth:`Settings.role_chain`;
    this chain is the fallback order behind it.
    """
    heavy = _chain(("gateway", GATEWAY_PRIMARY), ("gateway", GATEWAY_FAST))
    fast_first = _chain(("gateway", GATEWAY_FAST), ("gateway", GATEWAY_PRIMARY))
    return {
        "extract": [link.model_copy() for link in heavy],
        "research": [link.model_copy() for link in heavy],
        "analyze": [link.model_copy() for link in heavy],
        "write": [link.model_copy() for link in heavy],
        "computer": [link.model_copy() for link in fast_first],
        "validate": [link.model_copy() for link in fast_first],
        "repair": [link.model_copy() for link in fast_first],
        "classify": [link.model_copy() for link in fast_first],
    }


class DefaultsSettings(_Frozen):
    """What a new run starts from when the caller does not say (phase 37).

    These are defaults, not caps: an explicit ``--mode``/``--max-sources`` on
    the CLI or ``{"mode": ..., "max_sources": ...}`` on ``POST /runs`` still
    wins for that run, and the per-run values are recorded on it as before.
    """

    mode: Literal["research", "deep", "build", "computer"] = "research"
    max_sources: int = Field(default=4, ge=1, le=10)
    """The research source cap. A deep run keeps its own configured default.

    Four is the same default ``mas/runtime/research.DEFAULT_MAX_SOURCES`` uses;
    deep runs resolve ``MAS_DEEP__DEFAULT_SOURCES`` instead, so one product-wide
    number never silently undercuts a deep plan.
    """


_MASK_VISIBLE_CHARS: Final = 4
_MASK_MIN_LENGTH: Final = 8


def mask_secret(value: str) -> str:
    """Render a secret for human eyes: four characters then ``****``.

    An unset secret renders as an empty string so a settings table can show
    "not configured" instead of a mask that looks like a key.
    """

    if not value:
        return ""
    if len(value) < _MASK_MIN_LENGTH:
        return "****"
    return value[:_MASK_VISIBLE_CHARS] + "****"


_ENVIRON: ContextVar[Mapping[str, str] | None] = ContextVar("mas_settings_environ", default=None)


def read_environment(env_file: str | Path | None = ENV_FILE) -> dict[str, str]:
    """Merge ``env_file`` with ``os.environ``. Environment wins over the file."""
    values: dict[str, str] = {}
    if env_file is not None:
        path = Path(env_file)
        if path.is_file():
            try:
                from dotenv import dotenv_values
            except ImportError:  # pragma: no cover - python-dotenv ships with pydantic-settings
                dotenv_values = None  # type: ignore[assignment]
            if dotenv_values is not None:
                for key, value in dotenv_values(path, encoding="utf-8").items():
                    if value is not None:
                        values[key] = value
    values.update(os.environ)
    return values


def _current_environment() -> Mapping[str, str]:
    override = _ENVIRON.get()
    return override if override is not None else read_environment()


class _MergedEnvSource(EnvSettingsSource):
    """``MAS_*`` resolution over one already-merged mapping."""

    def __init__(self, settings_cls: type[BaseSettings], environ: Mapping[str, str]) -> None:
        self._environ = environ
        super().__init__(
            settings_cls,
            case_sensitive=False,
            env_prefix=_ENV_PREFIX,
            env_nested_delimiter=_ENV_DELIMITER,
        )

    def _load_env_vars(self) -> Mapping[str, str | None]:
        if self.case_sensitive:
            return dict(self._environ)
        return {key.lower(): value for key, value in self._environ.items()}


class _AliasSource(PydanticBaseSettingsSource):
    """Flat aliases: the legacy ``KEYPOOL_*`` names and ``MAS_OLLAMA_ENABLED``.

    Lowest priority of the real sources, so ``MAS_*`` always wins field by field.
    """

    def __init__(self, settings_cls: type[BaseSettings], environ: Mapping[str, str]) -> None:
        super().__init__(settings_cls)
        self._environ = environ

    def get_field_value(
        self, field: Any, field_name: str
    ) -> tuple[Any, str, bool]:  # pragma: no cover - required by the base class
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for alias, (field, attribute) in ENV_ALIASES.items():
            raw = self._environ.get(alias)
            if not raw:
                continue
            values.setdefault(field, {})[attribute] = raw
        return values


class Settings(BaseSettings):
    """Everything v2 reads from configuration."""

    model_config = SettingsConfigDict(
        env_prefix=_ENV_PREFIX,
        env_nested_delimiter=_ENV_DELIMITER,
        extra="ignore",
    )

    gateway: GatewaySettings = Field(default_factory=GatewaySettings)
    ollama: OllamaSettings = Field(default_factory=OllamaSettings)
    stub: StubSettings = Field(default_factory=StubSettings)
    provider: ProviderMode = "gateway"
    """``MAS_PROVIDER``: ``gateway`` (default) or ``stub`` (scripted, offline)."""
    budgets: BudgetSettings = Field(default_factory=BudgetSettings)
    analysis: AnalysisSettings = Field(default_factory=AnalysisSettings)
    breadth: BreadthSettings = Field(default_factory=BreadthSettings)
    deep: DeepSettings = Field(default_factory=DeepSettings)
    cache: CacheSettings = Field(default_factory=CacheSettings)
    search: SearchSettings = Field(default_factory=SearchSettings)
    breaker: BreakerSettings = Field(default_factory=BreakerSettings)
    concurrency: ConcurrencySettings = Field(default_factory=ConcurrencySettings)
    computer: ComputerSettings = Field(default_factory=ComputerSettings)
    defaults: DefaultsSettings = Field(default_factory=DefaultsSettings)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    roles: dict[str, list[RoleLink]] = Field(default_factory=_default_roles)
    trace_dir: Path = Path(".mas/traces")
    ledger_dir: Path = Path(".mas/ledger")
    # The resume index for the explicit runtime: one SQLite database holding
    # each run's latest state and one row per executed node. It is an index over
    # the trace, not a second record of the run.
    state_dir: Path = Path(".mas/state")
    # Build mode's workspace: one directory per run, holding page.html and the
    # section fragments under sections/. A build never writes outside its own
    # run directory, and two builds never share one.
    build_dir: Path = Path(".mas/builds")

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        environ = _current_environment()
        return (
            init_settings,
            _MergedEnvSource(settings_cls, environ),
            _AliasSource(settings_cls, environ),
            file_secret_settings,
        )

    @property
    def masked_api_key(self) -> str:
        """The gateway key, safe to print."""
        return mask_secret(self.gateway.api_key.get_secret_value())

    def role_chain(self, role: str) -> tuple[RoleLink, ...]:
        """The ordered links for ``role``.

        Raises ``ValueError`` for a role no configuration names: a typo must
        not silently fall through to some default chain. In stub mode every
        configured role resolves to the one scripted link, so a run that never
        touches the network still exercises the whole graph.

        The computer role is the one per-mode override: when
        ``MAS_COMPUTER__MODEL`` is set explicitly, that model is the first link
        and the configured chain stays behind it as the fallback order. The
        default chain already leads with the fast gateway model, because a
        desktop step is a small decision made again after every observation.
        """
        links = self.roles.get(role)
        if not links:
            known = ", ".join(sorted(self.roles))
            raise ValueError(f"unknown role {role!r}; configured roles: {known}")
        if self.provider == "stub":
            return (RoleLink(provider="stub", model=self.stub.model),)
        if role == COMPUTER_ROLE and "model" in self.computer.model_fields_set:
            return self._computer_chain(links)
        return tuple(links)

    def _computer_chain(self, links: list[RoleLink]) -> tuple[RoleLink, ...]:
        """Put the per-mode model first, keeping the configured links behind it."""
        model = self.computer.model
        first = links[0]
        if first.provider == "gateway" and self.model_for(first) == model:
            return tuple(links)
        head = RoleLink(provider="gateway", model=model)
        if first.provider == "gateway":
            return (head, *links[1:])
        return (head, *links)

    def model_for(self, link: RoleLink) -> str:
        """Resolve a link's model, falling back to the provider's default."""
        if link.model:
            return link.model
        if link.provider == "gateway":
            return self.gateway.model
        if link.provider == "ollama":
            return self.ollama.model
        if link.provider == "stub":
            return self.stub.model
        raise ValueError(
            f"link for provider {link.provider!r} names no model and the provider "
            "has no configured default"
        )

    def provider_default_model(self, provider: str) -> str | None:
        if provider == "gateway":
            return self.gateway.model
        if provider == "ollama":
            return self.ollama.model
        if provider == "stub":
            return self.stub.model
        return None

    def provider_timeout_s(self, provider: str) -> float | None:
        if provider == "gateway":
            return self.gateway.timeout_s
        if provider == "ollama":
            return self.ollama.timeout_s
        if provider == "stub":
            return self.gateway.timeout_s
        return None

    def provider_price(self, provider: str) -> tuple[float | None, float | None]:
        """``(input_per_1k, output_per_1k)`` or ``(None, None)`` when unknown."""
        if provider == "gateway":
            return self.gateway.cost_per_1k_input, self.gateway.cost_per_1k_output
        if provider == "ollama":
            return self.ollama.cost_per_1k_input, self.ollama.cost_per_1k_output
        if provider == "stub":
            return 0.0, 0.0
        return None, None


def load_settings(
    *,
    env_file: str | Path | None = ENV_FILE,
    environ: Mapping[str, str] | None = None,
    **overrides: Any,
) -> Settings:
    """Load settings from ``env_file`` and ``environ``.

    ``environ`` overrides ``env_file`` field by field. Passing ``environ={}``
    and ``env_file=None`` guarantees that nothing from the machine leaks in,
    which is what the tests and evals rely on.
    """
    merged = read_environment(env_file)
    if environ is not None:
        merged.update(environ)
    token = _ENVIRON.set(merged)
    try:
        settings = Settings(**overrides)
    finally:
        _ENVIRON.reset(token)
    # The normalised form, never the key and never the masked key: a base URL
    # missing its /v1 is the one configuration mistake that looks like an auth
    # failure, so the form the adapter will call is worth a log line.
    log.info(
        "gateway base_url=%s model=%s provider=%s",
        settings.gateway.base_url,
        settings.gateway.model,
        settings.provider,
    )
    return settings


def clear_caches() -> None:
    """Compatibility hook: settings hold no module caches, so this is a no-op."""
