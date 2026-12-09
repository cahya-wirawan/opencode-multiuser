import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app import gateway, portal, runtime

PLUGIN = "file:///opt/opencode-plugins/node_modules/@hueyexe/opencode-ensemble"


@pytest.fixture
def ensemble_on(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(runtime.settings, "data_root", str(tmp_path))
    monkeypatch.setattr(runtime.settings, "opencode_enabled_providers", "")
    monkeypatch.setattr(runtime.settings, "opencode_disabled_providers", "")
    monkeypatch.setattr(runtime.settings, "opencode_ensemble_enabled", True)
    monkeypatch.setattr(runtime.settings, "opencode_ensemble_dashboard", True)
    monkeypatch.setattr(runtime.settings, "workspace_dashboard_port_base", 42000)
    monkeypatch.setattr(runtime.settings, "podman_network", "opencode-net")
    return tmp_path


# --- managed config variants ------------------------------------------------

def test_ensemble_variant_registers_plugin_and_worktree_permission(ensemble_on):
    path = runtime.managed_opencode_config_path(ensemble=True)
    assert path.name == "opencode-ensemble.json"
    policy = json.loads(path.read_text())
    assert policy["plugin"] == [PLUGIN]
    assert policy["permission"]["external_directory"] == {
        "/home/opencode/.local/share/opencode/worktree/**": "allow"
    }


def test_plain_variant_has_no_plugin(ensemble_on, monkeypatch):
    monkeypatch.setattr(runtime.settings, "opencode_enabled_providers", "anthropic")
    path = runtime.managed_opencode_config_path(ensemble=False)
    assert path.name == "opencode.json"
    assert "plugin" not in json.loads(path.read_text())


def test_ensemble_variant_ignored_when_platform_disabled(ensemble_on, monkeypatch):
    monkeypatch.setattr(runtime.settings, "opencode_ensemble_enabled", False)
    assert runtime.managed_opencode_config_path(ensemble=True) is None


# --- per-workspace preference -----------------------------------------------

def test_preference_defaults_off_and_round_trips(ensemble_on):
    assert runtime.workspace_ensemble_requested("u1", "proj") is False
    runtime.set_workspace_ensemble("u1", "proj", True)
    assert runtime.workspace_ensemble_requested("u1", "proj") is True
    assert runtime.workspace_ensemble_requested("u1", "other") is False
    runtime.set_workspace_ensemble("u1", "proj", False)
    assert runtime.workspace_ensemble_requested("u1", "proj") is False


def test_preference_ignored_when_platform_disabled(ensemble_on, monkeypatch):
    runtime.set_workspace_ensemble("u1", "proj", True)
    monkeypatch.setattr(runtime.settings, "opencode_ensemble_enabled", False)
    assert runtime.workspace_ensemble_requested("u1", "proj") is False


# --- container start ----------------------------------------------------------

def _start(monkeypatch) -> list[list[str]]:
    monkeypatch.setattr(runtime.settings, "workspace_ready_timeout_seconds", 1)
    commands: list[list[str]] = []

    def fake_run(args, check=True):
        commands.append(args)
        # "network exists" -> pretend it does not exist yet
        rc = 1 if args[:2] == ["network", "exists"] else 0
        return SimpleNamespace(returncode=rc, stdout="", stderr="")

    monkeypatch.setattr(runtime, "_run", fake_run)
    monkeypatch.setattr(runtime, "wait_workspace_ready", lambda *a, **k: None)
    runtime.start_workspace("u1", "proj", "0123456789abcdef", 3)
    return commands


def _run_args(commands):
    return next(c for c in commands if c and c[0] == "run")


def _opt(args, flag):
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


def test_opted_out_workspace_is_unchanged(monkeypatch, ensemble_on):
    commands = _start(monkeypatch)
    args = _run_args(commands)
    assert _opt(args, "--network") == ["opencode-net"]
    assert not any(a.endswith(":4747") for a in args)
    assert not any("opencode-ensemble.json" in a for a in args)
    assert "npm_config_cache=/home/opencode/.cache/npm" in args
    assert not runtime.workspace_runs_ensemble("u1", "proj")


def test_opted_in_workspace_gets_plugin_dashboard_and_private_network(monkeypatch, ensemble_on):
    runtime.set_workspace_ensemble("u1", "proj", True)
    cfg_dir = ensemble_on / "users" / "u1" / "proj" / "opencode-config"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "ensemble.json").write_text(json.dumps({"timeoutMs": 5, "dashboardHost": "x"}))

    commands = _start(monkeypatch)
    args = _run_args(commands)

    assert ["network", "create", "oc-3-0123456789ab-net"] in commands
    assert _opt(args, "--network") == ["oc-3-0123456789ab-net"]
    assert "127.0.0.1:42003:4747" in _opt(args, "--publish")
    assert any(v.endswith("opencode-ensemble.json:/etc/opencode/opencode.json:ro,Z") for v in _opt(args, "--volume"))
    assert json.loads((cfg_dir / "ensemble.json").read_text()) == {
        "timeoutMs": 5, "dashboardHost": "0.0.0.0", "dashboardPort": 4747,
    }
    assert runtime.workspace_runs_ensemble("u1", "proj")


