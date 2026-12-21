"""Supervisor Agent - Synthesizes RCA findings into final diagnosis."""
import json
import re
from langgraph.graph import START, END, StateGraph
from langchain_core.prompts import ChatPromptTemplate
from models import SupervisorAgentState, SupervisorDecision, HypothesisSupervisorDecision, FinalReport
from prompts import SUPERVISOR_SYSTEM_PROMPT, SUPERVISOR_HUMAN_PROMPT, HYPOTHESIS_SUPERVISOR_CONTEXT, HYPOTHESIS_SUPERVISOR_NEW_TASKS, HYPOTHESIS_SUPERVISOR_SERVICE
from utils import get_system_prompt, read_snapshot
from config import GPT5_MINI
from .planner_agent import hypothesis_task, opposite_task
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


def contradictions(analyses: list[dict]) -> list[str]:
    """Architecture Q: where the investigators disagree. A service its own one does not support while others point to it,
    one refuted and supported in two rounds, and several supported ones."""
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
    return lines


def culprit(ranking: list[dict], analyses: list[dict]) -> str | None:
    """Architecture Q: the service to name if there is a fault. The detector's first suspect stays, unless no investigator of its own supports it
    and another service is supported by its own one. In code: told in words, the supervisor does not follow it (docs/s3_plan.md, 8.6)."""
    supported = [a["task"]["target_resource"] for a in analyses if a["verdict"] == "supported"]
    order = [r["service"] for r in ranking] + supported
    return next((s for s in order if s in supported), order[0] if order else None)


def discarded_first(ranking: list[dict], analyses: list[dict]) -> str | None:
    """Architecture Q: the detector's first suspect, if its investigators discarded it. The service they accuse gets no investigation of its own:
    on saved evidence it was confirmed 7 times in 8 though innocent, and `culprit` would name it (docs/s3_plan.md, 8.7)."""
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

    if can_open_tasks and (first := discarded_first(ranking, rca_analyses)):
        logger.info(f"Supervisor Decision: {first}, the detector's first suspect, was discarded. Looking at it again.")
        again = opposite_task(first, max(task.priority for task in rca_tasks) + 1)
        return {"final_report": {}, "rca_tasks": rca_tasks + [again], "tasks_to_be_executed": [again.priority], "new_tasks_used": True}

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
        if hypothesis and (clashes := contradictions(rca_analyses)):
            rca_findings_info += "## Contradictions\n\n" + "\n".join(clashes)
    to_explain = culprit(ranking, rca_analyses) if hypothesis else None
    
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
    
    supervisor_system_prompt = get_system_prompt(state, "supervisor_agent", SUPERVISOR_SYSTEM_PROMPT) #type: ignore
    if hypothesis:
        supervisor_system_prompt += HYPOTHESIS_SUPERVISOR_CONTEXT + (HYPOTHESIS_SUPERVISOR_NEW_TASKS if can_open_tasks else "")
    
    supervisor_prompt_template = ChatPromptTemplate.from_messages(
        [
            ("system", supervisor_system_prompt),
            ("human", SUPERVISOR_HUMAN_PROMPT + (HYPOTHESIS_SUPERVISOR_SERVICE.replace("{service}", to_explain) if to_explain else "")),
        ]
    )
    # Create and invoke chain
    llm_with_decision = GPT5_MINI.with_structured_output(HypothesisSupervisorDecision if can_open_tasks else SupervisorDecision)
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
        if to_explain and decision.final_report.detection and decision.final_report.localization != [to_explain]: # type: ignore
            logger.warning(f"The report names {decision.final_report.localization}: replaced with {to_explain}") # type: ignore
            decision.final_report.localization = [to_explain] # type: ignore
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
