"""kubectl port-forward tunnels from the host to telemetry services in the cluster.

Step 3 of the verification plan (project doc `driver-sregym.md`, passo [3d]). Prometheus and Jaeger live
in the `observe` namespace of the kind cluster and SREGym does not expose them on the host: the driver
opens one tunnel per service, checks it with a real HTTP request and closes it on exit.

Design choices (D7, D13, D16 in the project doc):
  - fixed local ports, different from ConfigManager's defaults (9090, 16686), so that a variable the
    driver forgets falls back to a closed port and fails visibly instead of working by accident;
  - the admin kubeconfig, passed explicitly: the driver inherits KUBECONFIG = SREGym's filtered
    kubeconfig, and the tunnels are experiment infrastructure, not an action of the agent;
  - stale tunnels left on our port by a previous run are killed, but only if their command line shows
    they are ours (kubectl port-forward to the same service): any other listener is an error;
  - readiness = an HTTP request that succeeds through the tunnel, as in SREGym's
    `_is_port_forward_healthy` (sregym/service/mcp_server.py), not just an open port.
"""

import os
import signal
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import requests

Log = Callable[[str], None]


def port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """True if something already listens on host:port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def _cmdline(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        return ""


def find_stale_tunnels(service: str, local_port: int) -> list[int]:
    """PIDs of `kubectl ... port-forward svc/<service> <local_port>:...` processes (Linux /proc scan)."""
    me = os.getpid()
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        cmd = _cmdline(int(entry.name))
        if "kubectl" in cmd and "port-forward" in cmd and f"svc/{service}" in cmd and f" {local_port}:" in f" {cmd}":
            pids.append(int(entry.name))
    return pids


class PortForward:
    """One `kubectl port-forward` tunnel, used as a context manager:

        with PortForward(...) as pf:
            requests.get(pf.url + "/api/v1/query", ...)

    The tunnel is closed on exit from the `with` block, also when an exception is raised.
    """

    def __init__(
        self,
        name: str,
        namespace: str,
        service: str,
        local_port: int,
        remote_port: int,
        health_path: str,
        kubeconfig: str,
        log: Log,
        log_dir: Path,
        ready_timeout_s: float = 30.0,
    ) -> None:
        self.name = name
        self.namespace = namespace
        self.service = service
        self.local_port = local_port
        self.remote_port = remote_port
        self.health_path = health_path
        self.kubeconfig = kubeconfig
        self.log = log
        self.ready_timeout_s = ready_timeout_s
        # kubectl's own output (e.g. "error: services ... not found") goes to a file, shown on failure.
        self.output_path = log_dir / f"port-forward-{name}.log"
        self.proc: subprocess.Popen | None = None

    @property
    def url(self) -> str:
        # 127.0.0.1 and not "localhost": kubectl binds the address we give it, and "localhost" may
        # resolve to ::1 first.
        return f"http://127.0.0.1:{self.local_port}"

    # ------------------------------------------------------------ lifecycle

    def __enter__(self) -> "PortForward":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()

    def start(self) -> None:
        self._clear_port()
        cmd = [
            "kubectl",
            "--kubeconfig", self.kubeconfig,
            "-n", self.namespace,
            "port-forward",
            "--address", "127.0.0.1",
            f"svc/{self.service}",
            f"{self.local_port}:{self.remote_port}",
        ]
        self.log(f"[{self.name}] starting: {' '.join(cmd)}")
        with open(self.output_path, "w") as out:
            # Same process group as the driver: if SREGym kills the driver's group (agent timeout),
            # the tunnel dies with it.
            self.proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT)
        self._wait_ready()

    def stop(self) -> None:
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.send_signal(signal.SIGTERM)
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        self.log(f"[{self.name}] stopped (pid {self.proc.pid}, return code {self.proc.returncode})")
        self.proc = None

    # ------------------------------------------------------------ helpers

    def _clear_port(self) -> None:
        """Kill our own stale tunnels on the port; refuse to touch anything else."""
        for pid in find_stale_tunnels(self.service, self.local_port):
            self.log(f"[{self.name}] killing stale tunnel pid {pid}: {_cmdline(pid)}")
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 5
        while port_in_use(self.local_port) and time.monotonic() < deadline:
            time.sleep(0.2)
        if port_in_use(self.local_port):
            raise RuntimeError(
                f"[{self.name}] port {self.local_port} is busy and not held by one of our tunnels: "
                "refusing to kill an unknown process"
            )

    def _wait_ready(self) -> None:
        """Poll the health URL until it answers 2xx; fail early if kubectl exits."""
        url = self.url + self.health_path
        deadline = time.monotonic() + self.ready_timeout_s
        last_error = "no attempt"
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"[{self.name}] kubectl exited with code {self.proc.returncode}: {self._output_tail()}"
                )
            try:
                resp = requests.get(url, timeout=3)
                if resp.ok:
                    self.log(f"[{self.name}] ready: GET {url} -> {resp.status_code}")
                    return
                last_error = f"HTTP {resp.status_code}"
            except requests.RequestException as e:
                last_error = type(e).__name__
            time.sleep(0.5)
        self.stop()
        raise RuntimeError(
            f"[{self.name}] not ready after {self.ready_timeout_s:.0f} s "
            f"(last: {last_error}); kubectl output: {self._output_tail()}"
        )

    def _output_tail(self, lines: int = 5) -> str:
        try:
            text = self.output_path.read_text(errors="replace").strip().splitlines()
        except OSError:
            return "(no output)"
        return " | ".join(text[-lines:]) or "(no output)"
