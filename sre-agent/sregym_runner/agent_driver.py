"""Real SRE-Agent driver for SREGym (verification step 5; project doc `driver-sregym.md`, §5bis).

Launched by SREGym's conductor once per attempt, from sre-agent/ as a module:
    python -m sregym_runner.agent_driver --agent-config experiments_runner/agent-configurations/plain-react-p2-b7.json

Sequence (§5bis), synchronous until the import of the graph:
  1. LangSmith tracing switch (S1), /status, /get_app, per-app table (exit 8);
  2. tunnels and checks 3.1/3.2 (exit 2, 6), environment ([3f]), Datagraph (exit 7);
  3. `import config` -> D8 -> configuration overrides -> effective values in the log;
  4. OpenAI key pair (exit 10);
  5. `from launch_experiment import run_sre_agent` (outside any event loop: tools/mcp_tools.py runs
     asyncio.run at import);
  6. the graph, inside the local token count, with an internal deadline and a SIGTERM handler;
  7-9. report -> text (§5 [6]), JSON and submission.txt saved BEFORE /submit, one submission;
  10. finally: tunnels closed, logs flushed, os._exit.

The agent's code is used as it is. The fake driver of verification steps 1-4 stays in driver.py; its
conductor calls and checks are reused from there.
"""

import argparse
import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import signal
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sregym_runner import driver as common
from sregym_runner.app_table import AppInfo, lookup
from sregym_runner.datagraph_setup import load_datagraph
from sregym_runner.port_forward import PortForward
from sregym_runner.telemetry_check import JAEGER, OBSERVE_NAMESPACE, PROMETHEUS

# Exit codes 0-9: see driver.py (shared meaning). New ones for the real driver (§5bis):
EXIT_OK = common.EXIT_OK
EXIT_OPENAI_KEYS = 10  # no OpenAI key usable (select_openai_key() returned False, or no key at all)
EXIT_GRAPH_EXCEPTION = 11  # the graph raised, or ended without a final report
EXIT_GRAPH_TIMEOUT = 12  # internal deadline reached (D10)
EXIT_SIGTERM = 13  # SREGym's agent timeout: SIGTERM received while the graph was running
EXIT_DRIVER_ERROR = 14  # unexpected error in the driver itself (a bug: see the traceback in driver.log)

RESULT_FILE = "sre_agent_result.json"
SUBMISSION_FILE = "submission.txt"
LOG_FILE = "driver.log"

# D4 (§5 [6]), fixed on 12 Dec 2026 before any run of the graph. Bump the version if the format changes.
SUBMISSION_FORMAT = "D4-v1 (2026-12-12): Root cause / Faulty component(s) / Evidence"
DEFAULT_DEADLINE_MARGIN_S = 120.0  # D10


# ---------------------------------------------------------------- logging

_log_file = None


def log(msg: str) -> None:
    """Driver log: stdout (the conductor's terminal) and AGENT_LOGS_DIR/driver.log.

    Only the driver's own lines go to the file, never the agent's output: the attempt's files must not
    contain the problem id (trap 11), and the driver controls what it writes.
    """
    line = f"{common.TAG} {msg}"
    print(line)
    if _log_file is not None:
        _log_file.write(f"{dt.datetime.now().isoformat(timespec='seconds')} {line}\n")
        _log_file.flush()


# The conductor and check helpers of driver.py log through their module's `log`: route them here too.
common.log = log


# ---------------------------------------------------------------- data


@dataclass
class GraphOutcome:
    status: str  # completed | timeout | sigterm | exception
    result: dict | None = None
    execution_time_s: float | None = None  # as measured by run_sre_agent (completed runs only)
    wall_time_s: float = 0.0
    usage_by_model: dict = field(default_factory=dict)
    error: dict | None = None


def _jsonable(obj: Any) -> Any:
    """json.dumps default: Pydantic models (Symptom, RCATask, messages) with model_dump, the rest as text."""
    if hasattr(obj, "model_dump"):
        try:
            return obj.model_dump(mode="json")
        except Exception:
            return obj.model_dump()
    if isinstance(obj, (set, tuple)):
        return list(obj)
    return str(obj)


def submission_text(report: dict) -> str:
    """§5 [6]: the only string the judge sees. Same three fields for every problem and every report kind."""
    localization = [c for c in (report.get("localization") or []) if str(c).strip()]
    return (
        f"Root cause: {report.get('root_cause', '')}\n"
        f"Faulty component(s): {', '.join(map(str, localization)) if localization else 'none identified'}\n"
        f"Evidence: {report.get('evidence_summary', '')}"
    )


