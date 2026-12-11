"""D8 (KUBECONFIG to the MCP servers, option B) and visibility check of verification step 4.

Project doc `driver-sregym.md`, [4bis] and section 9, step 4.

The problem: the RCA workers call tools through MCP servers started as stdio subprocesses. The `mcp`
package gives them only HOME, LOGNAME, PATH, SHELL, TERM, USER plus the `env` written in MCP_CONFIG, and
`get_mcp_config` (config/settings.py) never puts KUBECONFIG there: the servers fall back to
~/.kube/config (admin) and bypass SREGym's filtering proxy, while Triage and Planner (same process as the
driver) go through it.

Option B, without touching Marcello's code: after `import config` (which builds MCP_CONFIG) and before
`from tools import TOOLS` (which starts the servers to list the tools), write KUBECONFIG into the `env`
of every server of MCP_CONFIG. `config.MCP_CONFIG` and the `MCP_CONFIG` imported by tools/mcp_tools.py
are the same dict, and every tool call opens a new stdio session with the `env` of that moment.

The check calls the tools through TOOLS, i.e. through real MCP sessions, as the workers do, and looks
for objects the proxy hides (sregym/service/agent_visibility_policy.py) that exist in every attempt:
  - Helm release Secrets `sh.helm.release.v1.*` in `observe` (Prometheus, Loki, Promtail are installed
    with Helm at every attempt);
  - the load generator's pod in the app namespace (label `job: workload` for wrk2), prefix from the
    per-app table;
  - the namespaces chaos-mesh and khaos (only meaningful if Chaos Mesh is installed: it is not in our
    cluster, so they are never required to be visible).
Each MCP server is judged on its own: `kubernetes` (kubectl binary) through kubectl_get, `cluster_api`
(Python client) through get_cluster_pods_and_services, which returns pod names.

Pass: with D8 no hidden object is visible and every server gives at least one usable answer; without
D8 (--no-kubeconfig-fix, negative control) every server shows at least one hidden object. Otherwise
the test could not tell the two cases apart for that server.
"""

import asyncio
import json
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

Log = Callable[[str], None]

# Namespaces SREGym's proxy hides from every agent (agent_visibility_policy.py, HIDDEN_NAMESPACES).
HIDDEN_NAMESPACES = ("chaos-mesh", "khaos")
HELM_RELEASE_PATTERN = re.compile(r"sh\.helm\.release\.v1\.[A-Za-z0-9.-]+")
OBSERVE_NAMESPACE = "observe"


def apply_kubeconfig_fix(mcp_config: dict, log: Log) -> bool:
    """D8, option B: KUBECONFIG into the env of every MCP server (loop on all of them, not by name)."""
    kubeconfig = os.environ.get("KUBECONFIG")
    if not kubeconfig:
        # Launched outside SREGym: never fall back silently to ~/.kube/config.
        log("[4] ERROR: KUBECONFIG is not set in the driver's environment: D8 cannot be applied")
        return False
    for name, connection in mcp_config.items():
        connection.setdefault("env", {})["KUBECONFIG"] = kubeconfig
        # The path only, never the content: the file holds the proxy token.
        log(f"[4] D8: MCP server {name!r} <- KUBECONFIG={kubeconfig}")
    return True


@dataclass
class Signal:
    """One hidden object looked for through one MCP server."""

    server: str
    what: str
    usable: bool = False  # the call succeeded and returned real data
    hidden_found: list[str] = field(default_factory=list)


def _mentions(text: str, name: str) -> bool:
    """True if `name` appears as a whole Kubernetes name (not inside a longer one, e.g. chaos-mesh-x)."""
    return re.search(rf"(?<![\w.-]){re.escape(name)}(?![\w.-])", text) is not None


def _pods_with_prefix(text: str, prefix: str) -> list[str]:
    """Names `prefix` or `prefix-<suffix>` (e.g. wrk2-job-x7k2p) anywhere in the answer."""
    return sorted(set(re.findall(rf"(?<![\w.-]){re.escape(prefix)}(?:-[a-z0-9]+)*(?![\w.-])", text)))


async def _call(tool, args: dict) -> str:
    result = await tool.ainvoke(args)
    return result if isinstance(result, str) else json.dumps(result, default=str)


def _timed_call(tool, args: dict, log: Log) -> str | None:
    t0 = time.monotonic()
    try:
        text = asyncio.run(_call(tool, args))
    except Exception as e:
        log(f"[4] {tool.name} {args}: call failed ({time.monotonic() - t0:.1f} s): {str(e)[:300]!r}")
        return None
    log(f"[4] {tool.name} {args}: answered in {time.monotonic() - t0:.1f} s")
    return text


def _check_namespaces(tools: dict, namespace: str, log: Log) -> Signal | None:
    """kubectl_get namespaces. Returns None if the app namespace is missing: the tool does not work."""
    signal = Signal("kubernetes", "namespaces chaos-mesh/khaos")
    text = _timed_call(tools["kubectl_get"], {"resourceType": "namespaces"}, log)
    if text is None:
        return signal
    names = sorted(set(re.findall(r'"name"\s*:\s*"([^"]+)"', text)))
    log(f"[4]   namespaces: {names or text[:300]}")
    if not _mentions(text, namespace):
        log(f"[4] ERROR: the app namespace {namespace!r} is not in the answer: the tool does not work")
        return None
    signal.usable = True
    signal.hidden_found = [ns for ns in HIDDEN_NAMESPACES if _mentions(text, ns)]
    return signal


