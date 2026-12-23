"""RCA Agent Worker - Performs focused root cause analysis investigations."""
import os
from langgraph.graph import START, END, StateGraph
from langgraph.prebuilt import tools_condition, ToolNode
from langchain_core.messages import AIMessage, SystemMessage, HumanMessage

from models import RcaAgentState, RCAAgentExplaination
from prompts import RCA_SYSTEM_PROMPT, RCA_HUMAN_PROMPT, EXPLAIN_ANALYSIS_PROMPT, HYPOTHESIS_RCA_SYSTEM_PROMPT, HYPOTHESIS_RCA_CARD, DETECTOR_TOOL_LINE
from tools import TOOLS, submit_final_diagnosis, submit_verdict
from utils import count_tool_calls, count_non_submission_tool_calls, get_system_prompt
from config import GPT5_MINI, settings as config_settings


async def rcaAgent(state: RcaAgentState) -> dict:
    """Run one RCA reasoning step; may produce tool calls or final submission."""

    # Architecture Q: the task is a hypothesis, the detector's graph around it is in the prompt, and the worker gives a verdict
    card = state.get("rca_card")
    submit_tool = submit_verdict if card else submit_final_diagnosis

    # Count tool calls (excluding the submission)
    tool_call_count = count_non_submission_tool_calls(state["messages"])
    
    # Extract task details
    task = state["rca_task"]
    suggested_tools_str = ", ".join(task.suggested_tools) if task.suggested_tools else "Use your best judgment"

    # Build budget status message
    budget_status = ""
    max_tool_calls = config_settings.MAX_TOOL_CALLS

    if tool_call_count >= max_tool_calls:
        budget_status = f"""
⚠️ **BUDGET EXCEEDED**: You have made {tool_call_count}/{max_tool_calls} tool calls.

You MUST now call {submit_tool.name} with your best conclusion based on the evidence gathered so far.
Do NOT make any more tool calls. Submit your diagnosis immediately.
"""
    elif tool_call_count >= max_tool_calls - 2:
        budget_status = f"""
⚠️ **BUDGET WARNING**: You have made {tool_call_count}/{max_tool_calls} tool calls. You should prepare to submit your diagnosis soon.
"""

    default_prompt = HYPOTHESIS_RCA_SYSTEM_PROMPT if card else RCA_SYSTEM_PROMPT
    rca_system_prompt = get_system_prompt(state, "rca_agent", default_prompt, state_key="rca_prompts_config") #type: ignore
    if not card and os.environ.get("ANOMALY_LATEST"):  # the arm has get_anomalies (launch_experiment checks it)
        rca_system_prompt += DETECTOR_TOOL_LINE

    system_message = SystemMessage(content=rca_system_prompt)
    human_message = HumanMessage(content=RCA_HUMAN_PROMPT.format(
        app_summary=state["rca_app_summary"],
        target_namespace=state["rca_target_namespace"],
        investigation_goal=task.investigation_goal,
        resource_type=task.resource_type,
        target_resource=task.target_resource,
        suggested_tools=suggested_tools_str,
        investigation_budget=max_tool_calls,
        tool_calls_count=tool_call_count,
        budget_status=budget_status
    ) + (HYPOTHESIS_RCA_CARD.format(target_resource=task.target_resource, card=card) if card else ""))

    # Q's worker always answers with a tool: a plain text ends the graph without a verdict and its work is lost (live, 20/12).
    # The other architectures stay as they were
    llm_with_completion_tools = GPT5_MINI.bind_tools(TOOLS + [submit_tool], parallel_tool_calls=True, **({"tool_choice": "any"} if card else {}))
    return {"messages": [llm_with_completion_tools.invoke([system_message, human_message] + state["messages"])]}


async def explain_analysis(state: RcaAgentState) -> dict:
    """Summarize investigation into ordered steps and consolidated insights."""
    # LLM with structured output for summarization
    llm_explain_steps = GPT5_MINI.with_structured_output(RCAAgentExplaination)

    prompt = SystemMessage(content=EXPLAIN_ANALYSIS_PROMPT)

    explaination = llm_explain_steps.invoke([prompt] + state["messages"])

    result = explaination.model_dump() #type: ignore

    return {
        "prev_steps": result["steps"],
        "insights": result["insights"]
    }

async def format_response(state: RcaAgentState) -> dict:
    """Package final RCA output with task data, insights, steps, stats, and history."""

    final_report = state["rca_output"]
    
    task = state["rca_task"]
    final_report["task"] = {
        "priority": task.priority,
        "status": "completed",
        "investigation_goal": task.investigation_goal,
        "target_resource": task.target_resource,
        "resource_type": task.resource_type,
        "suggested_tools": task.suggested_tools
    }
    
    final_report["insights"] = state["insights"]
    final_report["steps_performed"] = state["prev_steps"]
    final_report["tools_stats"] = count_tool_calls(state["messages"])
    
    # Export complete message history as JSON
    message_history = []
    for msg in state["messages"]:
        message_dict = {
            "type": msg.__class__.__name__,
            "content": msg.content if hasattr(msg, 'content') else str(msg),
        }
        if isinstance(msg, AIMessage) and msg.tool_calls:
            message_dict["tool_calls"] = msg.tool_calls
        message_history.append(message_dict)
    
    final_report["message_history"] = message_history

    return {"rca_analyses_list": [final_report]}


def after_tools_condition(state: RcaAgentState) -> str:
    """Decide next node: summarize if diagnosis present else continue loop."""

    if state.get("rca_output"):
        # Investigation complete, summarise
        return "explain-analysis"
    return "rca-agent"


def build_rca_graph():
    """Construct and compile the RCA agent state graph."""

    builder = StateGraph(RcaAgentState)

    # Add nodes
    builder.add_node("rca-agent", rcaAgent)
    builder.add_node("tools", ToolNode(TOOLS + [submit_final_diagnosis, submit_verdict]))
    builder.add_node("explain-analysis", explain_analysis)
    builder.add_node("format-output", format_response)

    # Add edges
    builder.add_edge(START, "rca-agent")

    # Conditional edge from rca-agent
    builder.add_conditional_edges(
        "rca-agent",
        tools_condition,
    )

    # After tools, decide whether to continue the ReAct loop or summarise the entire analysis
    builder.add_conditional_edges(
        "tools",
        after_tools_condition,
        {
            "rca-agent": "rca-agent",
            "explain-analysis": "explain-analysis"
        }
    )
    
    builder.add_edge("explain-analysis", "format-output")

    builder.add_edge("format-output", END)

    # Compile with output keys to only return the analysis
    return builder.compile().with_config(
        run_name="RCA Agent",
        output_keys=["rca_analyses_list"]
    )


# Export the compiled graph
rca_agent_graph = build_rca_graph()
