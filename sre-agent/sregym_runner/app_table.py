"""Per-app data the SRE-Agent had on AIOpsLab and SREGym does not provide (project doc `driver-sregym.md`, [3c]).

Key: the `namespace` returned by GET /get_app (D1, provisional choice of 11 Dec 2026). Values come from
Marcello's scenario JSON files (experiments_runner/fault-scenarios/), identical for every fault of the same app.

Rule on inputs: everything the agent receives depends only on /get_app and on this table, so it is the
same for every problem of the same app. The driver never knows or looks for the fault: from the scenario
files only `app_summary` is taken, never a field of the fault.

`app_summary` (D2): Marcello's text, copied verbatim. `python -m sregym_runner.app_table` checks that it is
identical in every scenario file of the same app (fault-scenarios/ and fault-scenarios/dev/).
"""

import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

SCENARIOS_DIR = Path(__file__).resolve().parent.parent / "experiments_runner" / "fault-scenarios"


@dataclass(frozen=True)
class AppInfo:
    app_name: str  # name the SRE-Agent knows (not SREGym's metadata name)
    datagraph_file: str  # map in MCP-server/service-graph/
    trace_service_starting_point: str  # entry service for the Triage's trace analysis
    # Name prefix of SREGym's load generator pod, which the k8s proxy hides (label job=workload or
    # app=load-generator). Used only by the visibility check of step 4, never given to the agent.
    load_generator_pod_prefix: str
    # D2: Marcello's app summary, and the scenario file it was copied from (relative to SCENARIOS_DIR).
    app_summary: str = field(repr=False)
    app_summary_source: str = ""


HOTEL_RESERVATION_SUMMARY = (
    "The application implements a hotel reservation service, built with Go and gRPC. The initial project is "
    "extended in several ways, including adding back-end in-memory and persistent databases, adding a recommender "
    "system for obtaining hotel recommendations, and adding the functionality to place a hotel reservation."
)
SOCIAL_NETWORK_SUMMARY = (
    "A social network with unidirectional follow relationships, implemented with loosely-coupled microservices, "
    "communicating with each other via Thrift RPCs. Supported Operations: Create text post (optional media: image, "
    "video, shortened URL, user tag), Read post, Read entire user timeline, Receive recommendations on which users "
    "to follow, Search database for user or post, Register/Login using user credentials, Follow/Unfollow user"
)
ASTRONOMY_SHOP_SUMMARY = (
    "An online shop selling astronomy products, based on the OpenTelemetry Demo. It is built with polyglot "
    "microservices (Go, Java, .NET, Python, Node.js, Rust, ...) communicating via gRPC and HTTP behind an Envoy "
    "frontend-proxy, with Kafka for asynchronous order processing and Valkey as cart store. Supported Operations: "
    "View product catalog, Receive product recommendations and ads, Add item to cart, Checkout with selected items, "
    "Currency conversion, Process payment, Generate shipping quotes, Send order confirmation emails"
)

APPS: dict[str, AppInfo] = {
    # wrk2-job: Wrk2WorkloadManager default job_name (sregym/generators/workload/wrk2.py), verified.
    "hotel-reservation": AppInfo(
        "Hotel Reservation", "hotel-reservation-datagraph.txt", "frontend", "wrk2-job",
        HOTEL_RESERVATION_SUMMARY, "noop_hotel_res.json",
    ),
    # Same Wrk2 workload as Hotel Reservation: inferred, to be verified on the first Social Network run.
    "social-network": AppInfo(
        "Social Network", "social-network-datagraph.txt", "nginx-thrift", "wrk2-job",
        SOCIAL_NETWORK_SUMMARY, "noop_social_network.json",
    ),
    # Known mismatch with SREGym's Services (doc [3e]): fine for checks, to be fixed before Astronomy Shop runs.
    # load-generator: Helm chart component (sregym/service/apps/astronomy_shop.py): inferred, to be verified.
    "astronomy-shop": AppInfo(
        "Astronomy Shop", "astronomy-shop-datagraph.txt", "frontend-proxy", "load-generator",
        ASTRONOMY_SHOP_SUMMARY, "noop_astronomy_shop.json",
    ),
}


def lookup(namespace: str) -> AppInfo | None:
    return APPS.get(namespace)


def _scenario_items(scenarios_dir: Path):
    for path in sorted(scenarios_dir.glob("*.json")) + sorted(scenarios_dir.glob("dev/*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        for item in data if isinstance(data, list) else [data]:
            yield path.relative_to(scenarios_dir), item


def check_app_summaries(scenarios_dir: Path = SCENARIOS_DIR) -> tuple[list[str], dict[str, int]]:
    """Compare every scenario's (app_name, app_summary) with the table.

    Return (problems found, number of matching scenario files per app). Only these two fields are read.
    """
    by_name = {info.app_name: info for info in APPS.values()}
    problems: list[str] = []
    matched: dict[str, int] = {}
    items = list(_scenario_items(scenarios_dir))
    if not items:
        return [f"no scenario files in {scenarios_dir}"], matched
    for rel, item in items:
        name, summary = item.get("app_name"), item.get("app_summary")
        info = by_name.get(name)
        if info is None:
            problems.append(f"{rel}: app {name!r} not in the table")
        elif summary != info.app_summary:
            problems.append(f"{rel}: app_summary of {name!r} differs from the table")
        else:
            matched[name] = matched.get(name, 0) + 1
    for name, info in by_name.items():
        if not (scenarios_dir / info.app_summary_source).is_file():
            problems.append(f"source file of {name!r} missing: {info.app_summary_source}")
        if not matched.get(name):
            problems.append(f"no scenario file matches {name!r}")
    return problems, matched


if __name__ == "__main__":
    found, matched = check_app_summaries()
    print(f"scenario files matching the table, per app: {matched}")
    if found:
        print("app_summary check FAILED:")
        for p in found:
            print(f"  - {p}")
        sys.exit(1)
    print("app_summary check OK: the table matches every scenario file of each app")
