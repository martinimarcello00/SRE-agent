"""Per-app data the SRE-Agent had on AIOpsLab and SREGym does not provide (project doc `driver-sregym.md`, [3c]).

Key: the `namespace` returned by GET /get_app (D1, provisional choice of 11 Dec 2026). Values come from
Marcello's 32 scenario JSON files, identical for every fault of the same app.

Rule on inputs: everything the agent receives depends only on /get_app and on this table, so it is the
same for every problem of the same app. The driver never knows or looks for the fault.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class AppInfo:
    app_name: str  # name the SRE-Agent knows (not SREGym's metadata name)
    datagraph_file: str  # map in MCP-server/service-graph/
    trace_service_starting_point: str  # entry service for the Triage's trace analysis
    # Name prefix of SREGym's load generator pod, which the k8s proxy hides (label job=workload or
    # app=load-generator). Used only by the visibility check of step 4, never given to the agent.
    load_generator_pod_prefix: str
    # app_summary (D2): added with the full driver (step 5).


APPS: dict[str, AppInfo] = {
    # wrk2-job: Wrk2WorkloadManager default job_name (sregym/generators/workload/wrk2.py), verified.
    "hotel-reservation": AppInfo("Hotel Reservation", "hotel-reservation-datagraph.txt", "frontend", "wrk2-job"),
    # Same Wrk2 workload as Hotel Reservation: inferred, to be verified on the first Social Network run.
    "social-network": AppInfo("Social Network", "social-network-datagraph.txt", "nginx-thrift", "wrk2-job"),
    # Known mismatch with SREGym's Services (doc [3e]): fine for checks, to be fixed before Astronomy Shop runs.
    # load-generator: Helm chart component (sregym/service/apps/astronomy_shop.py): inferred, to be verified.
    "astronomy-shop": AppInfo("Astronomy Shop", "astronomy-shop-datagraph.txt", "frontend-proxy", "load-generator"),
}


def lookup(namespace: str) -> AppInfo | None:
    return APPS.get(namespace)
