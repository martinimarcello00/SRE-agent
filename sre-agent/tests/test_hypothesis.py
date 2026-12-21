# Run from sre-agent/: PYTHONPATH=. poetry run python tests/test_hypothesis.py
# Architecture Q and evidence "orcrist" end to end, through the real graphs: the LLM and `tools` are fake, no cluster needed.
import asyncio
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace

from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import tool

folder = Path(tempfile.mkdtemp())
os.environ.update(OPENAI_API_KEY="dummy", LANGSMITH_TRACING="false", LANGCHAIN_TRACING_V2="false", LANGSMITH_API_KEY="",
                  ANOMALY_SNAPSHOT=str(folder / "snapshot.json"))


@tool
def kubectl_get(resource: str) -> str:
    """Fake tool."""
    return f"{resource}: ok"


fake_tools = ModuleType("tools")
fake_tools.__path__ = ["tools"]  # the real submission tools, without connecting to the MCP servers
sys.modules["tools"] = fake_tools
submissions = importlib.import_module("tools.rca_tools")
fake_tools.TOOLS, fake_tools.get_mcp_tools = [kubectl_get], None
fake_tools.submit_final_diagnosis, fake_tools.submit_verdict = submissions.submit_final_diagnosis, submissions.submit_verdict

from config import settings  # noqa: E402
import launch_experiment  # noqa: E402
from models import RCAAgentExplaination, HypothesisSupervisorDecision, SupervisorDecision, SymptomList, TriageDecision  # noqa: E402
import prompts  # noqa: E402
from utils import count_non_submission_tool_calls, count_tool_calls  # noqa: E402

agents = {n: importlib.import_module(f"agents.{n}_agent") for n in ("triage", "triage_verifier", "planner", "rca", "supervisor")}

# --- the snapshot of the detector: search and geo in alarm, then rate too
node = lambda kind, rank, degree, why: {"kind": kind, "description": None, "why": [why], "rank": rank, "degree": degree, "in_alarm": degree > 1, "since": None,
                                        "rules": [], "features": [], "spans": None, "tags_errors": True, "logs": []}
edge = lambda a, b: {"caller": a, "callee": b, "relation": "CALLS", "calls": None}
ranking = [{"service": s, "rank": n, "degree": d} for n, (s, d) in enumerate([("search", 9.0), ("geo", 2.0), ("memcached-rate", .9), ("user", .1)], 1)]
graph = {"t_alarm": 60, "t_snap": 90, "t_normal": [0, 30], "alarm": True, "entry": None, "impact": None,
         "nodes": {"search": node("Service", 1, 9.0, "Orcrist #1"), "geo": node("Service", 2, 2.0, "Orcrist #2"), "rate": node("Service", 5, .05, "neighbour of search")},
         "edges": [edge("search", "geo"), edge("search", "rate")]}
snapshot = {"app": "hotel", "ranking": ranking, "graph": graph, "text": "SNAPSHOT TEXT {with braces}",
            "since": {"t": 120, "changes": [], "in_alarm": {}, "text": "SINCE rate entered alarm"}}
(folder / "snapshot.json").write_text(json.dumps(snapshot))


class FakeLLM:
    """bind_tools: `act(tool names, messages)` gives the next call. with_structured_output: `decide(schema, messages)`.
    Everything the agents asked is in `seen`, as (what, text of the system prompt, text of the human one)."""

    def __init__(self, act=None, decide=None):
        self.act, self.decide, self.seen, self.n = act, decide, [], 0

    def bind_tools(self, tools, **kw):
        def invoke(messages):
            names = [t.name for t in tools]
            self.seen.append((names, messages[0].content, messages[1].content, kw))
            self.n += 1
            name, args = self.act(names, messages)
            return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"c{self.n}"}])  # as the Responses API: no additional_kwargs
        return SimpleNamespace(invoke=invoke)

    def with_structured_output(self, schema):
        def invoke(value):
            messages = value if isinstance(value, list) else value.to_messages()
            if schema is not RCAAgentExplaination:
                self.seen.append((schema, messages[0].content, messages[1].content, {}))
            return self.decide(schema, messages)
        return RunnableLambda(invoke)


