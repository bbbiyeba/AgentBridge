import os

from .http import ProviderError, post_json, provider_timeout

DEFAULT_HOST = "http://localhost:11434"
SCHEMA_OPTION = "format"


def chat(
    model: str,
    system: str,
    messages: list[dict],
    credential: str | None = None,
    schema: dict | None = None,
    cache_points: list[int] | None = None,
) -> str:
    host = (credential or os.environ.get("OLLAMA_HOST", DEFAULT_HOST)).rstrip("/")
    full_messages = [{"role": "system", "content": system}] + messages
    body = {"model": model, "messages": full_messages, "stream": False}
    if schema:
        # Ollama 0.5+. The older "format": "json" only promises valid JSON,
        # not JSON with the right keys.
        body[SCHEMA_OPTION] = schema
    # Local models are slow, hence the longer default.
    data = post_json(f"{host}/api/chat", body, headers={}, timeout=provider_timeout(300), optional=SCHEMA_OPTION)
    try:
        return data["message"]["content"]
    except KeyError as e:
        raise ProviderError(f"Unexpected Ollama response shape: {data}") from e
