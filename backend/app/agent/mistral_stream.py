"""Mistral 5 (reasoning) streams each delta's content as a list of parts:
[{"type": "thinking", "thinking": [...]}, {"type": "text", "text": "..."}]. The voice pipeline reads content as a
string, so a raw stream errors on every turn (and the fallback model answers instead). This transport rewrites the
stream as it arrives: thinking is dropped (never spoken), text parts become plain string content.
"""

from __future__ import annotations

import json

import httpx


def flatten_content(content):
    """List-of-parts content → the spoken text only (None when a chunk is all thinking)."""
    if not isinstance(content, list):
        return content
    text = "".join(p.get("text") or "" for p in content if isinstance(p, dict) and p.get("type") == "text")
    return text or None


def rewrite_line(line: str) -> str:
    if not line.startswith("data:") or line.strip() == "data: [DONE]":
        return line
    try:
        data = json.loads(line[5:])
    except ValueError:
        return line
    changed = False
    for choice in data.get("choices") or []:
        delta = choice.get("delta") if isinstance(choice, dict) else None
        if isinstance(delta, dict) and isinstance(delta.get("content"), list):
            delta["content"] = flatten_content(delta["content"])
            changed = True
        msg = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(msg, dict) and isinstance(msg.get("content"), list):
            msg["content"] = flatten_content(msg["content"])
            changed = True
    return "data: " + json.dumps(data) if changed else line


class _Rewritten(httpx.AsyncByteStream):
    def __init__(self, inner):
        self._inner = inner

    async def __aiter__(self):
        buf = b""
        async for chunk in self._inner:
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                yield (rewrite_line(line.decode("utf-8", "replace").rstrip("\r")) + "\n").encode()
        if buf:
            yield rewrite_line(buf.decode("utf-8", "replace")).encode()

    async def aclose(self):
        await self._inner.aclose()


class FlattenTransport(httpx.AsyncBaseTransport):
    def __init__(self):
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request):
        response = await self._inner.handle_async_request(request)
        if "text/event-stream" not in response.headers.get("content-type", ""):
            return response
        return httpx.Response(response.status_code, headers=response.headers, stream=_Rewritten(response.stream),
                              extensions=response.extensions, request=request)

    async def aclose(self):
        await self._inner.aclose()


def client(api_key: str, base_url: str):
    import openai as oa

    return oa.AsyncClient(api_key=api_key, base_url=base_url, max_retries=0,
                          http_client=httpx.AsyncClient(transport=FlattenTransport(),
                                                        timeout=httpx.Timeout(connect=15.0, read=5.0, write=5.0, pool=5.0)))
