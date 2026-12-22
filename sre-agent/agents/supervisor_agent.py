"""Supervisor Agent - Synthesizes RCA findings into final diagnosis."""
import json
import re
from langgraph.graph import START, END, StateGraph
from langchain_core.prompts import ChatPromptTemplate
from models import SupervisorAgentState, SupervisorDecision, HypothesisSupervisorDecision, HypothesisSupervisorReport, FinalReport
from prompts import SUPERVISOR_SYSTEM_PROMPT, SUPERVISOR_HUMAN_PROMPT, HYPOTHESIS_SUPERVISOR_SYSTEM_PROMPT, HYPOTHESIS_SUPERVISOR_NEW_TASKS, HYPOTHESIS_SUPERVISOR_SERVICE
from utils import get_system_prompt, read_snapshot
from config import GPT5_MINI
from .planner_agent import hypothesis_task, opposite_task, pointed_task
import logging

logger = logging.getLogger(__name__)

MAX_NEW_TASKS = 2  # hypothesis: new tasks the supervisor may open, once
NO_FAULT = "No fault: the triage saw none and no investigator supported one."


def triage_info(state: SupervisorAgentState) -> str:
    """Architecture Q has no list of symptoms: the detector's snapshot, what changed since, and the triage's judgement."""
    decision, since = state["triage_decision"], read_snapshot().get("since")
    parts = ["## Anomaly detector", state["info_graph"]["text"], *([since["text"]] if since else []), "## Triage",
             f"**Fault now**: {'yes' if decision['incident'] else 'no'} (confidence {decision['confidence']})",
             f"**Why**: {decision['rationale']}"]
    if decision["discarded"]:
        parts.append("**Discarded**:\n" + "\n".join(f"- {d['service']}: {d['reason']}" for d in decision["discarded"]))
    return "\n\n".join(parts)


def known_services(ranking: list[dict], graph: dict | None) -> list[str]:
    """Architecture Q: the services a points_to can name, in the detector's order: its ranking, then the other nodes of its graph."""
    return list(dict.fromkeys([r["service"] for r in ranking] + list((graph or {}).get("nodes") or {})))


def pointed(analyses: list[dict], known: list[str]) -> dict[str, list[str]]:
    """Architecture Q: {service nobody investigated: the services whose investigators point to it}, the most pointed first.
    points_to is free text: "geo and rate" names two services."""
    investigated, by = {a["task"]["target_resource"] for a in analyses}, {}
    for a in analyses:
        for service in re.findall(r"[\w-]+", a["points_to"] or ""):
            if service in known and service not in investigated and a["task"]["target_resource"] not in by.setdefault(service, []):
                by[service].append(a["task"]["target_resource"])
    return dict(sorted(by.items(), key=lambda kv: (-len(kv[1]), known.index(kv[0]))))


def entered(since: dict | None) -> list[str]:
    """Architecture Q: the services that entered alarm after the snapshot and were still in alarm at the last read."""
    last = {c["service"]: c for c in (since or {}).get("changes", [])}
    return [s for s, c in last.items() if c["in_alarm"]]


def contradictions(analyses: list[dict], known: list[str] = (), new_alarms: list[str] = ()) -> list[str]:
    """Architecture Q: where the investigators disagree. A service its own one does not support while others point to it,
    one refuted and supported in two rounds, several supported ones; and the leads nobody followed: a service the investigators
    point to without an investigation of its own, one that entered alarm after the snapshot."""
    of = lambda verdict: list(dict.fromkeys(a["task"]["target_resource"] for a in analyses if a["verdict"] == verdict))
    supported, refuted, lines = of("supported"), of("refuted"), []
    for service in refuted + [s for s in of("inconclusive") if s not in refuted]:
        # points_to is free text: "geo and rate" names two services
        others = sorted({a["task"]["target_resource"] for a in analyses if service in re.findall(r"[\w-]+", a["points_to"] or "")} - {service})
        own = "refuted it" if service in refuted else "could not tell"
        if others:
            lines.append(f"- {service}: its own investigator {own}, the ones of {', '.join(others)} point to it.")
        if service in supported:
            lines.append(f"- {service}: one investigator {own}, another one supported it.")
    if len(supported) > 1:
        lines.append(f"- {', '.join(supported)}: all supported, while one fault usually has one origin and the others suffer from it.")
    for service, by in pointed(analyses, list(known)).items():
        lines.append(f"- {service}: nobody investigated it, the investigators of {', '.join(by)} point to it.")
    investigated = {a["task"]["target_resource"] for a in analyses}
    lines += [f"- {s}: entered alarm after the snapshot, nobody investigated it." for s in new_alarms if s not in investigated]
    return lines


def culprit(ranking: list[dict], analyses: list[dict]) -> str | None:
    """Architecture Q: the service its investigator supported, the first in the detector's order when several are. None when nobody
    supported one: a service without evidence is never named, also when it is the detector's first suspect (docs/s3_plan.md, 12)."""
    supported = [a["task"]["target_resource"] for a in analyses if a["verdict"] == "supported"]
    return next((s for s in [r["service"] for r in ranking] + supported if s in supported), None)


