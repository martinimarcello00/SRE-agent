# sregym_runner

Harness that runs the SRE-Agent on [SREGym](https://github.com/SREGym/SREGym), next to
`experiments_runner/` (the AIOpsLab harness). The agent code is not changed.

| Path | Content |
| --- | --- |
| `agent_driver.py` | the real driver (verification step 5): runs the SRE-Agent graph and submits its diagnosis; registry entry `sre-agent` |
| `driver.py` | fake driver of verification steps 1-4 (no agent graph); its conductor calls and checks are reused by `agent_driver.py` |
| `agents.yaml` | agent registry passed to SREGym with `SREGYM_AGENT_REGISTRY`; replaces SREGym's own `agents.yaml` |
| `langsmith_setup.py` | LangSmith tracing on only if an API key exists (`configure_tracing`), trace name per attempt (`trace_name`) |
| `token_usage.py` | local token count of a run (`run_with_usage`, LangChain usage callback) and cost from a price list with source and date (`summarize_usage`) |
| `model_smoke.py` | live check of the agent's LLM client with another model (invoke, structured output, tool call): `python -m sregym_runner.model_smoke --model gpt-6.1-terra [--responses-api]` |
| `usage_selftest.py` | offline check of the token count on a toy LangGraph graph: `python -m sregym_runner.usage_selftest` |
| `submissions/` | hand-written diagnoses submitted by the fake driver (`--submit-file`) |

The driver must run as a module from `sre-agent/` (`python -m sregym_runner.driver`), so that
`sre-agent/` is on `sys.path` and the agent's modules can be imported.

Run (from the SREGym repo):

```bash
export SREGYM_AGENT_REGISTRY=<path to>/SRE-agent/sre-agent/sregym_runner/agents.yaml
uv run main.py --agent sre-agent-fake --problem network_policy_block --stages diagnosis \
  --internet-access open --judge-model gpt-5-mini
```

`agents.yaml` still contains absolute paths of the development laptop (prototype).

Metrics: the driver never calls `get_experiment_metrics` nor `export_json_results` of `launch_experiment.py`
(they wait for LangSmith and fail without a key). Token counts come from `token_usage.py`; LangSmith stats,
when tracing is on, are fetched after the run by a separate script (project doc `driver-sregym.md`, [7bis]).
