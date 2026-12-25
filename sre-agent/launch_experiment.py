"""
SRE Agent - Automated Root Cause Analysis for Kubernetes

This script is used to launch SRE agent experiments.
It serves as the main entry point for the SRE Agent workflow.
For detailed documentation, see README.md
"""

import asyncio
import time
import json
from typing import Optional
from langsmith import Client
import os
import uuid
from datetime import datetime
import logging
from dotenv import load_dotenv
from pathlib import Path

# Configure logging for the SRE Agent script
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("mcp.client.streamable_http").setLevel(logging.WARNING)

# Import the compiled parent graph
from graph import parent_graph
from models import SreParentState
from agents import react_baseline_graph
from utils import read_snapshot

logger = logging.getLogger(__name__)
NO_ALARM = "No fault: Orcrist raised no alarm in its wait after the injection, so no investigation started."

async def run_sre_agent(
    app_name: str,
    fault_name: str,
    app_summary: str,
    target_namespace: str,
    trace_service_starting_point: str,
    trace_name: Optional[str] = None,
    agent_configuration_name: Optional[str] = None,
    agent_id: Optional[str] = None,
    prompts_config: Optional[dict[str, str]] = None,
    architecture: Optional[str] = None,
    evidence: Optional[str] = None
) -> tuple[dict, float]:
    """Execute the complete SRE agent workflow.
    
    Args:
        app_name: Name of the application being diagnosed
        app_summary: Brief description of the application architecture
        target_namespace: Kubernetes namespace to investigate
        trace_service_starting_point: Service name to start trace analysis
        trace_name: Optional name for the execution trace
        architecture: None or "multi_agent" runs the grounded multi-agent graph;
            "react_baseline" runs the single ReAct agent;
            "planner_no_grounding" runs the multi-agent graph without planner DataGraph injection;
            "agentic_triage" runs the multi-agent graph with a ReAct agent instead of the heuristic triage checks;
            "no_planner" runs the multi-agent graph with one RCA task per symptom instead of the planner LLM;
            "hypothesis" runs architecture Q: a triage-verifier on the detector's snapshot gives the hypotheses, the
            workers return a verdict on each, and the supervisor may open new tasks once.
        evidence: None or "none" runs without the anomaly detector; "orcrist" starts from its snapshot, the file named by
            ANOMALY_SNAPSHOT: in the triage's data with "multi_agent", in the triage-verifier with "hypothesis", in the first message of
            the one agent with "react_baseline" (S). "tool" (multi_agent and react_baseline) starts as "none" and has get_anomalies, the
            detector's last reading (ANOMALY_LATEST), as every arm with the detector.
            With "hypothesis" and with "react_baseline" + "orcrist" a snapshot without alarm ends the run there: no fault, no LLM called (NO_ALARM).

    Returns:
        Tuple of (result dictionary, execution time in seconds)

    Raises:
        ValueError: If architecture is not a supported mode, or evidence does not fit it or the environment.
    """

    selected_architecture = "multi_agent" if architecture is None else architecture
    if selected_architecture not in {
        "multi_agent", "react_baseline", "planner_no_grounding", "agentic_triage", "no_planner", "hypothesis"
    }:
        raise ValueError(f"Unsupported architecture: {selected_architecture!r}")

    evidence = evidence or "none"
    if evidence not in (("none", "orcrist", "tool") if selected_architecture in ("multi_agent", "react_baseline") else
                        ("orcrist",) if selected_architecture == "hypothesis" else ("none",)):
        raise ValueError(f"Unsupported evidence for {selected_architecture}: {evidence!r}")
    # The tools are loaded at import, get_anomalies among them if the variable is set: an arm without the detector must not see it
    if (evidence == "orcrist") != bool(os.environ.get("ANOMALY_SNAPSHOT")) or (evidence != "none") != bool(os.environ.get("ANOMALY_LATEST")):
        raise ValueError(f"evidence {evidence!r} with ANOMALY_SNAPSHOT={os.environ.get('ANOMALY_SNAPSHOT')!r}, "
                         f"ANOMALY_LATEST={os.environ.get('ANOMALY_LATEST')!r}: run each arm in its own process")

    if not prompts_config:
        prompts_config = {}

    initial_state = SreParentState(
        architecture=selected_architecture,
        app_name=app_name,
        app_summary=app_summary,
        target_namespace=target_namespace,
        trace_service_starting_point=trace_service_starting_point,
        problematic_pods={},
        slow_traces={},
        problematic_traces={},
        problematic_metrics={},
        tasks_to_be_executed=[],
        symptoms=[],
        rca_tasks=[],
        rca_analyses_list=[],
        final_report={},
        prompts_config=prompts_config
    )
    if evidence == "orcrist":
        initial_state["evidence"] = evidence
        initial_state["info_graph"] = read_snapshot()
    if evidence == "orcrist" and selected_architecture in ("hypothesis", "react_baseline") and not (initial_state["info_graph"].get("graph") or {}).get("alarm"):
        logger.info("Orcrist raised no alarm: no fault, no investigation")
        return {**initial_state, "final_report": {"root_cause": NO_ALARM, "affected_resources": [], "evidence_summary": NO_ALARM,
                                                   "investigation_summary": NO_ALARM, "detection": False, "localization": None},
                "architecture": selected_architecture, "langsmith_run_id": None}, 0.0

    graph = parent_graph
    if selected_architecture == "react_baseline":
        graph = react_baseline_graph
        initial_state["messages"] = []  # type: ignore

    if not agent_configuration_name:
        agent_configuration_name = "Default"

    if not agent_id:
        agent_id = "Z"
    
    start_time = time.time()

    config = {
        "run_id": uuid.uuid4(),
        "recursion_limit": 100,
        "metadata": {
            "app_name": app_name,
            "namespace": target_namespace,
            "starting_service": trace_service_starting_point,
            "experiment_name": trace_name or app_name,
            "fault_name" : fault_name,
            "agent_configuration": agent_configuration_name,
            "agent_id" : agent_id,
            "architecture": selected_architecture,
            "evidence": evidence,
            "parallel_rca_tasks": os.environ.get("RCA_TASKS_PER_ITERATION","Unknown"),
            "max_tool_calls": os.environ.get("MAX_TOOL_CALLS","Unknown"),
            "triage_max_tool_calls": os.environ.get("TRIAGE_MAX_TOOL_CALLS","Unknown")
        }
    }
    if trace_name:
        config["run_name"] = trace_name  # type: ignore

    result = await graph.ainvoke(initial_state, config) #type: ignore
    
    execution_time = time.time() - start_time

    if graph is react_baseline_graph:
        result.pop("messages", None)  # already exported as rca_analyses_list[0]["message_history"]

    result["architecture"] = selected_architecture
    result["langsmith_run_id"] = str(config["run_id"])
    return result, execution_time

