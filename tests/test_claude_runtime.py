"""Real subprocess/HTTP boundaries with a fake CLI, never a subscription call."""

import asyncio
import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from quant_company.contracts import ProviderFault, ProviderRequest
from quant_company.providers.claude_runner import (
    CLI_VERSION,
    FORBIDDEN_AUTH,
    RENEWAL_RETRY_SECONDS,
    RENEWAL_TRIES,
    ClaudeConfig,
    ClaudeRunner,
)
from quant_company.providers.client import RuntimeClient
from quant_company.providers.codex_runner import atomic_json, request_digest
from quant_company.providers.codex_runtime import create_app
from quant_company.staff.review_contract import REVIEW_MODEL


def review_fixture():
    dimension = {"assessment": "supported", "explanation": "The supplied calculation supports this conclusion.",
                 "evidence_quotes": ["2+2=4"]}
    return {**{key: dimension.copy() for key in ("grounding", "reasoning", "assumptions", "limitations")},
            "conclusion": "A synthetic fixture only, not evidence of reviewer accuracy."}


@pytest.fixture
def fake_claude(tmp_path):
    control = tmp_path / "control.json"
    log = tmp_path / "calls.jsonl"
    binary = tmp_path / "claude"
    control.write_text(json.dumps({"version": CLI_VERSION, "model": REVIEW_MODEL, "used_model": REVIEW_MODEL,
                                   "review": review_fixture()}))
    binary.write_text(f"#!{sys.executable}\n" + r'''
import json, os, sys, time
from pathlib import Path
root = Path(__file__).parent
control = json.loads((root/'control.json').read_text())
if sys.argv[1:] == ['--version']:
    print(control['version'] + ' (Claude Code)')
    sys.exit(0)
if sys.argv[1:] == ['auth', 'status']:
    print(json.dumps(control.get('auth', {'loggedIn': True, 'authMethod': 'claude.ai', 'subscriptionType': 'pro'})))
    sys.exit(0)
with (root/'calls.jsonl').open('a') as f:
    f.write(json.dumps({'args': sys.argv[1:], 'env': dict(os.environ), 'stdin': sys.stdin.read()})+'\n')
time.sleep(control.get('delay', 0))
if 'login' in control:
    (Path(os.environ['CLAUDE_CONFIG_DIR'])/'.credentials.json').write_text(json.dumps(control['login']))
if control.get('crash'):
    print('SECRET-ERROR', file=sys.stderr)
    sys.exit(7)
start = {'type': 'system', 'subtype': 'init', 'model': control['model'],
         'tools': control.get('tools', ['StructuredOutput']), 'mcp_servers': []}
if control.get('no_tools_key'):
    del start['tools']
print(json.dumps(start))
for n, query in enumerate(control.get('searches', [])):
    identity = 'search-' + str(n)
    print(json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'id': identity, 'name': 'WebSearch', 'input': {'query': query}}]}}))
    print(json.dumps({'type': 'user', 'message': {'content': [
        {'type': 'tool_result', 'tool_use_id': identity, 'is_error': control.get('search_error', False),
         'content': 'Synthetic search result https://example.org/source'}]}}))
if control.get('rate_limit'):
    print(json.dumps({'type': 'rate_limit_event', 'rate_limit_info': control['rate_limit']}))
if control.get('error'):
    print(json.dumps({'type': 'assistant', 'error': control['error'], 'message': {'usage': {'output_tokens': 0}}}))
    sys.exit(1)
if control.get('action'):
    print(json.dumps({'type': 'assistant', 'message': {'content': [{'type':'tool_use','name':control['action']}]}}))
if control.get('refused'):
    # Real CLI shape (2.1.x): a call to a tool the session never offered comes back as an error result.
    print(json.dumps({'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'id': 'toolu_r1', 'name': control['refused'], 'input': {}}]}}))
    print(json.dumps({'type': 'user', 'message': {'role': 'user', 'content': [
        {'type': 'tool_result', 'tool_use_id': control.get('refusal_for', 'toolu_r1'), 'is_error': True,
         'content': control.get('refusal_text', '<tool_use_error>Error: No such tool available: ' + control['refused']
                                + '</tool_use_error>')}]}}))
if control.get('incomplete'):
    print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'SECRET-MODEL-TEXT'}],
                                                      'usage': {'output_tokens': 5}}}))
    print(json.dumps({'type': 'result', 'subtype': control['incomplete'], 'is_error': True,
                      'usage': {'input_tokens': 10, 'output_tokens': 5}}))
    sys.exit(1)
print(json.dumps({'type': 'result', 'subtype': control.get('result_subtype', 'success'),
    'is_error': control.get('result_is_error', False), 'permission_denials': control.get('denials', []),
    'modelUsage': {control['used_model']: {'costUSD': 100}},
    'usage': {'input_tokens': 10, 'output_tokens': 20}, 'total_cost_usd': 100,
    'structured_output': control['review']}))
''')
    binary.chmod(0o700)
    config = ClaudeConfig(tmp_path / "auth", tmp_path / "jobs", str(binary),
                          usage_credits_disabled_confirmed=True)

    def configure(**changes):
        control.write_text(json.dumps({**json.loads(control.read_text()), **changes}))

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    return config, configure, calls


