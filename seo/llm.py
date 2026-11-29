"""Shared Claude calls for the SEO autopilot (draft, refresh, review, keyword triage).

One place for model choice, refusal fallback, prompt caching and stop-reason
handling, so every agent fails the same, visible way.
"""
import json
import os
import sys

MODEL = os.environ.get("SEO_MODEL", "claude-opus-5")


class LLMError(RuntimeError):
    pass


def _client():
    import anthropic  # imported lazily so dry runs work without the SDK
    return anthropic.Anthropic()


MAX_CONTINUATIONS = 5  # resumes of a paused server-tool turn (web search / fetch)


def call(system, blocks, *, effort="high", schema=None, max_tokens=64000, tools=None):
    """Stream one request; return text, or parsed JSON when a schema is given.

    blocks: list of user text blocks; the first ones should be the stable,
    cacheable context (data, examples) and the last the per-call instruction.
    tools: Anthropic server tools (web search, web fetch). They run on Anthropic's
    side; a long turn can come back as 'pause_turn' and is resumed here.
    """
    output_config = {"effort": effort}
    if schema:
        output_config["format"] = {"type": "json_schema", "schema": schema}
    import anthropic
    content = [{"type": "text", "text": b} for b in blocks]
    if len(content) > 1:
        content[-2]["cache_control"] = {"type": "ephemeral"}
    messages = [{"role": "user", "content": content}]
    try:
        msg = _stream(system, messages, output_config, max_tokens, tools)
        for _ in range(MAX_CONTINUATIONS):
            if msg.stop_reason != "pause_turn":
                break
            # No "continue" message: the trailing server_tool_use block tells the API to resume.
            messages = messages[:1] + [{"role": "assistant", "content": msg.content}]
            msg = _stream(system, messages, output_config, max_tokens, tools)
    except anthropic.APIError as e:  # rate limits, overload, auth: the caller skips this item
        raise LLMError(f"{type(e).__name__}: {e}") from e
    if msg.stop_reason == "pause_turn":
        raise LLMError("server tools still running after %d resumes" % MAX_CONTINUATIONS)
    return _finish(msg, schema)


def _stream(system, messages, output_config, max_tokens, tools=None):
    extra = {"tools": tools} if tools else {}
    with _client().beta.messages.stream(
        model=MODEL,
        max_tokens=max_tokens,
        thinking={"type": "adaptive"},
        output_config=output_config,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        messages=messages,
        **extra,
    ) as stream:
        return stream.get_final_message()


def _finish(msg, schema):
    if msg.stop_reason == "refusal":
        raise LLMError(f"refused ({getattr(msg.stop_details, 'category', None)})")
    if msg.stop_reason == "max_tokens":
        raise LLMError("output cut off at max_tokens")
    u = msg.usage
    print(f"  llm model={msg.model} in={u.input_tokens} out={u.output_tokens} "
          f"cache_read={u.cache_read_input_tokens}", file=sys.stderr)
    texts = [b.text for b in msg.content if b.type == "text" and b.text.strip()]
    text = "".join(texts).strip()
    if not schema:
        return text
    # With server tools the model may say a line before searching; the answer is the last block.
    for candidate in (text, texts[-1].strip() if texts else ""):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    raise LLMError("answer was not the JSON asked for: " + text[:200])
