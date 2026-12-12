"""Offline check of the local token count (project doc `driver-sregym.md`, [7bis], point 7).

No OpenAI, no cluster, no LangSmith. Run from sre-agent/ with the agent's Poetry interpreter:
    python -m sregym_runner.usage_selftest

A minimal LangGraph graph whose nodes call fake chat models that answer with known `usage_metadata`:
    START -> sync_node -> (par_a, par_b in parallel, both sync) -> async_node -> async_sync_call -> END
`async_sync_call` is an async node that calls the model with the sync `.invoke()`: the pattern of the
SRE-Agent's RCA workers (agents/rca_agent.py). LangGraph runs sync nodes in worker threads: the check
passes only if every call is counted, the sync
nodes really ran outside the event loop's thread, and the totals and costs match the expected ones.
Each call has a distinct power of two as input tokens, so a missing call can be identified from the sum.

Two more cases document the edges of the callback: a call outside it is not counted, and an answer
without `response_metadata["model_name"]` is skipped silently.
"""

import asyncio
import importlib.metadata
import operator
import os
import sys
import threading
from typing import Annotated, TypedDict

# No uploads to LangSmith from a test, whatever the shell environment says.
os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGSMITH_TRACING_V2"] = "false"

from langchain_core.callbacks import get_usage_metadata_callback  # noqa: E402  (the import check of point 2)
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel  # noqa: E402
from langchain_core.messages import AIMessage  # noqa: E402
from langgraph.graph import END, START, StateGraph  # noqa: E402

from sregym_runner.token_usage import PRICES_PER_MTOK, run_with_usage, summarize_usage  # noqa: E402

MINI = "gpt-5-mini-2025-08-07"
FULL = "gpt-5.1-2025-11-13"

# node -> (model name, input tokens, cached input tokens, output tokens, reasoning tokens)
CALLS = {
    "sync_node": (MINI, 1, 0, 16, 8),
    "par_a": (MINI, 2, 1, 32, 0),
    "par_b": (MINI, 4, 0, 64, 32),
    "async_node": (FULL, 8, 4, 128, 64),
    "async_sync_call": (MINI, 16, 8, 256, 128),
}


def _answer(model: str, inp: int, cached: int, out: int, reasoning: int, with_model_name: bool = True) -> AIMessage:
    return AIMessage(
        content="ok",
        usage_metadata={
            "input_tokens": inp,
            "output_tokens": out,
            "total_tokens": inp + out,
            "input_token_details": {"cache_read": cached},
            "output_token_details": {"reasoning": reasoning},
        },
        response_metadata={"model_name": model} if with_model_name else {},
    )


def _model(node: str) -> GenericFakeChatModel:
    # One model (and one answer iterator) per node: parallel nodes must not race on a shared iterator.
    return GenericFakeChatModel(messages=iter([_answer(*CALLS[node])]))


class State(TypedDict):
    visited: Annotated[list[str], operator.add]
    threads: Annotated[list[tuple[str, int]], operator.add]


def _sync(name: str):
    model = _model(name)

    def node(state: State) -> dict:
        model.invoke("question")
        return {"visited": [name], "threads": [(name, threading.get_ident())]}

    return node


async_model = _model("async_node")


async def async_node(state: State) -> dict:
    await async_model.ainvoke("question")
    return {"visited": ["async_node"], "threads": [("async_node", threading.get_ident())]}


sync_in_async_model = _model("async_sync_call")


async def async_sync_call(state: State) -> dict:
    sync_in_async_model.invoke("question")  # blocking call inside an async node, as in rcaAgent
    return {"visited": ["async_sync_call"], "threads": [("async_sync_call", threading.get_ident())]}


def build_graph():
    g = StateGraph(State)
    for name in ("sync_node", "par_a", "par_b"):
        g.add_node(name, _sync(name))
    g.add_node("async_node", async_node)
    g.add_node("async_sync_call", async_sync_call)
    g.add_edge(START, "sync_node")
    g.add_edge("sync_node", "par_a")
    g.add_edge("sync_node", "par_b")
    g.add_edge(["par_a", "par_b"], "async_node")
    g.add_edge("async_node", "async_sync_call")
    g.add_edge("async_sync_call", END)
    return g.compile()