def request():
    return ProviderRequest(request_id="review-001", model=REVIEW_MODEL, prompt="Case: 2+2=4")


def runner(config):
    return ClaudeRunner(config, source_environment={"PATH": os.environ["PATH"]})


@pytest.mark.parametrize("effort,expected", [(None, "high"), ("max", "max")])
async def test_review_effort_is_explicit_and_cannot_change_during_retry(fake_claude, effort, expected):
    config, _, calls = fake_claude
    frozen = request().model_copy(update={"reasoning_effort": effort})
    result = await runner(config).run(frozen)
    args = calls()[0]["args"]
    assert args[args.index("--effort") + 1] == expected
    assert result.usage["effort"] == expected
    assert result.usage["effort_evidence"] == "requested_cli_argument_not_provider_attested"
    assert await runner(config).run(frozen) == result
    changed = frozen.model_copy(update={"reasoning_effort": "low"})
    with pytest.raises(ProviderFault):
        await runner(config).run(changed)
    assert len(calls()) == 1


async def test_restart_and_private_http_reuse_completed_receipt(fake_claude):
    config, _, calls = fake_claude
    app = create_app(runner=runner(config), token="private")
    client = RuntimeClient("http://runtime", "private", expected_provider="claude",
                           transport=httpx.ASGITransport(app=app))
    result = await client.run(request())
    assert result.provider == "claude" and result.usage["actual_model"] == REVIEW_MODEL
    assert result.usage["cli_version"] == CLI_VERSION
    assert "cost" not in json.dumps(result.usage).lower()
    assert await runner(config).run(request()) == result
    assert len(calls()) == 1
    with pytest.raises(ProviderFault) as mismatch:
        await runner(config).run(request().model_copy(update={"prompt": "altered"}))
    assert mismatch.value.code == "uncertain" and len(calls()) == 1


async def test_credentials_tools_and_configuration_are_isolated(fake_claude):
    config, _, calls = fake_claude
    source = {"PATH": os.environ["PATH"], "DATABASE_URL": "SECRET", "SLACK_BOT_TOKEN": "SECRET",
              "MODEL_RUNTIME_TOKEN": "SECRET", "NODE_OPTIONS": "SECRET", "HTTP_PROXY": "SECRET"}
    await ClaudeRunner(config, source_environment=source).run(request())
    call = calls()[0]
    assert "SECRET" not in json.dumps(call)
    assert not (set(source) - {"PATH"}) & set(call["env"])
    assert call["env"]["CLAUDE_CONFIG_DIR"] == str(config.auth_dir)
    args = call["args"]
    assert "--safe-mode" in args and "--bare" not in args
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--setting-sources") + 1] == ""
    assert json.loads(args[args.index("--mcp-config") + 1]) == {"mcpServers": {}}
    assert json.loads(args[args.index("--settings") + 1]) == {"fastMode": False, "forceLoginMethod": "claudeai"}
    assert "--fallback-model" not in args and request().prompt not in args


@pytest.mark.parametrize("key", FORBIDDEN_AUTH)
async def test_api_or_alternative_provider_cannot_start_inference(fake_claude, key):
    config, _, calls = fake_claude
    with pytest.raises(ProviderFault) as fault:
        await ClaudeRunner(config, source_environment={key: "SECRET"}).run(request())
    assert fault.value.code == "auth" and not calls()
    assert "SECRET" not in str(fault.value)