def write_json(path: Path, record: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False, default=_jsonable), encoding="utf-8")
    tmp.replace(path)  # atomic: a SIGKILL never leaves half a JSON


# ---------------------------------------------------------------- steps


def load_agent_config(path: str) -> dict:
    """The configuration JSON (D3). Read before talking to the conductor: a wrong path fails fast."""
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"agent configuration not found: {p.resolve()}")
    cfg = json.loads(p.read_text(encoding="utf-8"))
    for key in ("id", "name", "prompts_config"):
        if key not in cfg:
            raise ValueError(f"agent configuration {p} has no {key!r}")
    cfg["_file"] = str(p)
    return cfg


def open_tunnels(stack: contextlib.ExitStack, logs_dir: Path) -> tuple[str, str]:
    """Prometheus and Jaeger tunnels with the admin kubeconfig (D7), closed by the stack in `finally`."""
    if not Path(common.ADMIN_KUBECONFIG).is_file():
        raise RuntimeError(f"admin kubeconfig not found: {common.ADMIN_KUBECONFIG} (set SREGYM_RUNNER_ADMIN_KUBECONFIG)")
    shared = {"namespace": OBSERVE_NAMESPACE, "kubeconfig": common.ADMIN_KUBECONFIG, "log": log, "log_dir": logs_dir}
    prom = stack.enter_context(PortForward(name="prometheus", **PROMETHEUS, **shared))
    jaeger = stack.enter_context(PortForward(name="jaeger", **JAEGER, **shared))
    return prom.url, jaeger.url


def override_agent_model(settings: Any, model: str | None, responses_api: bool, reasoning_effort: str | None = None) -> dict:
    """Model of the agent's LLM client (decided by Sna on 12 Dec 2026: gpt-5-mini was shut down on 11 Dec).

    Every agent uses the single client `GPT5_MINI` of config/settings.py, directly or through bind_tools /
    with_structured_output, which keep a reference to the same object: changing its attributes here
    changes the model for the whole graph without touching Marcello's code (same pattern as D8).
    `responses_api`: some newer models need OpenAI's Responses API for tool calling.
    `reasoning_effort`: sent explicitly (none/low/medium/high/...); None keeps the model's own default,
    which differs between models (e.g. none for gpt-5.4-mini, medium for gpt-6.1-terra).
    """
    llm = settings.GPT5_MINI
    info = {
        "code_default": llm.model_name,
        "used": llm.model_name,
        "responses_api": bool(getattr(llm, "use_responses_api", False)),
        "reasoning_effort": getattr(llm, "reasoning_effort", None),
    }
    if model:
        llm.model_name = model
        info["used"] = model
    if responses_api:
        llm.use_responses_api = True
        info["responses_api"] = True
    if reasoning_effort:
        llm.reasoning_effort = reasoning_effort
        info["reasoning_effort"] = reasoning_effort
    return info


def select_key(settings: Any) -> tuple[bool, str]:
    """Step 4 of §5bis, with Sna's decision of 12 Dec 2026 for a .env without admin keys.

    select_openai_key() only considers pairs with both the API key and the admin key (it reads today's
    gpt-5-mini usage with the admin key). Without any admin key it always returns False: in that case the
    daily-limit check and the key rotation are skipped and OPENAI_API_KEY is used as it is.
    Returns (usable, description for the log and the JSON). Never the keys themselves.
    """
    complete = [name for name, key, admin, _ in settings.OPENAI_KEY_CHAIN if key and admin]
    if not complete:
        if not os.environ.get("OPENAI_API_KEY"):
            return False, "no OpenAI key at all"
        return True, "OPENAI_API_KEY (no admin key: daily-limit check and key rotation skipped)"
    if not settings.select_openai_key():
        return False, f"select_openai_key() = False: every complete pair is over its daily limit ({complete})"
    name = settings.OPENAI_KEY_CHAIN[settings._active_key_index][0]
    return True, f"{name} (selected by select_openai_key, under its daily gpt-5-mini limit)"


