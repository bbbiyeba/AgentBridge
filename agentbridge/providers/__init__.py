"""Provider-agnostic chat interface.

chat(provider, model, system, messages) dispatches to the right backend
(Anthropic, OpenAI, or a local Ollama server) based on `provider`, so the
orchestrator never needs to know which API it's actually talking to.
"""

from . import anthropic_provider, ollama_provider, openai_provider
from .http import ProviderError

_PROVIDERS = {
    "anthropic": anthropic_provider,
    "openai": openai_provider,
    "ollama": ollama_provider,
}


def chat(
    provider: str,
    model: str,
    system: str,
    messages: list[dict],
    credential: str | None = None,
    schema: dict | None = None,
    cache_points: list[int] | None = None,
) -> str:
    """credential overrides the provider's env-var default: an API key for
    anthropic/openai, or a host URL for ollama. Pass None to use the env var.

    schema is a JSON schema the provider is asked to make the reply fit, each
    through its own API option. It's a request, not a guarantee: the reply is
    still returned as text, for the caller to parse and check.

    cache_points are offsets into the last message, in ascending order. The
    text before each of them is likely to come back unchanged next turn, so a
    provider that has to be told what to cache (Anthropic) caches up to there.
    The others are sent the same message and ignore them."""
    try:
        module = _PROVIDERS[provider]
    except KeyError:
        raise ValueError(
            f"Unknown provider '{provider}'. Available: {', '.join(_PROVIDERS)}"
        ) from None
    options = {"credential": credential, "cache_points": cache_points}
    if schema:
        try:
            return module.chat(model, system, messages, schema=schema, **options)
        except ProviderError as e:
            # Older models, and Ollama before 0.5, refuse the option itself.
            # Then the prompt's description of the format has to do.
            if e.status != 400 or module.SCHEMA_OPTION not in str(e):
                raise
    return module.chat(model, system, messages, **options)


__all__ = ["chat", "ProviderError"]