LANGSMITH_WAITS_S = (10, 20, 30)


def get_experiment_metrics(experiment_name: str, exec_time: float | int, run_id: str) -> dict:
    """
    Get comprehensive metrics for a LangSmith experiment.
    
    Args:
        experiment_name: Name of the experiment, for the error message
        run_id: Its LangSmith run. Not searched by name: LangSmith cuts names at 128 characters, so a longer one is never
            found, and the cut drops the repetition number
    
    Returns:
        Dictionary with experiment ID, execution time, total tokens, and token breakdown by agent
    """
    langsmith_client = Client()

    for wait in (*LANGSMITH_WAITS_S, None):  # a run that just ended may not be found yet (live, 22/12: 1 run in 15)
        run = next(iter(langsmith_client.list_runs(project_name=os.environ.get("LANGSMITH_PROJECT"), id=[run_id], limit=1)), None)
        if run or wait is None:
            break
        time.sleep(wait)

    if not run:
        return {"error": f"Experiment '{experiment_name}' not found"}
    
    # Calculate execution time
    execution_time = (run.end_time - run.start_time).total_seconds() if run.end_time else exec_time
    
    # Get all child runs
    child_runs = list(langsmith_client.list_runs(parent_run_id=run.id))

    # Map every LLM run and its ancestors to the models used
    models_by_run = {}
    for llm_run in langsmith_client.list_runs(trace_id=run.trace_id, run_type="llm"):
        model = llm_run.metadata.get("ls_model_name")
        for run_id in [llm_run.id, *(llm_run.parent_run_ids or [])] if model else []:
            models_by_run.setdefault(run_id, set()).add(model)

    # Aggregate token usage by agent name
    agent_stats = {}

    for agent_run in child_runs:
        agent_name = agent_run.name

        if agent_name not in agent_stats:
            agent_stats[agent_name] = {
                "total_tokens": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost": 0.0,
                "runs_count": 0,
                "execution_time_seconds": 0.0,
                "models": set()
            }

        agent_stats[agent_name]["total_tokens"] += agent_run.total_tokens or 0
        agent_stats[agent_name]["input_tokens"] += (agent_run.input_tokens or 0)
        agent_stats[agent_name]["output_tokens"] += (agent_run.output_tokens or 0)
        agent_stats[agent_name]["cost"] += float((agent_run.completion_cost or 0.0))
        agent_stats[agent_name]["runs_count"] += 1
        if agent_run.end_time:
            agent_stats[agent_name]["execution_time_seconds"] += (agent_run.end_time - agent_run.start_time).total_seconds()
        agent_stats[agent_name]["models"] |= models_by_run.get(agent_run.id, set())

    for stats in agent_stats.values():
        stats["models"] = sorted(stats["models"])

    run_url = getattr(run, "url", None)

    # Build final metrics dictionary
    return {
        "run_id": str(run.id),
        "experiment_name": run.name,
        "status": run.status,
        "execution_time_seconds": execution_time,
        "total_tokens": run.total_tokens or 0,
        "total_cost": sum(s["cost"] for s in agent_stats.values()),
        "langsmith_url": run_url,
        "agent_stats": agent_stats
    }