@pytest.mark.parametrize("change,code", [
    ({"auth": {"loggedIn": True, "authMethod": "api-key", "subscriptionType": "pro"}}, "auth"),
    ({"auth": {"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "free"}}, "auth"),
    ({"version": "unqualified"}, "unavailable"),
])
async def test_preflight_refuses_unqualified_cli_or_login(fake_claude, change, code):
    config, configure, calls = fake_claude
    configure(**change)
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(request())
    assert fault.value.code == code and not calls()
    assert not (config.jobs_dir / "review-001.json").exists()


def login(config, seconds):
    """A saved login whose access token ends this many seconds from now."""
    config.auth_dir.mkdir(exist_ok=True)
    (config.auth_dir / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "SECRET", "expiresAt": int((time.time() + seconds) * 1000)}}))


RENEWED = {"claudeAiOauth": {"expiresAt": 9_999_999_999_999}}


def saved(config):
    return json.loads((config.jobs_dir / "review-001.json").read_text())


def end_the_wait(config):
    (config.jobs_dir / "review-001.json").write_text(json.dumps({**saved(config), "retry_at": 0}))


@pytest.mark.parametrize("error", ["server_error", "authentication_failed"])
async def test_a_turn_that_met_a_failed_login_renewal_runs_again_by_its_own_id(fake_claude, error):
    """2026-12: three in ten of the turns that had to renew the login got a server error; the news desk dropped theirs."""
    config, configure, calls = fake_claude
    login(config, -60)
    configure(error=error)
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(request())
    assert (fault.value.code, fault.value.retry_after_seconds) == ("unavailable", RENEWAL_RETRY_SECONDS)
    assert saved(config)["state"] == "deferred" and "SECRET" not in json.dumps(saved(config))
    with pytest.raises(ProviderFault) as early:
        await runner(config).run(request())
    assert early.value.code == "unavailable" and len(calls()) == 1  # not before the pause is over
    end_the_wait(config)
    configure(error=None, login=RENEWED)
    result = await runner(config).run(request())
    assert result.usage["actual_model"] == REVIEW_MODEL and len(calls()) == 2
    assert [(a["outcome"], a.get("reason")) for a in saved(config)["attempts"]] == [
        ("not_executed", "login_renewal"), ("complete", None)]


@pytest.mark.parametrize("seconds,change", [
    (600, {"error": "server_error"}),  # the token was still good: the service may have run the turn
    (None, {"error": "server_error"}),  # nothing says that it was not
    (-60, {"error": "server_error", "login": RENEWED}),  # a new token came during the turn
    (-60, {"error": "unknown"}), (-60, {"incomplete": "error_during_execution"}), (-60, {"crash": True}),
])
async def test_any_other_server_error_is_never_repeated(fake_claude, seconds, change):
    config, configure, calls = fake_claude
    if seconds is None:
        config.auth_dir.mkdir()
    else:
        login(config, seconds)
    configure(**change)
    for _ in range(2):
        with pytest.raises(ProviderFault) as fault:
            await runner(config).run(request())
        assert fault.value.code == "uncertain"
    assert saved(config)["state"] == "failed" and len(calls()) == 1


async def test_a_login_that_cannot_be_renewed_counts_as_lapsed_until_the_owner_renews_it(fake_claude):
    config, configure, calls = fake_claude
    login(config, -60)
    configure(error="server_error")
    codes = []
    for _ in range(RENEWAL_TRIES + 1):
        with pytest.raises(ProviderFault) as fault:
            await runner(config).run(request())
        codes.append(fault.value.code)
        end_the_wait(config)
    assert codes == ["unavailable"] * (RENEWAL_TRIES - 1) + ["auth"] * 2
    login(config, 8 * 3600)
    configure(error=None)
    assert (await runner(config).run(request())).usage["billing_mode"] == "subscription"
    assert len(calls()) == RENEWAL_TRIES + 2


async def test_a_turn_that_lost_the_login_runs_once_the_owner_logged_in_again(fake_claude):
    config, configure, calls = fake_claude
    login(config, -60)
    configure(error="authentication_failed", login={})  # the CLI gave the login up
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(request())
    assert fault.value.code == "auth" and saved(config)["state"] == "deferred"
    configure(error=None, login=RENEWED)
    assert (await runner(config).run(request())).usage["actual_model"] == REVIEW_MODEL and len(calls()) == 2


