"""Enterprise CLI wiring and the documented bootstrap flow (ENT-03/ENT-05/ENT-08).

`ogx enterprise init` and `ogx enterprise org-create` head the bootstrap sequence
in `docs/INSTALLATION.md` and `docs/ENTERPRISE_AUTHENTICATION.md`. Both were
implemented in `cmd_enterprise` but were never registered on the argument
parser, so a fresh install could not create an organization - and therefore
could not issue a service token for `ogx serve`, which prints exactly that
instruction when it starts.

These tests pin the parser wiring and prove the bootstrap works end to end:
CLI commands, a real token, and an authenticated request against the API.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import re
import threading
from pathlib import Path

from ogx.api.server import ApiContext, create_server
from ogx.cli import build_parser, main
from ogx.enterprise.store import EnterpriseStore

CLI_SOURCE = Path(__file__).resolve().parents[1] / "src" / "ogx" / "cli.py"


def _run(argv: list[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def _enterprise_choices(parser) -> set[str]:
    group = next(
        action for action in parser._actions
        if getattr(action, "choices", None) and "enterprise" in action.choices
    )
    subcommands = next(
        action for action in group.choices["enterprise"]._actions
        if getattr(action, "choices", None)
    )
    return set(subcommands.choices)


def _get(port: int, path: str, token: str):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {token}"})
        response = connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else None
    finally:
        connection.close()


def test_every_handled_enterprise_action_has_a_subcommand():
    registered = _enterprise_choices(build_parser())
    handled = set(re.findall(r'args\.enterprise_action == "([^"]+)"',
                             CLI_SOURCE.read_text(encoding="utf-8")))
    assert handled <= registered, f"unregistered: {sorted(handled - registered)}"
    assert {"init", "org-create"} <= registered


def test_documented_bootstrap_issues_a_token_the_api_accepts(tmp_path, monkeypatch):
    monkeypatch.setenv("OGX_HOME", str(tmp_path / "home"))

    code, output, error = _run(["enterprise", "init"])
    assert code == 0, error
    assert "enterprise" in output.lower()

    code, output, error = _run([
        "enterprise", "org-create", "--slug", "acme", "--name", "Acme Inc",
        "--owner-subject", "owner@example.com",
    ])
    assert code == 0, error
    organization_id = json.loads(output)["organization_id"]

    code, output, error = _run([
        "enterprise", "service-account-create", "--org", organization_id,
        "--name", "ci", "--role", "admin",
        "--scopes", "organization.read,project.read",
        "--actor-subject", "owner@example.com",
    ])
    assert code == 0, error
    account_id = json.loads(output)["account_id"]

    code, output, error = _run([
        "enterprise", "token-issue", "--org", organization_id,
        "--account", account_id, "--actor-subject", "owner@example.com", "--json",
    ])
    assert code == 0, error
    token = json.loads(output)["token"]

    context = ApiContext(store=EnterpriseStore(), rate_limit=100)
    server = create_server(context, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, body = _get(server.server_address[1], "/api/v1/organizations", token)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)

    assert status == 200, body
    assert organization_id in json.dumps(body)
