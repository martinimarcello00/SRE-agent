"""Fake SRE-Agent driver for SREGym.

Step 1 of the verification plan (project doc `driver-sregym.md`, section 9): checks the hookup
with the conductor without running the agent.
  - prints the interpreter, the working directory and the variables received from the conductor;
  - waits for the "diagnosis" stage (GET /status) and reads the app info (GET /get_app);
  - submits ONLY when asked, with --submit "TEXT" or --submit-file PATH (step 2);
    otherwise exits without submitting.

Imports no SRE-Agent module: it must run even if the agent's environment is broken.

Run from sre-agent/ as a module, so that sre-agent/ is on sys.path:
    python -m sregym_runner.driver [--submit TEXT | --submit-file PATH]
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path

import requests

# The conductor reads our stdout through a pipe (agent_launcher.py, ensure_started + _pipe_logs).
# On a pipe Python block-buffers its output: without this line every print would show up at once,
# only when the process exits. With line buffering each line reaches the conductor's terminal immediately.
sys.stdout.reconfigure(line_buffering=True)

TAG = "[sre-agent-driver]"

EXIT_OK = 0  # submission accepted
EXIT_CONDUCTOR = 1  # conductor unreachable, or not in the expected stage
EXIT_BAD_INPUT = 3  # submission file missing or empty
EXIT_NO_SUBMISSION = 4  # exited without submitting (intended in step 1); same code as mini_sre
EXIT_SUBMIT_REJECTED = 5  # /submit returned an error (409, 503, ...)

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
    args = parser.parse_args()

    started = time.monotonic()
    log("starting")
    print_environment()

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