async def run_graph(run_sre_agent: Any, params: dict, timeout_s: float) -> GraphOutcome:
    """Step 6: the graph inside the token count, with the internal deadline and the SIGTERM handler."""
    from sregym_runner.token_usage import run_with_usage

    loop = asyncio.get_running_loop()
    sink: dict = {}
    task = asyncio.create_task(run_with_usage(run_sre_agent, _usage_sink=sink, **params))
    sigterm_at: list[float] = []

    def on_sigterm() -> None:
        # Runs only when the event loop gets control back: a sync .invoke() inside an async node (the RCA
        # workers) delays it until that LLM call returns (doc §5bis, diario §7.26).
        sigterm_at.append(time.monotonic())
        log("SIGTERM received: cancelling the graph to save the results")
        task.cancel()

    loop.add_signal_handler(signal.SIGTERM, on_sigterm)
    started = time.monotonic()
    outcome = GraphOutcome(status="exception")
    try:
        (result, exec_time), usage = await asyncio.wait_for(task, timeout=timeout_s)
        outcome = GraphOutcome(status="completed", result=result, execution_time_s=exec_time, usage_by_model=usage)
    except TimeoutError:
        outcome = GraphOutcome(status="timeout")
    except asyncio.CancelledError:
        if not sigterm_at:
            raise
        outcome = GraphOutcome(status="sigterm")
    except Exception as e:
        outcome = GraphOutcome(
            status="exception",
            error={"type": type(e).__name__, "message": str(e)[:2000], "traceback": traceback.format_exc()[-6000:]},
        )
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
    outcome.wall_time_s = time.monotonic() - started
    if not outcome.usage_by_model and "handler" in sink:
        outcome.usage_by_model = dict(sink["handler"].usage_metadata)  # tokens spent before the interruption
    if sigterm_at:
        outcome.error = {**(outcome.error or {}), "sigterm_to_cancel_s": round(time.monotonic() - sigterm_at[0], 1)}
    return outcome


# ---------------------------------------------------------------- main flow


