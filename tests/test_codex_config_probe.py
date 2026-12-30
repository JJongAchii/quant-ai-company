"""Opt-in checks of the real local CLI; no credentials or inference. The turns run against a model service on this machine."""

import base64
import json
import os
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from quant_company.contracts import ProviderRequest, ProviderSession
from quant_company.providers.codex_runner import (
    SUPPORTED_CLI_VERSION,
    CodexRunner,
    ProcessRunner,
    RunnerConfig,
    safe_environment,
)
from quant_company.providers.video_image_runtime import ImageRequest, image_command

pytestmark = [pytest.mark.integration, pytest.mark.skipif(
    os.environ.get("CODEX_CONFIG_PROBE") != "1", reason="Set CODEX_CONFIG_PROBE=1 for the local CLI probe")]
FINAL = {"type": "message", "role": "assistant", "id": "msg", "content": [{
    "type": "output_text", "annotations": [],
    "text": json.dumps({"decision_json": json.dumps({"say": "ok", "status": "complete"})})}]}


@pytest.fixture
def probe(tmp_path):
    binary = shutil.which("codex")
    if not binary:
        pytest.skip("Official Codex CLI is not installed")
    (tmp_path / "auth").mkdir()
    (tmp_path / "empty-work").mkdir()
    config = RunnerConfig(codex_bin=binary, codex_home=tmp_path / "auth", jobs_dir=tmp_path / "jobs", timeout_seconds=60)
    return config, {name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ}, tmp_path / "empty-work"


@pytest.mark.parametrize("model,effort", [("gpt-6.3-astra", "max"), ("gpt-6.2-sol", "max"), ("gpt-6.1-terra", "high"),
                                          ("gpt-6-astra", "max"), ("gpt-6.1-sol", "max")])
async def test_real_cli_accepts_required_configuration_without_inference(probe, model, effort):
    config, source, work_dir = probe
    env = safe_environment(config, source)
    runner = CodexRunner(config, environment=source)
    version = await runner.process.run([config.codex_bin, "--version"], cwd=work_dir, env=env, timeout_seconds=15,
                                       max_stdout_bytes=65536, max_stderr_bytes=65536)
    assert version.returncode == 0
    assert version.stdout.strip() == f"codex-cli {SUPPORTED_CLI_VERSION}".encode()
    request = ProviderRequest(request_id="configuration-probe", model=model, reasoning_effort=effort, prompt="Never sent")
    await runner._configuration_preflight(request, work_dir, env)
    await runner._configuration_preflight(request.model_copy(update={"web_search": True}), work_dir, env)
    request.session = ProviderSession(id="audit-config-probe")
    await runner._configuration_preflight(request, work_dir, env)
    await runner._configuration_preflight(request, work_dir, env, "00000000-0000-4000-8000-000000000001")
    assert not config.jobs_dir.exists()
    assert not list(config.codex_home.glob("auth*"))


async def test_real_cli_accepts_the_image_configuration_without_inference(probe):
    config, source, work_dir = probe
    image = ImageRequest(request_id="video-00000000-0000-4000-8000-000000000001-illustration-probe",
                         model="gpt-6.3-astra", prompt="Never sent to any model.")
    result = await ProcessRunner().run(image_command(config, image, work_dir), cwd=work_dir, stdin=b"",
                                       env=safe_environment(config, source), timeout_seconds=15,
                                       max_stdout_bytes=65536, max_stderr_bytes=65536)
    assert (result.returncode, result.stdout, result.stderr.strip()) == (1, b"", b"No prompt provided via stdin.")


class LocalModel(BaseHTTPRequestHandler):
    """Answers each model request with the next scripted item, then with the final message."""

    protocol_version = "HTTP/1.1"  # the CLI retries a websocket refused over HTTP/1.0 instead of moving on to HTTP

    def log_message(self, *args):
        pass

    def answer(self, status, body=b"{}", kind="application/json"):
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(426 if self.headers.get("upgrade") else 404)  # plain HTTP, and the CLI's own model list

    def do_POST(self):
        self.rfile.read(int(self.headers["content-length"]))
        if not self.path.endswith("/responses"):
            return self.answer(404)
        script = self.server.script
        usage = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 40}, "output_tokens": 7,
                 "output_tokens_details": {"reasoning_tokens": 3}, "total_tokens": 107}
        events = [{"type": "response.created", "response": {"id": "r"}},
                  {"type": "response.output_item.done", "output_index": 0, "item": script.pop(0) if script else FINAL},
                  {"type": "response.completed", "response": {"id": "r", "usage": usage}}]
        self.answer(200, "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode(),
                    "text/event-stream")


@pytest.fixture
def local_runner(probe):
    """The production runner and its own commands, signed in to nothing and pointed at the local model service."""
    config, source, _ = probe
    server = ThreadingHTTPServer(("127.0.0.1", 0), LocalModel)
    server.script = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    address = f"http://127.0.0.1:{server.server_address[1]}"

    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode()

    token = ".".join([part({"alg": "none"}), part({"exp": 4102444800, "https://api.openai.com/auth": {
        "chatgpt_plan_type": "pro", "chatgpt_account_id": "probe"}}), part("unsigned")])
    (config.codex_home / "auth.json").write_text(json.dumps({
        "auth_mode": "chatgpt", "last_refresh": "2099-01-01T00:00:00Z", "tokens": {
            "id_token": token, "access_token": token, "refresh_token": "probe", "account_id": "probe"}}))

    class Local(ProcessRunner):
        async def run(self, argv, **options):
            if argv[1] == "exec":
                argv = [*argv[:3], "-c", f'openai_base_url="{address}/v1"', "-c",
                        f'chatgpt_base_url="{address}/backend-api/"', *argv[3:]]
            return await super().run(argv, **options)

    yield CodexRunner(config, process_runner=Local(), environment=source), server.script
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("web_search,code,searches", [
    (True, "text(await tools.web__run({search_query: [{q: 'fed rate'}]}))", ["fed rate"]), (False, "text(1 + 1)", [])])
async def test_real_cli_turn_that_uses_code_mode_is_accepted(local_runner, web_search, code, searches):
    # 0.180.0 began to report the code-mode call that every web search runs in. A fake CLI cannot notice such a change.
    runner, script = local_runner
    script.append({"type": "custom_tool_call", "id": "c", "call_id": "call", "name": "exec", "input": code})
    response = await runner.run(ProviderRequest(request_id="event-probe", model="gpt-6.2-sol", reasoning_effort="low",
                                                web_search=web_search, prompt="Local fixture"))
    assert response.decision.say == "ok" and not script
    assert [search.query for search in response.web_searches] == searches
    assert response.usage["input_tokens"] == 200


async def test_real_cli_resumes_a_session_and_reports_its_running_total(local_runner):
    runner, _ = local_runner
    previous, usage = None, []
    for number in range(2):
        request = ProviderRequest(request_id=f"0000000{number}-0000-4000-8000-000000000001", model="gpt-6.3-astra",
                                  reasoning_effort="max", prompt="Local fixture",
                                  session=ProviderSession(id="audit-event-probe", previous_request_id=previous))
        usage.append((await runner.run(request)).usage["input_tokens"])
        previous = request.request_id
    assert usage == [100, 100]  # codex_sessions.turn_usage takes the earlier turn off the CLI's session total
