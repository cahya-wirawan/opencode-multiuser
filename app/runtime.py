import base64
import http.client
import json
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from .config import settings

_SAFE = re.compile(r"^[a-zA-Z0-9_.-]+$")


@dataclass
class RuntimeResult:
    container_name: str
    basic_password: str
    host_port: int


def _run(args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    cp = subprocess.run(
        [settings.podman_bin, *args],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=90,
    )
    if check and cp.returncode != 0:
        raise RuntimeError(
            f"Podman command failed with exit code {cp.returncode}\n"
            f"stdout:\n{cp.stdout}\n"
            f"stderr:\n{cp.stderr}"
        )
    return cp


def ensure_network() -> None:
    result = _run(["network", "exists", settings.podman_network], check=False)
    if result.returncode != 0:
        _run(["network", "create", settings.podman_network])


def workspace_root(user_id: str, project_slug: str) -> Path:
    if project_slug in {".", ".."} or not _SAFE.fullmatch(project_slug):
        raise ValueError("invalid project slug")
    return settings.expanded_data_root / "users" / user_id / project_slug


def workspace_paths(user_id: str, project_slug: str) -> tuple[Path, Path, Path, Path]:
    root = workspace_root(user_id, project_slug)
    workspace = root / "workspace"
    data = root / "opencode-data"
    state = root / "opencode-state"
    config = root / "opencode-config"
    for path in (workspace, data, state, config):
        path.mkdir(parents=True, exist_ok=True)
    return workspace, data, state, config


def ensure_workspace_network(name: str) -> None:
    """Create a private network for one workspace container."""
    if _run(["network", "exists", name], check=False).returncode != 0:
        _run(["network", "create", name])


def workspace_network_name(container_name: str) -> str:
    return f"{container_name}-net"


def _features_path(user_id: str, project_slug: str) -> Path:
    return workspace_root(user_id, project_slug) / "features.json"


def read_workspace_features(user_id: str, project_slug: str) -> dict:
    path = _features_path(user_id, project_slug)
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def set_workspace_ensemble(user_id: str, project_slug: str, enabled: bool) -> None:
    """Persist the user's per-workspace Ensemble choice (applied on next start)."""
    features = read_workspace_features(user_id, project_slug)
    features["ensemble"] = bool(enabled)
    path = _features_path(user_id, project_slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(features, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)


def workspace_ensemble_requested(user_id: str, project_slug: str) -> bool:
    """User opted in for this workspace and the administrator allows it."""
    if not settings.opencode_ensemble_enabled:
        return False
    return bool(read_workspace_features(user_id, project_slug).get("ensemble", False))


def _ensemble_runtime_marker(user_id: str, project_slug: str) -> Path:
    return workspace_root(user_id, project_slug) / "ensemble-runtime"


def workspace_runs_ensemble(user_id: str, project_slug: str) -> bool:
    """Whether the current/last runtime was started with Ensemble loaded."""
    return settings.opencode_ensemble_enabled and _ensemble_runtime_marker(user_id, project_slug).is_file()


def managed_opencode_config_path(ensemble: bool = False) -> Path | None:
    """Write the administrator policy as immutable OpenCode settings.

    Two variants are kept under DATA_ROOT/policy: opencode.json (provider
    policy only) and opencode-ensemble.json (policy plus the Ensemble plugin),
    so the plugin is loaded only in workspaces whose owner opted in.
    """
    policy: dict[str, list[str] | str] = {
        "$schema": "https://opencode.ai/config.json",
    }
    if settings.enabled_provider_ids:
        policy["enabled_providers"] = settings.enabled_provider_ids
    if settings.disabled_provider_ids:
        policy["disabled_providers"] = settings.disabled_provider_ids
    ensemble = ensemble and settings.opencode_ensemble_enabled
    if ensemble:
        # OpenCode concatenates `plugin` arrays across config layers, so users
        # keep their own plugins and cannot remove this one.
        policy["plugin"] = [f"file://{settings.opencode_ensemble_plugin_path}"]
        # Teammates edit files in git worktrees outside /workspace.
        policy["permission"] = {
            "external_directory": {
                "/home/opencode/.local/share/opencode/worktree/**": "allow",
            }
        }
    if len(policy) == 1:
        return None

    policy_dir = settings.expanded_data_root / "policy"
    policy_dir.mkdir(parents=True, exist_ok=True)
    path = policy_dir / ("opencode-ensemble.json" if ensemble else "opencode.json")
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=policy_dir, prefix=".opencode.", delete=False
    ) as output:
        json.dump(policy, output, sort_keys=True)
        output.write("\n")
        temporary_path = Path(output.name)
    temporary_path.chmod(0o644)
    temporary_path.replace(path)
    return path


def remove_workspace_data(user_id: str, project_slug: str) -> None:
    """Permanently remove one workspace's project and OpenCode state."""
    root = workspace_root(user_id, project_slug)
    user_root = settings.expanded_data_root / "users" / user_id
    if root.parent != user_root or root.is_symlink():
        raise ValueError("unsafe workspace data path")
    if root.exists():
        shutil.rmtree(root)



def workspace_activity_path(user_id: str, project_slug: str) -> Path:
    return workspace_root(user_id, project_slug) / "last-activity"


def touch_workspace_activity(user_id: str, project_slug: str) -> None:
    path = workspace_activity_path(user_id, project_slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)


def workspace_last_activity(user_id: str, project_slug: str) -> datetime | None:
    path = workspace_activity_path(user_id, project_slug)
    if not path.exists():
        return None
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)


