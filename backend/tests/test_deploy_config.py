"""Static checks on deployment config (docs/SECURITY.md findings stay fixed)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / "frontend" / "nginx.conf").exists():  # pragma: no cover - partial checkout
    pytest.skip("repository root not available", allow_module_level=True)


def _nginx() -> str:
    return (ROOT / "frontend" / "nginx.conf").read_text()


def _csp() -> dict[str, list[str]]:
    m = re.search(r'add_header Content-Security-Policy "([^"]+)" always;', _nginx())
    assert m, "nginx.conf must send a CSP"
    out: dict[str, list[str]] = {}
    for directive in m.group(1).split(";"):
        name, *values = directive.split()
        out[name] = values
    return out


def test_backend_image_runs_unprivileged_with_healthcheck() -> None:
    lines = (ROOT / "backend" / "Dockerfile").read_text().splitlines()
    users = [ln.split()[1] for ln in lines if ln.startswith("USER ")]
    assert users and users[-1] not in ("root", "0")
    user_at = max(i for i, ln in enumerate(lines) if ln.startswith("USER "))
    cmd_at = max(i for i, ln in enumerate(lines) if ln.startswith("CMD "))
    assert user_at < cmd_at
    assert any(ln.startswith("HEALTHCHECK") for ln in lines)
    assert "--ws-max-size" in "\n".join(lines)


def test_nginx_sends_security_headers() -> None:
    conf = _nginx()
    for header in (
        'X-Content-Type-Options "nosniff"',
        "Referrer-Policy",
        'X-Frame-Options "DENY"',
        "Permissions-Policy",
    ):
        assert f"add_header {header}" in conf
    assert "server_tokens off;" in conf
    # add_header inside a location would silently drop the server-level headers.
    for block in re.findall(r"location [^{]+\{([^}]*)\}", conf):
        assert "add_header" not in block


def test_csp_is_strict_but_allows_the_map_tiles_and_websocket() -> None:
    csp = _csp()
    assert csp["default-src"] == ["'self'"]
    assert csp["script-src"] == ["'self'"]  # no unsafe-inline / unsafe-eval for scripts
    assert csp["frame-ancestors"] == ["'none'"]
    assert csp["object-src"] == ["'none'"]
    assert "'self'" in csp["connect-src"]  # same-origin /api and /ws/live
    mapview = (ROOT / "frontend" / "src" / "map" / "MapView.tsx").read_text()
    tile = re.search(r'TILE_URL = "https://([^/"]+)/', mapview)
    assert tile, "TILE_URL not found in MapView.tsx"
    host = tile.group(1).replace("{s}", "a")
    allowed = [s.removeprefix("https://") for s in csp["img-src"] if s.startswith("https://")]
    assert any(
        host == pat or (pat.startswith("*.") and host.endswith(pat[1:])) for pat in allowed
    ), f"tile host {host} not in img-src {allowed}"


def _workflows() -> dict[str, Any]:
    wf_dir = ROOT / ".github" / "workflows"
    return {p.name: yaml.safe_load(p.read_text()) for p in sorted(wf_dir.glob("*.yml"))}


def test_workflows_use_least_privilege() -> None:
    workflows = _workflows()
    assert workflows
    for name, wf in workflows.items():
        top = wf.get("permissions")
        assert top == {"contents": "read"}, f"{name}: top-level permissions must be read-only"
        for job_name, job in wf["jobs"].items():
            perms = job.get("permissions", {})
            assert perms != "write-all", f"{name}:{job_name}"
            for step in job.get("steps", []):
                if str(step.get("uses", "")).startswith("actions/checkout@"):
                    assert step.get("with", {}).get("persist-credentials") is False, (
                        f"{name}:{job_name}: checkout must not persist the token"
                    )


def test_only_the_frontend_is_published_beyond_loopback() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    for name, service in compose["services"].items():
        for port in service.get("ports", []):
            if name != "frontend":
                assert str(port).startswith("127.0.0.1:"), f"{name} publishes {port}"