def export_json_results(
        result: dict,
        experiment_name: str,
        exec_time: float | int,
        fault_name: str,
        application_name: str,
        target_namespace: str,
        trace_service_starting_point: str,
        agent_configuration_name: Optional[str] = None,
        agent_id: Optional[str] = None
        ) -> dict:

    export = result

    export["experiment_name"] = experiment_name

    if agent_id:
        export["agent_id"] = agent_id
    
    if agent_configuration_name:
        export["agent_configuration_name"] = agent_configuration_name

    # Convert symptom pydantic objects to dict
    symptoms = []
    for s in result["symptoms"]:
        symptoms.append(s.model_dump())
    export["symptoms"] = symptoms

    # Convert rca_task pydantic objects to dict
    rca_tasks = []
    for t in result["rca_tasks"]:
        rca_tasks.append(t.model_dump())
    export["rca_tasks"] = rca_tasks

    export["stats"] = get_experiment_metrics(experiment_name, exec_time, result["langsmith_run_id"]) if result["langsmith_run_id"] else {
        "execution_time_seconds": exec_time, "total_tokens": 0, "total_cost": 0.0, "agent_stats": {}}  # no LLM called (NO_ALARM)

    testbed = {}
    testbed["application_name"] = application_name,
    testbed["fault_name"] = fault_name
    testbed["target_namespace"] = target_namespace
    testbed["trace_service_starting_point"] = trace_service_starting_point
    # Add divide and conquer parameter
    testbed["rca_tasks_per_iteration"] = os.environ.get("RCA_TASKS_PER_ITERATION", "")
    # Add tool calls budgeting parameter
    testbed["max_tool_calls"] = os.environ.get("MAX_TOOL_CALLS", "")
    testbed["triage_max_tool_calls"] = os.environ.get("TRIAGE_MAX_TOOL_CALLS", "")

    export["testbed"] = testbed
    
    return export

async def main():

    load_dotenv(dotenv_path="../.env")

    # Get experiment name
    experiment_name = input("Enter experiment name (press Enter for default): ").strip()
    if not experiment_name:
        experiment_name = "SRE Agent Test"

    # Prompt for fault name (AIOpsLab experiment name)
    fault_name = ""
    while not fault_name:
        fault_name = input("Enter fault name (AIOpsLab experiment name): ").strip()

    # Prompt for agent id (AIOpsLab experiment name)
    agent_id = ""
    while not agent_id:
        agent_id = input("Enter agent configuration ID: ").strip()
    
    # Application configuration
    app_summary = """
        The application implements a hotel reservation service, built with Go and gRPC. 
        The initial project is extended in several ways, including adding back-end 
        in-memory and persistent databases, adding a recommender system for obtaining 
        hotel recommendations, and adding the functionality to place a hotel reservation.
    """
    target_namespace = "test-hotel-reservation"
    service_starting_point = "frontend"
    app_name = "Hotel Reservation"
    
    print(f"\n🚀 Starting SRE Agent: {experiment_name}")
    print(f"📦 Application: {app_name}")
    print(f"🎯 Namespace: {target_namespace}")
    print(f"🔍 Starting service: {service_starting_point}\n")
    
    # Run the agent
    result, exec_time = await run_sre_agent(
        app_name=app_name,
        fault_name=fault_name,
        app_summary=app_summary,
        target_namespace=target_namespace,
        trace_service_starting_point=service_starting_point,
        trace_name=experiment_name,
        agent_configuration_name="Plain ReAct",
        agent_id=agent_id,

    )

    # Display results
    print(f"\n✅ Analysis Complete!")
    print(f"⏱️  Execution time: {exec_time:.2f} seconds\n")
    
    final_report = result.get("final_report", {})
    if final_report:
        print("📋 Final Report:")
        print(f"  Root Cause: {final_report.get('root_cause', 'N/A')}")
        print(f"  Affected Resources: {', '.join(final_report.get('affected_resources', []))}")
        print(f"\n  Evidence Summary:\n  {final_report.get('evidence_summary', 'N/A')}")
    
    # Save results
    date_str = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    safe_experiment_name = experiment_name.replace(" ", "-").replace("/", "-")  # a fault type can name a path (/data/db)
    output_file = f"{date_str}_{safe_experiment_name}.json"

    enriched_result = export_json_results(
        result=result,
        experiment_name=experiment_name,
        exec_time = exec_time,
        fault_name=fault_name,
        application_name=app_name,
        target_namespace=target_namespace,
        trace_service_starting_point=service_starting_point,
        agent_id=agent_id
    )

    output_dir = os.environ.get("RESULTS_PATH", "results")
    output_dir_path = Path(output_dir)
    if not output_dir_path.is_absolute():
        output_dir_path = Path.cwd() / output_dir_path
    output_dir_path.mkdir(parents=True, exist_ok=True)
    output_file_path = output_dir_path / output_file

    with open(output_file_path, "w") as f:
        json.dump(enriched_result, f, indent=2, default=str)
    
    print(f"\n💾 Results saved to: {output_file_path}")
    
    return result

if __name__ == "__main__":
    asyncio.run(main())