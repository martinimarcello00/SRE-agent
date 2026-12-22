"""TypedDict state definitions for LangGraph agents."""
from typing import TypedDict, List, Annotated, Dict, NotRequired
from langgraph.graph.message import add_messages, AnyMessage
from .schemas import Symptom, RCATask
from .reducers import merge_rca_analyses


class TriageAgentState(TypedDict):
    """State for the Triage Agent"""
    architecture: NotRequired[str]
    app_name: str
    app_summary: str
    target_namespace: str
    trace_service_starting_point: str
    problematic_pods: dict
    slow_traces: dict
    problematic_metrics: dict
    problematic_traces: dict
    symptoms: List[Symptom]
    triage_analysis: NotRequired[dict]
    evidence: NotRequired[str]
    info_graph: NotRequired[dict]
    triage_decision: NotRequired[dict]
    prompts_config: Dict[str, str]


class PlannerAgentState(TypedDict):
    """State for the Planner Agent"""
    architecture: NotRequired[str]
    app_name: str
    app_summary: str
    target_namespace: str
    symptoms: List[Symptom]
    rca_tasks: List[RCATask]
    tasks_to_be_executed: NotRequired[List[int]]
    info_graph: NotRequired[dict]
    triage_decision: NotRequired[dict]
    prompts_config: Dict[str, str]


class RcaAgentState(TypedDict):
    """State for the RCA Worker Agent"""
    messages: Annotated[list[AnyMessage], add_messages]
    rca_app_summary: str
    rca_target_namespace: str
    rca_task: RCATask
    insights: list[str]
    prev_steps: list[str]
    rca_output: dict
    rca_analyses_list: list[dict]
    rca_prompts_config: Dict[str, str]
    rca_card: NotRequired[str]  # hypothesis only: the detector's graph around the target
    

class SupervisorAgentState(TypedDict):
    """State for the Supervisor Agent"""
    architecture: NotRequired[str]
    app_name: str
    app_summary: str
    symptoms: List[Symptom]
    rca_analyses_list: List[dict]
    final_report: dict
    rca_tasks: List[RCATask]
    tasks_to_be_executed: List[int]
    info_graph: NotRequired[dict]
    triage_decision: NotRequired[dict]
    new_tasks_used: NotRequired[bool]
    auto_tasks_used: NotRequired[bool]
    prompts_config: Dict[str, str]


class SreParentState(TypedDict):
    """Parent state for the complete SRE workflow"""
    architecture: NotRequired[str]
    app_name: str
    app_summary: str
    target_namespace: str
    trace_service_starting_point: str

    # Triage Agent
    problematic_pods: dict
    slow_traces: dict
    problematic_metrics: dict
    problematic_traces: dict
    symptoms: List[Symptom]
    triage_analysis: NotRequired[dict]  # agentic_triage and hypothesis only: tool stats and message history

    # Anomaly detector (evidence "orcrist" only)
    evidence: NotRequired[str]
    info_graph: NotRequired[dict]  # its snapshot: ranking, graph and the graph's text

    # Architecture "hypothesis" only
    triage_decision: NotRequired[dict]  # the triage-verifier's judgement, hypotheses and discarded services
    new_tasks_used: NotRequired[bool]  # the supervisor may open new tasks once
    auto_tasks_used: NotRequired[bool]  # the code opens tasks once: on the services the investigators point to, else on the detector's first suspect

    # Planner agent
    rca_tasks: List[RCATask]

    # RCA Worker agent
    rca_analyses_list: Annotated[list[dict], merge_rca_analyses]

    # Tasks to be executed by the RCA agent
    tasks_to_be_executed: List[int]

    # Supervisor agent
    final_report: dict

    # Prompt configuration
    prompts_config: Dict[str, str]