def run(llm, **kw):
    for module in agents.values():
        module.GPT5_MINI = llm
    result, _ = asyncio.run(launch_experiment.run_sre_agent(**{**dict(
        app_name="Hotel", fault_name="f", app_summary="s", target_namespace="ns", trace_service_starting_point="frontend",
        trace_name="t", agent_configuration_name="Q", agent_id="Q", architecture="hypothesis", evidence="orcrist"), **kw}))
    return result


hypothesis = lambda service, now: dict(service=service, status="probable", claim=f"{service} is slow.", alternative="a neighbour is.",
                                       suggested_tools=["get_traces"], investigate_now=now)
report = dict(root_cause="rc", affected_resources=["geo"], evidence_summary="e", investigation_summary="s", detection=True, localization=["geo"])
explained = RCAAgentExplaination(steps=["s"], insights=["i"])
settings.TRIAGE_MAX_TOOL_CALLS, settings.RCA_TASKS_PER_ITERATION, settings.MAX_TOOL_CALLS = 3, 2, 2

# --- Q: 3 tool calls then the judgement; the triage chooses the first round; verdicts; new tasks once; report
supervisor_turns, search_verdict = [], "inconclusive"


def act(names, messages):
    if "submit_triage" in names:
        if "kubectl_get" in names:
            return "kubectl_get", {"resource": "pods"}
        return "submit_triage", dict(rationale="why", incident=True, confidence="high", discarded=[{"service": "user", "reason": "healthy"}],
                                     hypotheses=[hypothesis("rate", False), hypothesis("geo", True), hypothesis("search", False), hypothesis("user", True)])
    if "EXCEEDED" in messages[1].content:
        target = messages[1].content.split("named '")[1].split("'")[0]
        return "submit_verdict", dict(evidence=[f"{target}: p95 {{9}} ms (get_traces)"], diagnosis="d", reasoning="r", verdict=search_verdict if target == "search" else "refuted", points_to="geo and rate")
    return "kubectl_get", {"resource": "pods"}


def decide(schema, messages):
    if schema is RCAAgentExplaination:
        return explained
    supervisor_turns.append(schema)
    if len(supervisor_turns) == 1:
        return schema(tasks_to_be_executed=[1], new_tasks=[hypothesis(s, False) for s in ("geo", "mongodb-geo", "frontend")])
    return schema(final_report=report)


llm = FakeLLM(act, decide)
result = run(llm)
with_tool = lambda name: [s for s in llm.seen if isinstance(s[0], list) and name in s[0]]
triage = with_tool("submit_triage")
assert [s[0] for s in triage] == [["kubectl_get", "submit_triage"]] * 3 + [["submit_triage"]]  # the 4th step can only submit
assert all(s[3] == {"tool_choice": "any", "parallel_tool_calls": False} for s in triage)
assert "SNAPSHOT TEXT {with braces}" in triage[0][2] and "start together: 2" in triage[0][2] and "already made **3**" in triage[3][2]
assert result["triage_decision"]["incident"] and result["triage_analysis"]["tools_stats"] == {"kubectl_get": 3, "submit_triage": 1}
tasks = {t.priority: t for t in result["rca_tasks"]}
# the triage's order; memcached-rate, 3rd of the detector, was left out by the triage and waits; at most 2 new tasks
assert [tasks[p].target_resource for p in sorted(tasks)] == ["rate", "geo", "search", "user", "memcached-rate", "geo", "mongodb-geo"]
assert "search is slow. Rival explanation: a neighbour is." in tasks[3].investigation_goal and "number 3" in tasks[5].investigation_goal
assert all(t.investigation_goal.startswith(f"Explain what is happening to {t.target_resource}: ") for t in tasks.values())  # the question is on the service
done = {a["task"]["priority"]: a for a in result["rca_analyses_list"]}
assert sorted(done) == [1, 2, 3, 6, 7], sorted(done)  # 1 and the new ones after the first round
assert all(a["verdict"] == ("inconclusive" if a["task"]["target_resource"] == "search" else "refuted") and a["points_to"] == "geo and rate" and a["tools_stats"] == {"kubectl_get": 2, "submit_verdict": 1} for a in done.values()), done[2]
workers = with_tool("submit_verdict")
assert all(s[0] == ["kubectl_get", "submit_verdict"] and s[1] == prompts.HYPOTHESIS_RCA_SYSTEM_PROMPT for s in workers)
assert all(s[3] == {"tool_choice": "any", "parallel_tool_calls": True} for s in workers)  # never a plain text, which would lose the verdict
round1 = {s[2].split("named '")[1].split("'")[0] for s in workers if "earlier investigators" not in s[2]}
assert round1 == {"search", "geo"}  # the detector's first suspect, though the triage did not ask for it, and one choice of the triage
later = [s[2] for s in workers if "earlier investigators" in s[2]]  # the next round has the evidence of the first, not its verdicts
assert len(later) == 9 and all("conclusions):\n- geo: p95 {9} ms (get_traces)\n- search: p95 {9} ms (get_traces)" in s and "refuted" not in s for s in later), later[0]
card = next(s[2] for s in workers if "named 'search'" in s[2])
assert "What the detector saw around search" in card and "\nsearch [service; Orcrist #1]" in card and "search -> geo" in card, card
assert "mongodb-geo is not in the detector's graph" in next(s[2] for s in workers if "named 'mongodb-geo'" in s[2])
first, second = [s for s in llm.seen if s[0] in (HypothesisSupervisorDecision, SupervisorDecision)]
assert supervisor_turns == [HypothesisSupervisorDecision, SupervisorDecision]  # new tasks once: the second time it cannot
assert first[1] == prompts.SUPERVISOR_SYSTEM_PROMPT + prompts.HYPOTHESIS_SUPERVISOR_CONTEXT + prompts.HYPOTHESIS_SUPERVISOR_NEW_TASKS
assert second[1] == prompts.SUPERVISOR_SYSTEM_PROMPT + prompts.HYPOTHESIS_SUPERVISOR_CONTEXT
for text in ("SNAPSHOT TEXT {with braces}", "SINCE rate entered alarm", "**Fault now**: yes (confidence high)", "- user: healthy", '"verdict": "refuted"', '"points_to": "geo and rate"',
             "## Contradictions\n\n- geo: its own investigator refuted it, the ones of search point to it.\n"):
    assert text in first[2], text
