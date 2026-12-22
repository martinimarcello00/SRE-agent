# Run from sre-agent/: PYTHONPATH=.:experiments_runner poetry run python tests/test_arms.py  (no cluster needed)
# The runner of the agents with real processes: the detector and the arms are shell scripts that do what the real ones would leave behind.
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace as NS

from experiments_runner import arms

NOW = time.time()
utc = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))
job = lambda *starts: json.dumps({"items": [{"status": {"containerStatuses": [{"state": {"running": {"startedAt": utc(t)}} if t else {"waiting": {}}}]}} for t in starts]})

# --- the load's start: the running container of the job, not the one of a cluster left over from before
assert arms.load_start(lambda a: job(), NOW) is None and arms.load_start(lambda a: job(None), NOW) is None
assert arms.load_start(lambda a: job(NOW - 600), NOW - 60) is None
assert arms.load_start(lambda a: job(NOW), NOW - 60) == int(NOW)

folder = Path(tempfile.mkdtemp())
configs = []
for name, evidence in (("q", {"evidence": "orcrist"}), ("m", {}), ("slow", {"evidence": "none"}), ("f", {"evidence": "tool"})):
    configs.append(folder / f"{name}.json")
    configs[-1].write_text(json.dumps({"id": name, **evidence}))
fake = folder / "python"  # the detector: its command is <python> -m anomaly.detector APP --out FILE --load-start T --settle S
fake.write_text('#!/bin/sh\necho "$@" > "$(dirname "$5")/detector.args"\n[ -n "$NO_SNAPSHOT" ] && exit 1\nsleep 0.2\necho "{}" > "$5"\nexec sleep 60\n')
fake.chmod(0o755)
started = []
real_start = arms.start


def start(command, log, **kw):
    """The arms' processes become scripts: they note what they see and end as their name says."""
    if "experiments_runner.arms" in command:
        name = Path(command[3]).stem
        command = ["sh", "-c", f'echo "seen=$ANOMALY_SNAPSHOT latest=$ANOMALY_LATEST from=$DATA_START_US"; {SCRIPT.get(name, "exit 0")}']
    process = real_start(command, log, **kw)
    started.append(process)
    return process


arms.start, arms.POLL_S, arms.FIXED_START_S = start, 0.1, 1.5


def attempt(observe_s=60, chosen=(configs[0], configs[1], configs[3])):
    """One run around agents(): the cluster comes up after a while, then the gate passes and the arms work."""
    started.clear()
    attempt_dir = Path(tempfile.mkdtemp()) / "attempt-1"
    attempt_dir.mkdir()
    calls = []

    def kubectl(args):
        calls.append(args)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(1, args)  # no cluster yet
        return job(time.time())

    run = {"id": "dev/x__r1", "scenario": {"target_namespace": "ns", "port_forward_command": "sleep 60"}}
    meta = {"run_meta": {"t_injected": time.time()}, "observe_s": observe_s, "reason": None}
    attempt.t_injected = meta["run_meta"]["t_injected"]
    with arms.agents(run, attempt_dir, "hotel", NS(arms=chosen, settle=300, detector_python=str(fake)), kubectl) as launch:
        launch(meta)
        alive = [p.poll() is None for p in started]
    assert all(p.poll() is not None for p in started)  # nothing is left behind
    return meta, attempt_dir, alive


SCRIPT = {}
os.environ.update(ANOMALY_SNAPSHOT="left over", ANOMALY_LATEST="left over")  # an arm without the detector must not see one, wherever it comes from
meta, out, alive = attempt()
assert meta["reason"] is None and meta["agents"]["arms"] == {"q": 0, "m": 0, "f": 0}, meta
began = meta["agents"]["t_start"]  # Q at the snapshot; F with the tool and M at the fixed time after the injection, whatever Orcrist does
assert meta["agents"]["t_load"] <= meta["agents"]["t_snapshot"] <= began["q"] < attempt.t_injected + 1.5 <= min(began["m"], began["f"]), meta
assert alive == [True, True, False, False, False]  # port-forward and detector live as long as the run, after the arms too
detector = (out / "detector.args").read_text().split()
assert detector[:5] == ["-m", "anomaly.detector", "hotel", "--out", str(out / "snapshot.json")] and detector[7:] == ["--settle", "300", "--latest", str(out / "latest.json")], detector
since = int(meta["agents"]["t_load"] * 1e6)  # every arm's tools start from the load
assert (out / "q.log").read_text() == f"seen={out / 'snapshot.json'} latest={out / 'latest.json'} from={since}\n", (out / "q.log").read_text()
assert (out / "f.log").read_text() == f"seen= latest={out / 'latest.json'} from={since}\n" and (out / "m.log").read_text() == f"seen= latest= from={since}\n"

# an arm that crashes makes the run invalid; one still working when the observation ends is stopped, and that is its result
SCRIPT = {"q": "exit 3"}
assert attempt()[0]["reason"] == "agents: q crashed (see their logs)"
SCRIPT = {"slow": "sleep 60"}
began = time.time()
meta, *_ = attempt(observe_s=10, chosen=configs)
assert meta["reason"] is None and meta["agents"]["arms"] == {"q": 0, "m": 0, "slow": "stopped at the end of the observation", "f": 0}, meta
assert 9 < time.time() - began < 40  # stopped then, not after its 60 s

# the detector dies without a snapshot: said at once, before the fixed time no arm starts
os.environ["NO_SNAPSHOT"] = "1"
meta, *_ = attempt()
assert "gave no snapshot" in meta["reason"] and "arms" not in meta["agents"] and len(started) == 2
meta, *_ = attempt(chosen=configs[1:2])  # without an arm that needs it, the snapshot is not waited for
assert meta["reason"] is None and meta["agents"]["arms"] == {"m": 0}, meta
del os.environ["NO_SNAPSHOT"]

# a run waits for the quota
answers, naps = [False, False, True], []
arms.wait_for_quota(lambda: answers.pop(0), naps.append)
assert naps == [600, 600] and not answers
print("ok")
