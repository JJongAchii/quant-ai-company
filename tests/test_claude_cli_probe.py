"""Opt-in checks of the real Claude CLI: no login and no inference. The answered turns run against a model service on
this machine. CI runs them on the pinned Linux binary inside claude-runtime's container limits, before a release does."""

import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from quant_company.contracts import AgentDecision, ProviderFault, ProviderRequest
from quant_company.providers.claude_runner import (
    ClaudeConfig,
    ClaudeRunner,
    command,
    environment,
    parse_result,
    stdin_payload,
)
from quant_company.providers.routing import CLAUDE_MODEL, CLAUDE_MODELS

from .test_claude_api_lane import VIDEO_REVIEW, stream_ok

pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    os.environ.get("CLAUDE_CLI_PROBE") != "1", reason="Set CLAUDE_CLI_PROBE=1 for the local Claude CLI probe")]
MODELS = [item["model"] for item in CLAUDE_MODELS]


@pytest.fixture
def probe(tmp_path):
    binary = os.environ.get("CLAUDE_BIN") or shutil.which("claude")
    if not binary:
        pytest.skip("Official Claude CLI is not installed")
    for name in ("auth", "empty-work"):
        (tmp_path / name).mkdir()
    (tmp_path / "home").mkdir(mode=0o500)  # read-only, as in claude-runtime; and never the home of whoever runs this
    config = ClaudeConfig(tmp_path / "auth", tmp_path / "jobs", binary, timeout_seconds=60,
                          usage_credits_disabled_confirmed=True)
    source = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home")}
    runner = ClaudeRunner(config, source_environment=source)

    async def turn(request, **extra):
        return await runner.process.run(command(config, request), cwd=tmp_path / "empty-work",
                                        env=environment(config, source) | extra, stdin=stdin_payload(request),
                                        timeout_seconds=60, max_stdout_bytes=1024 * 1024, max_stderr_bytes=65536)

    return runner, config, source, tmp_path / "empty-work", turn


def review(model):
    return ProviderRequest(request_id="video-probe-review", model=model, reasoning_effort="max", prompt="Plan: fixture",
                           output_contract="video_review_v1")


async def test_the_installed_cli_is_the_pinned_one_and_says_it_has_no_login(probe):
    runner, config, source, work, _ = probe
    with pytest.raises(ProviderFault) as fault:
        await runner._preflight(work, environment(config, source))
    assert fault.value.code == "auth"  # another version is refused first, as 'unavailable'


@pytest.mark.parametrize("model", MODELS)
async def test_the_cli_knows_every_model_and_takes_the_runners_options(probe, model):
    *_, turn = probe
    searching = ProviderRequest(request_id="probe", model=model, reasoning_effort="low", prompt="Never sent", web_search=True)
    for request in (review(model), searching):
        output = await turn(request)
        assert b"unrecognized_model" not in output.stderr
        with pytest.raises(ProviderFault) as fault:  # refused options would leave no session to read: 'uncertain'
            parse_result(request, output)
        assert fault.value.code == "auth"


async def test_the_cli_reports_a_model_it_does_not_know_before_the_login(probe):
    """What the check above relies on: 2.1.280 answered Fable this way, and 2.1.358 is the first pin that knows Opus 5.6."""
    *_, turn = probe
    assert b"unrecognized_model" in (await turn(review("claude-opus-0-0"))).stderr


@pytest.fixture
def model_service():
    """A Messages endpoint on this machine that answers with one StructuredOutput call."""
    seen, answer = [], {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, body))
            data = stream_ok(parts=(json.dumps(answer["input"]),), model=body["model"])
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}", "ANTHROPIC_API_KEY": "probe"}, answer, seen
    server.shutdown()


async def test_the_runner_reads_the_clis_answer(probe, model_service):
    *_, turn = probe
    service, answer, seen = model_service
    answer["input"] = VIDEO_REVIEW
    response = parse_result(review(CLAUDE_MODEL), await turn(review(CLAUDE_MODEL), **service))
    assert json.loads(response.decision.artifacts[0].content) == VIDEO_REVIEW
    assert response.usage["actual_model"] == CLAUDE_MODEL
    decision = AgentDecision(status="complete", say="ok")
    answer["input"] = {"decision_json": decision.model_dump_json()}
    company = ProviderRequest(request_id="probe", model=CLAUDE_MODEL, reasoning_effort="medium", prompt="Fixture")
    assert parse_result(company, await turn(company, **service)).decision == decision
    efforts = [body["output_config"]["effort"] for path, body in seen if path.startswith("/v1/messages") and "tools" in body]
    assert efforts == ["max", "medium"]
