"""Local token count and cost of one SRE-Agent run (S1, B + C: project doc `driver-sregym.md`, [7bis], point 2).

`run_with_usage` awaits a coroutine inside `langchain_core.callbacks.get_usage_metadata_callback()`, which
registers a callback handler for every LangChain run started in that context and sums, per model, the
`usage_metadata` of the chat model answers. It is independent of LangSmith.

How the handler sees calls made in other threads: it is attached through a ContextVar
(`register_configure_hook`). LangGraph runs sync nodes in a thread pool with a copy of the current context,
and asyncio tasks copy the context when created, so calls from both should be counted. Verified on a toy
graph by `usage_selftest.py`; on the real agent, by comparing with LangSmith ([7bis], point 6).

Known blind spot of the handler (langchain_core/callbacks/usage.py, `on_llm_end`): an answer is counted only
if it carries both `usage_metadata` and `response_metadata["model_name"]`; otherwise it is skipped silently.
ChatOpenAI sets both.
"""

import re
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.callbacks import get_usage_metadata_callback

# USD per 1M tokens, standard processing (no Batch/Flex/Fast discounts).
# Source: OpenAI model pages, "Text tokens" pricing, checked on 12 Dec 2026:
#   https://developers.openai.com/api/docs/models/gpt-5-mini   (shut down on 11 Dec 2026)
#   https://developers.openai.com/api/docs/models/gpt-5.1      (deprecated, shutdown 1 Apr 2027)
#   https://developers.openai.com/api/docs/models/gpt-6.1-terra (replacement of gpt-5-mini; also lists
#     cache writes at $1.25/1M, not modelled here: usage_metadata does not report them separately)
#   https://developers.openai.com/api/docs/models/gpt-5.4-mini, .../gpt-5.6-terra (candidates, 12 Dec 2026)
PRICE_SOURCE = "developers.openai.com/api/docs/models/{gpt-5-mini,gpt-5.1,gpt-6.1-terra,gpt-5.4-mini,gpt-5.6-terra}, checked 2026-12-12"
PRICES_PER_MTOK: dict[str, dict[str, float]] = {
    "gpt-5-mini": {"input": 0.25, "cached_input": 0.025, "output": 2.00},
    "gpt-5.1": {"input": 1.25, "cached_input": 0.125, "output": 10.00},
    "gpt-6.1-terra": {"input": 1.00, "cached_input": 0.05, "output": 5.00},
    "gpt-5.4-mini": {"input": 0.75, "cached_input": 0.075, "output": 4.50},
    "gpt-5.6-terra": {"input": 2.00, "cached_input": 0.20, "output": 12.00},
}

_SNAPSHOT_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")


async def run_with_usage(
    coro_fn: Callable[..., Awaitable[Any]], *args: Any, _usage_sink: dict | None = None, **kwargs: Any
) -> tuple[Any, dict]:
    """Await coro_fn(*args, **kwargs) inside the usage callback; return (its result, raw usage per model).

    The coroutine is created inside the `with`, so everything it starts inherits the callback.
    `_usage_sink`, if given, receives the handler under "handler" as soon as counting starts: when the run
    is interrupted (timeout, SIGTERM, exception) the caller can still read the tokens spent so far.
    """
    with get_usage_metadata_callback() as cb:
        if _usage_sink is not None:
            _usage_sink["handler"] = cb
        result = await coro_fn(*args, **kwargs)
    return result, dict(cb.usage_metadata)


def price_key(model_name: str) -> str:
    """OpenAI answers with the snapshot name (e.g. gpt-5-mini-2025-08-07): drop the date suffix."""
    return _SNAPSHOT_SUFFIX.sub("", model_name)


def summarize_usage(usage_by_model: dict) -> dict:
    """Tokens and cost per model and in total, for the driver's JSON.

    Cost: (input - cached) * input price + cached * cached-input price + output * output price.
    Reasoning tokens are already inside output_tokens (billed as output). A model missing from the price
    list gets cost None, and the total cost becomes None: never a partial total presented as complete.
    """
    models = {}
    totals = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0, "total_tokens": 0}
    total_cost: float | None = 0.0
    for model_name, usage in sorted(usage_by_model.items()):
        input_tokens = int(usage.get("input_tokens", 0))
        output_tokens = int(usage.get("output_tokens", 0))
        cached = int((usage.get("input_token_details") or {}).get("cache_read", 0) or 0)
        reasoning = int((usage.get("output_token_details") or {}).get("reasoning", 0) or 0)
        total = int(usage.get("total_tokens", input_tokens + output_tokens))
        prices = PRICES_PER_MTOK.get(price_key(model_name))
        cost = None
        if prices is not None:
            cost = (
                (input_tokens - cached) * prices["input"]
                + cached * prices["cached_input"]
                + output_tokens * prices["output"]
            ) / 1_000_000
        models[model_name] = {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "output_tokens": output_tokens,
            "reasoning_tokens": reasoning,
            "total_tokens": total,
            "cost_usd": cost,
        }
        for field, value in (
            ("input_tokens", input_tokens),
            ("cached_input_tokens", cached),
            ("output_tokens", output_tokens),
            ("reasoning_tokens", reasoning),
            ("total_tokens", total),
        ):
            totals[field] += value
        total_cost = None if cost is None or total_cost is None else total_cost + cost
    return {
        "models": models,
        "total": {**totals, "cost_usd": total_cost},
        "price_source": PRICE_SOURCE,
        "unpriced_models": sorted(m for m, v in models.items() if v["cost_usd"] is None),
    }
