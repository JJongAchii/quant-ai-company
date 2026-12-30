"""The Analyst's signal turns on Claude: Fable 5.2 from 2026-11-24 ("모델은 CODEX말고 claude 5.2 Fable 이면 좋겠다"),
Opus by default since 2026-12-07 (owner).
Real PostgreSQL and subprocess boundaries; the CLI is a fake, never a subscription call."""

import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from quant_company.config import Settings
from quant_company.contracts import AgentDecision, ProviderRequest
from quant_company.model_policy import selection
from quant_company.providers.claude_runner import CLI_VERSION, ClaudeRunner
from quant_company.providers.routing import CLAUDE_FABLE, CLAUDE_MODEL, CLAUDE_MODELS, is_claude, own_lane
from quant_company.signals.store import SignalStore

from .signals_fixtures import DAY, KST, clock, signals, snapshot  # noqa: F401
from .test_claude_runtime import fake_claude  # noqa: F401

DECISION = AgentDecision(status="complete", say="합성 응답")


def kst(hour, minute=0):
    return datetime(DAY.year, DAY.month, DAY.day, hour, minute, tzinfo=KST)


def test_fable_routes_to_claude_on_the_company_lane():
    request = ProviderRequest(request_id=str(uuid4()), model=CLAUDE_FABLE, reasoning_effort="high", prompt="p")
    assert is_claude(CLAUDE_FABLE) and own_lane(request) == "company"
    assert CLAUDE_FABLE in {item["model"] for item in CLAUDE_MODELS}


@pytest.mark.parametrize("model", [item["model"] for item in CLAUDE_MODELS])
async def test_every_claude_model_runs_on_the_one_cli(fake_claude, model):  # noqa: F811
    """Two CLI versions sharing the subscription login logged it out (12/1, 12/3, 12/4), so no model has its own."""
    config, configure, calls = fake_claude
    configure(model=model, used_model=model, review={"decision_json": DECISION.model_dump_json()})
    request = ProviderRequest(request_id=str(uuid4()), model=model, reasoning_effort="high", prompt="Synthetic signal task")
    response = await ClaudeRunner(config, source_environment={"PATH": "/usr/bin:/bin"}).run(request)
    assert response.decision == DECISION and response.usage["cli_version"] == CLI_VERSION
    [call] = calls()
    assert call["args"][call["args"].index("--model") + 1] == model


def test_signal_model_setting():
    assert (Settings().analyst_signals_model, Settings().analyst_signals_effort) == (CLAUDE_MODEL, "high")
    assert Settings(analyst_signals_model="").analyst_signals_model == ""
    for bad in ({"analyst_signals_model": "gpt-6-astra"}, {"analyst_signals_effort": "ultra"}):
        with pytest.raises(ValidationError):
            Settings(**bad)
    compose = (Path(__file__).resolve().parents[1] / "deploy" / "compose.yaml").read_text()
    # No colon: an empty runtime.env value keeps the Analyst's own binding instead of falling back to Opus.
    assert "ANALYST_SIGNALS_MODEL: ${ANALYST_SIGNALS_MODEL-claude-opus-5-6}" in compose
    assert "ANALYST_SIGNALS_EFFORT: ${ANALYST_SIGNALS_EFFORT:-high}" in compose


def test_dockerfile_installs_one_claude_cli():
    dockerfile = (Path(__file__).resolve().parents[1] / "deploy" / "Dockerfile").read_text()
    assert re.findall(r"@anthropic-ai/claude-code@(\S+)", dockerfile) == [CLI_VERSION]
    assert f"/claude --version | grep -Fx '{CLI_VERSION} (Claude Code)'" in dockerfile
    assert re.findall(r"COPY --from=claude-dist (.+)", dockerfile) == ["/claude /usr/local/bin/claude"]


def one(company, query, *args):
    with company.db.transaction() as conn:
        return conn.execute(query, args).fetchone()


def test_signal_task_carries_the_signal_model(signals):  # noqa: F811
    store = SignalStore(signals)
    store.schedule(kst(7))
    [row] = store.due_asks(kst(8))
    assert store.ask(row, snapshot("intraday"), kst(8))
    task = one(signals, "SELECT id,model_selection FROM tasks WHERE kind='trading_signal'")
    assert task["model_selection"] == {"model": CLAUDE_MODEL, "reasoning_effort": "high", "source": "analyst_signals"}
    # With model assignments on (production), the task's own selection is the turn's model; the Analyst's thread
    # answers and briefing keep the Analyst's binding.
    company = SimpleNamespace(settings=SimpleNamespace(model_assignments_enabled=True), roles=signals.roles)
    assert selection(company, None, "market_brief", task=dict(task))["model"] == CLAUDE_MODEL


def test_empty_signal_model_keeps_the_analyst_binding(signals):  # noqa: F811
    signals.settings.analyst_signals_model = ""
    store = SignalStore(signals)
    store.schedule(kst(7))
    [row] = store.due_asks(kst(8))
    assert store.ask(row, snapshot("intraday"), kst(8))
    assert one(signals, "SELECT model_selection FROM tasks WHERE kind='trading_signal'")["model_selection"] is None