assert first[2].endswith(prompts.HYPOTHESIS_SUPERVISOR_SERVICE.replace("{service}", "search"))
pending = first[2].split("# Pending RCA Tasks")[1]
assert [f"Priority #{p}**" in pending for p in range(1, 6)] == [True, False, False, True, True], pending  # what was just done is not pending
# nobody is supported: the detector's first suspect stays, though the report of the LLM names geo
assert result["final_report"]["localization"] == ["search"] and result["architecture"] == "hypothesis" and result["evidence"] == "orcrist"
launch_experiment.get_experiment_metrics = lambda *_, **__: {}  # needs LangSmith
exported = json.loads(json.dumps(launch_experiment.export_json_results(
    result=result, experiment_name="t", exec_time=1, fault_name="f", application_name="x", target_namespace="ns", trace_service_starting_point="frontend")))
assert exported["info_graph"]["text"] and exported["triage_decision"]["hypotheses"][1]["investigate_now"] and len(exported["rca_tasks"]) == 7

# --- the detector's first suspect is discarded: before any answer of the supervisor it is looked at again, with the opposite question
supervisor_turns, search_verdict = [0], "refuted"
llm = FakeLLM(act, decide)
result = run(llm)
assert supervisor_turns == [0, SupervisorDecision]  # asked once, and it cannot open other tasks
assert [a["task"]["target_resource"] for a in sorted(result["rca_analyses_list"], key=lambda a: a["task"]["priority"])] == ["geo", "search", "search"]
assert len(result["rca_tasks"]) == 6 and "suppose that the fault is in it" in result["rca_tasks"][-1].investigation_goal and result["final_report"]["localization"] == ["search"]

# --- who to name, and when to look again
rows = lambda *rows: [{"task": {"target_resource": s}, "verdict": v, "points_to": p} for s, v, p in rows]
culprit, again = agents["supervisor"].culprit, lambda *r: agents["supervisor"].discarded_first(ranking, rows(*r))
assert culprit(ranking, rows(("search", "refuted", "geo"), ("geo", "inconclusive", None))) == "search"
assert culprit(ranking, rows(("search", "refuted", "geo"), ("geo", "supported", None))) == "geo"
assert culprit(ranking, rows(("geo", "supported", None), ("search", "refuted", "geo"), ("search", "supported", None))) == "search"
assert culprit(ranking, rows(("other", "supported", None))) == "other" and culprit([], []) is None
assert again(("search", "refuted", "geo"), ("geo", "supported", None)) == "search"
assert again(("search", "inconclusive", "geo")) == again(("geo", "refuted", "search")) == again(("search", "refuted", "geo"), ("search", "supported", None)) is None