async def test_a_login_refusal_is_never_repeated_when_the_token_was_still_good(fake_claude):
    """The turn may have run before its connection dropped and the token ended."""
    config, configure, calls = fake_claude
    login(config, 600)
    configure(error="authentication_failed")
    codes = []
    for _ in range(2):
        with pytest.raises(ProviderFault) as fault:
            await runner(config).run(request())
        codes.append(fault.value.code)
    assert codes == ["auth", "uncertain"] and len(calls()) == 1


async def test_owner_billing_confirmation_is_required(fake_claude):
    config, _, calls = fake_claude
    with pytest.raises(ProviderFault) as fault:
        await runner(replace(config, usage_credits_disabled_confirmed=False)).run(request())
    assert fault.value.code == "auth" and not calls()


@pytest.mark.parametrize("change,code", [
    ({"model": "claude-fable-5"}, "uncertain"), ({"used_model": "claude-sonnet-5"}, "uncertain"),
    ({"tools": ["Bash"]}, "uncertain"), ({"action": "WebSearch"}, "uncertain"),
    ({"refused": "TodoWrite", "refusal_for": "toolu_other"}, "uncertain"),
    ({"refused": "TodoWrite", "tools": ["StructuredOutput", "TodoWrite"]}, "uncertain"),
    # Accepting a refused call needs the offered-tool list and the CLI's own "no such tool" refusal.
    ({"refused": "TodoWrite", "no_tools_key": True}, "uncertain"),
    ({"refused": "Bash", "refusal_text": "Exit code 1\nls: cannot access 'x'"}, "uncertain"),
    ({"refused": "Todo", "refusal_text": "<tool_use_error>Error: No such tool available: TodoWrite</tool_use_error>"},
     "uncertain"),
    # A run with a refused call that then fails stays uncertain, as it was before refused calls were accepted.
    ({"refused": "TodoWrite", "result_subtype": "error_during_execution", "result_is_error": True}, "uncertain"),
    ({"refused": "TodoWrite", "denials": [{"tool_name": "TodoWrite"}]}, "uncertain"),
    ({"review": {"conclusion": "incomplete"}}, "invalid_output"), ({"crash": True}, "uncertain"),
])
async def test_bad_results_never_repeat_inference(fake_claude, change, code):
    config, configure, calls = fake_claude
    configure(**change)
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(request())
    assert fault.value.code == code
    with pytest.raises(ProviderFault) as cached:
        await runner(config).run(request())
    # A definitive failure is reported again with its own code; anything ambiguous stays uncertain. No second run.
    assert cached.value.code == (code if code in {"invalid_output", "timeout"} else "uncertain") and len(calls()) == 1
    assert "SECRET" not in (config.jobs_dir / "review-001.json").read_text()


async def test_a_refused_call_to_an_unoffered_tool_keeps_the_valid_review(fake_claude):
    # Production 10/09-10/22: 7 of 13 failed reviews were these, discarded although nothing ran.
    config, configure, calls = fake_claude
    configure(refused="TodoWrite")
    result = await runner(config).run(request())
    assert result.usage["refused_tool_attempts"] == ["TodoWrite"]
    assert json.loads(result.decision.artifacts[0].content)["conclusion"] == review_fixture()["conclusion"]
    assert await runner(config).run(request()) == result and len(calls()) == 1


async def test_an_incomplete_run_records_exit_and_result_kind_but_no_model_text(fake_claude):
    config, configure, calls = fake_claude
    configure(incomplete="error_max_turns")
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(request())
    assert fault.value.code == "uncertain"
    detail = json.loads((config.jobs_dir / "review-001.json").read_text())["fault_detail"]
    assert "exit 1" in detail and "error_max_turns" in detail
    assert "SECRET-MODEL-TEXT" not in (config.jobs_dir / "review-001.json").read_text()
    assert len(calls()) == 1


async def test_quota_waits_and_retries_only_the_same_bound_input(fake_claude):
    config, configure, calls = fake_claude
    configure(error="rate_limit")
    for _ in range(2):
        with pytest.raises(ProviderFault) as fault:
            await runner(config).run(request())
        assert fault.value.code == "quota"
    assert len(calls()) == 1
    path = config.jobs_dir / "review-001.json"
    receipt = json.loads(path.read_text())
    atomic_json(path, {**receipt, "retry_at": time.time() - 1})
    configure(error=None)
    assert (await runner(config).run(request())).provider == "claude"
    assert len(calls()) == 2


