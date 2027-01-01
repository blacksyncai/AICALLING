"""Mistral 5 streams list-shaped content; the live voice LLM must get plain text with thinking dropped."""

import asyncio
import json

import httpx

from app.agent import mistral_stream


def _sse(parts_list):
    lines = []
    for parts in parts_list:
        lines.append("data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "mistral-5-flash",
                                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": parts},
                                                         "finish_reason": None}]}))
    lines.append("data: " + json.dumps({"id": "x", "object": "chat.completion.chunk", "created": 1, "model": "mistral-5-flash",
                                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}))
    lines.append("data: [DONE]")
    return ("\n\n".join(lines) + "\n\n").encode()


BODY = _sse([
    [{"type": "thinking", "thinking": [{"type": "text", "text": "I should greet them as Sam."}]}],
    [{"type": "thinking", "thinking": [{"type": "text", "text": " Keep it short."}]}],
    [{"type": "text", "text": "Hi, this is Sam"}],
    ", calling about your report.",  # plain string chunks pass through unchanged
])


def test_flatten_drops_thinking_and_keeps_text():
    assert mistral_stream.flatten_content([{"type": "thinking", "thinking": []}]) is None
    assert mistral_stream.flatten_content([{"type": "text", "text": "Hi"}, {"type": "text", "text": " there"}]) == "Hi there"
    assert mistral_stream.flatten_content("plain") == "plain"


def test_voice_llm_reads_only_spoken_text():
    from livekit.agents import llm
    from livekit.plugins import openai as lk_openai

    transport = mistral_stream.FlattenTransport()
    transport._inner = httpx.MockTransport(
        lambda req: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=BODY))
    import openai as oa
    client = oa.AsyncClient(api_key="k", base_url="https://api.mistral.ai/v1", max_retries=0,
                            http_client=httpx.AsyncClient(transport=transport))

    async def go():
        model = lk_openai.LLM(model="mistral-5-flash", client=client, reasoning_effort="low")
        ctx = llm.ChatContext()
        ctx.add_message(role="user", content="Hi, who is this?")
        text = ""
        async with model.chat(chat_ctx=ctx) as stream:
            async for chunk in stream:
                if chunk.delta and chunk.delta.content:
                    text += chunk.delta.content
        return text
    assert asyncio.run(go()) == "Hi, this is Sam, calling about your report."


def test_blacksync_mini_is_second_with_green_badge_and_rate():
    from app.agent.models import LLM_MODELS
    from app.services.billing.settings_store import DEFAULT_MODEL_RATES

    mini = LLM_MODELS[1]
    assert mini["id"] == "mistral-5-nano" and mini["name"] == "BlackSync Mini" and not mini.get("locked")
    assert mini["badge"] == '"NVIDIA"' and mini["badge_color"] == "green" and mini["group"] == "recommended"
    assert DEFAULT_MODEL_RATES["mistral-5-nano"] == 0.9
