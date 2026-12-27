import os

from .http import ProviderError, post_json, provider_timeout

API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
SCHEMA_OPTION = "output_config"
# A turn can return the full content of every file it touches, so 4096 tokens
# (~16KB) truncated multi-file turns mid-JSON. 16000 is the recommended
# ceiling for a non-streaming request; see the stop_reason check below.
MAX_TOKENS = 16000
# The most a request may have.
CACHE_MARKERS = 4
# For each marker Anthropic looks for a stored start of the prompt among the
# 20 blocks up to it, so this many blocks leave no gap between four markers.
MAX_STABLE_BLOCKS = 80


def chat(
    model: str,
    system: str,
    messages: list[dict],
    credential: str | None = None,
    schema: dict | None = None,
    cache_points: list[int] | None = None,
) -> str:
    api_key = credential or os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise ProviderError("No Anthropic API key available (ANTHROPIC_API_KEY not set, and none supplied)")

    if cache_points:
        *earlier, last = messages
        messages = [*earlier, {**last, "content": _cacheable_blocks(last["content"], cache_points)}]
    body = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "system": system,
        "messages": messages,
    }
    if schema:
        # Not a forced tool call: newer models reject forcing one with a 400.
        body[SCHEMA_OPTION] = {"format": {"type": "json_schema", "schema": schema}}
    headers = {
        "x-api-key": api_key,
        "anthropic-version": ANTHROPIC_VERSION,
    }
    data = post_json(API_URL, body, headers, timeout=provider_timeout(120), optional=SCHEMA_OPTION)
    stop_reason = data.get("stop_reason")
    if stop_reason == "max_tokens":
        raise ProviderError(
            f"Anthropic's reply was cut off at the {MAX_TOKENS}-token output limit before the JSON was "
            "complete. Ask the agent for a smaller change (fewer or shorter files) and try again."
        )
    if stop_reason == "refusal":
        details = data.get("stop_details") or {}
        category = f" ({details.get('category')})" if details.get("category") else ""
        raise ProviderError(f"The model declined this request{category}.")
    if stop_reason == "schema_enforcement_failed":
        # Anthropic's docs say to discard this reply, and that sending the
        # same request again can succeed.
        raise ProviderError("Anthropic's reply didn't fit the required format, so it was discarded. Run the turn again.")
    # Thinking blocks may precede the answer; only text blocks are the reply.
    parts = data.get("content", [])
    text = "".join(p.get("text", "") for p in parts if p.get("type") == "text")
    if not text:
        raise ProviderError(f"Anthropic response had no text content: {data}")
    return text


def _cacheable_blocks(text: str, cache_points: list[int]) -> list[dict]:
    """`text` cut into content blocks at `cache_points`, with cache markers
    on up to four of the blocks before the last point.

    Anthropic stores the prompt up to each marker, system prompt included,
    and on the next request reuses the longest stored start that is still the
    same. The markers are spread out so that when a block changes, whatever
    comes before the previous marker is still reused. With many files, several
    share a block, or the markers would be too far apart for that; the price
    is that a new file at the end can cost the last marker's part. Marking more
    places costs nothing extra, and a start that is too short to store (under
    1,024 tokens for Claude Sonnet 5; it depends on the model) is billed as
    usual."""
    per_block = 1
    while len(cache_points) > per_block * MAX_STABLE_BLOCKS:
        per_block *= 2  # doubled, so most blocks still end where they did
    cache_points = [*cache_points[per_block - 1 : -1 : per_block], cache_points[-1]]
    edges = [0, *cache_points, len(text)]
    blocks = [{"type": "text", "text": text[start:end]} for start, end in zip(edges, edges[1:])]
    for i in range(1, CACHE_MARKERS + 1):
        marked = len(cache_points) * i // CACHE_MARKERS - 1
        if marked >= 0:
            blocks[marked]["cache_control"] = {"type": "ephemeral"}
    return blocks
