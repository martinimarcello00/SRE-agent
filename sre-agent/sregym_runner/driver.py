"""Fake SRE-Agent driver for SREGym.

Verification steps of the project doc `driver-sregym.md`, section 9, without running the agent graph:
  - step 1: prints the interpreter, the working directory and the variables received from the conductor;
    waits for the "diagnosis" stage (GET /status) and reads the app info (GET /get_app);
  - step 2: submits ONLY when asked, with --submit "TEXT" or --submit-file PATH;
    otherwise exits without submitting;
  - step 3 (--telemetry-check): opens kubectl port-forward tunnels to Prometheus and Jaeger, checks them
    with direct HTTP queries (3.1), sets the variables the agent reads and queries the same backends
    through the agent's own code (3.2). --hold keeps the tunnels open for manual checks;
  - step 3bis (--datagraph-check, implies --telemetry-check): reloads Neo4j with the app's map and
    checks it (the app comes from the per-app table, keyed by the namespace of /get_app);
  - step 4 (--visibility-check, implies --datagraph-check): imports the agent's config, applies D8
    (KUBECONFIG to the MCP servers, option B; --no-kubeconfig-fix skips it for the negative control),
    imports the tools and checks through them, server by server, whether objects hidden by the proxy are visible.

Imports SRE-Agent code only in step 3.2, after setting the environment: steps 1 and 2 must run even if
the agent's environment is broken.

Run from sre-agent/ as a module, so that sre-agent/ is on sys.path:
    python -m sregym_runner.driver [--submit TEXT | --submit-file PATH]
"""

import argparse
import contextlib
import json
import os
import sys
import time
from pathlib import Path

import requests

from sregym_runner.app_table import AppInfo, lookup
from sregym_runner.datagraph_setup import load_datagraph
from sregym_runner.port_forward import PortForward
from sregym_runner.visibility_check import check_visibility
from sregym_runner.telemetry_check import (
    JAEGER,
    OBSERVE_NAMESPACE,
    PROMETHEUS,
    check_agent_code,
    check_direct,
)

# The conductor reads our stdout through a pipe (agent_launcher.py, ensure_started + _pipe_logs).
# On a pipe Python block-buffers its output: without this line every print would show up at once,
# only when the process exits. With line buffering each line reaches the conductor's terminal immediately.
sys.stdout.reconfigure(line_buffering=True)

TAG = "[sre-agent-driver]"

EXIT_OK = 0  # submission accepted
EXIT_CONDUCTOR = 1  # conductor unreachable, or not in the expected stage
EXIT_TELEMETRY = 2  # step 3.1: tunnels not ready or telemetry backends not answering
EXIT_BAD_INPUT = 3  # submission file missing or empty
EXIT_NO_SUBMISSION = 4  # exited without submitting (intended in step 1); same code as mini_sre
EXIT_SUBMIT_REJECTED = 5  # /submit returned an error (409, 503, ...)
EXIT_AGENT_CONFIG = 6  # step 3.2: the agent's code reads wrong URLs or cannot reach the backends
EXIT_DATAGRAPH = 7  # step 3bis: Neo4j unreachable, graph empty or without the app's entry service
EXIT_UNKNOWN_APP = 8  # the namespace of /get_app is not in the per-app table
EXIT_VISIBILITY = 9  # step 4: hidden objects visible with D8, not visible without it, or a server not judgeable

# Neo4j runs in a container on the host (doc, trap 19). Set explicitly: otherwise ConfigManager takes it
# from the .env (trap 15). NEO4J_USER and NEO4J_PASSWORD stay in the .env: they are secrets.
NEO4J_URI = "bolt://127.0.0.1:7687"

# sre-agent/ is the working directory (kickoff_workdir); MCP-server/ sits next to it in the repo.
MCP_SERVER_DIR = Path(__file__).resolve().parent.parent.parent / "MCP-server"
# Admin kubeconfig for the tunnels (D7). Not KUBECONFIG: that is SREGym's filtered one.
ADMIN_KUBECONFIG = os.environ.get("SREGYM_RUNNER_ADMIN_KUBECONFIG", str(Path.home() / ".kube" / "config"))

# Stages after which waiting for "diagnosis" is pointless.
TERMINAL_STAGES = {"tearing_down", "done", "aborted"}

