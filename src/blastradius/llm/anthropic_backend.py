"""Anthropic backend for the budget guard (D-127).

The `anthropic` package is a dependency (pinned in uv.lock since the merge into
main); it is imported only when a real client is built. Automatic retries are always off, so no
billed call can happen outside the ledger (D-054).
"""

from __future__ import annotations

import importlib
from typing import Any

from blastradius.llm.budget import LLMResponse, RetriesEnabled, Usage

# Request fields passed to the token counting endpoint. Others (max_tokens, effort)
# do not change the input token count.
COUNT_FIELDS = ("model", "messages", "system", "tools", "output_config")


def make_sdk_client(**kwargs: Any) -> Any:
    if kwargs.get("max_retries", 0) != 0:
        raise RetriesEnabled("max_retries must be 0")
    kwargs["max_retries"] = 0
    anthropic = importlib.import_module("anthropic")
    return anthropic.Anthropic(**kwargs)


def usage_from_sdk(usage: Any) -> Usage:
    details = getattr(usage, "output_tokens_details", None)
    thinking = getattr(details, "thinking_tokens", None) if details is not None else None
    return Usage(
        input_tokens=int(usage.input_tokens),
        output_tokens=int(usage.output_tokens),
        thinking_tokens=None if thinking is None else int(thinking),
        cache_creation_input_tokens=int(getattr(usage, "cache_creation_input_tokens", 0) or 0),
        cache_read_input_tokens=int(getattr(usage, "cache_read_input_tokens", 0) or 0),
    )


class AnthropicBackend:
    def __init__(self, sdk_client: Any) -> None:
        self.sdk = sdk_client

    @property
    def max_retries(self) -> int:
        return int(self.sdk.max_retries)

    def count_tokens(self, **request: Any) -> int:
        params = {k: v for k, v in request.items() if k in COUNT_FIELDS}
        return int(self.sdk.messages.count_tokens(**params).input_tokens)

    def create(self, **request: Any) -> LLMResponse:
        msg = self.sdk.messages.create(**request)
        texts = [
            b.text for b in getattr(msg, "content", None) or [] if getattr(b, "type", "") == "text"
        ]
        return LLMResponse(
            usage=usage_from_sdk(msg.usage),
            stop_reason=msg.stop_reason,
            raw=msg,
            text="".join(texts) if texts else None,
        )