def workspace_secret_path(user_id: str, project_slug: str) -> Path:
    return workspace_root(user_id, project_slug) / "runtime-secret"


def workspace_stop_reason_path(user_id: str, project_slug: str) -> Path:
    return workspace_root(user_id, project_slug) / "stop-reason"


def write_workspace_stop_reason(user_id: str, project_slug: str, reason: str) -> None:
    path = workspace_stop_reason_path(user_id, project_slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(reason.strip() + "\n", encoding="utf-8")
    path.chmod(0o600)


def read_workspace_stop_reason(user_id: str, project_slug: str) -> str | None:
    path = workspace_stop_reason_path(user_id, project_slug)
    if not path.is_file():
        return None
    value = path.read_text(encoding="utf-8").strip()
    return value or None


def clear_workspace_stop_reason(user_id: str, project_slug: str) -> None:
    workspace_stop_reason_path(user_id, project_slug).unlink(missing_ok=True)


def write_workspace_secret(user_id: str, project_slug: str, password: str) -> None:
    path = workspace_secret_path(user_id, project_slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(password, encoding="utf-8")
    path.chmod(0o600)


def read_workspace_secret(user_id: str, project_slug: str) -> str:
    path = workspace_secret_path(user_id, project_slug)
    if not path.is_file():
        raise RuntimeError(
            "Workspace runtime secret is missing. Stop and restart this workspace "
            "so it is recreated by the gateway-enabled runtime."
        )
    return path.read_text(encoding="utf-8").strip()


def workspace_host_port(slot_id: int) -> int:
    return settings.workspace_host_port_base + slot_id


ENSEMBLE_DASHBOARD_CONTAINER_PORT = 4747


def workspace_dashboard_port(slot_id: int) -> int:
    return settings.workspace_dashboard_port_base + slot_id


def write_ensemble_dashboard_config(config_dir: Path) -> None:
    """Force Ensemble's dashboard bind settings, keeping any other user keys.

    Ensemble has no env override for host/port; it reads
    ~/.config/opencode/ensemble.json (the per-workspace config mount).
    """
    path = config_dir / "ensemble.json"
    current: dict = {}
    if path.is_file() and not path.is_symlink():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = loaded
        except (OSError, ValueError):
            current = {}
    if settings.opencode_ensemble_dashboard:
        current["dashboardHost"] = "0.0.0.0"
        current["dashboardPort"] = ENSEMBLE_DASHBOARD_CONTAINER_PORT
    else:
        current["dashboardPort"] = 0
    path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")


def ensemble_team_busy(user_id: str, project_slug: str) -> bool:
    """True when the workspace's Ensemble DB shows teammates still working.

    The gateway only sees browser traffic, but teammates keep working after
    the tab is closed, so the idle reaper consults this before reclaiming.
    """
    if not workspace_runs_ensemble(user_id, project_slug):
        return False
    db_path = workspace_root(user_id, project_slug) / "opencode-config" / "ensemble.db"
    if not db_path.is_file():
        return False
    import sqlite3
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM team_member m JOIN team t ON t.id = m.team_id "
                "WHERE t.status = 'active' AND (m.status = 'busy' "
                "OR m.execution_status IN ('starting', 'running', 'completing'))"
            ).fetchone()
            return bool(row and row[0])
    except sqlite3.Error:
        return False



def wait_workspace_ready(container_name: str, host_port: int, password: str) -> None:
    deadline = time.monotonic() + settings.workspace_ready_timeout_seconds
    credentials = base64.b64encode(f"opencode:{password}".encode("utf-8")).decode("ascii")
    last_error = "backend has not accepted a connection yet"

    while time.monotonic() < deadline:
        if not container_running(container_name):
            logs = _run(["logs", "--tail", "80", container_name], check=False)
            detail = (logs.stderr or logs.stdout or "no container logs available").strip()
            raise RuntimeError(f"OpenCode container exited before becoming ready: {detail}")

        connection = None
        try:
            connection = http.client.HTTPConnection("127.0.0.1", host_port, timeout=2)
            connection.request(
                "GET",
                "/global/health",
                headers={"Authorization": f"Basic {credentials}"},
            )
            response = connection.getresponse()
            response.read()
            if 200 <= response.status < 300:
                return
            last_error = f"health endpoint returned HTTP {response.status}"
        except (TimeoutError, OSError, http.client.HTTPException) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        finally:
            if connection is not None:
                connection.close()

        time.sleep(settings.workspace_ready_poll_interval_seconds)

    raise RuntimeError(
        f"OpenCode did not become ready within {settings.workspace_ready_timeout_seconds}s "
        f"on 127.0.0.1:{host_port} ({last_error})"
    )


def start_workspace(user_id: str, project_slug: str, workspace_id: str, slot_id: int) -> RuntimeResult:
    workspace, data, state, config = workspace_paths(user_id, project_slug)
    ensemble = workspace_ensemble_requested(user_id, project_slug)
    managed_config = managed_opencode_config_path(ensemble=ensemble)
    short = workspace_id.replace("-", "")[:12]
    container_name = f"oc-{slot_id}-{short}"
    password = secrets.token_urlsafe(32)
    host_port = workspace_host_port(slot_id)

    # Defensive cleanup in case a prior crash left the slot's name behind.
    _run(["rm", "-f", container_name], check=False)
    _run(["network", "rm", "-f", workspace_network_name(container_name)], check=False)
    clear_workspace_stop_reason(user_id, project_slug)
    write_workspace_secret(user_id, project_slug, password)

    marker = _ensemble_runtime_marker(user_id, project_slug)
    if ensemble:
        # Ensemble's dashboard has no authentication and must bind 0.0.0.0 to
        # be published, so such a workspace gets a private network: no other
        # workspace container can reach it. Only the host (via the
        # loopback-published port, i.e. the gateway) can.
        network = workspace_network_name(container_name)
        ensure_workspace_network(network)
        marker.write_text("1\n", encoding="utf-8")
    else:
        ensure_network()
        network = settings.podman_network
        marker.unlink(missing_ok=True)

    args = [
        "run", "-d",
        "--name", container_name,
        "--network", network,
        # The gateway is a native user service, so expose OpenCode only on
        # loopback. Nothing outside the host can connect directly to this port.
        "--publish", f"127.0.0.1:{host_port}:4096",
        "--memory", settings.workspace_memory,
        "--cpus", str(settings.workspace_cpus),
        "--pids-limit", str(settings.workspace_pids_limit),
        "--security-opt", "no-new-privileges",
        "--cap-drop", "ALL",
        "--userns", "keep-id:uid=10001,gid=10001",
        "--read-only",
        "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g,mode=1777",
        "--tmpfs", "/home/opencode/.cache:rw,nosuid,nodev,size=512m,mode=1777",
        "--volume", f"{workspace}:/workspace:rw,Z",
        "--volume", f"{data}:/home/opencode/.local/share/opencode:rw,Z",
        "--volume", f"{state}:/home/opencode/.local/state:rw,Z",
        "--volume", f"{config}:/home/opencode/.config/opencode:rw,Z",
        "--env", "HOME=/home/opencode",
        "--env", "XDG_DATA_HOME=/home/opencode/.local/share",
        "--env", "XDG_STATE_HOME=/home/opencode/.local/state",
        "--env", "XDG_CACHE_HOME=/home/opencode/.cache",
        "--env", "XDG_CONFIG_HOME=/home/opencode/.config",
        "--env", "OPENCODE_SERVER_USERNAME=opencode",
        "--env", f"OPENCODE_SERVER_PASSWORD={password}",
        # The root FS is read-only, so npm's default ~/.npm cache fails with
        # EROFS whenever OpenCode installs a plugin or config dependency.
        "--env", "npm_config_cache=/home/opencode/.cache/npm",
    ]
    if ensemble:
        write_ensemble_dashboard_config(config)
        if settings.opencode_ensemble_dashboard:
            args.extend([
                "--publish",
                f"127.0.0.1:{workspace_dashboard_port(slot_id)}:{ENSEMBLE_DASHBOARD_CONTAINER_PORT}",
            ])
    if managed_config is not None:
        args.extend([
            "--volume", f"{managed_config}:/etc/opencode/opencode.json:ro,Z",
        ])
    if settings.opencode_cors:
        args.extend(["--env", f"OPENCODE_CORS={settings.opencode_cors}"])
    args.extend([
        settings.workspace_image,
        "serve", "--hostname", "0.0.0.0", "--port", "4096"
    ])
    _run(args)
    try:
        wait_workspace_ready(container_name, host_port, password)
    except Exception:
        _run(["rm", "-f", container_name], check=False)
        _run(["network", "rm", "-f", workspace_network_name(container_name)], check=False)
        raise
    touch_workspace_activity(user_id, project_slug)
    return RuntimeResult(container_name=container_name, basic_password=password, host_port=host_port)


def stop_workspace(container_name: str | None) -> None:
    if not container_name:
        return
    _run(["rm", "-f", container_name], check=False)
    # Private per-workspace network (Ensemble workspaces); no-op otherwise.
    _run(["network", "rm", "-f", workspace_network_name(container_name)], check=False)


def container_running(container_name: str | None) -> bool:
    if not container_name:
        return False
    cp = _run(["inspect", "-f", "{{.State.Running}}", container_name], check=False)
    return cp.returncode == 0 and cp.stdout.strip() == "true"


def container_has_workspace_port(container_name: str | None, slot_id: int | None) -> bool:
    """Return True when the runtime exposes slot's expected loopback port."""
    if not container_name or slot_id is None:
        return False
    cp = _run(["port", container_name, "4096/tcp"], check=False)
    if cp.returncode != 0:
        return False
    expected = f"127.0.0.1:{workspace_host_port(slot_id)}"
    return any(line.strip() == expected for line in cp.stdout.splitlines())