# Variables printed in full (no secrets).
ENV_VARS = [
    "KUBECONFIG",
    "AGENT_LOGS_DIR",
    "SREGYM_ARTIFACT_ID",
    "SREGYM_PROBLEM_ID",  # must be unset: SREGym removes it on purpose
    "AGENT_MODEL_ID",
    "API_HOSTNAME",
    "API_PORT",
    "VIRTUAL_ENV",  # which venv is "active" in the environment inherited from `uv run`
]
# Variables whose presence only is printed (they are secrets).
SECRET_VARS = ["OPENAI_API_KEY", "GOOGLE_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"]


def log(msg: str) -> None:
    print(f"{TAG} {msg}")


def base_url() -> str:
    host = os.getenv("API_HOSTNAME", "localhost")
    port = os.getenv("API_PORT", "8000")
    return f"http://{host}:{port}"


# ---------------------------------------------------------------- environment


def print_environment() -> None:
    log(f"sys.executable = {sys.executable}")
    log(f"python         = {sys.version.split()[0]}")
    log(f"cwd            = {os.getcwd()}")
    for name in ENV_VARS:
        log(f"{name} = {os.getenv(name)}")
    for name in SECRET_VARS:
        log(f"{name} set = {bool(os.getenv(name))}")
    print_kubeconfig_servers(os.getenv("KUBECONFIG"))


def print_kubeconfig_servers(path: str | None) -> None:
    """Print the kubeconfig's `server:` lines: with SREGym's proxy we expect port 16443."""
    if not path:
        log("KUBECONFIG is not set")
        return
    p = Path(path)
    if not p.is_file():
        log(f"KUBECONFIG points to a missing file: {path}")
        return
    servers = [line.strip() for line in p.read_text().splitlines() if line.strip().startswith("server:")]
    log(f"kubeconfig server = {servers}")


# ---------------------------------------------------------------- conductor


def get_status(base: str) -> dict | None:
    """Return /status, or None if the conductor does not answer (or answers 400: no problem started)."""
    try:
        resp = requests.get(f"{base}/status", timeout=10)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        log(f"/status unavailable: {e}")
        return None


