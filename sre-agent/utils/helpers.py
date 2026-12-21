"""Utility helper functions for SRE Agent."""
from langchain_core.messages import AIMessage
from collections import Counter
from typing import Optional
import json
import logging
import os


logger = logging.getLogger(__name__)


def get_insights_str(state) -> str:
    """Return a formatted string of insights gathered during exploration.
    
    Args:
        state: Agent state containing 'insights' list
        
    Returns:
        Formatted string of insights
    """
    if len(state["insights"]) > 0:
        return "\n- ".join([""] + state["insights"])
    else:
        return "No insights yet"


def get_prev_steps_str(state) -> str:
    """Return a formatted string of previous steps performed during exploration.
    
    Args:
        state: Agent state containing 'prev_steps' list
        
    Returns:
        Formatted string of previous steps
    """
    if len(state["prev_steps"]) > 0:
        return "\n- ".join([""] + state["prev_steps"])
    else:
        return "No previous steps yet"


def count_tool_calls(messages) -> dict:
    """Count tool call occurrences by tool name from state messages.

    Read from AIMessage.tool_calls, which every API fills: the Responses API leaves additional_kwargs without them.
    """
    return dict(Counter(call["name"] for msg in messages if isinstance(msg, AIMessage) for call in msg.tool_calls))


def count_non_submission_tool_calls(messages) -> int:
    """Count the tool calls that use up the investigation budget: all but the submissions (submit_*)."""
    return sum(n for name, n in count_tool_calls(messages).items() if not name.startswith("submit_"))


def get_system_prompt(state: dict, agent_name: str, default_prompt: str, state_key: Optional[str] = "prompts_config") -> str:
    """Determine which system prompt to use (default or custom from config).
    
    Args:
        state: Agent state containing potential 'prompts_config'
        agent_name: Key name for the agent in the config (e.g., 'triage_agent')
        default_prompt: The default system prompt string to use if no override exists
        state_key (Optional[str], optional): The key in `state` where prompt configurations are stored. Defaults to "prompts_config".
        
    Returns:
        The selected system prompt string
    """
    system_prompt = default_prompt
    prompt_configs = state.get(state_key, {})
    
    if isinstance(prompt_configs, dict):
        custom_prompt = prompt_configs.get(agent_name)
        if custom_prompt:
            system_prompt = custom_prompt
            logger.info(f"Using custom system prompt for {agent_name}.")
        else:
            logger.info(f"No custom system prompt found for {agent_name}; using default.")
    
    return system_prompt


def read_snapshot() -> dict:
    """The anomaly detector's snapshot (anomaly/detector.py in MCP-server), from the file named by ANOMALY_SNAPSHOT."""
    with open(os.environ["ANOMALY_SNAPSHOT"]) as f:
        return json.load(f)


def service_card(snapshot: dict, service: str) -> str:
    """The part of the snapshot's graph around a service: its facts, its neighbours', the calls between them."""
    from anomaly import cards  # MCP-server is on sys.path via config; pandas loads only for the arms with the detector
    graph = snapshot["graph"]
    if not graph or service not in graph["nodes"]:
        return f"{service} is not in the detector's graph: no alarm, no new error line and no failed request starts there."
    return cards.render(cards.around(graph, service))