def run(args: argparse.Namespace, stack: contextlib.ExitStack, logs_dir: Path, record: dict) -> int:
    log("starting (real driver, step 5)")
    common.print_environment()

    from sregym_runner.langsmith_setup import configure_tracing, trace_name

    tracing = configure_tracing(log)
    record["langsmith_tracing"] = tracing.enabled
    record["langsmith_project"] = tracing.project

    try:
        cfg = load_agent_config(args.agent_config)
    except ValueError as e:
        log(f"ERROR: {e}")
        return common.EXIT_BAD_INPUT
    architecture = cfg.get("architecture") or "multi_agent"
    record["configuration"] = {"id": cfg["id"], "name": cfg["name"], "architecture": architecture, "file": cfg["_file"]}
    log(f"agent configuration: {cfg['id']} - {cfg['name']} ({cfg['_file']}), architecture {architecture}")

    # 1. Conductor and per-app table.
    base = common.base_url()
    try:
        status = common.wait_for_diagnosis(base)
    except RuntimeError as e:
        log(f"ERROR: {e}")
        return common.EXIT_CONDUCTOR
    status_at = time.monotonic()
    remaining = status.get("agent_remaining_seconds")
    log(f"/status -> {json.dumps(status)}")
    try:
        app = common.get_app(base)
    except Exception as e:
        log(f"ERROR: /get_app does not answer: {e}")
        return common.EXIT_CONDUCTOR
    log(f"/get_app -> app_name={app.get('app_name')!r}, namespace={app.get('namespace')!r}")
    namespace = app["namespace"]
    app_info: AppInfo | None = lookup(namespace)
    if app_info is None:
        log(f"ERROR: namespace {namespace!r} is not in the per-app table (sregym_runner/app_table.py)")
        return common.EXIT_UNKNOWN_APP
    record["app"] = {
        "sregym_app_name": app.get("app_name"),
        "namespace": namespace,
        "agent_app_name": app_info.app_name,
        "app_summary_source": f"experiments_runner/fault-scenarios/{app_info.app_summary_source} (D2: Marcello's text)",
        "trace_service_starting_point": app_info.trace_service_starting_point,
        "datagraph_file": app_info.datagraph_file,
    }
    log(f"per-app table: {app_info}")

    # 2. Tunnels, checks 3.1/3.2 (they also set the environment of [3f]), Datagraph.
    try:
        prometheus_url, jaeger_url = open_tunnels(stack, logs_dir)
    except RuntimeError as e:
        log(f"ERROR: {e}")
        return common.EXIT_TELEMETRY
    rc = common._run_checks(prometheus_url, jaeger_url, namespace, app_info)
    if rc != EXIT_OK:
        return rc
    if not load_datagraph(app_info, namespace, common.MCP_SERVER_DIR, log):
        return common.EXIT_DATAGRAPH
    if os.environ.pop("JAEGER_START_US", None) is not None:  # D5: not set (Hotel Reservation, Social Network)
        log("JAEGER_START_US removed from the environment (D5: not set)")

    # 3. Agent config, D8, configuration overrides.
    import config
    from config import settings
    from sregym_runner.visibility_check import apply_kubeconfig_fix

    if not apply_kubeconfig_fix(config.MCP_CONFIG, log):
        return common.EXIT_VISIBILITY
    for name, conn in config.MCP_CONFIG.items():
        conn.get("env", {}).pop("JAEGER_START_US", None)
    record["agent_model"] = model_info = override_agent_model(settings, args.agent_model, args.responses_api, args.reasoning_effort)
    log(f"agent model: {model_info}")
    config.apply_config_overrides(cfg)
    effective = {
        "MAX_TOOL_CALLS": settings.MAX_TOOL_CALLS,
        "RCA_TASKS_PER_ITERATION": settings.RCA_TASKS_PER_ITERATION,
        "TRIAGE_MAX_TOOL_CALLS": settings.TRIAGE_MAX_TOOL_CALLS,
    }
    record["configuration"]["effective"] = effective
    log(f"effective configuration (trap 17): {effective}, architecture={architecture}")

    # 4. OpenAI key.
    usable, key_info = select_key(settings)
    record["openai_key"] = key_info
    log(f"OpenAI key: {key_info}")
    if not usable:
        return EXIT_OPENAI_KEYS

    # 5. The graph's modules (asyncio.run inside tools/mcp_tools.py: no loop must be running here).
    # Check 3.2 configured the root logger first (WARNING), so launch_experiment's basicConfig(INFO) is a
    # no-op: restore the agent's INFO level, as under Marcello's harness.
    logging.getLogger().setLevel(logging.INFO)
    t0 = time.monotonic()
    from launch_experiment import run_sre_agent

    log(f"graph imported in {time.monotonic() - t0:.1f} s")

    # 6. Run, with the internal deadline (D10).
    artifact_id = os.environ.get("SREGYM_ARTIFACT_ID")
    record["trace_name"] = name = trace_name(cfg["id"], app_info.app_name, artifact_id)
    params = {
        "app_name": app_info.app_name,
        "fault_name": artifact_id,  # the fault is unknown to the driver, on purpose
        "app_summary": app_info.app_summary,
        "target_namespace": namespace,
        "trace_service_starting_point": app_info.trace_service_starting_point,
        "trace_name": name,
        "agent_configuration_name": f"{cfg['id']} - {cfg['name']}",
        "agent_id": cfg["id"],
        "prompts_config": cfg["prompts_config"],
        "architecture": cfg.get("architecture"),
    }
    elapsed = time.monotonic() - status_at
    if not isinstance(remaining, (int, float)):
        log(f"ERROR: /status gave no agent_remaining_seconds ({remaining!r}): cannot set the deadline")
        return common.EXIT_CONDUCTOR
    deadline_s = remaining - elapsed - args.deadline_margin
    record["deadline"] = {
        "agent_remaining_seconds_at_status": remaining,
        "elapsed_since_status_s": round(elapsed, 1),
        "margin_s": args.deadline_margin,
        "graph_timeout_s": round(deadline_s, 1),
    }
    log(f"graph deadline: {remaining:.0f} s left at /status - {elapsed:.0f} s elapsed - {args.deadline_margin:.0f} s margin = {deadline_s:.0f} s")
    if deadline_s <= 0:
        log("ERROR: no time left for the graph")
        record["outcome"] = "timeout"
        write_json(logs_dir / RESULT_FILE, record)
        return EXIT_GRAPH_TIMEOUT

    # A loop of our own, never closed: asyncio.run would wait (up to 300 s) for the default executor's
    # threads, which may still be inside a sync LLM call after a timeout or SIGTERM. os._exit ends them.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    log("graph started")
    outcome = loop.run_until_complete(run_graph(run_sre_agent, params, deadline_s))
    log(f"graph finished: {outcome.status} after {outcome.wall_time_s:.1f} s")

    # 7-8. Record, saved before any submission.
    from sregym_runner.token_usage import summarize_usage

    record["outcome"] = outcome.status
    record["execution_time_s"] = outcome.execution_time_s
    record["graph_wall_time_s"] = round(outcome.wall_time_s, 1)
    record["token_usage"] = summarize_usage(outcome.usage_by_model)
    record["error"] = outcome.error
    log(f"tokens (local count): {record['token_usage']['total']}")
    result = outcome.result or {}
    for key in ("final_report", "symptoms", "rca_tasks", "rca_analyses_list"):
        record[key] = result.get(key)

    if outcome.status == "timeout":
        write_json(logs_dir / RESULT_FILE, record)
        log("internal deadline reached: no submission")
        return EXIT_GRAPH_TIMEOUT
    if outcome.status == "sigterm":
        write_json(logs_dir / RESULT_FILE, record)
        log("stopped by SIGTERM: no submission")
        return EXIT_SIGTERM
    if outcome.status == "exception":
        write_json(logs_dir / RESULT_FILE, record)
        log(f"ERROR: the graph raised {outcome.error['type']}: {outcome.error['message'][:300]}")
        return EXIT_GRAPH_EXCEPTION
    report = result.get("final_report") or {}
    if not report.get("root_cause"):
        record["outcome"] = "no_report"
        write_json(logs_dir / RESULT_FILE, record)
        log("ERROR: the graph ended without a final report: no submission")
        return EXIT_GRAPH_EXCEPTION

    text = submission_text(report)
    record["submission"] = {"format": SUBMISSION_FORMAT, "text": text, "response": None}
    (logs_dir / SUBMISSION_FILE).write_text(text + "\n", encoding="utf-8")
    write_json(logs_dir / RESULT_FILE, record)
    log(f"saved {RESULT_FILE} and {SUBMISSION_FILE}; submitting:")
    print(text)

    # 9. One submission, never retried.
    try:
        resp = common.submit(base, text)
        record["submission"]["response"] = {"status_code": resp.status_code, "body": resp.text[:2000]}
    except Exception as e:
        record["submission"]["response"] = {"error": f"{type(e).__name__}: {e}"}
        write_json(logs_dir / RESULT_FILE, record)
        log(f"ERROR: /submit failed: {e}")
        return common.EXIT_SUBMIT_REJECTED
    write_json(logs_dir / RESULT_FILE, record)
    log(f"/submit -> {resp.status_code}: {resp.text[:300]}")
    return EXIT_OK if resp.ok else common.EXIT_SUBMIT_REJECTED


