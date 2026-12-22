"""RCA-specific tools including submission tool."""
from typing import Annotated, Literal, Optional
from langgraph.types import Command
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool, InjectedToolCallId


@tool
def submit_final_diagnosis(
    diagnosis: str,
    reasoning: str,
    tool_call_id: Annotated[str, InjectedToolCallId]
) -> Command:
    """Submit the final diagnosis when investigation is complete.
    
    Args:
        diagnosis: The issue you have identified (without fixing it)
        reasoning: Your reasoning and thought process behind the diagnosis (keep it concise)
        tool_call_id: Injected tool call ID from LangChain
    
    Returns:
        Command to update state and end workflow
    """
    final_response = {
        "diagnosis": diagnosis,
        "reasoning": reasoning
    }
    
    return Command(
        update={
            "rca_output": final_response,
            "messages": [
                ToolMessage(
                    content="Final diagnosis submitted successfully. Investigation complete.",
                    tool_call_id=tool_call_id
                )
            ]
        },
        goto="format-output"  # End the loop cycle
    )


@tool
def submit_verdict(
    evidence: list[str],
    diagnosis: str,
    reasoning: str,
    verdict: Literal["supported", "refuted", "inconclusive"],
    tool_call_id: Annotated[str, InjectedToolCallId],
    points_to: Optional[str] = None,
) -> Command:
    """Submit what is happening to the service you investigated (architecture Q), when the investigation is complete.

    Args:
        evidence: What you read, one observation per item: the service, the fact with its numbers, the tool. Facts only, no conclusions
        diagnosis: What is happening to the service (without fixing it); if the fault is there, the precise mechanism
        reasoning: Why the evidence fits this explanation better than the other one (keep it concise)
        verdict: supported: the fault is in this service, its own network included (for its network, the calls to it suffering while the caller's other calls do not is enough); refuted: it is in another service, named in points_to; inconclusive: you cannot tell
        points_to: Exact name of the other service the fault is in, with refuted
    """
    if verdict == "refuted" and not points_to:  # discarding a service takes naming who explains it better
        verdict = "inconclusive"
    return Command(update={
        "rca_output": {"verdict": verdict, "points_to": points_to, "evidence": evidence, "diagnosis": diagnosis, "reasoning": reasoning},
        "messages": [ToolMessage(content="Verdict submitted successfully. Investigation complete.", tool_call_id=tool_call_id)],
    })