def wait_for_diagnosis(base: str, timeout_s: float = 300, poll_s: float = 2) -> dict:
    """Poll /status until the stage is "diagnosis". Raise RuntimeError on a terminal stage or on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status = get_status(base)
        stage = status.get("stage") if status else None
        if stage == "diagnosis":
            return status
        if stage in TERMINAL_STAGES:
            raise RuntimeError(f"the conductor is already in stage {stage!r}")
        time.sleep(poll_s)
    raise RuntimeError(f"stage 'diagnosis' not reached within {timeout_s:.0f} s")


def get_app(base: str, retries: int = 6, backoff_s: float = 5) -> dict:
    """GET /get_app with a few retries, like get_app_info in clients/mini_sre/driver.py."""
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(f"{base}/get_app", timeout=10)
            resp.raise_for_status()
            return resp.json()
        except Exception as e:
            if attempt == retries:
                raise
            log(f"/get_app attempt {attempt}/{retries} failed: {e}")
            time.sleep(backoff_s)
    raise AssertionError("unreachable")


# ---------------------------------------------------------------- step 3: telemetry


def telemetry_check(
    app: dict,
    app_info: AppInfo,
    prometheus_service: str,
    hold_s: float,
    datagraph: bool,
    visibility: bool = False,
    kubeconfig_fix: bool = True,
) -> int:
    """Step 3: tunnels, direct queries (3.1), environment, queries through the agent's code (3.2);
    with `datagraph`, step 3bis on top (Neo4j reload and check); with `visibility`, step 4 on top
    (D8 unless `kubeconfig_fix` is False, then the namespaces seen by the MCP servers).

    The tunnels are closed when this function returns, whatever happens (ExitStack + `with`).
    """
    namespace = app["namespace"]
    if not Path(ADMIN_KUBECONFIG).is_file():
        log(f"ERROR: admin kubeconfig not found: {ADMIN_KUBECONFIG} (set SREGYM_RUNNER_ADMIN_KUBECONFIG)")
        return EXIT_TELEMETRY
    log(f"admin kubeconfig for the tunnels = {ADMIN_KUBECONFIG}")
    print_kubeconfig_servers(ADMIN_KUBECONFIG)

    logs_dir = Path(os.environ.get("AGENT_LOGS_DIR") or "/tmp/sregym-driver")
    logs_dir.mkdir(parents=True, exist_ok=True)
    common = {"namespace": OBSERVE_NAMESPACE, "kubeconfig": ADMIN_KUBECONFIG, "log": log, "log_dir": logs_dir}

    with contextlib.ExitStack() as stack:
        try:
            prom = stack.enter_context(
                PortForward(name="prometheus", **{**PROMETHEUS, "service": prometheus_service}, **common)
            )
            jaeger = stack.enter_context(PortForward(name="jaeger", **JAEGER, **common))
        except RuntimeError as e:
            log(f"ERROR: {e}")
            return EXIT_TELEMETRY

        rc = _run_checks(prom.url, jaeger.url, namespace, app_info)
        if rc == EXIT_OK and datagraph:
            if load_datagraph(app_info, namespace, MCP_SERVER_DIR, log):
                log("step 3bis ok")
            else:
                log("ERROR: step 3bis failed")
                rc = EXIT_DATAGRAPH
        if rc == EXIT_OK and visibility:
            if check_visibility(namespace, app_info.load_generator_pod_prefix, kubeconfig_fix, log):
                log("step 4 ok")
            else:
                log("ERROR: step 4 failed")
                rc = EXIT_VISIBILITY

        # The hold also follows a failed check: that is when the open tunnels are most useful by hand.
        if hold_s > 0:
            log(f"holding the tunnels for {hold_s:.0f} s: prometheus {prom.url}, jaeger {jaeger.url}")
            time.sleep(hold_s)
    return rc


def _run_checks(prometheus_url: str, jaeger_url: str, namespace: str, app_info: AppInfo) -> int:
    """Steps 3.1 and 3.2 on open tunnels. Return EXIT_OK or the code of the step that failed."""
    if not check_direct(prometheus_url, jaeger_url, namespace, log):
        log("ERROR: step 3.1 failed")
        return EXIT_TELEMETRY
    log("step 3.1 ok")

    # Every variable the agent reads is set explicitly, before any import of agent code (passo [4]).
    expected = {
        "target_namespace": namespace,
        "prometheus_url": prometheus_url,
        "jaeger_url": jaeger_url,
        "neo4j_uri": NEO4J_URI,
        "trace_service_starting_point": app_info.trace_service_starting_point,
    }
    env = {
        "TARGET_NAMESPACE": namespace,
        "PROMETHEUS_SERVER_URL": prometheus_url,
        "JAEGER_URL": jaeger_url,
        "NEO4J_URI": NEO4J_URI,
        # The Triage reads the entry service from the graph state (run_sre_agent's parameter); the
        # variable is set anyway because get_mcp_config passes it to the MCP servers.
        "TRACE_SERVICE_STARTING_POINT": app_info.trace_service_starting_point,
    }
    env_before = set(os.environ)
    os.environ.update(env)
    log("set " + " ".join(f"{k}={v}" for k, v in env.items()))

    if not check_agent_code(expected, env_before, MCP_SERVER_DIR, log):
        log("ERROR: step 3.2 failed")
        return EXIT_AGENT_CONFIG
    log("step 3.2 ok")
    return EXIT_OK


def read_submission_file(path: str) -> str:
    """Read the diagnosis to submit. Relative paths resolve against the working directory (kickoff_workdir).

    Raise ValueError if the file is missing or empty: submitting an empty diagnosis would waste the attempt.
    """
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"submission file not found: {p.resolve()}")
    text = p.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"submission file is empty: {p.resolve()}")
    return text


def submit(base: str, solution: str) -> requests.Response:
    # The server waits up to 300 s for the requested stage to open (conductor_api.py,
    # _SUBMISSION_WAIT_SECONDS): the client timeout must be above that.
    return requests.post(
        f"{base}/submit",
        json={"stage": "diagnosis", "solution": solution},
        timeout=330,
    )


# ---------------------------------------------------------------- main


def main() -> int:
    parser = argparse.ArgumentParser(description="Fake SRE-Agent driver for SREGym")
    # At most one of the two: without either, the driver does not submit (step 1).
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--submit", metavar="TEXT", default=None, help="submit TEXT as the diagnosis")
    source.add_argument(
        "--submit-file",
        metavar="PATH",
        default=None,
        help="submit the content of PATH as the diagnosis (relative to the working directory). "
        "Preferred in the agent registry: the text never goes through the shell.",
    )
    parser.add_argument(
        "--telemetry-check",
        action="store_true",
        help="step 3: open the Prometheus and Jaeger tunnels and check them (3.1 direct, 3.2 via the agent's code)",
    )
    parser.add_argument(
        "--datagraph-check",
        action="store_true",
        help="step 3bis (implies --telemetry-check): reload Neo4j with the app's map and check it",
    )
    parser.add_argument(
        "--visibility-check",
        action="store_true",
        help="step 4 (implies --datagraph-check): apply D8 and check which hidden objects the MCP servers can see",
    )
    parser.add_argument(
        "--no-kubeconfig-fix",
        action="store_true",
        help="with --visibility-check: do NOT apply D8 (negative control of step 4 only, never for real runs)",
    )
    parser.add_argument(
        "--hold",
        metavar="SECONDS",
        type=float,
        default=0,
        help="with --telemetry-check: keep the tunnels open this long before closing them (manual checks)",
    )
    parser.add_argument(
        "--prometheus-service",
        default=PROMETHEUS["service"],
        help="Service name for the Prometheus tunnel (a wrong one gives the negative test of step 3)",
    )
    args = parser.parse_args()

    started = time.monotonic()
    log("starting")
    print_environment()

    # S1 ([7bis], point 1): decide LangSmith tracing before anything can import the agent's config.
    # Imported here, not at the top: the fake driver of step 1 must start even with a broken agent env.
    from sregym_runner.langsmith_setup import configure_tracing

    configure_tracing(log)

    # Read the file before talking to the conductor, so a wrong path fails fast and visibly.
    solution = args.submit
    if args.submit_file is not None:
        try:
            solution = read_submission_file(args.submit_file)
        except ValueError as e:
            log(f"ERROR: {e}")
            return EXIT_BAD_INPUT
        log(f"submission loaded from {args.submit_file} ({len(solution)} chars)")

    base = base_url()
    log(f"conductor = {base}")

    try:
        status = wait_for_diagnosis(base)
    except RuntimeError as e:
        log(f"ERROR: {e}")
        return EXIT_CONDUCTOR
    log(f"/status -> {json.dumps(status)}")
    remaining = status.get("agent_remaining_seconds")
    if isinstance(remaining, (int, float)):
        log(f"agent time left ~ {remaining:.0f} s (driver started {time.monotonic() - started:.1f} s ago)")

    try:
        app = get_app(base)
    except Exception as e:
        log(f"ERROR: /get_app does not answer: {e}")
        return EXIT_CONDUCTOR
    log("/get_app ->")
    print(json.dumps(app, indent=2, ensure_ascii=False))

    if args.visibility_check:
        args.datagraph_check = True
    if args.telemetry_check or args.datagraph_check:
        app_info = lookup(app["namespace"])
        if app_info is None:
            log(f"ERROR: namespace {app['namespace']!r} is not in the per-app table (sregym_runner/app_table.py)")
            return EXIT_UNKNOWN_APP
        log(f"per-app table: {app_info}")
        rc = telemetry_check(
            app,
            app_info,
            args.prometheus_service,
            args.hold,
            args.datagraph_check,
            visibility=args.visibility_check,
            kubeconfig_fix=not args.no_kubeconfig_fix,
        )
        if rc != EXIT_OK:
            log(f"checks failed: exiting with code {rc}, without submitting")
            return rc

    if solution is None:
        log("no submission (step 1): exiting. The conductor will record the attempt as incomplete.")
        return EXIT_NO_SUBMISSION

    log("submitting:")
    print(solution)
    resp = submit(base, solution)
    log(f"/submit -> {resp.status_code}: {resp.text}")
    if not resp.ok:
        # 409 = stage not ready / already passed / duplicate submission: record it, do not retry.
        return EXIT_SUBMIT_REJECTED
    after = get_status(base)
    log(f"/status after submission -> {json.dumps(after)}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