def main() -> None:
    global _log_file
    parser = argparse.ArgumentParser(description="SRE-Agent driver for SREGym (step 5)")
    parser.add_argument("--agent-config", required=True, help="agent configuration JSON (D3), relative to sre-agent/")
    parser.add_argument(
        "--deadline-margin",
        type=float,
        default=DEFAULT_DEADLINE_MARGIN_S,
        help="seconds kept free before SREGym's agent timeout (D10). Default 120; other values only for tests",
    )
    parser.add_argument(
        "--agent-model",
        default=None,
        help="model of the agent's LLM client (GPT5_MINI), e.g. gpt-6.1-terra; default: the one in the agent's code",
    )
    parser.add_argument("--responses-api", action="store_true", help="use OpenAI's Responses API for the agent's LLM client")
    parser.add_argument("--reasoning-effort", default=None, help="reasoning effort for the agent's LLM client (default: the model's)")
    args = parser.parse_args()

    logs_dir = Path(os.environ.get("AGENT_LOGS_DIR") or "/tmp/sregym-driver")
    logs_dir.mkdir(parents=True, exist_ok=True)
    _log_file = open(logs_dir / LOG_FILE, "a", encoding="utf-8")
    record: dict = {
        "artifact_id": os.environ.get("SREGYM_ARTIFACT_ID"),  # never the problem id (trap 11)
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "stats": {},  # LangSmith stats: filled after the run by a separate script ([7bis], point 5)
    }
    code = EXIT_DRIVER_ERROR
    stack = contextlib.ExitStack()
    try:
        code = run(args, stack, logs_dir, record)
    except BaseException:
        log(f"ERROR: unexpected driver error:\n{traceback.format_exc()}")
        record["driver_error"] = traceback.format_exc()[-6000:]
        with contextlib.suppress(Exception):
            write_json(logs_dir / RESULT_FILE, record)
        code = EXIT_DRIVER_ERROR
    finally:
        with contextlib.suppress(Exception):
            stack.close()  # tunnels
        # Every attempt leaves a JSON, also when it stopped before the graph (setup failures, codes 1-10).
        record["exit_code"] = code
        record.setdefault("outcome", "setup_failed")
        with contextlib.suppress(Exception):
            write_json(logs_dir / RESULT_FILE, record)
        log(f"exiting with code {code}")
        sys.stdout.flush()
        sys.stderr.flush()
        if _log_file is not None:
            _log_file.close()
        # Threads still inside a sync LLM call must not keep the process alive.
        os._exit(code)


if __name__ == "__main__":
    main()