def _check_helm_secrets(tools: dict, log: Log) -> Signal:
    """kubectl_get secrets in observe. Only Secret names are logged, never the answer: it may hold data."""
    signal = Signal("kubernetes", f"Helm release Secrets in {OBSERVE_NAMESPACE!r}")
    text = _timed_call(tools["kubectl_get"], {"resourceType": "secrets", "namespace": OBSERVE_NAMESPACE}, log)
    if text is None:
        return signal
    signal.usable = True
    signal.hidden_found = sorted(set(HELM_RELEASE_PATTERN.findall(text)))
    log(f"[4]   Helm release Secrets visible: {signal.hidden_found}")
    return signal


def _check_pods_kubectl(tools: dict, namespace: str, prefix: str, log: Log) -> Signal:
    signal = Signal("kubernetes", f"load generator pod {prefix!r} via kubectl_get")
    text = _timed_call(tools["kubectl_get"], {"resourceType": "pods", "namespace": namespace}, log)
    if text is None:
        return signal
    names = sorted(set(re.findall(r'"name"\s*:\s*"([^"]+)"', text)))
    # An empty pod list would also hide the load generator: not usable as evidence.
    signal.usable = bool(names)
    signal.hidden_found = _pods_with_prefix(text, prefix)
    log(f"[4]   pods via kubectl_get: {len(names)} names, load generator visible: {signal.hidden_found}")
    if not names:
        log(f"[4]   answer without pod names: {text[:300]}")
    return signal


def _check_pods_cluster_api(tools: dict, prefix: str, log: Log) -> Signal:
    signal = Signal("cluster_api", f"load generator pod {prefix!r} via get_cluster_pods_and_services")
    text = _timed_call(tools["get_cluster_pods_and_services"], {}, log)
    if text is None:
        return signal
    try:
        pods = json.loads(text).get("pods") or []
    except (ValueError, AttributeError):
        pods = []
    summary = re.search(r"Found \d+ pods and \d+ services in namespace '[^']*'", text)
    # Marcello's client returns [] on any Kubernetes error (base_k8s_client.py): 0 pods is not evidence.
    signal.usable = bool(pods)
    signal.hidden_found = sorted(p for p in pods if isinstance(p, str) and _pods_with_prefix(p, prefix))
    log(f"[4]   {summary.group(0) if summary else text[:300]}; load generator visible: {signal.hidden_found}")
    return signal


def _evaluate(signals: list[Signal], apply_fix: bool, log: Log) -> bool:
    ok = True
    for server in sorted({s.server for s in signals}):
        own = [s for s in signals if s.server == server]
        usable = [s for s in own if s.usable]
        visible = [s for s in usable if s.hidden_found]
        if not usable:
            log(f"[4] ERROR: server {server!r}: no usable answer, D8 cannot be judged for it")
            ok = False
        elif apply_fix and visible:
            for s in visible:
                log(f"[4] ERROR: server {server!r} with D8 still sees hidden objects ({s.what}): {s.hidden_found}")
            ok = False
        elif not apply_fix and not visible:
            log(
                f"[4] ERROR: server {server!r} without D8 sees no hidden object "
                f"({[s.what for s in usable]}): the negative control cannot tell the cases apart"
            )
            ok = False
        else:
            state = "no hidden object visible" if apply_fix else f"hidden objects visible: {[s.what for s in visible]}"
            log(f"[4] server {server!r}: {state} ({len(usable)}/{len(own)} signals usable)")
    return ok


def check_visibility(namespace: str, load_generator_prefix: str, apply_fix: bool, log: Log) -> bool:
    """Step 4. Must run after the driver has set its environment and before any other import of the graph."""
    import config  # builds MCP_CONFIG with get_mcp_config()

    if apply_fix:
        if not apply_kubeconfig_fix(config.MCP_CONFIG, log):
            return False
    else:
        log("[4] D8 NOT applied (--no-kubeconfig-fix): negative control, the MCP servers use ~/.kube/config")
    for name, connection in config.MCP_CONFIG.items():
        log(f"[4] MCP server {name!r}: command={connection.get('command')!r}, env keys={sorted(connection.get('env', {}))}")

    t0 = time.monotonic()
    from tools import TOOLS  # starts every server once to list the tools

    tools = {tool.name: tool for tool in TOOLS}
    log(f"[4] TOOLS: {len(tools)} tools listed in {time.monotonic() - t0:.1f} s: {sorted(tools)}")
    for required in ("kubectl_get", "get_cluster_pods_and_services"):
        if required not in tools:
            log(f"[4] ERROR: tool {required!r} not available")
            return False

    namespaces = _check_namespaces(tools, namespace, log)
    if namespaces is None:
        return False
    signals = [
        _check_helm_secrets(tools, log),
        _check_pods_kubectl(tools, namespace, load_generator_prefix, log),
        _check_pods_cluster_api(tools, load_generator_prefix, log),
    ]
    if apply_fix:
        # chaos-mesh/khaos must stay hidden with D8; without D8 they count only if installed.
        signals.append(namespaces)
    elif namespaces.hidden_found:
        signals.append(namespaces)
    else:
        log("[4]   chaos-mesh/khaos not visible without D8 either: not installed, signal not used")
    return _evaluate(signals, apply_fix, log)
