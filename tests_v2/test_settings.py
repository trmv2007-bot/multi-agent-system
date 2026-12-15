"""Settings: one surface, the legacy fallback, and a key that never escapes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mas.providers import FaultyProvider
from mas.settings import Settings, load_settings, mask_secret
from mas.supervisor import Supervisor
from mas.trace import TraceStore


def _clean(**overrides: object) -> Settings:
    return load_settings(environ={}, env_file=None, **overrides)


def test_defaults_cover_every_surface() -> None:
    settings = _clean()
    assert settings.gateway.base_url.startswith("https://")
    assert settings.gateway.timeout_s > 0
    assert settings.ollama.base_url.startswith("http://")
    assert settings.budgets.run_deadline_s == 600
    assert settings.budgets.attempt_timeout_s == 90
    assert settings.budgets.max_attempts_per_link == 3
    assert settings.breaker.threshold == 3
    assert settings.breaker.cooldown_s == 60
    assert settings.ollama.enabled is False
    assert settings.concurrency.for_provider("ollama") == 1
    assert settings.trace_dir.name == "traces"
    assert settings.ledger_dir.name == "ledger"
    assert set(settings.roles) == {
        "extract",
        "research",
        "analyze",
        "write",
        "validate",
        "repair",
        "classify",
        "computer",
    }


def test_default_chains_are_gateway_only() -> None:
    settings = _clean()
    heavy = [("gateway", "pooled-model"), ("gateway", "pooled-deepseek")]
    fast = [("gateway", "pooled-deepseek"), ("gateway", "pooled-model")]
    for role in ("extract", "research", "analyze", "write"):
        links = [(link.provider, settings.model_for(link)) for link in settings.role_chain(role)]
        assert links == heavy, role
    for role in ("computer", "validate", "repair", "classify"):
        links = [(link.provider, settings.model_for(link)) for link in settings.role_chain(role)]
        assert links == fast, role
    assert all(link.provider != "ollama" for link in settings.roles["write"])


def test_the_computer_role_defaults_to_the_fast_model() -> None:
    """A desktop step must not wait on the reasoning model research uses.

    The loop makes one decision per observation, and a person is watching the
    pointer between them; the same cheap decision on the fast model is the whole
    point of the mode. Research keeps the bigger model.
    """
    settings = _clean()
    assert settings.computer.model == "pooled-deepseek"
    computer = settings.role_chain("computer")
    assert (computer[0].provider, settings.model_for(computer[0])) == (
        "gateway",
        "pooled-deepseek",
    )
    research = settings.role_chain("research")
    assert settings.model_for(research[0]) == "pooled-model"


def test_the_computer_model_is_configurable_per_mode() -> None:
    settings = load_settings(environ={"MAS_COMPUTER__MODEL": "pooled-fast-2"}, env_file=None)
    assert settings.computer.model == "pooled-fast-2"
    links = [(link.provider, settings.model_for(link)) for link in settings.role_chain("computer")]
    assert links == [("gateway", "pooled-fast-2"), ("gateway", "pooled-model")]
    research = settings.role_chain("research")
    assert settings.model_for(research[0]) == "pooled-model"


def test_the_computer_model_leads_even_a_configured_chain() -> None:
    settings = load_settings(
        environ={
            "MAS_COMPUTER__MODEL": "pooled-fast-2",
            "MAS_ROLES": json.dumps({"computer": [{"provider": "ollama", "model": "tiny"}]}),
        },
        env_file=None,
    )
    links = [(link.provider, settings.model_for(link)) for link in settings.role_chain("computer")]
    assert links == [("gateway", "pooled-fast-2"), ("ollama", "tiny")]


def test_extractor_and_validator_resolve_to_different_models() -> None:
    """Model independence is a safety property, not a cost decision.

    The extractor proposes claims; the validator decides whether the source
    supports them. If both roles ran on the same model family, a blind spot in
    that family — a negation it habitually skips, a date it misreads — would be
    present on both sides of the check, and the verdict would agree with the
    claim for the wrong reason. Different families make the two failures
    independent, which is the only reason a second model call is worth its cost.
    """
    settings = _clean()
    extract_model = settings.model_for(settings.role_chain("extract")[0])
    validate_model = settings.model_for(settings.role_chain("validate")[0])
    assert extract_model == "pooled-model"
    assert validate_model == "pooled-deepseek"
    assert extract_model != validate_model


def test_ollama_is_disabled_by_default_and_can_be_enabled() -> None:
    assert _clean().ollama.enabled is False
    flat = load_settings(environ={"MAS_OLLAMA_ENABLED": "true"}, env_file=None)
    assert flat.ollama.enabled is True
    nested = load_settings(environ={"MAS_OLLAMA__ENABLED": "true"}, env_file=None)
    assert nested.ollama.enabled is True


def test_env_nested_names_resolve() -> None:
    settings = load_settings(
        environ={
            "MAS_GATEWAY__BASE_URL": "https://mas.example/v1",
            "MAS_GATEWAY__MODEL": "mas-model",
            "MAS_BUDGETS__RUN_DEADLINE_S": "42",
            "MAS_BREAKER__COOLDOWN_S": "7",
        },
        env_file=None,
    )
    assert settings.gateway.base_url == "https://mas.example/v1"
    assert settings.gateway.model == "mas-model"
    assert settings.budgets.run_deadline_s == 42
    assert settings.breaker.cooldown_s == 7


def test_mas_wins_over_the_legacy_names_field_by_field() -> None:
    settings = load_settings(
        environ={
            "MAS_GATEWAY__BASE_URL": "https://mas.example/v1",
            "KEYPOOL_BASE_URL": "https://legacy.example/v1",
            "KEYPOOL_API_KEY": "sk-legacy-key-123456",
            "KEYPOOL_MODEL": "legacy-model",
        },
        env_file=None,
    )
    assert settings.gateway.base_url == "https://mas.example/v1"
    assert settings.gateway.model == "legacy-model"
    assert settings.gateway.api_key.get_secret_value() == "sk-legacy-key-123456"


def test_legacy_names_in_a_dotenv_file_are_the_fallback(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "KEYPOOL_BASE_URL=https://legacy.example/v1\n"
        "KEYPOOL_API_KEY=sk-from-dotenv-123456\n"
        "KEYPOOL_MODEL=dotenv-model\n"
        "UNRELATED=value\n",
        encoding="utf-8",
    )
    settings = load_settings(env_file=env_file, environ={})
    assert settings.gateway.base_url == "https://legacy.example/v1"
    assert settings.gateway.model == "dotenv-model"
    assert settings.gateway.api_key.get_secret_value() == "sk-from-dotenv-123456"


def test_an_empty_environment_reads_nothing(tmp_path: Path) -> None:
    settings = load_settings(env_file=tmp_path / "missing.env", environ={})
    assert settings.gateway.api_key.get_secret_value() == ""
    assert settings.gateway.base_url != "https://legacy.example/v1"


def test_the_api_key_is_masked_and_never_in_repr() -> None:
    secret = "sk-super-secret-key-abcdef"
    settings = load_settings(
        environ={"KEYPOOL_API_KEY": secret, "KEYPOOL_BASE_URL": "https://legacy.example/v1"},
        env_file=None,
    )
    assert secret not in repr(settings)
    assert secret not in str(settings)
    assert secret not in settings.model_dump_json()
    assert settings.masked_api_key == "sk-s****"
    assert mask_secret("") == ""
    assert mask_secret("short") == "****"


def test_the_api_key_never_reaches_a_trace_file(tmp_path: Path) -> None:
    secret = "sk-trace-canary-abcdef"
    settings = load_settings(
        environ={"KEYPOOL_API_KEY": secret},
        env_file=None,
        roles={
            "write": [{"provider": "gateway", "model": "gw-1"}],
            "repair": [{"provider": "local", "model": "loc-1"}],
        },
    )
    provider = FaultyProvider(name="gateway")
    with TraceStore(tmp_path / "trace") as store:
        run_id = store.start_run("key-canary")
        supervisor = Supervisor(
            settings, providers={"gateway": provider}, trace=store, run_id=run_id
        )
        supervisor.call("write", [{"role": "user", "content": "hi"}])
    raw = (tmp_path / "trace" / "runs" / run_id / "events.jsonl").read_text(encoding="utf-8")
    assert secret not in raw
    assert "sk-t" not in raw
    assert len(raw.splitlines()) >= 3


def test_roles_can_be_configured_as_json() -> None:
    settings = load_settings(
        environ={
            "MAS_ROLES": json.dumps(
                {
                    "write": [{"provider": "ollama", "model": "tiny"}],
                    "repair": [{"provider": "ollama", "model": "tiny"}],
                }
            )
        },
        env_file=None,
    )
    assert [link.provider for link in settings.role_chain("write")] == ["ollama"]
    assert settings.model_for(settings.role_chain("write")[0]) == "tiny"


def test_an_unknown_role_raises_instead_of_falling_through() -> None:
    settings = _clean()
    with pytest.raises(ValueError, match="unknown role"):
        settings.role_chain("nonexistent")


def test_model_resolution_uses_the_provider_default() -> None:
    settings = _clean(
        gateway={"model": "gw-default"},
        ollama={"model": "local-default", "enabled": True},
        roles={
            "write": [{"provider": "gateway"}, {"provider": "ollama"}],
            "repair": [{"provider": "ollama"}],
        },
    )
    assert settings.model_for(settings.role_chain("write")[0]) == "gw-default"
    assert settings.model_for(settings.role_chain("repair")[0]) == "local-default"


def test_budget_settings_build_a_run_budget() -> None:
    settings = _clean(
        budgets={
            "run_deadline_s": 12,
            "attempt_timeout_s": 3,
            "max_attempts_per_link": 2,
            "max_attempts_per_run": 5,
        }
    )
    budget = settings.budgets.to_budget()
    assert budget.deadline_s == 12
    assert budget.attempt_timeout_s == 3
    assert budget.max_attempts_per_link == 2
    assert budget.max_attempts_per_run == 5
    assert 11.0 < budget.remaining_s() <= 12.0