async def test_failed_cli_preserves_execution_cause_without_output_leak_or_replay(fake_claude):
    config, configure, calls = fake_claude
    configure(crash=True)
    with pytest.raises(ProviderFault):
        await runner(config).run(request())
    path = config.jobs_dir / "review-001.json"
    receipt = json.loads(path.read_text())
    evidence = receipt.get("execution_evidence", {})
    assert evidence.get("returncode") == 7, "The original CLI exit must be retained to diagnose repeated uncertain outcomes"
    assert evidence["stderr_bytes"] > 0 and len(evidence["stderr_sha256"]) == 64
    assert receipt["fault_detail"] == ("Claude did not confirm a complete review (exit 7, result none); "
                                       "reconcile its original ID.")
    assert "SECRET" not in path.read_text() and path.stat().st_mode & 0o777 == 0o600
    before = path.read_bytes()
    with pytest.raises(ProviderFault):
        await runner(config).run(request())
    assert len(calls()) == 1 and path.read_bytes() == before


async def test_orphan_receipt_and_early_cancellation_prevent_execution(fake_claude):
    config, _, calls = fake_claude
    config.jobs_dir.mkdir()
    atomic_json(config.jobs_dir / "review-001.json", {"provider": "claude", "request_id": "review-001",
        "input_digest": request_digest(request()), "state": "running"})
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(request())
    assert fault.value.code == "uncertain" and not calls()
    assert await runner(config).cancel("early") == "cancelled"
    with pytest.raises(ProviderFault):
        await runner(config).run(request().model_copy(update={"request_id": "early"}))
    with pytest.raises(ProviderFault):
        await runner(config).cancel("../escape")
    assert not calls()


async def test_single_flight_and_cancellation_preserve_ambiguous_receipt(fake_claude):
    config, configure, calls = fake_claude
    configure(delay=10)
    active = runner(config)
    task = asyncio.create_task(active.run(request()))
    for _ in range(300):
        if calls():
            break
        await asyncio.sleep(0.01)
    assert calls()
    with pytest.raises(ProviderFault) as pending:
        await runner(config).run(request())
    assert pending.value.code == "pending"  # the same request is still running: ask again by its ID
    with pytest.raises(ProviderFault) as busy:
        await runner(config).run(request().model_copy(update={"request_id": "review-002"}))
    assert busy.value.code == "busy"
    assert await active.cancel("review-001") == "uncertain"
    assert task.cancelled()
    with pytest.raises(ProviderFault) as orphan:
        await runner(config).run(request())
    assert orphan.value.code == "uncertain" and len(calls()) == 1
    assert not list(Path(config.jobs_dir).glob(".review-*"))


async def test_video_contracts_get_a_longer_process_limit_than_reviews(fake_claude):
    config, configure, _ = fake_claude
    config = replace(config, timeout_seconds=1, video_timeout_seconds=10)
    configure(delay=2)
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(request())
    assert fault.value.code == "timeout"
    configure(review={"facts": True, "numbers": True, "conditions": True, "coverage": True, "readability": True,
                      "concerns": []})
    video = ProviderRequest(request_id="video-001-review", model=REVIEW_MODEL, reasoning_effort="high",
                            prompt="Plan: fixture", output_contract="video_review_v1")
    result = await runner(config).run(video)
    assert result.decision.artifacts[0].title == "Video adaptation review"
    with pytest.raises(ValueError):
        replace(config, video_timeout_seconds=10801)


async def test_rejected_video_output_records_rule_not_text(fake_claude):
    config, configure, calls = fake_claude
    configure(review={"facts": True, "numbers": "SECRET-TEXT", "conditions": True, "coverage": True,
                      "readability": True, "concerns": []})
    video = ProviderRequest(request_id="video-002-review", model=REVIEW_MODEL, reasoning_effort="high",
                            prompt="Plan: fixture", output_contract="video_review_v1")
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(video)
    assert fault.value.code == "invalid_output"
    receipt = json.loads((config.jobs_dir / "video-002-review.json").read_text())
    assert receipt["state"] == "failed" and receipt["execution_evidence"]["returncode"] == 0
    assert "numbers" in receipt["fault_detail"] and "SECRET-TEXT" not in receipt["fault_detail"]
    with pytest.raises(ProviderFault):
        await runner(config).run(video)
    assert len(calls()) == 1


