"""Live smoke test of the agent's LLM client with other models (a few cents, no cluster, no SREGym).

gpt-5-mini was shut down on 11 Dec 2026; the driver can switch the agent's client (`GPT5_MINI` of
config/settings.py) to another model (--agent-model), API (--responses-api) and reasoning effort
(--reasoning-effort). This script calls that same client object in the three ways the agents use it:
  1. plain invoke;
  2. with_structured_output (Triage, Planner, Supervisor, RCA explanation);
  3. bind_tools with a dummy tool (RCA workers, agentic triage): a tool call is expected;
  4. tool round trip: the tool result is sent back with the history, as in the RCA workers' ReAct loop,
     and a final answer is expected (with the Responses API the history carries reasoning items too).
One line per call: ok/failed, model in the answer, type of `content`, reasoning tokens.

Run from sre-agent/ with the agent's Poetry interpreter, one or more models:
    python -m sregym_runner.model_smoke --model gpt-5.4-mini gpt-6.1-terra [--responses-api] [--reasoning-effort medium]
Exit 0 only if every call works for every model. Keys are never printed.
"""

import argparse
import sys
import time

from pydantic import BaseModel, Field


class Verdict(BaseModel):
    root_cause: str = Field(..., description="One sentence")
    localization: list[str] = Field(default_factory=list, description="Faulty components")


def check_model(settings, model: str, responses_api: bool, effort: str | None, code_default: str) -> list[str]:
    from langchain_core.messages import HumanMessage, ToolMessage
    from langchain_core.tools import tool

    from sregym_runner.agent_driver import override_agent_model

    info = override_agent_model(settings, model, responses_api, effort)
    info["code_default"] = code_default  # the client object is reused across models: report the code's one
    print(f"--- {info}")
    llm = settings.GPT5_MINI

    @tool
    def get_pod_count(namespace: str) -> int:
        """Return the number of pods in a Kubernetes namespace."""
        return 19

    question = [HumanMessage("How many pods are in namespace hotel-reservation? Use the tool, then answer in one sentence.")]

    def round_trip():
        with_tools = llm.bind_tools([get_pod_count], parallel_tool_calls=True)
        first = with_tools.invoke(question)
        if not first.tool_calls:
            raise RuntimeError("no tool call in the first turn")
        results = [ToolMessage(content=str(get_pod_count.invoke(c["args"])), tool_call_id=c["id"]) for c in first.tool_calls]
        return with_tools.invoke(question + [first] + results)

    calls = {
        "invoke": lambda: llm.invoke("Reply with exactly: ok"),
        "structured_output": lambda: llm.with_structured_output(Verdict).invoke(
            "A NetworkPolicy blocks all traffic of the 'recommendation' service. Fill the verdict."
        ),
        "bind_tools": lambda: llm.bind_tools([get_pod_count], parallel_tool_calls=True).invoke(
            "How many pods are in namespace hotel-reservation? Use the tool."
        ),
        "tool_round_trip": round_trip,
    }
    failed = []
    for name, call in calls.items():
        t0 = time.monotonic()
        try:
            out = call()
        except Exception as e:
            failed.append(name)
            print(f"  [{name}] FAILED in {time.monotonic() - t0:.1f} s: {type(e).__name__}: {str(e)[:300]}")
            continue
        if isinstance(out, Verdict):
            print(f"  [{name}] ok in {time.monotonic() - t0:.1f} s: {out.model_dump()}")
            continue
        usage = out.usage_metadata or {}
        reasoning = (usage.get("output_token_details") or {}).get("reasoning")
        detail = f"content {type(out.content).__name__}"
        if name == "tool_round_trip":
            detail += f", final text {str(out.content)[:80]!r}"
            if out.tool_calls or "19" not in str(out.content):
                failed.append(name)
        if name == "bind_tools":
            detail += f", tool_calls {[c['name'] for c in out.tool_calls]}"
            if not out.tool_calls:
                failed.append(name)
        status = "ok" if name not in failed else "UNEXPECTED ANSWER"
        print(f"  [{name}] {status} in {time.monotonic() - t0:.1f} s: model {out.response_metadata.get('model_name')!r}, "
              f"{detail}, tokens in/out {usage.get('input_tokens')}/{usage.get('output_tokens')}, reasoning {reasoning}")
    return failed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", nargs="+", required=True)
    parser.add_argument("--responses-api", action="store_true")
    parser.add_argument("--reasoning-effort", default=None, help="none, low, medium, high, ... (default: the model's)")
    args = parser.parse_args()

    from sregym_runner.langsmith_setup import configure_tracing

    configure_tracing(print)
    from config import settings

    code_default = settings.GPT5_MINI.model_name
    results = {}
    for model in args.model:
        results[model] = check_model(settings, model, args.responses_api, args.reasoning_effort, code_default)
    for model, failed in results.items():
        print(f"{model}: {'OK' if not failed else 'FAILED ' + str(failed)}")
    return 0 if not any(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
