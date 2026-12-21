# SRE Agent

## 📁 Project Structure

```
Studio/
├── sre-agent.py              # Main entry point
├── config/
│   ├── __init__.py
│   └── settings.py           # Environment & configuration
├── models/
│   ├── __init__.py
│   ├── schemas.py            # Pydantic models
│   └── states.py             # LangGraph state definitions
├── agents/
│   ├── __init__.py
│   ├── triage_agent.py       # Triage agent implementation
│   ├── planner_agent.py      # Planner agent implementation
│   ├── rca_agent.py          # RCA worker agent implementation
│   └── supervisor_agent.py   # Supervisor agent implementation
├── prompts/
│   ├── __init__.py
│   ├── triage_prompts.py     # Triage agent prompts
│   ├── planner_prompts.py    # Planner agent prompts
│   ├── rca_prompts.py        # RCA agent prompts
│   └── supervisor_prompts.py # Supervisor agent prompts
├── tools/
│   ├── __init__.py
│   ├── mcp_tools.py          # MCP client & tool setup
│   └── rca_tools.py          # RCA-specific tools
├── utils/
│   ├── __init__.py
│   └── helpers.py            # Utility functions
└── graph.py                  # Main workflow graph assembly
```

## 🚀 How to Use

### Using LangGraph Studio (Recommended)

LangGraph Studio provides a visual interface for developing and debugging the agent workflow:

```bash
# Navigate to the sre-agent directory
cd sre-agent

# Start LangGraph Studio
poetry run langgraph dev
```

This will:
- Launch the LangGraph Studio UI
- Enable visual debugging of the agent workflow
- Allow step-by-step execution and inspection
- Provide real-time state visualization

### Basic Usage
```python
# In sre-agent.py or any script
from graph import parent_graph

result = await parent_graph.ainvoke(initial_state)
```

### Architecture selection and ablations

The experiment runner uses the `architecture` field in an agent configuration:

| Value | Workflow |
|---|---|
| Omitted or `"multi_agent"` | Multi-agent workflow with grounded planning (default). |
| `"react_baseline"` | Single ReAct agent with all MCP tools. |
| `"planner_no_grounding"` | Multi-agent workflow without DataGraph injection into the planner. |
| `"agentic_triage"` | Multi-agent workflow with a ReAct triage agent instead of the heuristic triage checks. |
| `"no_planner"` | Multi-agent workflow with one RCA task per symptom instead of the planner LLM. |
| `"hypothesis"` | Architecture Q: hypotheses from the anomaly detector's snapshot, a verdict on each (needs `"evidence": "orcrist"`). |

For example, this is a fragment of an agent configuration:

```json
{
  "architecture": "planner_no_grounding",
  "execute": false,
  "MAX_TOOL_CALLS": 7,
  "RCA_TASKS_PER_ITERATION": 2
}
```

The complete [Planner No Grounding P2 B7 configuration](./experiments_runner/agent-configurations/planner-no-grounding-p2-b7.json)
is paired with the [Plain React P2 B7 control](./experiments_runner/agent-configurations/plain-react-p2-b7.json).
It preserves the control's budgets, concurrency, and non-planner prompts.
It is disabled by default: set `"execute": true` only when preparing the desired experiment batch.
Use identical scenarios, model, repetitions, and other runtime settings for the paired comparison.

In this ablation, the planner skips dependency lookups and omits both service/data and
infrastructure dependency sections. Its prompt grounds hypotheses in the supplied symptoms,
evidence, and application context, without assuming known upstream/downstream relationships.
Unknown relationships require planned discovery before connection validation; the planner
itself does not execute tools. Omitted topology is not represented as "no dependencies found."

Triage, RCA workers, supervisor, application summaries, symptom evidence, and tools remain
unchanged. Therefore, evidence, application context, model prior knowledge, or later RCA tool
calls may still reveal topology. This ablates automatic planner grounding, not all possible
topology knowledge. Do not clear or disable the global DataGraph.

For custom prompts, use `prompts_config["planner_no_grounding"]` to override the ablation
planner prompt. The normal `prompts_config["planner_agent"]` override is ignored in this mode
so that grounded instructions cannot accidentally be restored; it still applies in normal mode.

