"""The agents on the runs of collect_dataset (--arms): Orcrist starts with the load. An arm with evidence "orcrist" (Q) starts
from its snapshot, at the first alarm or at the end of its wait; the others (F with the tool, M) start FIXED_START_S after the
injection, whatever Orcrist does.

Every arm is a process of its own: apply_config_overrides and the tools are global to a process. Only the arms with evidence
"orcrist" see the snapshot; those with "orcrist" or "tool" have get_anomalies, which reads the detector's last step. What they
need is left in the attempt's folder: snapshot.json (then updated with who entered or left alarm), latest.json (each step's
reading), detector.log, and for each arm its log and, in arms/, the same result file of automated_experiment.

    python -m experiments_runner.arms CONFIG.json SCENARIO.json OUT_DIR BATCH    (one arm; agents() starts it)
"""
import asyncio
from contextlib import contextmanager
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

logger = logging.getLogger(__name__)

SRE_DIR = Path(__file__).resolve().parents[1]
MCP_DIR = SRE_DIR.parent / "MCP-server"
POLL_S = 1
FIXED_START_S = 90  # on the dev runs the slowest alarm came 59 s after the injection and the snapshot 30 s after the alarm


def load_start(kubectl, since):
    """When the load began: the start of the wrk2 job's container, or None before. AIOpsLab writes its t_workload only after
    the injection. A job older than `since` belongs to a cluster left over from before."""
    for pod in json.loads(kubectl(["get", "pods", "-n", "default", "-l", "job-name=wrk2-job", "-o", "json"]))["items"]:
        for c in pod["status"].get("containerStatuses", []):
            at = (c["state"].get("running") or {}).get("startedAt")
            if at and datetime.fromisoformat(at).timestamp() >= since:
                return datetime.fromisoformat(at).timestamp()
    return None


def start(command, log, **kw):
    with open(log, "w") as out:
        return subprocess.Popen(command, stdout=out, stderr=subprocess.STDOUT, start_new_session=True, **kw)


def stop(process):
    """The process and its children (an arm has its MCP servers), only if it still runs."""
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(30)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