def discarded_first(ranking: list[dict], analyses: list[dict]) -> str | None:
    """Architecture Q: the detector's first suspect, if its investigators discarded it. Looked at again only when they point to no service
    that nobody investigated (`pointed`, which goes first). On the saved evidence of 20/12 the worker of an accused service confirmed
    the accusation 7 times in 8 though innocent (docs/s3_plan.md, 8.7): the dev round of 12 counts it again."""
    first = ranking[0]["service"] if ranking else None
    own = {a["verdict"] for a in analyses if a["task"]["target_resource"] == first}
    return first if "refuted" in own and "supported" not in own else None


def supervisor_agent(state: SupervisorAgentState) -> dict:
    """Analyze all RCA findings and produce final root cause diagnosis.
    
    Args:
        state: Current supervisor agent state with symptoms and RCA analyses
        
    Returns:
        Dictionary with final report
    """
    symptoms = state.get("symptoms", [])
    rca_analyses = state.get("rca_analyses_list", [])
    app_summary = state.get("app_summary", "")
    app_name = state.get("app_name", "")
    rca_tasks = state.get("rca_tasks", [])
    hypothesis = state.get("architecture") == "hypothesis"
    can_open_tasks = hypothesis and not state.get("new_tasks_used")
    ranking = state["info_graph"].get("ranking", []) if hypothesis else []
    known = known_services(ranking, state["info_graph"].get("graph")) if hypothesis else []

    # Architecture Q, once, before the LLM: the services the investigators point to and nobody investigated, else the detector's first
    # suspect its investigators discarded. The LLM keeps its own chance of new tasks (docs/s3_plan.md, 12)
    if hypothesis and not state.get("auto_tasks_used") and rca_tasks:
        last, done = max(task.priority for task in rca_tasks), {a["task"]["priority"] for a in rca_analyses}
        if targets := list(pointed(rca_analyses, known).items())[:MAX_NEW_TASKS]:
            waiting = {t.target_resource: t.priority for t in rca_tasks if t.status == "pending" and t.priority not in done}
            new = [pointed_task(s, by, last + i) for i, (s, by) in enumerate([x for x in targets if x[0] not in waiting], 1)]
            logger.info(f"Supervisor Decision: the investigators point to {[s for s, _ in targets]}, which nobody investigated. Looking at them.")
            return {"final_report": {}, "rca_tasks": rca_tasks + new, "auto_tasks_used": True,
                    "tasks_to_be_executed": [waiting[s] for s, _ in targets if s in waiting] + [t.priority for t in new]}
        if first := discarded_first(ranking, rca_analyses):
            logger.info(f"Supervisor Decision: {first}, the detector's first suspect, was discarded. Looking at it again.")
            again = opposite_task(first, last + 1)
            return {"final_report": {}, "rca_tasks": rca_tasks + [again], "tasks_to_be_executed": [again.priority], "auto_tasks_used": True}

    logger.info("Supervisor Agent is synthesizing findings to produce the final RCA diagnosis.")
    
    if not rca_analyses and not symptoms and not hypothesis:
        return {
            "final_report": FinalReport(
                root_cause="No analysis data available",
                affected_resources=[],
                evidence_summary="No symptoms or RCA analysis provided",
                investigation_summary="Investigation incomplete - insufficient data",
                detection=False,
                localization=None
            ).model_dump()
        }
    
    # Build human prompt with all investigation data in markdown format
    symptoms_info = ""
    if symptoms:
        symptoms_parts = []
        for i, symptom in enumerate(symptoms, 1):
            symptoms_parts.extend([
                f"## Symptom {i}\n\n",
                f"**Type**: {symptom.potential_symptom}\n\n",
                f"**Resource**: `{symptom.affected_resource}` ({symptom.resource_type})\n\n",
                f"**Evidence**: {symptom.evidence}\n\n"
            ])
        symptoms_info = "".join(symptoms_parts)
    if hypothesis:
        symptoms_info = triage_info(state)
    
    # Add RCA analysis findings
    rca_findings_info = ""
    if rca_analyses:
        rca_parts = []
        for analysis in rca_analyses:
            # Create a copy excluding message_history for the prompt
            analysis_for_prompt = {k: v for k, v in analysis.items() if k != 'message_history'}
            rca_parts.extend([
                f"## Investigation (priority #{analysis['task']['priority']})\n\n",
                f"```json\n{json.dumps(analysis_for_prompt, indent=2)}\n```\n\n"
            ])
        rca_findings_info = "".join(rca_parts)
        if hypothesis and (clashes := contradictions(rca_analyses, known, entered(read_snapshot().get("since")))):
            rca_findings_info += "## Contradictions\n\n" + "\n".join(clashes)
    confirmed = culprit(ranking, rca_analyses) if hypothesis else None
    
    # Add pending RCA tasks
    pending_tasks_info = ""
    if rca_tasks:
        # The scheduler marks a task completed only at the next round: the ones just done are still in_progress here
        done = {analysis["task"]["priority"] for analysis in rca_analyses}
        pending_tasks = [task for task in rca_tasks if task.status in ("pending", "in_progress") and task.priority not in done]
        if not pending_tasks:
            pending_tasks_info = "All planned RCA tasks have been completed.\n"
        else:
            pending_parts = []
            for task in pending_tasks:
                pending_parts.extend([
                    f"- **Priority #{task.priority}**: {task.investigation_goal}",
                    f"  - **Target**: {task.resource_type} `{task.target_resource}`",
                    f"  - **Suggested Tools**: {', '.join(task.suggested_tools)}\n"
                ])
            pending_tasks_info = "\n".join(pending_parts)
    
    supervisor_system_prompt = get_system_prompt(state, "supervisor_agent", HYPOTHESIS_SUPERVISOR_SYSTEM_PROMPT if hypothesis else SUPERVISOR_SYSTEM_PROMPT) #type: ignore
    if can_open_tasks:
        supervisor_system_prompt += HYPOTHESIS_SUPERVISOR_NEW_TASKS
    
    supervisor_prompt_template = ChatPromptTemplate.from_messages(
        [
            ("system", supervisor_system_prompt),
            ("human", SUPERVISOR_HUMAN_PROMPT + (HYPOTHESIS_SUPERVISOR_SERVICE.replace("{service}", confirmed) if confirmed else "")),
        ]
    )
    # Create and invoke chain
    llm_with_decision = GPT5_MINI.with_structured_output(HypothesisSupervisorDecision if can_open_tasks else HypothesisSupervisorReport if hypothesis else SupervisorDecision)
    supervisor_chain = supervisor_prompt_template | llm_with_decision
    decision = supervisor_chain.invoke({
        "app_name": app_name,
        "app_summary": app_summary,
        "symptoms_info": symptoms_info,
        "rca_findings_info": rca_findings_info,
        "pending_tasks_info": pending_tasks_info
    })

    new_tasks = []
    if can_open_tasks:
        last = max((task.priority for task in rca_tasks), default=0)
        new_tasks = [hypothesis_task(h, last + i) for i, h in enumerate(decision.new_tasks[:MAX_NEW_TASKS], 1)] # type: ignore

    # Evaluate the decision
    if decision.final_report: # type: ignore
        logger.info("Supervisor Decision: Investigation COMPLETE. Generating final report.")
        report = decision.final_report # type: ignore
        # Architecture Q: the investigation goes on after a triage that sees no fault, but only a supported verdict can overturn it.
        # In words the supervisor does not hold to it: it named a fault in a run without one where nobody supported any (docs/s3_plan.md, 10)
        if hypothesis and report.detection and not state["triage_decision"]["incident"] and not any(a["verdict"] == "supported" for a in rca_analyses):
            logger.warning(f"The report names a fault in {report.localization}, which no investigator supported after a triage that saw none: no fault")
            report.root_cause, report.affected_resources, report.detection, report.localization = NO_FAULT, [], False, None
        # Return final report and clear tasks list
        return {
            "final_report": decision.final_report.model_dump(), # type: ignore
            "tasks_to_be_executed": []
        }
    elif new_tasks:
        logger.info(f"Supervisor Decision: Investigation INCOMPLETE. New tasks on: {[task.target_resource for task in new_tasks]}")
        return {
            "final_report": {},
            "rca_tasks": rca_tasks + new_tasks,
            "tasks_to_be_executed": decision.tasks_to_be_executed + [task.priority for task in new_tasks], # type: ignore
            "new_tasks_used": True
        }
    elif decision.tasks_to_be_executed: # type: ignore
        logger.info(f"Supervisor Decision: Investigation INCOMPLETE. Requesting tasks: {decision.tasks_to_be_executed}") # type: ignore
        # Return tasks to be executed and clear final report
        return {
            "final_report": {}, # Ensure final_report is empty
            "tasks_to_be_executed": decision.tasks_to_be_executed # type: ignore
        }
    else:
        # Fallback: If LLM returns neither, assume investigation is done
        logger.warning("Supervisor Warning: LLM returned no decision. Defaulting to incomplete report.")
        final_report = FinalReport(
            root_cause="Investigation Inconclusive",
            affected_resources=[],
            evidence_summary="Supervisor agent failed to make a clear decision.",
            investigation_summary="Incomplete",
            detection=False,
            localization=None
        )
        return {"final_report": final_report.model_dump(), "tasks_to_be_executed": []}

def build_supervisor_graph():
    """Build and compile the supervisor agent graph.
    
    Returns:
        Compiled supervisor agent graph
    """
    builder = StateGraph(SupervisorAgentState)
    builder.add_node("supervisor", supervisor_agent)
    builder.add_edge(START, "supervisor")
    builder.add_edge("supervisor", END)
    
    return builder.compile().with_config(run_name="Supervisor Agent")


# Export the compiled graph
supervisor_agent_graph = build_supervisor_graph()
