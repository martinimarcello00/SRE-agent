"""Planner Agent - Creates RCA investigation tasks from symptoms."""
import json
import sys
import os
from pathlib import Path
from langgraph.graph import START, END, StateGraph
import logging
from langchain_core.prompts import ChatPromptTemplate

logger = logging.getLogger(__name__)

# Add MCP-server to path for api imports
mcp_server_path = str(Path(__file__).parent.parent.parent / "MCP-server")
if mcp_server_path not in sys.path:
    sys.path.insert(0, mcp_server_path)

from api.k8s_api import K8sAPI
from api.datagraph import DataGraph

from models import Hypothesis, PlannerAgentState, RCATask, RCATaskList, Symptom
from prompts import PLANNER_SYSTEM_PROMPT, PLANNER_HUMAN_PROMPT, PLANNER_NO_GROUNDING_SYSTEM_PROMPT
from config import GPT5_MINI, settings as config_settings
from utils import get_system_prompt

DETECTOR_TOP = 3  # hypothesis: the detector's first suspects in alarm always have a task, even when the triage names none of them
# hypothesis: the question is about the service, not about the lead, which can be wrong on what the fault is and right on where (live, 19/12)
HYPOTHESIS_GOAL = "Explain what is happening to {service}: is the fault in it, its own network included, or in another service? {lead}"
OPPOSITE_GOAL = ("Explain what is happening to {service}: suppose that the fault is in it, its own network included. Which mechanism would leave what was "
                 "read so far, and what else would it leave? Look for that. If no mechanism fits, do not support it.")


def get_resource_dependencies(symptom: Symptom) -> dict:
    """Get dependencies for a symptom's affected resource.
    
    Args:
        symptom: Symptom with affected resource information
        
    Returns:
        Dictionary with data and infrastructure dependencies
    """
    result: dict = {
        "resource_name": symptom.affected_resource,
        "resource_type": symptom.resource_type
    }

    service = ""
    k8s_api = K8sAPI()

    if symptom.resource_type == "pod":
        services = k8s_api.get_services_from_pod(symptom.affected_resource)
        if not services["services"]:
            # e.g. a pod name that does not exist: plan without dependencies instead of crashing the run
            logger.warning(f"Planner Agent: no service found for pod {symptom.affected_resource}: {services.get('error')}")
            return result
        service = services["services"][0]["service_name"]
    else:
        service = symptom.affected_resource

    datagraph = DataGraph()
    
    data_dependencies = datagraph.get_services_used_by(service)
    infra_dependencies = datagraph.get_dependencies(service)

    if len(data_dependencies) > 0:
        result["data_dependencies"] = []
        for dep in data_dependencies:
            temp = {
                "service": dep,
                "pods": []
            }
            pods = k8s_api.get_pods_from_service(dep)
            for pod in pods["pods"]:
                temp["pods"].append(pod["pod_name"])
            result["data_dependencies"].append(temp)

    if isinstance(infra_dependencies, dict) and len(infra_dependencies) > 0:
        result["infra_dependencies"] = []
        for dep_name, dep_type in infra_dependencies.items():
            dep = {
                "service": dep_name,
                "dependency_type": dep_type,
                "pods": []
            }
            pods = k8s_api.get_pods_from_service(dep_name)
            for pod in pods["pods"]:
                dep["pods"].append(pod["pod_name"])
            result["infra_dependencies"].append(dep)
    
    return result


def symptom_tasks(symptoms: list[Symptom]) -> list[RCATask]:
    """no_planner ablation: one RCA task per symptom, in triage order, built from the symptom alone."""
    return [
        RCATask(
            priority=i,
            investigation_goal=f"Identify the root cause of the symptom observed on {s.resource_type} '{s.affected_resource}': "
                               f"{s.potential_symptom}. Triage evidence: {s.evidence}",
            target_resource=s.affected_resource,
            resource_type=s.resource_type,
        )
        for i, s in enumerate(symptoms, 1)
    ]


def hypothesis_task(h: Hypothesis, priority: int) -> RCATask:
    """The task on a hypothesis of the triage-verifier or of Q's supervisor."""
    return RCATask(
        priority=priority,
        investigation_goal=HYPOTHESIS_GOAL.format(service=h.service, lead=f"Lead: {h.claim}"),  # without the triage's alternative, which the worker took as its conclusion (docs/s3_plan.md, 12)
        target_resource=h.service,
        resource_type="service",
        suggested_tools=h.suggested_tools,
    )


def pointed_task(service: str, by: list[str], priority: int) -> RCATask:
    """Architecture Q: a service the investigators of `by` point to and nobody investigated."""
    return RCATask(priority=priority, investigation_goal=HYPOTHESIS_GOAL.format(service=service, lead=f"Lead: the investigators of {', '.join(by)} point to it."),
                   target_resource=service, resource_type="service")


def opposite_task(service: str, priority: int) -> RCATask:
    """Architecture Q: the detector's first suspect again, after its investigator discarded it, with the opposite question."""
    return RCATask(priority=priority, investigation_goal=OPPOSITE_GOAL.format(service=service), target_resource=service, resource_type="service")