# --- the triage sees no fault: the gate only signals, the investigation starts on the detector's first suspects
quiet = lambda names, messages: (("submit_triage", dict(rationale="noise", incident=False, confidence="low")) if "submit_triage" in names else
                                 ("submit_verdict", dict(evidence=[], diagnosis="healthy", reasoning="r", verdict="refuted")))
llm = FakeLLM(quiet, lambda schema, messages: explained if schema is RCAAgentExplaination else schema(final_report={**report, "detection": False, "localization": None}))
result = run(llm)
assert [t.target_resource for t in result["rca_tasks"]] == ["search", "geo", "memcached-rate"] and len(result["rca_analyses_list"]) == 2
assert all(a["verdict"] == "inconclusive" for a in result["rca_analyses_list"])  # nobody named as the origin: not refuted
assert "## Contradictions" not in llm.seen[-1][2]
assert "**Fault now**: no (confidence low)" in llm.seen[-1][2] and result["final_report"]["detection"] is False

# the detector had no data: no graph, no ranking, and the supervisor still answers on what the triage said
(folder / "snapshot.json").write_text(json.dumps({"app": "hotel", "graph": None, "text": "The detector has no data: refused"}))
result = run(llm)
assert result["rca_tasks"] == [] and "The detector has no data" in llm.seen[-1][2]
(folder / "snapshot.json").write_text(json.dumps(snapshot))

# the supervisor names a fault after that triage: it stands only if an investigator supported one
llm = FakeLLM(quiet, lambda schema, messages: explained if schema is RCAAgentExplaination else schema(final_report=report))
fr = run(llm)["final_report"]
assert (fr["detection"], fr["localization"], fr["affected_resources"], fr["root_cause"]) == (False, None, [], agents["supervisor"].NO_FAULT), fr
found = lambda names, messages: ("submit_verdict", {**quiet(names, messages)[1], "verdict": "supported"}) if "submit_verdict" in names else quiet(names, messages)
fr = run(FakeLLM(found, llm.decide))["final_report"]
assert fr["detection"] and fr["localization"] == ["search"] and fr["root_cause"] == "rc", fr

# --- where the workers disagree
verdicts = lambda *rows: agents["supervisor"].contradictions([{"task": {"target_resource": s}, "verdict": v, "points_to": p} for s, v, p in rows])
assert verdicts(("a", "refuted", "b"), ("b", "supported", None), ("c", "inconclusive", None)) == []  # they agree
assert verdicts(("a", "inconclusive", None), ("b", "refuted", "a")) == ["- a: its own investigator could not tell, the ones of b point to it."]
assert verdicts(("a", "refuted", "b"), ("a", "supported", None)) == ["- a: one investigator refuted it, another one supported it."]
assert verdicts(("a", "supported", None), ("b", "supported", None)) == ["- a, b: all supported, while one fault usually has one origin and the others suffer from it."]

# --- F + Orcrist: the snapshot joins the triage's data; from there on F, its supervisor and its submission included
api = agents["triage"]
api.JaegerAPI = lambda: SimpleNamespace(get_processed_traces=lambda **_: {"info": "no traces"}, get_slow_traces=lambda **_: {"info": "no slow traces"})
api.K8sAPI = lambda ns: SimpleNamespace(get_problematic_pods=lambda: {"info": "no pods"}, get_pods_list=lambda: [])
api.PrometheusAPI = lambda namespace: None
agents["planner"].get_resource_dependencies = lambda symptom: {}
f_act = lambda names, messages: ("submit_final_diagnosis", dict(diagnosis="d", reasoning="r"))


def f_decide(schema, messages):
    return {RCAAgentExplaination: lambda: explained,
            SymptomList: lambda: schema(symptoms=[dict(potential_symptom="slow", resource_type="service", affected_resource="geo", evidence="e")]),
            agents["planner"].RCATaskList: lambda: schema(rca_tasks=[dict(priority=1, investigation_goal="g", target_resource="geo", resource_type="service")]),
            SupervisorDecision: lambda: schema(final_report=report)}[schema]()


