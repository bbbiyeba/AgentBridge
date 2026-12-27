"""A local worker that runs turns for one agent using a LOCAL API key.

The key lives only in this process's environment and is used to call the
provider (Anthropic/OpenAI/Ollama) directly from this machine. Only the
non-secret prompt (fetched from the server) and the non-secret result
(sent back to the server) ever cross the network to the hosted app — the
key itself never does.
"""

import http.client
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from .orchestrator import parse_response
from .providers import ProviderError, chat

CREDENTIAL_ENV = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
    "ollama": "OLLAMA_HOST",
}


# The longest wait after a rejected turn, unless --poll-interval is longer.
MAX_REJECTED_WAIT = 120.0


class WorkerError(RuntimeError):
    """Raised for anything that goes wrong talking to the hosted server or
    running a turn locally. `status` is the HTTP status, if that's what was
    wrong."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _request(req: urllib.request.Request | str, timeout: float) -> dict:
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")
        except (OSError, http.client.HTTPException):
            detail = "(the error message was cut off)"
        try:
            message = json.loads(detail)["error"]  # AgentBridge's own errors
            if isinstance(message, str) and message:
                detail = message
        except (ValueError, KeyError, TypeError, RecursionError):
            pass
        raise WorkerError(f"{url} returned HTTP {e.code}: {detail}", status=e.code) from e
    except TimeoutError as e:
        raise WorkerError(f"{url} didn't respond within {timeout}s") from e
    except (OSError, http.client.HTTPException, ValueError) as e:
        # URLError, dropped connections, and urllib's ValueError/InvalidURL
        # for a malformed --server -- all reported, none crash watch().
        raise WorkerError(f"Could not reach {url}: {getattr(e, 'reason', e)}") from e
    try:
        answer = json.loads(raw.decode("utf-8"))
        if not isinstance(answer, dict):
            raise ValueError("not a JSON object")
        return answer
    except ValueError as e:
        # e.g. a login wall or platform error page served with HTTP 200
        raise WorkerError(f"{url} returned a page that isn't AgentBridge's JSON -- is --server pointing at it?") from e


def _get(url: str) -> dict:
    return _request(url, timeout=30)


def _post(url: str, payload: dict) -> dict:
    headers = {"content-type": "application/json"}
    worker_token = os.environ.get("WORKER_SUBMIT_TOKEN")
    if worker_token:
        headers["X-Worker-Token"] = worker_token
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    return _request(req, timeout=180)


def credential_for(provider: str) -> str | None:
    env_var = CREDENTIAL_ENV.get(provider)
    return os.environ.get(env_var) if env_var else None


def run_one_turn(server: str, agent_name: str) -> dict:
    server = server.rstrip("/")
    # Encoded: a name with a space, & or # would otherwise crash or
    # silently ask for a different agent.
    prepared = _get(f"{server}/api/turn/prepare?{urllib.parse.urlencode({'agent': agent_name})}")
    if not prepared.get("ok"):
        raise WorkerError(prepared.get("error", "prepare failed"))

    agent = prepared["agent"]
    credential = credential_for(agent["provider"])
    if agent["provider"] in ("anthropic", "openai") and not credential:
        raise WorkerError(
            f"{CREDENTIAL_ENV[agent['provider']]} is not set locally — this worker "
            f"needs it to act as '{agent_name}' ({agent['provider']}/{agent['model']})."
        )

    try:
        raw = chat(
            agent["provider"],
            agent["model"],
            prepared["system"],
            [{"role": "user", "content": prepared["user_prompt"]}],
            credential=credential,
            schema=prepared.get("schema"),  # none from an older server
            cache_points=prepared.get("cache_points"),  # an older server doesn't send any
        )
    except ProviderError as e:
        raise WorkerError(str(e)) from e

    try:
        parsed = parse_response(raw)
    except ValueError as e:
        raise WorkerError(str(e)) from e

    result = _post(
        f"{server}/api/turn/submit",
        {
            "agent": agent_name,
            "message": parsed["message"],
            "files": parsed["files"],
            "handoff": parsed.get("handoff"),
            "version": prepared.get("version"),
        },
    )
    if not result.get("ok"):
        raise WorkerError(result.get("error", "submit failed"))
    return result["entry"]


def whose_turn(server: str) -> str | None:
    try:
        return _get(f"{server}/api/next").get("next_agent")
    except WorkerError as e:
        if e.status != 404:
            raise
    # A server from before /api/next: work it out from the full state.
    state = _get(f"{server}/api/state")
    agents = state.get("agents")
    if agents and not state.get("entries") and state.get("next_agent") is None:
        return agents[0]["name"]
    return state.get("next_agent")


def watch(server: str, agent_name: str, poll_interval: float) -> None:
    server = server.rstrip("/")
    print(f"Watching {server} — will act as '{agent_name}' whenever it's that agent's turn.")
    print("(Your provider API key is read from this machine's environment and never leaves it.) Ctrl+C to stop.\n")

    first_wait = max(poll_interval, 1.0)  # doubling 0 would never wait
    rejected_wait = first_wait
    while True:
        try:
            is_my_turn = whose_turn(server) == agent_name
        except WorkerError as e:
            print(f"  ! {e}", file=sys.stderr)
            is_my_turn = False
        if not is_my_turn:
            time.sleep(poll_interval)
            continue

        try:
            entry = run_one_turn(server, agent_name)
            rejected_wait = first_wait
            print(f"[{entry['id']}] ran turn: {entry['message']}")
            for f in entry["files"]:
                print(f"    {f['action']}: {f['path']}")
        except WorkerError as e:
            print(f"  ! turn failed: {e}", file=sys.stderr)
            if e.status != 409:
                time.sleep(poll_interval)
                continue
            # Someone else's turn came first, and the model call was paid for
            # anyway. Wait twice as long after each one of these, and a little
            # less at random, so that two workers don't stay in step.
            rejected_wait = min(rejected_wait * 2, max(MAX_REJECTED_WAIT, poll_interval))
            wait = max(poll_interval, rejected_wait * random.uniform(0.8, 1))
            print(f"  waiting {wait:.0f}s before trying again", file=sys.stderr)
            time.sleep(wait)
