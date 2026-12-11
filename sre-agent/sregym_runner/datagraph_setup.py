"""Datagraph setup of verification step 3bis (project doc `driver-sregym.md`, [3e], D11, D18).

For every attempt the driver empties Neo4j and loads the map of the current app with the agent's own
`DataGraph` class, then checks the result with a fresh instance:
  - an empty graph, or a graph without the app's entry service, is an error (exit code 7 in the driver):
    `DataGraph` swallows Neo4j errors and the agent's tools would answer "service X doesn't exist";
  - every node of the map is compared with the Services of the app's namespace (read through SREGym's
    filtered kubeconfig, as the agent does); differences are logged as warnings, they do not stop the run.

`update_datagraph_for_scenario` (experiments_runner/automated_datagraph.py) is not used: it looks the map
up by lowercase app name, skips Astronomy Shop with a warning and leaves the previous map in Neo4j.

Before using `DataGraph` the connection is checked with the neo4j driver directly (`verify_connectivity`):
with Neo4j down or wrong credentials `DataGraph` would log one malformed error per query of the map
(`logger.error("Query failed:", e)` has no %s, so `logging` prints a traceback each time) and return [].

Must run after the driver has set NEO4J_URI and the other variables: `DataGraph` reads `ConfigManager`.
"""

import sys
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from sregym_runner.app_table import AppInfo

Log = Callable[[str], None]


def load_datagraph(app: AppInfo, namespace: str, mcp_server_dir: Path, log: Log) -> bool:
    """Reload Neo4j with the app's map and check it. True if the graph is usable by the agent."""
    if str(mcp_server_dir) not in sys.path:
        sys.path.insert(0, str(mcp_server_dir))
    from api.config_manager import ConfigManager
    from api.datagraph import DataGraph
    from api.k8s_api import K8sAPI

    map_path = mcp_server_dir / "service-graph" / app.datagraph_file
    if not map_path.is_file():
        log(f"[3bis] ERROR: map not found: {map_path}")
        return False
    config = ConfigManager().config
    # The password is never logged.
    log(f"[3bis] neo4j: uri={config.neo4j_uri}, user={config.neo4j_user!r}, map={map_path.name}")
    if not _neo4j_reachable(config.neo4j_uri, config.neo4j_user, config.neo4j_password, log):
        return False

    t0 = time.monotonic()
    loader = DataGraph()
    try:
        loader.drop_datagraph(confirmation=True)
        loader.create_datagraph(str(map_path))
    finally:
        loader.close()

    # A fresh instance: DataGraph caches the Service list when it is created.
    check = DataGraph()
    try:
        services = check.get_services()
        nodes = check.query("MATCH (n) RETURN n.name AS name, labels(n)[0] AS label") or []
        rels = check.query("MATCH ()-[r]->() RETURN type(r) AS type, count(*) AS n") or []
    finally:
        check.close()

    by_label = Counter(row["label"] for row in nodes)
    log(
        f"[3bis] loaded in {time.monotonic() - t0:.1f} s: {len(nodes)} nodes {dict(by_label)}, "
        f"relationships {({row['type']: row['n'] for row in rels})}"
    )
    if not nodes:
        log("[3bis] ERROR: the graph is empty (Neo4j unreachable, wrong credentials or map not loaded)")
        return False
    entry = app.trace_service_starting_point
    if entry not in services:
        log(f"[3bis] ERROR: entry service {entry!r} is not a Service node of the graph: {sorted(services)}")
        return False
    log(f"[3bis] entry service {entry!r} found among {len(services)} Service nodes")

    # Map <-> cluster: warnings only (known mismatches, e.g. Astronomy Shop, must not block the checks).
    cluster = set(K8sAPI(namespace).services)
    if not cluster:
        log(f"[3bis] WARNING: no Services listed in {namespace!r}: map/cluster comparison skipped")
        return True
    names = {row["name"] for row in nodes}
    missing = sorted(names - cluster)
    extra = sorted(cluster - names)
    if missing:
        log(f"[3bis] WARNING: map nodes with no Service in {namespace!r}: {missing}")
    else:
        log(f"[3bis] all {len(names)} map nodes have a Service in {namespace!r}")
    log(f"[3bis] Services in {namespace!r} not in the map: {extra}")
    return True


def _neo4j_reachable(uri: str, user: str, password: str, log: Log) -> bool:
    """Connect and authenticate once, with a clear error instead of DataGraph's silent empty results."""
    from neo4j import GraphDatabase

    if not user or not password:
        log("[3bis] ERROR: NEO4J_USER or NEO4J_PASSWORD is empty (they come from SRE-agent/.env)")
        return False
    try:
        with GraphDatabase.driver(uri, auth=(user, password)) as driver:
            driver.verify_connectivity()
    except Exception as e:
        log(f"[3bis] ERROR: cannot connect to Neo4j at {uri}: {type(e).__name__}: {e}")
        return False
    log("[3bis] neo4j reachable, credentials accepted")
    return True