def expected() -> dict:
    out: dict = {}
    for model, inp, cached, o, r in CALLS.values():
        m = out.setdefault(model, {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "reasoning_tokens": 0})
        m["input_tokens"] += inp
        m["cached_input_tokens"] += cached
        m["output_tokens"] += o
        m["reasoning_tokens"] += r
    return out


def main() -> int:
    versions = {p: importlib.metadata.version(p) for p in ("langchain-core", "langgraph", "langsmith")}
    print(f"versions: {versions}, python {sys.version.split()[0]}")
    print(f"get_usage_metadata_callback importable: {get_usage_metadata_callback.__module__}")
    failures = []

    async def run():
        loop_thread = threading.get_ident()
        state, usage = await run_with_usage(build_graph().ainvoke, {"visited": [], "threads": []})
        return loop_thread, state, usage

    loop_thread, state, usage = asyncio.run(run())
    summary = summarize_usage(usage)
    print(f"visited: {sorted(state['visited'])}")
    print(f"raw usage per model: {usage}")

    # 1. Every node ran, and the sync ones outside the event loop's thread (otherwise nothing is tested).
    if sorted(state["visited"]) != sorted(CALLS):
        failures.append(f"nodes visited {state['visited']}")
    sync_threads = {n: t for n, t in state["threads"] if not n.startswith("async")}
    if any(t == loop_thread for t in sync_threads.values()):
        failures.append(f"a sync node ran in the event loop thread: {sync_threads}, loop {loop_thread}")
    print(f"event loop thread {loop_thread}; sync nodes in threads {sync_threads}")

    # 2. Tokens per model: all four calls counted.
    for model, exp in expected().items():
        got = summary["models"].get(model)
        if got is None:
            failures.append(f"model {model} missing")
            continue
        for field, value in exp.items():
            if got[field] != value:
                failures.append(f"{model} {field}: got {got[field]}, expected {value}")
    exp_input = sum(c[1] for c in CALLS.values())
    if summary["total"]["input_tokens"] != exp_input:
        missing = exp_input - summary["total"]["input_tokens"]
        lost = [n for n, c in CALLS.items() if missing & c[1]]
        failures.append(f"total input {summary['total']['input_tokens']} != {exp_input}: calls not counted {lost}")

    # 3. Cost from the price list, with cached input and the snapshot names mapped to the list keys.
    exp_cost = 0.0
    for model, inp, cached, o, _ in CALLS.values():
        p = PRICES_PER_MTOK[model.rsplit("-", 3)[0]]
        exp_cost += ((inp - cached) * p["input"] + cached * p["cached_input"] + o * p["output"]) / 1e6
    got_cost = summary["total"]["cost_usd"]
    if got_cost is None or abs(got_cost - exp_cost) > 1e-12:
        failures.append(f"total cost {got_cost} != {exp_cost}")
    print(f"summary: {summary['total']}  unpriced: {summary['unpriced_models']}")

    # 4. Edges of the callback (documented behaviour, not requirements of the driver).
    outside = GenericFakeChatModel(messages=iter([_answer(MINI, 1000, 0, 1000, 0)]))
    no_name = GenericFakeChatModel(messages=iter([_answer(MINI, 1000, 0, 1000, 0, with_model_name=False)]))
    outside.invoke("question")  # before entering the callback

    async def edge():
        return await run_with_usage(no_name.ainvoke, "question")

    _, edge_usage = asyncio.run(edge())
    print(f"call outside the callback: not part of any count (by construction); answer without model_name counted as: {edge_usage}")
    if edge_usage:
        failures.append(f"answer without model_name was counted ({edge_usage}): the handler changed, revisit token_usage.py")

    # 5. Unknown model: cost None, never a partial total.
    unknown = summarize_usage({"some-other-model": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20}})
    if unknown["total"]["cost_usd"] is not None or unknown["unpriced_models"] != ["some-other-model"]:
        failures.append(f"unknown model handling: {unknown}")

    if failures:
        print("FAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("usage selftest OK: sync (worker threads), parallel, async and sync-in-async calls all counted; costs match")
    return 0


if __name__ == "__main__":
    sys.exit(main())
