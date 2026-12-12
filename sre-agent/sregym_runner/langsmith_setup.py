"""LangSmith tracing for the SRE-Agent on SREGym (S1, B + C: project doc `driver-sregym.md`, [7bis], points 1 and 4).

Tracing stays on only if a LangSmith API key exists; without one the driver turns it off before
`import config`, so LangChain never tries to upload runs (the 401 errors seen in verification step 4).

Why the driver reads SRE-agent/.env itself: the key lives there, and `config/settings.py` loads that file
only at import (`load_dotenv(..., override=False)`). To decide before the import, the driver computes the
value the agent WILL see with the same rule: a variable already in the environment wins, otherwise the .env.

Why two variables are set to "false": langsmith (`utils.tracing_is_enabled`) reads TRACING_V2 before
TRACING, each first with the LANGSMITH_ prefix then with LANGCHAIN_. Setting only LANGSMITH_TRACING=false
would be ignored if LANGCHAIN_TRACING_V2=true came from the conductor's environment or from the .env.
LANGSMITH_TRACING_V2 is the first name looked up, so it decides.

The API key is never logged, not even its length.
"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values

Log = Callable[[str], None]

# The .env that config/settings.py loads: <SRE-agent repo>/.env (root_dir = config/../..).
AGENT_ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"
DEFAULT_ENDPOINT = "https://api.smith.langchain.com"
NAMESPACES = ("LANGSMITH", "LANGCHAIN")  # lookup order of langsmith.utils.get_env_var


@dataclass(frozen=True)
class TracingInfo:
    enabled: bool
    project: str | None
    endpoint: str | None


def _effective(name: str, dotenv: dict[str, str | None]) -> str | None:
    """Value the agent will see after load_dotenv(override=False): environment first, then the .env."""
    if name in os.environ:
        return os.environ[name]
    return dotenv.get(name)


def _lookup(suffix: str, dotenv: dict[str, str | None]) -> str | None:
    """Like langsmith.utils.get_env_var: LANGSMITH_<suffix>, then LANGCHAIN_<suffix>; first one that is set."""
    for namespace in NAMESPACES:
        value = _effective(f"{namespace}_{suffix}", dotenv)
        if value is not None:
            return value
    return None


def configure_tracing(log: Log, env_file: Path = AGENT_ENV_FILE) -> TracingInfo:
    """Point 1 of [7bis]. Must run before `import config` (and before any LangChain import that traces)."""
    dotenv = dotenv_values(env_file) if env_file.is_file() else {}
    key = (_lookup("API_KEY", dotenv) or "").strip()
    if not key:
        os.environ["LANGSMITH_TRACING"] = "false"
        os.environ["LANGSMITH_TRACING_V2"] = "false"
        log(f"LangSmith: no API key (environment, {env_file}): tracing OFF (LANGSMITH_TRACING=false, LANGSMITH_TRACING_V2=false)")
        return TracingInfo(enabled=False, project=None, endpoint=None)

    # Same precedence as langsmith.utils.tracing_is_enabled: TRACING_V2 first, then TRACING.
    requested = _lookup("TRACING_V2", dotenv)
    if requested is None:
        requested = _lookup("TRACING", dotenv)
    if (requested or "").strip().strip('"').lower() != "true":
        log(f"LangSmith: API key set but tracing not requested (value {requested!r}): tracing OFF")
        return TracingInfo(enabled=False, project=None, endpoint=None)

    project = _lookup("PROJECT", dotenv) or "default"
    endpoint = _lookup("ENDPOINT", dotenv) or DEFAULT_ENDPOINT
    log(f"LangSmith: API key set: tracing ON, project={project!r}, endpoint={endpoint}")
    return TracingInfo(enabled=True, project=project, endpoint=endpoint)


def trace_name(config_id: str, app_name: str, artifact_id: str | None) -> str:
    """Point 4 of [7bis]: '{config id} - {app_name} - {SREGYM_ARTIFACT_ID}', unique per attempt.

    No problem id (it must never appear in the agent's files: SREGym rejects them at finalization).
    """
    if not artifact_id:
        # Outside SREGym there is no artifact id: a name shared by several runs would make
        # get_experiment_metrics (search by name, limit=1) pick an arbitrary trace.
        raise ValueError("SREGYM_ARTIFACT_ID is not set: cannot build a unique trace name")
    if not config_id or not app_name:
        raise ValueError(f"empty part in trace name: config_id={config_id!r}, app_name={app_name!r}")
    return f"{config_id} - {app_name} - {artifact_id}"
