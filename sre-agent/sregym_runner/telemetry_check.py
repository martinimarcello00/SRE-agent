"""Telemetry checks of verification step 3 (project doc `driver-sregym.md`, section 9, D17).

3.1  direct HTTP queries through the tunnels: does Prometheus answer, which services does Jaeger see,
     how many recent traces each service has;
3.2  the same backends through the SRE-Agent's own code (`ConfigManager`, `PrometheusAPI`, `JaegerAPI`
     from MCP-server/api): are the URLs the agent reads the tunnel URLs, and where did each value come
     from (driver, .env or code default)?

The queries are generic on purpose: they describe what telemetry exists, they never look for the fault.
"""

import logging
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path

import requests

Log = Callable[[str], None]

# Telemetry services installed by SREGym (verified from the URLs of SREGym's MCP server).
OBSERVE_NAMESPACE = "observe"
PROMETHEUS = {"service": "prometheus-server", "remote_port": 80, "local_port": 19090, "health_path": "/-/ready"}
JAEGER = {"service": "jaeger-out", "remote_port": 16686, "local_port": 26686, "health_path": "/api/services"}

# Variables ConfigManager reads, with the defaults it falls back to (MCP-server/api/config_manager.py).
CONFIG_FIELDS = {
    "target_namespace": ("TARGET_NAMESPACE", "default"),
    "prometheus_url": ("PROMETHEUS_SERVER_URL", "http://localhost:9090"),
    "jaeger_url": ("JAEGER_URL", "http://localhost:16686"),
    "neo4j_uri": ("NEO4J_URI", "bolt://localhost:7687"),
    "trace_service_starting_point": ("TRACE_SERVICE_STARTING_POINT", "frontend"),
}


# ---------------------------------------------------------------- 3.1 direct HTTP


def check_direct(prometheus_url: str, jaeger_url: str, namespace: str, log: Log) -> bool:
    """Step 3.1. True if Prometheus returns at least one `up` series and Jaeger lists at least one service."""
    ok = True

    try:
        r = requests.get(f"{prometheus_url}/api/v1/query", params={"query": "up"}, timeout=10)
        r.raise_for_status()
        series = r.json()["data"]["result"]
        up = sum(1 for s in series if s["value"][1] == "1")
        log(f"[3.1] prometheus: query 'up' -> {len(series)} series, {up} with value 1")
        ok &= len(series) > 0
        r = requests.get(
            f"{prometheus_url}/api/v1/query", params={"query": f'count({{namespace="{namespace}"}})'}, timeout=10
        )
        r.raise_for_status()
        result = r.json()["data"]["result"]
        count = result[0]["value"][1] if result else "0"
        log(f"[3.1] prometheus: series with namespace={namespace!r} -> {count}")
    except Exception as e:
        log(f"[3.1] ERROR prometheus: {e}")
        ok = False

    try:
        r = requests.get(f"{jaeger_url}/api/services", timeout=10)
        r.raise_for_status()
        services = sorted(r.json().get("data") or [])
        log(f"[3.1] jaeger: {len(services)} services: {services}")
        ok &= len(services) > 0
        # Recent traffic per service: tells how much telemetry exists when the agent starts (D15).
        counts = {}
        for service in services:
            r = requests.get(
                f"{jaeger_url}/api/traces",
                params={"service": service, "lookback": "5m", "limit": 200},
                timeout=10,
            )
            counts[service] = len(r.json().get("data") or []) if r.ok else f"HTTP {r.status_code}"
        log(f"[3.1] jaeger: traces in the last 5 min (max 200 per service): {counts}")
    except Exception as e:
        log(f"[3.1] ERROR jaeger: {e}")
        ok = False

    return ok


# ---------------------------------------------------------------- 3.2 through the agent's code


def check_agent_code(expected: dict[str, str], env_before: set[str], mcp_server_dir: Path, log: Log) -> bool:
    """Step 3.2. Must be the first import of agent code in the process (ConfigManager is a singleton).

    expected:   ConfigManager field -> value the driver set (e.g. prometheus_url -> tunnel URL)
    env_before: names in os.environ before the driver set its variables, to tell the sources apart
                (load_dotenv(override=False) adds the missing ones to os.environ).
    """
    # Show the agent code's own error logs: its k8s helpers log and return [] instead of raising.
    logging.basicConfig(level=logging.WARNING, format="[sre-agent-driver] [agent-log] %(name)s %(levelname)s %(message)s")

    # Same import path the agent uses (agents/triage_agent.py adds MCP-server to sys.path).
    if str(mcp_server_dir) not in sys.path:
        sys.path.insert(0, str(mcp_server_dir))
    try:
        from api.config_manager import ConfigManager
        from api.jaeger_api import JaegerAPI
        from api.prometheus_api import PrometheusAPI
    except Exception as e:
        log(f"[3.2] ERROR importing the agent's api modules from {mcp_server_dir}: {e!r}")
        return False

    driver_set = set(expected_env_names(expected))
    config = ConfigManager().config
    ok = True
    for field, (var, default) in CONFIG_FIELDS.items():
        value = getattr(config, field)
        if var in driver_set:
            source = "driver"
        elif var in os.environ and var not in env_before:
            source = ".env"
        elif var in env_before:
            source = "inherited environment"
        else:
            source = "code default"
        log(f"[3.2] ConfigManager.{field} = {value!r}  (source: {source})")
        if field in expected and value != expected[field]:
            log(f"[3.2] ERROR: {field} is {value!r}, expected {expected[field]!r}")
            ok = False
    if not ok:
        return False

    try:
        t0 = time.monotonic()
        prom = PrometheusAPI()
        log(
            f"[3.2] PrometheusAPI: url={prom.url}, namespace={prom.namespace}, "
            f"{len(prom.pods)} pods and {len(prom.services)} services via the Kubernetes API "
            f"({time.monotonic() - t0:.1f} s)"
        )
        if not prom.pods:
            # BaseK8sClient swallows Kubernetes errors and returns []: an empty list is a failure here.
            log("[3.2] ERROR: no pods listed: the agent's Kubernetes client cannot read the namespace")
            ok = False
        series = prom.prometheusClient.custom_query("up")
        log(f"[3.2] PrometheusAPI: query 'up' -> {len(series)} series")
        ok &= len(series) > 0
    except Exception as e:
        log(f"[3.2] ERROR PrometheusAPI: {e!r}")
        ok = False

    try:
        jaeger = JaegerAPI()
        service = expected.get("trace_service_starting_point") or "frontend"
        traces = jaeger.get_jaeger_traces(service, limit=20, lookback="5m")
        n = "error (None)" if traces is None else len(traces)
        log(f"[3.2] JaegerAPI: url={jaeger.jaeger_url}, traces for {service!r} in the last 5 min -> {n}")
        ok &= traces is not None
    except Exception as e:
        log(f"[3.2] ERROR JaegerAPI: {e!r}")
        ok = False

    return ok


def expected_env_names(expected: dict[str, str]) -> list[str]:
    return [CONFIG_FIELDS[field][0] for field in expected]