async def test_only_the_claude_runtime_serves_the_newsletter_contract(fake_claude):
    from quant_company.newsletter.contracts import NewsletterDraft
    from quant_company.providers.claude_runner import ClaudeRequest

    from .newsletter_fixtures import v5_draft

    config, configure, calls = fake_claude
    configure(model="claude-opus-5-5", used_model="claude-opus-5-5", review=v5_draft().model_dump(mode="json"))
    email = ClaudeRequest(request_id="newsletter-fixture-1", model="claude-opus-5-5", reasoning_effort="high",
                          prompt="DATA: fixture", output_contract="newsletter_v1")
    app = create_app(runner=runner(config), token="private", request_model=ClaudeRequest)
    client = RuntimeClient("http://runtime", "private", expected_provider="claude",
                           transport=httpx.ASGITransport(app=app))
    result = await client.run(email)
    assert NewsletterDraft.model_validate_json(result.decision.artifacts[0].content) == v5_draft()
    args = calls()[0]["args"]
    assert "accent" in json.loads(args[args.index("--json-schema") + 1])["properties"]
    # contracts.py, which the render task and codex-runtime use, does not know the contract.
    codex = create_app(runner=runner(config), token="private")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=codex), base_url="http://runtime") as http:
        response = await http.post("/v1/turns", json=email.model_dump(mode="json"),
                                   headers={"Authorization": "Bearer private"})
    assert response.status_code == 422 and len(calls()) == 1
    with pytest.raises(ValueError):
        ProviderRequest.model_validate(email.model_dump())
    # Every other request is the same request, with the same receipt digest.
    video = {"request_id": "video-9-plan", "model": REVIEW_MODEL, "prompt": "p", "output_contract": "video_plan_v1"}
    assert request_digest(ClaudeRequest(**video)) == request_digest(ProviderRequest(**video))
    for bad in ({"request_id": "video-x-1"}, {"web_search": True}):
        with pytest.raises(ValueError):
            ClaudeRequest(**{**email.model_dump(), **bad})


async def test_newsletter_turns_get_a_short_process_limit_of_their_own(fake_claude):
    from quant_company.providers.claude_runner import ClaudeRequest

    from .newsletter_fixtures import v5_draft

    config, configure, _ = fake_claude
    assert config.newsletter_timeout_seconds == 900 and config.video_timeout_seconds == 7200
    config = replace(config, newsletter_timeout_seconds=1, video_timeout_seconds=10)
    configure(delay=2, model="claude-opus-5-5", used_model="claude-opus-5-5", review=v5_draft().model_dump(mode="json"))
    email = ClaudeRequest(request_id="newsletter-fixture-2", model="claude-opus-5-5", reasoning_effort="high",
                          prompt="DATA: fixture", output_contract="newsletter_v1")
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(email)
    assert fault.value.code == "timeout"
    with pytest.raises(ValueError):
        replace(config, newsletter_timeout_seconds=3601)


@pytest.mark.parametrize("model", ["claude-opus-5-6", "claude-opus-5-5"])
async def test_video_contracts_run_on_the_opus_their_job_froze_but_reviews_on_theirs(fake_claude, model):
    config, configure, calls = fake_claude
    configure(model=model, used_model=model,
              review={"facts": True, "numbers": True, "conditions": True, "coverage": True, "readability": True,
                      "concerns": []})
    video = ProviderRequest(request_id="video-003-review", model=model, reasoning_effort="max",
                            prompt="Plan: fixture", output_contract="video_review_v1")
    result = await runner(config).run(video)
    args = calls()[0]["args"]
    assert args[args.index("--model") + 1] == model and args[args.index("--effort") + 1] == "max"
    assert result.usage["actual_model"] == model
    with pytest.raises(ProviderFault) as fault:
        await runner(config).run(request().model_copy(update={"model": "claude-opus-5-5"}))
    assert fault.value.code == "invalid_output" and len(calls()) == 1


