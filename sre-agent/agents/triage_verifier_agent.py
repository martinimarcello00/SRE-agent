"""Triage-verifier of architecture Q: reads the detector's snapshot, makes a few tool calls, then judges and gives hypotheses."""
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool, InjectedToolCallId
from langgraph.graph import START, END, StateGraph
from langgraph.graph.message import add_messages, AnyMessage
from langgraph.prebuilt import ToolNode
from langgraph.types import Command

from models import TriageDecision
from prompts import TRIAGE_VERIFIER_SYSTEM_PROMPT, TRIAGE_VERIFIER_HUMAN_PROMPT
from tools import TOOLS
from utils import count_non_submission_tool_calls, count_tool_calls, get_system_prompt
from config import GPT5_MINI, settings as config_settings


class TriageVerifierState(TypedDict):
    """Triage input/output keys plus the message history."""
    messages: Annotated[list[AnyMessage], add_messages]
    app_name: str
    target_namespace: str
    info_graph: dict
    triage_decision: dict
    triage_analysis: dict
    prompts_config: dict[str, str]


class SubmitTriage(TriageDecision):
    """Submit the judgement on the snapshot and the hypotheses for the investigators."""
    tool_call_id: Annotated[str, InjectedToolCallId]


@tool(args_schema=SubmitTriage)
def submit_triage(tool_call_id: Annotated[str, InjectedToolCallId], **decision) -> Command:
    """Submit the judgement on the snapshot and the hypotheses for the investigators."""
    return Command(update={
        "triage_decision": TriageDecision(**decision).model_dump(),
        "messages": [ToolMessage(content="Triage submitted successfully.", tool_call_id=tool_call_id)],
    })


async def triage_verifier(state: TriageVerifierState) -> dict:
    """One step: a tool call, or the submission. Over the budget only the submission is left."""
    count, budget = count_non_submission_tool_calls(state["messages"]), config_settings.TRIAGE_MAX_TOOL_CALLS
    system_message = SystemMessage(content=get_system_prompt(state, "triage_verifier", TRIAGE_VERIFIER_SYSTEM_PROMPT))  # type: ignore
    human_message = HumanMessage(content=TRIAGE_VERIFIER_HUMAN_PROMPT.format(
        app_name=state["app_name"],
        target_namespace=state["target_namespace"],
        tools=", ".join(t.name for t in TOOLS),
        tasks_per_iteration=config_settings.RCA_TASKS_PER_ITERATION,
        snapshot=state["info_graph"]["text"],
        investigation_budget=budget,
        tool_calls_count=count,
    ))
    # One call at a time and always a tool: the budget is a hard limit and the answer is never free text
    llm = GPT5_MINI.bind_tools([submit_triage] if count >= budget else TOOLS + [submit_triage],
                               tool_choice="any", parallel_tool_calls=False)
    return {"messages": [llm.invoke([system_message, human_message] + state["messages"])]}


async def format_response(state: TriageVerifierState) -> dict:
    """The triage history for the audit."""
    return {"triage_analysis": {
        "tools_stats": count_tool_calls(state["messages"]),
        "message_history": [{"type": m.__class__.__name__, "content": m.content} | ({"tool_calls": m.tool_calls} if isinstance(m, AIMessage) else {})
                            for m in state["messages"]],
    }}


def build_triage_verifier_graph():
    """Construct and compile the triage-verifier graph."""
    builder = StateGraph(TriageVerifierState)
    builder.add_node("triage-verifier", triage_verifier)
    builder.add_node("tools", ToolNode(TOOLS + [submit_triage]))
    builder.add_node("format-output", format_response)
    builder.add_edge(START, "triage-verifier")
    builder.add_edge("triage-verifier", "tools")
    builder.add_conditional_edges("tools", lambda state: "format-output" if state.get("triage_decision") else "triage-verifier",
                                  ["triage-verifier", "format-output"])
    builder.add_edge("format-output", END)
    return builder.compile().with_config(run_name="Triage Verifier Agent")


triage_verifier_graph = build_triage_verifier_graph()