def f_run(**kw):
    llm = FakeLLM(f_act, f_decide)
    return run(llm, architecture=None, **kw), llm.seen


result, with_detector = f_run()
assert "### Anomaly Detector" in with_detector[0][2] and with_detector[0][2].rstrip().endswith("SNAPSHOT TEXT {with braces}")
assert result["evidence"] == "orcrist" and result["final_report"]["localization"] == ["geo"]
del os.environ["ANOMALY_SNAPSHOT"]  # F alone, as an existing configuration runs it
result, without = f_run(evidence=None)
assert "evidence" not in result and "info_graph" not in result and "triage_decision" not in result
assert without[0][2] == with_detector[0][2].split("\n### Anomaly Detector")[0] and [s[:3] for s in without[1:]] == [s[:3] for s in with_detector[1:]]
assert [s[0] for s in without] == [SymptomList, agents["planner"].RCATaskList, ["kubectl_get", "submit_final_diagnosis"], SupervisorDecision]
assert "All planned RCA tasks have been completed." in without[-1][2]  # its only task is done: not pending any more
assert without[-1][1] == prompts.SUPERVISOR_SYSTEM_PROMPT and without[2][1] == prompts.RCA_SYSTEM_PROMPT and without[2][3] == {"parallel_tool_calls": True}

# --- what cannot run fails before any agent starts
for bad, env in (({"evidence": "orcrist"}, False), ({"architecture": "hypothesis"}, False), ({"architecture": None}, True), ({"evidence": "rules"}, False),
                 ({"architecture": "hypothesis", "evidence": "none"}, False), ({"architecture": "react_baseline", "evidence": "orcrist"}, True)):
    os.environ.pop("ANOMALY_SNAPSHOT", None)
    if env:
        os.environ["ANOMALY_SNAPSHOT"] = str(folder / "snapshot.json")
    try:
        run(FakeLLM(), **{"architecture": None, "evidence": None, **bad})
        raise AssertionError(f"accepted {bad}")
    except ValueError:
        pass

# --- the configurations: only the two new ones have evidence, and Q has F's budgets
configs = {p.name: json.loads(p.read_text()) for p in Path("experiments_runner/agent-configurations").glob("*.json")}
assert {n for n, c in configs.items() if "evidence" in c} == {"hypothesis-orcrist-p2-b7.json", "react-tool-free-planning-orcrist-p2-b7.json"}
assert len({c["id"] for c in configs.values()}) == len(configs)
f, q, fo = (configs[n] for n in ("react-tool-free-planning-p2-b7.json", "hypothesis-orcrist-p2-b7.json", "react-tool-free-planning-orcrist-p2-b7.json"))
assert all(f[k] == q[k] == fo[k] for k in ("MAX_TOOL_CALLS", "RCA_TASKS_PER_ITERATION")) and fo["prompts_config"] == f["prompts_config"]
assert f["prompts_config"]["supervisor_agent"].strip() == prompts.SUPERVISOR_SYSTEM_PROMPT.strip()  # Q's supervisor has F's prompt

# --- an arm with the snapshot has the detector's tool and gives the MCP server its file (test_launch_experiment: the others do not)
assert "get_anomalies" in settings.TOOLS_ALLOWED and settings.MCP_CONFIG["cluster_api"]["env"]["ANOMALY_SNAPSHOT"] == str(folder / "snapshot.json")

# --- the tool-call budget counts with both APIs of OpenAI: Chat Completions also fills additional_kwargs
calls = [{"name": n, "args": {}, "id": str(i)} for i, n in enumerate(["kubectl_get", "kubectl_get", "submit_verdict"])]
messages = [AIMessage(content="", tool_calls=calls), AIMessage(content="", tool_calls=calls[:1], additional_kwargs={"tool_calls": [{"function": {"name": "kubectl_get"}}]})]
assert count_tool_calls(messages) == {"kubectl_get": 3, "submit_verdict": 1} and count_non_submission_tool_calls(messages) == 3

# --- the schemas the API must accept: strict structured outputs refuse a default other than null
from openai.lib._parsing._completions import type_to_response_format_param  # noqa: E402
for schema in (HypothesisSupervisorDecision, TriageDecision):
    assert '"default"' not in json.dumps(type_to_response_format_param(schema)), schema
print("ok")