def hypothesis_tasks(triage_decision: dict, ranking: list[dict]) -> dict:
    """Architecture Q: no LLM planning. One task per hypothesis, in the triage's order, then the detector's first suspects
    the triage left out. First round: the detector's first suspect, then the triage's choices, then the first tasks waiting,
    so that no investigator stays idle."""
    hypotheses = [Hypothesis(**h) for h in triage_decision["hypotheses"]]
    tasks = [hypothesis_task(h, i) for i, h in enumerate(hypotheses, 1)]
    named = {h.service for h in hypotheses}
    for r in ranking[:DETECTOR_TOP]:
        if r["service"] not in named and r.get("in_alarm"):  # a service out of alarm is not a suspect of the detector
            tasks.append(RCATask(
                priority=len(tasks) + 1,
                investigation_goal=HYPOTHESIS_GOAL.format(service=r["service"], lead=f"The anomaly detector ranks it number {r['rank']} (degree {r['degree']}, "
                                                          "in alarm: above 1) and the triage gave no hypothesis on it."),
                target_resource=r["service"],
                resource_type="service",
            ))
    first = [t.priority for t in tasks if ranking and t.target_resource == ranking[0]["service"]][:1]
    order = first + [i for i, h in enumerate(hypotheses, 1) if h.investigate_now] + [t.priority for t in tasks]
    return {"rca_tasks": tasks, "tasks_to_be_executed": list(dict.fromkeys(order))[:config_settings.RCA_TASKS_PER_ITERATION]}


def planner_agent(state: PlannerAgentState) -> dict:
    """Create RCA tasks, optionally without injected dependency grounding.
    
    Args:
        state: Current planner agent state with identified symptoms
        
    Returns:
        Dictionary with list of RCA tasks
    """
    if state.get("architecture") == "hypothesis":
        return hypothesis_tasks(state["triage_decision"], state["info_graph"].get("ranking", []))

    symptoms = state["symptoms"]
    
    if not symptoms:
        return {"rca_tasks": []}

    if state.get("architecture") == "no_planner":
        logger.info("Planner Agent: no LLM planning, one RCA task per symptom")
        return {"rca_tasks": symptom_tasks(symptoms)}
    
    no_grounding = state.get("architecture") == "planner_no_grounding"

    enriched_symptoms = []
    for symptom in symptoms:
        enriched = {
            "symptom": symptom.model_dump(),
            "dependencies": {} if no_grounding else get_resource_dependencies(symptom)
        }
        enriched_symptoms.append(enriched)
    
    # Build human prompt with all symptom information in markdown format
    symptoms_info_parts = []
    
    for i, enriched in enumerate(enriched_symptoms, 1):
        symptom_dict = enriched["symptom"]
        deps = enriched["dependencies"]
        
        symptoms_info_parts.extend([
            f"## Symptom {i}\n\n",
            f"**Type**: {symptom_dict['potential_symptom']}\n\n",
            f"**Resource**: `{symptom_dict['affected_resource']}` (`{symptom_dict['resource_type']}`)\n\n",
            f"**Evidence**:\n{symptom_dict['evidence']}\n\n"
        ])
        
        if not no_grounding:
            if "data_dependencies" in deps and deps["data_dependencies"]:
                symptoms_info_parts.append(f"**Data Dependencies**:\n```json\n{json.dumps(deps['data_dependencies'], indent=2)}\n```\n\n")
            else:
                symptoms_info_parts.append(f"**Data Dependencies**:\nNo data dependencies found for the affected resource\n\n")

            if "infra_dependencies" in deps and deps["infra_dependencies"]:
                symptoms_info_parts.append(f"**Infrastructure Dependencies**:\n```json\n{json.dumps(deps['infra_dependencies'], indent=2)}\n```\n\n")
            else:
                symptoms_info_parts.append(f"**Infrastructure Dependencies**:\nNo infrastructure dependencies found for the affected resource\n\n")

            if "data_dependencies" not in deps and "infra_dependencies" not in deps:
                symptoms_info_parts.append("**Dependencies**: None found\n\n")

        
        symptoms_info_parts.append("---\n\n")
    
    symptoms_info = "".join(symptoms_info_parts)
    
    # Create and invoke chain
    llm_for_tasks = GPT5_MINI.with_structured_output(RCATaskList)

    logger.info("Planner Agent: Finding investigation plan (RCA task list)")

    prompt_key = "planner_no_grounding" if no_grounding else "planner_agent"
    default_prompt = PLANNER_NO_GROUNDING_SYSTEM_PROMPT if no_grounding else PLANNER_SYSTEM_PROMPT
    planner_system_prompt = get_system_prompt(state, prompt_key, default_prompt) #type: ignore
    if no_grounding:
        logger.info("Planner Agent: DataGraph grounding disabled")

    planner_prompt_template = ChatPromptTemplate.from_messages(
    [
        ("system", planner_system_prompt),
        ("human", PLANNER_HUMAN_PROMPT),
    ]
    )

    planner_chain = planner_prompt_template | llm_for_tasks
    
    task_list = planner_chain.invoke({
        "app_name": state["app_name"],
        "target_namespace": state["target_namespace"],
        "app_summary": state["app_summary"],
        "symptoms_info": symptoms_info
    })

    # order the task_list.rca_tasks by priority number (ascending)
    tasks_list = sorted(task_list.rca_tasks, key=lambda t: t.priority)  # type: ignore
    
    return {"rca_tasks": tasks_list}


def build_planner_graph():
    """Build and compile the planner agent graph.
    
    Returns:
        Compiled planner agent graph
    """
    builder = StateGraph(PlannerAgentState)
    builder.add_node("planner", planner_agent)
    builder.add_edge(START, "planner")
    builder.add_edge("planner", END)
    
    return builder.compile().with_config(run_name="Planner Agent")


# Export the compiled graph
planner_agent_graph = build_planner_graph()
