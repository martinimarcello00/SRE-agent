# sregym_runner

Harness that runs the SRE-Agent on [SREGym](https://github.com/SREGym/SREGym), next to
`experiments_runner/` (the AIOpsLab harness). The agent code is not changed.

| Path | Content |
| --- | --- |
| `driver.py` | process launched by SREGym's conductor for each attempt (currently the fake driver of verification steps 1-2) |
| `agents.yaml` | agent registry passed to SREGym with `SREGYM_AGENT_REGISTRY`; replaces SREGym's own `agents.yaml` |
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