def test_dashboard_can_be_disabled_platform_wide(monkeypatch, ensemble_on):
    monkeypatch.setattr(runtime.settings, "opencode_ensemble_dashboard", False)
    runtime.set_workspace_ensemble("u1", "proj", True)
    args = _run_args(_start(monkeypatch))
    assert not any(a.endswith(":4747") for a in args)
    cfg = ensemble_on / "users" / "u1" / "proj" / "opencode-config" / "ensemble.json"
    assert json.loads(cfg.read_text()) == {"dashboardPort": 0}


def test_opting_out_clears_runtime_marker(monkeypatch, ensemble_on):
    runtime.set_workspace_ensemble("u1", "proj", True)
    _start(monkeypatch)
    runtime.set_workspace_ensemble("u1", "proj", False)
    _start(monkeypatch)
    assert not runtime.workspace_runs_ensemble("u1", "proj")


def test_stop_removes_private_network(monkeypatch):
    commands = []
    monkeypatch.setattr(runtime, "_run", lambda args, check=True: commands.append(args))
    runtime.stop_workspace("oc-3-abc")
    assert commands == [["rm", "-f", "oc-3-abc"], ["network", "rm", "-f", "oc-3-abc-net"]]


# --- idle reaper helper -----------------------------------------------------

def _make_db(path: Path, member_status: str, execution_status: str, team_status: str = "active"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE team (id TEXT PRIMARY KEY, status TEXT)")
        conn.execute("CREATE TABLE team_member (team_id TEXT, name TEXT, status TEXT, execution_status TEXT)")
        conn.execute("INSERT INTO team VALUES ('t1', ?)", (team_status,))
        conn.execute("INSERT INTO team_member VALUES ('t1', 'alice', ?, ?)", (member_status, execution_status))


@pytest.mark.parametrize(
    ("member", "execution", "team", "busy"),
    [
        ("busy", "running", "active", True),
        ("ready", "starting", "active", True),
        ("ready", "completed", "active", False),
        ("busy", "running", "archived", False),
    ],
)
def test_ensemble_team_busy(monkeypatch, ensemble_on, member, execution, team, busy):
    runtime.set_workspace_ensemble("u1", "proj", True)
    _start(monkeypatch)
    _make_db(ensemble_on / "users" / "u1" / "proj" / "opencode-config" / "ensemble.db", member, execution, team)
    assert runtime.ensemble_team_busy("u1", "proj") is busy


def test_ensemble_team_busy_false_when_runtime_without_ensemble(ensemble_on):
    _make_db(ensemble_on / "users" / "u1" / "proj" / "opencode-config" / "ensemble.db", "busy", "running")
    assert runtime.ensemble_team_busy("u1", "proj") is False


# --- gateway / portal ---------------------------------------------------------

def _ws(monkeypatch, runs: bool):
    monkeypatch.setattr(gateway, "selected_workspace_for_request", lambda *a: SimpleNamespace(slot_id=1, project_slug="p"))
    monkeypatch.setattr(gateway, "workspace_runs_ensemble", lambda *a: runs)


def test_dashboard_proxy_404_when_workspace_has_no_ensemble(monkeypatch):
    _ws(monkeypatch, runs=False)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(gateway.proxy_ensemble_dashboard(SimpleNamespace(), SimpleNamespace(id="u"), None, ""))
    assert exc.value.status_code == 404


def test_dashboard_proxy_rejects_unknown_paths(monkeypatch):
    _ws(monkeypatch, runs=True)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(gateway.proxy_ensemble_dashboard(SimpleNamespace(), SimpleNamespace(id="u"), None, "../etc"))
    assert exc.value.status_code == 404


def test_portal_link_only_for_ensemble_workspaces(monkeypatch):
    monkeypatch.setattr(runtime.settings, "opencode_ensemble_dashboard", True)
    assert "/_ensemble/" not in portal.portal_markup("p")
    assert "/_ensemble/" in portal.portal_markup("p", ensemble=True)
    monkeypatch.setattr(runtime.settings, "opencode_ensemble_dashboard", False)
    assert "/_ensemble/" not in portal.portal_markup("p", ensemble=True)