The [Agentic Triage P2 B7 configuration](./experiments_runner/agent-configurations/agentic-triage-p2-b7.json)
(id `O`) is paired with the [Tool-free planning React P2 B7 control](./experiments_runner/agent-configurations/react-tool-free-planning-p2-b7.json)
(id `F`), with the same budgets, concurrency, and planner/RCA/supervisor prompts. The heuristic
checks of the triage (problematic pods, error and slow traces, anomalous pod metrics) are replaced
by a ReAct agent with the same MCP tools as the RCA workers. It submits the usual symptom list
to the planner with `submit_symptoms`, within `TRIAGE_MAX_TOOL_CALLS` tool calls (defaults to
`MAX_TOOL_CALLS`). Its prompt names the four golden signals but none of the heuristic thresholds.
If the agent stops without submitting, the symptom list is empty. The snapshot fields
(`problematic_pods`, ...) stay empty; the result carries `triage_analysis` instead
(`submitted`, `tools_stats`, `message_history`). Use `prompts_config["agentic_triage"]` to
override its prompt; `prompts_config["triage_agent"]` is ignored in this mode.

The [No Planner B7 configuration](./experiments_runner/agent-configurations/no-planner-b7.json)
(id `P`) is paired with the same F control. The planner makes no LLM call and no dependency
lookup: a rule creates one RCA task per triage symptom (priority = triage order, goal built from
the symptom type and evidence, no suggested tools), and every task starts in the first batch, so
no symptom is held back by its position and `RCA_TASKS_PER_ITERATION` is not used. Triage, RCA
workers and supervisor are unchanged; the supervisor still reads the priority, which here is only
the triage order.

#### Architecture Q and the anomaly detector

The `evidence` field says what the agents start from: omitted or `"none"`, nothing more than today; `"orcrist"`, the snapshot
of the anomaly detector of [MCP-server](../MCP-server/README.md) (`anomaly.detector`), read from the file named by
`ANOMALY_SNAPSHOT`. Only an arm with `"orcrist"` has the MCP tool `get_anomalies`.

- [Hypothesis Orcrist P2 B7](./experiments_runner/agent-configurations/hypothesis-orcrist-p2-b7.json) (id `Q`). The
  triage-verifier reads the snapshot, makes at most `TRIAGE_MAX_TOOL_CALLS` tool calls, says whether there is a fault and gives
  the hypotheses. The planner makes no LLM call: a task per hypothesis, then the detector's first 3 suspects the triage left
  out. The first round (`RCA_TASKS_PER_ITERATION` workers) is the detector's first suspect, then the triage's choices. Each
  worker gets the part of the snapshot around its service, explains what is happening to it and returns the `evidence` it read,
  a `verdict` and `points_to`: `supported` (the fault is there, its own network included), `refuted` (it is in `points_to`;
  without a name it becomes `inconclusive`) or `inconclusive`. The workers of the next rounds also get the evidence read
  before, without verdicts. The supervisor has the prompt of the other architectures, reads the snapshot, what changed since,
  the triage's judgement and where the workers disagree (listed by code), and may open at most 2 new tasks, once, also on a
  service already investigated. When there is a fault, the code chooses the service to name (`culprit`): the detector's first
  suspect, unless no worker of its own supports it and another service is supported by its own worker. If the worker of the first
  suspect discards it, the code opens one more task on it, instead of the supervisor's new ones, asked to suppose that the fault is there. The supervisor says whether there is a fault and explains that service. Prompts
  to override in `prompts_config`: `triage_verifier`, `rca_agent`, `supervisor_agent`.
- [F + Orcrist](./experiments_runner/agent-configurations/react-tool-free-planning-orcrist-p2-b7.json) (id `F-Orcrist`): the
  multi-agent workflow of `F`, with the snapshot added to the data of its triage.

The detector must start with the load, so these arms run from the dataset collector, under its continuous load:

```bash
poetry run python -m experiments_runner.collect_dataset --app hotel --out /path/outside/the/repo --rates 10,20,40,80,160 \
  --clean 0 --dev-reps 0 --reps 3 --detector-python /path/to/the/detector/env/bin/python \
  --arms experiments_runner/agent-configurations/{hypothesis-orcrist-p2-b7,react-baseline-b14}.json
```

At the detector's first new alarm after the settle (or 5 minutes after it without one) all the arms start together, each in its
own process; their results are in the attempt's `arms/` folder, in the format of `automated_experiment.py`. For every arm the logs,
traces and metric series start with the load (`DATA_START_US`): what the application did while it was being installed stays out.

Direct launcher usage:

```python
from launch_experiment import run_sre_agent

result, execution_time = await run_sre_agent(
    app_name="Hotel Reservation",
    fault_name="Your fault scenario",
    app_summary="Hotel reservation application",
    target_namespace="test-hotel-reservation",
    trace_service_starting_point="frontend",
    architecture="planner_no_grounding",
)
```

When calling `parent_graph.ainvoke(initial_state)` directly, add
`initial_state["architecture"] = "planner_no_grounding"`. Direct graph invocation does not
perform launcher validation; `run_sre_agent` raises `ValueError` for unsupported modes.
The launcher records the selected mode in LangSmith metadata and the top-level
`architecture` field of returned/exported results.