@contextmanager
def agents(run, attempt_dir, app, args, kubectl):
    """Around a run of collect_dataset, from before its cluster exists to the end of the observation. Yields launch(meta), to
    call after the readiness gate: it waits for the snapshot, starts the arms together and returns when they are done.

    The observation's end stops an arm that still runs: after it the load and the fault may be over. That is the arm's
    result (no report in time). An arm that crashes makes the run invalid, with its reason, and the run is done again."""
    snapshot, began, over, running = attempt_dir / "snapshot.json", time.time(), threading.Event(), {}
    scenario = run["scenario"]
    (attempt_dir / "scenario.json").write_text(json.dumps(scenario))
    forward = scenario.get("port_forward_command") or f"kubectl port-forward svc/jaeger 16686:16686 -n {scenario['target_namespace']}"
    info = {"t_load": None}

    def detect():
        """Jaeger's port, open for the whole run (the detector and the tools read it), and the detector from the load's start."""
        running["port-forward"] = start(f"while true; do {forward}; sleep 1; done", attempt_dir / "port-forward.log", shell=True)
        while not over.wait(POLL_S):
            try:
                info["t_load"] = load_start(kubectl, began)
            except (subprocess.SubprocessError, ValueError):  # no cluster yet
                continue
            if info["t_load"]:
                running["detector"] = start(
                    [args.detector_python, "-m", "anomaly.detector", app, "--out", str(snapshot), "--load-start", str(info["t_load"]),
                     "--settle", str(args.settle), "--latest", str(attempt_dir / "latest.json")], attempt_dir / "detector.log", cwd=MCP_DIR, env=os.environ | {"PYTHONPATH": str(MCP_DIR)})
                return

    def launch(meta):
        until, fixed = meta["run_meta"]["t_injected"] + meta["observe_s"], meta["run_meta"]["t_injected"] + FIXED_START_S
        meta["agents"] = info
        batch = f"{run['id'].replace('/', '_')}_{attempt_dir.name}"
        waiting = {config: json.loads(config.read_text()).get("evidence", "none") for config in args.arms}
        while waiting:
            if "t_snapshot" not in info and snapshot.exists():
                info["t_snapshot"] = snapshot.stat().st_mtime
            for config, evidence in list(waiting.items()):
                if not ("t_snapshot" in info if evidence == "orcrist" else time.time() >= fixed):
                    continue
                (attempt_dir / "arms").mkdir(exist_ok=True)
                env = {k: v for k, v in os.environ.items() if k not in ("ANOMALY_SNAPSHOT", "ANOMALY_LATEST")}
                env["DATA_START_US"] = str(int(info["t_load"] * 1e6))  # every arm: the tools show nothing of the app's installation
                if evidence != "none":
                    env["ANOMALY_LATEST"] = str(attempt_dir / "latest.json")
                if evidence == "orcrist":
                    env["ANOMALY_SNAPSHOT"] = str(snapshot)
                running[config.stem] = start([sys.executable, "-m", "experiments_runner.arms", str(config), str(attempt_dir / "scenario.json"),
                                              str(attempt_dir / "arms"), batch], attempt_dir / f"{config.stem}.log", cwd=SRE_DIR, env=env)
                info.setdefault("t_start", {})[config.stem] = time.time()
                info.setdefault("arms", {})
                del waiting[config]
            detector = running.get("detector")
            if "orcrist" in waiting.values() and (time.time() > until or (detector and detector.poll() is not None and not snapshot.exists())):
                meta["reason"] = "agents: the detector gave no snapshot (detector.log)"
                return
            if waiting:
                time.sleep(POLL_S)
        for config in args.arms:
            try:
                info["arms"][config.stem] = running[config.stem].wait(max(0.0, until - time.time()))
            except subprocess.TimeoutExpired:
                info["arms"][config.stem] = "stopped at the end of the observation"
                stop(running[config.stem])
        crashed = [name for name, code in info["arms"].items() if isinstance(code, int) and code != 0]
        if crashed:
            meta["reason"] = f"agents: {', '.join(crashed)} crashed (see their logs)"

    thread = threading.Thread(target=detect, daemon=True)
    thread.start()
    try:
        yield launch
    finally:
        over.set()
        thread.join()
        for process in running.values():
            stop(process)


def check(args):
    """What would otherwise fail after the cluster is up: the detector's environment and the arms' files."""
    subprocess.run([args.detector_python, "-c", "import torch, anomaly.detector"], cwd=MCP_DIR, env=os.environ | {"PYTHONPATH": str(MCP_DIR)}, check=True)
    for config in args.arms:
        json.loads(config.read_text())


def wait_for_quota(select_key, sleep=time.sleep):
    """A run starts only with a key pair under its daily limit: the usage restarts at 00:00 UTC."""
    while not select_key():
        logger.warning("No OpenAI key pair under its daily token limit: next try in 10 minutes")
        sleep(600)


def run_arm(config, scenario, out, batch):
    """One arm on the running cluster, with the functions of automated_experiment."""
    from config import apply_config_overrides, select_openai_key
    apply_config_overrides(config)
    if not select_openai_key():
        raise SystemExit("No OpenAI key pair under its daily token limit")
    from automated_experiment import run_experiment
    from evaluation import evaluate_experiment
    from launch_experiment import run_sre_agent, export_json_results  # loads the tools: the cluster must be up
    asyncio.run(run_experiment(
        agent_id=config["id"], fault_scenario={**scenario, "wait_before_launch_agent": 0},
        agent_configuration_name=f"{config['id']} - {config['name']}", run_sre_agent_func=run_sre_agent,
        export_json_results_func=export_json_results, evaluation_func=evaluate_experiment, batch_name=batch, results_group_dir=Path(out),
        prompts_config=config.get("prompts_config", {}), architecture=config.get("architecture"), evidence=config.get("evidence")))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
    config_path, scenario_path, out_dir, batch_name = sys.argv[1:]
    run_arm(json.loads(Path(config_path).read_text()), json.loads(Path(scenario_path).read_text()), out_dir, batch_name)