async def test_claude_client_reports_a_slow_turn_as_pending_and_keeps_contract_detail():
    def slow(request):
        raise httpx.ReadTimeout("still running", request=request)

    video = ProviderRequest(request_id="video-004-plan", model="claude-opus-5-5", prompt="p", output_contract="video_plan_v1")
    client = RuntimeClient("http://claude-runtime:8080", "token", transport=httpx.MockTransport(slow), expected_provider="claude")
    with pytest.raises(ProviderFault) as pending:
        await client.run(video)
    assert pending.value.code == "pending"
    codex = RuntimeClient("http://codex-runtime:8080", "token", transport=httpx.MockTransport(slow))
    with pytest.raises(ProviderFault) as lost:
        await codex.run(request())
    assert lost.value.code == "uncertain"

    def rejected(request):
        return httpx.Response(422, json={"code": "invalid_output", "retry_after_seconds": 0,
                                         "message": "Video output failed its contract: upload.hashtags: Value error"})
    client = RuntimeClient("http://claude-runtime:8080", "token", transport=httpx.MockTransport(rejected),
                           expected_provider="claude")
    with pytest.raises(ProviderFault) as fault:
        await client.run(video)
    assert fault.value.code == "invalid_output" and "upload.hashtags" in fault.value.message


async def test_video_turns_may_stream_more_than_a_review(fake_claude):
    from quant_company.providers import claude_runner

    config, configure, calls = fake_claude
    configure(review={"facts": True, "numbers": True, "conditions": True, "coverage": True, "readability": True,
                      "concerns": ["x" * 200] * 12})
    video = ProviderRequest(request_id="video-005-review", model=REVIEW_MODEL, reasoning_effort="max",
                            prompt="Plan: fixture", output_contract="video_review_v1")
    original = claude_runner.MAX_OUTPUT
    claude_runner.MAX_OUTPUT = 512  # far below this stream: only staff reviews keep the small cap
    try:
        result = await runner(config).run(video)
        assert result.decision.artifacts[0].title == "Video adaptation review"
        with pytest.raises(ProviderFault):
            await runner(config).run(request())
    finally:
        claude_runner.MAX_OUTPUT = original


async def test_shared_scope_cancel_reports_kept_over_http(fake_claude, tmp_path):
    from dataclasses import replace

    from quant_company.providers.claude_runner import ClaudeRequest

    from .newsletter_fixtures import v5_draft
    from .test_claude_api_lane import KEY, Api, ok

    config, _, _ = fake_claude
    key = tmp_path / "claude_api_key"
    key.write_text(KEY + "\n")
    config = replace(config, api_enabled=True, api_key_file=key)
    api = Api(ok(v5_draft().model_dump(mode="json")))
    api.gate = asyncio.Event()
    app = create_app(runner=ClaudeRunner(config, source_environment={"PATH": os.environ["PATH"]},
                                         api_transport=api.transport()), token="private",
                     request_model=ClaudeRequest)
    client = RuntimeClient("http://runtime", "private", expected_provider="claude",
                           transport=httpx.ASGITransport(app=app))
    email = ClaudeRequest(request_id="newsletter-kept-1", model="claude-opus-5-5", reasoning_effort="high",
                          prompt="DATA: fixture", output_contract="newsletter_v1")
    turn = asyncio.create_task(client.run(email))
    for _ in range(500):
        if api.seen:
            break
        await asyncio.sleep(0.01)
    assert api.seen
    assert await client.cancel(email.request_id, shared_only=True) == "kept"
    api.gate.set()
    assert (await turn).usage["billing_mode"] == "api_credit"
    assert await client.cancel(email.request_id, shared_only=True) == "completed"


async def test_shared_scope_is_only_passed_to_a_claude_runner():
    seen = []

    class Other:
        async def cancel(self, request_id):
            seen.append(request_id)
            return "cancelled"

    app = create_app(runner=Other(), token="private")
    client = RuntimeClient("http://runtime", "private", expected_provider="claude",
                           transport=httpx.ASGITransport(app=app))
    assert await client.cancel("some-turn", shared_only=True) == "cancelled" and seen == ["some-turn"]


def test_claude_only_contracts_keep_the_prompt_limit():
    from pydantic import ValidationError

    from quant_company.providers.claude_runner import ClaudeRequest

    fields = dict(request_id="newsletter-fixture-9", model="claude-opus-5-5", output_contract="newsletter_v1")
    ClaudeRequest(prompt="x" * 90_000, **fields)
    with pytest.raises(ValidationError):
        ClaudeRequest(prompt="x" * 90_001, **fields)