Offline regression tests (no cluster, Neo4j, MCP server, or API key needed):

```bash
PYTHONPATH=. poetry run python tests/test_planner_no_grounding.py
PYTHONPATH=. poetry run python tests/test_architecture_selection.py
PYTHONPATH=. poetry run python tests/test_react_baseline.py
PYTHONPATH=. poetry run python tests/test_agentic_triage.py
PYTHONPATH=. poetry run python tests/test_no_planner.py
```

### Modifying a Specific Component

#### Change a Prompt
```python
# Edit: prompts/rca_prompts.py
RCA_AGENT_PROMPT = """
Your modified prompt here...
"""
```

#### Modify Agent Logic
```python
# Edit: agents/rca_agent.py
async def rcaAgent(state: RcaAgentState):
    # Your modified logic here
    pass
```

#### Update Configuration
```python
# Edit: config/settings.py
MAX_TOOL_CALLS = 10  # Change budget
```

#### Add New Tools
```python
# Edit: tools/rca_tools.py
@tool
def my_new_tool(param: str) -> str:
    """My new tool description"""
    return "result"
```

## 📝 Module Documentation

### `config/settings.py`
- Environment variables loading
- LLM configuration (GPT5_MINI)
- Tool budget (MAX_TOOL_CALLS)
- MCP server configuration
- Allowed tools list

### `models/schemas.py`
- `Symptom`: Cluster symptom definition
- `SymptomList`: List of symptoms
- `RCATask`: Investigation task definition
- `RCATaskList`: List of RCA tasks
- `UpdateAgentData`: Agent step tracking
- `FinalReport`: Final diagnosis report

### `models/states.py`
- `TriageAgentState`: Triage workflow state
- `PlannerAgentState`: Planning workflow state
- `RcaAgentState`: RCA investigation state
- `SupervisorAgentState`: Supervision state
- `SreParentState`: Complete workflow state

### `agents/`
Each agent module contains:
- Data gathering functions
- Agent logic functions
- Graph building function
- Exported compiled graph

### `prompts/`
Prompt templates for each agent:
- System prompts (constants)
- ChatPromptTemplate instances
- Prompt formatting logic

### `tools/`
- `mcp_tools.py`: MCP client setup and tool filtering
- `rca_tools.py`: Custom RCA tools (submit_final_diagnosis)

### `utils/helpers.py`
Helper functions:
- `get_insights_str()`: Format insights
- `get_prev_steps_str()`: Format previous steps
- `count_tool_calls()`: Count tool usage
- `count_non_submission_tool_calls()`: Count investigation tools

## 🔧 Common Tasks

### Adding a New Agent

1. Create `agents/my_agent.py`:
```python
from langgraph.graph import START, END, StateGraph
from models import MyAgentState

def my_agent(state: MyAgentState):
    # Your logic
    return {"result": "value"}

def build_my_agent_graph():
    builder = StateGraph(MyAgentState)
    builder.add_node("my-agent", my_agent)
    builder.add_edge(START, "my-agent")
    builder.add_edge("my-agent", END)
    return builder.compile()

my_agent_graph = build_my_agent_graph()
```

2. Add state to `models/states.py`
3. Add prompts to `prompts/my_prompts.py`
4. Integrate into `graph.py`

### Debugging a Specific Agent

```python
# Test triage agent in isolation
from agents.triage_agent import triage_agent_graph

test_state = {
    "app_name": "Test App",
    "app_summary": "Test summary",
    # ... other required fields
}

result = await triage_agent_graph.ainvoke(test_state)
print(result["symptoms"])
```

### Modifying Prompt Behavior

```python
# Edit prompts/rca_prompts.py
RCA_AGENT_PROMPT = """
Your new instructions here...
Use {app_summary}, {investigation_goal}, etc.
"""

# Changes are automatically picked up by agents/rca_agent.py
```

## 📦 Dependencies

- `langchain-openai`: LLM integration
- `langgraph`: Agent orchestration
- `pydantic`: Data validation
- `langchain-mcp-adapters`: MCP tool integration
- Custom API modules from `../MCP-server/api/`

## 🐛 Troubleshooting

### Import Errors
```bash
# Ensure MCP-server path is correct in config/settings.py
# Check that you're running from the Studio/ directory
cd /home/vm-kubernetes/SRE-agent/Studio
python sre-agent.py
```

### Agent Not Working
1. Check the agent file in `agents/`
2. Verify state definition in `models/states.py`
3. Check prompts in `prompts/`
4. Enable debug logging

### Tool Errors
1. Check tool configuration in `config/settings.py`
2. Verify MCP server is running
3. Check tool permissions in `TOOLS_ALLOWED`