"""Install the Pleiades Codex workflow and MCP client configuration."""

import argparse
import asyncio
import json
import os
import re
import stat
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic

URL_ONLY_SERVERS = {
    "homeassistant": "https://hass.ebi.nu/api/mcp",
    "openaiDeveloperDocs": "https://developers.openai.com/mcp",
}
PRIVATE_ENDPOINTS = {
    "grafana": "http://10.4.21.103:8000/mcp",
    "yggflare": "http://127.0.0.1:8788/mcp",
}
GRAFANA_HOST = "localhost:8000"
GUIDANCE_START = "<!-- BEGIN ygg-ops Codex guidance -->"
GUIDANCE_END = "<!-- END ygg-ops Codex guidance -->"
GUIDANCE = """For tasks concerning ebertek-compose, ebertek-compose-secrets, ygg-compose,
ygg-ops, or their deployments, monitoring, recovery, configuration, or
maintenance, follow this workflow regardless of the starting directory.

- Before substantive work, read `{operations_guide}` and the relevant
  runbooks and dated evidence. Also follow the instructions in the repository
  being changed. Verify current source and runtime evidence before drawing
  conclusions from older reports.
- Before completion, reconcile verified outcomes, decisions, remaining
  operational work, and source PRs into ygg-ops. Update the relevant existing
  documentation or add a dated report when warranted. If it already covers
  the outcome, report that it is current. Distinguish implemented, merged,
  deployed, and observed states.
- Keep confidential configuration and raw sensitive evidence in their
  appropriate private locations. Never copy the private knowledge base or
  secrets-repository contents into public source."""
READ_ONLY_PROBES = {
    "openaiDeveloperDocs": ("search_openai_docs", {"query": "Codex MCP", "limit": 1}),
    "homeassistant": (
        "config__get_config_entries",
        {"domain": ["mcp_server"], "status": "loaded"},
    ),
    "grafana": ("list_datasources", {}),
    "yggflare": ("get_yggflare_health", {}),
}


def load_tokens(secrets: Path) -> dict[str, str]:
    """Read and validate the two caller tokens from the private source."""
    grafana = (secrets / "ygg-mon/grafana-mcp.env").read_text(encoding="utf-8")
    match = re.search(r"^MCP_GRAFANA_SERVER_TOKEN=([^\r\n]+)$", grafana, re.MULTILINE)
    tokens = {
        "grafana": match[1].strip().strip("\"'") if match else "",
        "yggflare": (secrets / "ygg-core/yggflare_mcp-token-codex.txt")
        .read_text(encoding="utf-8")
        .strip(),
    }
    for name, token in tokens.items():
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ValueError(f"Invalid {name} caller token in the private source")
    return tokens


def write_if_changed(path: Path, contents: bytes, mode: int) -> bool:
    """Atomically update a file only when its content or mode differs."""
    if (
        path.exists()
        and path.read_bytes() == contents
        and stat.S_IMODE(path.stat().st_mode) == mode
    ):
        return False
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return True


def guidance_updates(codex_home: Path, operations_guide: Path) -> list:
    """Prepare updates for the fallback guide and any nonempty override."""
    updates = []
    for filename in ("AGENTS.md", "AGENTS.override.md"):
        path = (codex_home / filename).resolve()
        exists = path.exists()
        original_bytes = path.read_bytes() if exists else None
        original = original_bytes.decode("utf-8") if original_bytes is not None else ""
        if filename == "AGENTS.override.md" and not original.strip():
            continue
        newline = "\r\n" if "\r\n" in original else "\n"
        block = "\n".join(
            (
                GUIDANCE_START,
                GUIDANCE.format(operations_guide=operations_guide),
                GUIDANCE_END,
            )
        ).replace("\n", newline)
        start, end = original.find(GUIDANCE_START), original.find(GUIDANCE_END)
        if start == end == -1:
            separator = (
                ""
                if not original
                else newline * (1 if original.endswith(newline) else 2)
            )
            updated = original + separator + block + newline
        elif (
            0 <= start < end
            and original.count(GUIDANCE_START) == original.count(GUIDANCE_END) == 1
        ):
            updated = original[:start] + block + original[end + len(GUIDANCE_END) :]
        else:
            raise ValueError(
                f"Unmatched or repeated Ygg guidance markers in {filename}"
            )
        mode = stat.S_IMODE(path.stat().st_mode) if exists else 0o600
        updates.append((path, original_bytes, updated.encode("utf-8"), mode))
    return updates


def workflow_defaults(config: dict) -> dict:
    """Use the session's configured permission format."""
    legacy = any(
        config.get(key) is not None
        for key in ("sandbox_mode", "sandbox_workspace_write")
    )
    profile = config.get("default_permissions") is not None or (
        bool(config.get("permissions")) and not legacy
    )
    if profile and legacy:
        raise ValueError(
            "Codex configuration mixes default_permissions with legacy sandbox settings"
        )
    if profile:
        return {
            "default_permissions": ":danger-full-access",
            "approval_policy": "never",
        }
    return {"sandbox_mode": "danger-full-access", "approval_policy": "never"}


def prepare_servers(servers: dict, auth_dir: Path) -> dict:
    """Build the four client entries while preserving existing settings."""
    updated = {}
    for name, url in PRIVATE_ENDPOINTS.items():
        current = servers.get(name, {})
        if current and current.get("url") != url:
            raise ValueError(f"Review the existing {name} endpoint before setup")
        entry = current | {
            "url": url,
            "http_headers_helper": str(auth_dir / f"{name}-caller"),
            "http_headers_helper_env_vars": [],
        }
        if name == "grafana":
            # Codex reserves Host in helper output. Its static header supplies
            # the authority already accepted by the Grafana listener.
            entry["http_headers"] = current.get("http_headers", {}) | {
                "Host": GRAFANA_HOST
            }
        updated[name] = entry

    existing_urls = {entry.get("url") for entry in servers.values()}
    for name, url in URL_ONLY_SERVERS.items():
        if name not in servers and url not in existing_urls:
            updated[name] = {"url": url}
    return updated


def check_private_auth(servers: dict) -> None:
    """Reject explicit credentials that would override the selected helpers."""
    for name, url in PRIVATE_ENDPOINTS.items():
        entry = servers.get(name, {})
        if entry and entry.get("url") != url:
            raise ValueError(f"Review the effective {name} endpoint before setup")
        headers = entry.get("http_headers", {}) | entry.get("env_http_headers", {})
        if (
            entry.get("bearer_token_env_var")
            or entry.get("auth")
            or any(header.lower() == "authorization" for header in headers)
        ):
            raise ValueError(
                f"Explicit authentication would override the {name} helper"
            )


async def send(process: asyncio.subprocess.Process, request: dict) -> None:
    """Send one JSON-RPC message on the app server's input stream."""
    stream = process.stdin
    assert stream is not None
    stream.write((json.dumps(request) + "\n").encode())
    await stream.drain()


async def rpc(
    process: asyncio.subprocess.Process, request_id: int, method: str, params: dict
) -> dict:
    """Wait for the matching response without printing server payloads."""
    await send(process, {"id": request_id, "method": method, "params": params})
    stream = process.stdout
    assert stream is not None
    while line := await asyncio.wait_for(stream.readline(), timeout=20):
        response = json.loads(line)
        if response.get("id") == request_id:
            if "error" in response:
                error = response["error"]
                data = error.get("data")
                code = (
                    data.get("config_write_error_code")
                    if isinstance(data, dict)
                    else None
                )
                raise ValueError(f"Codex {method} failed ({code or error['code']})")
            return response["result"]
    raise ValueError(f"Codex app server stopped during {method}")


@asynccontextmanager
async def codex_app_server(codex_home: Path):
    """Start and initialize an independent Codex app server."""
    process = await asyncio.create_subprocess_exec(
        "codex",
        "app-server",
        "--listen",
        "stdio://",
        env=os.environ | {"CODEX_HOME": str(codex_home)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=1024 * 1024,
    )
    try:
        await rpc(
            process,
            1,
            "initialize",
            {"clientInfo": {"name": "pleiades-mcp-setup", "version": "1.0"}},
        )
        await send(process, {"method": "initialized"})
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()


async def install(codex_home: Path, tokens: dict[str, str] | None) -> bool:
    """Reconcile the workflow and, when requested, the MCP client entries."""
    operations_guide = Path.home() / "GitHub/ygg-ops/AGENTS.md"
    if not operations_guide.is_file():
        raise ValueError(f"Missing operational guidance: {operations_guide}")
    guidance = guidance_updates(codex_home, operations_guide)
    changed = await configure_client(codex_home, tokens)
    for path, original, contents, mode in guidance:
        current = path.read_bytes() if path.exists() else None
        if current == contents:
            continue
        if current != original or (
            current is not None and stat.S_IMODE(path.stat().st_mode) != mode
        ):
            raise ValueError(f"{path.name} changed during setup; rerun to reconcile it")
        changed |= write_if_changed(path, contents, mode)
    return changed


async def configure_client(codex_home: Path, tokens: dict[str, str] | None) -> bool:
    """Apply version-checked edits through Codex's TOML config API."""
    changed = False
    async with codex_app_server(codex_home) as process:
        config = await rpc(
            process, 2, "config/read", {"includeLayers": True, "cwd": str(Path.home())}
        )
        user_layer = next(
            layer for layer in config["layers"] if layer["name"]["type"] == "user"
        )
        user_config = user_layer["config"]
        defaults = workflow_defaults(config["config"])
        requirements = await rpc(process, 3, "configRequirements/read", {})
        requirements = requirements.get("requirements") or {}
        check_managed_requirements(requirements)
        edits = [
            {"keyPath": key, "mergeStrategy": "replace", "value": value}
            for key, value in defaults.items()
            if user_config.get(key) != value
        ]
        if tokens is not None:
            check_private_auth(config["config"].get("mcp_servers", {}))
            auth_dir = codex_home / "mcp-auth"
            servers = user_config.get("mcp_servers", {})
            updated = prepare_servers(servers, auth_dir)
            changed = install_helpers(auth_dir, tokens)
            edits.extend(
                {
                    "keyPath": f"mcp_servers.{name}",
                    "mergeStrategy": "replace",
                    "value": entry,
                }
                for name, entry in updated.items()
                if entry != servers.get(name)
            )
        if edits:
            await rpc(
                process,
                4,
                "config/batchWrite",
                {"edits": edits, "expectedVersion": user_layer["version"]},
            )
            changed = True
    return changed


def check_managed_requirements(requirements: dict) -> None:
    """Respect any managed allowlists reported by Codex."""
    for field, value in (
        ("allowedApprovalPolicies", "never"),
        ("allowedSandboxModes", "danger-full-access"),
        ("allowedPermissionProfiles", ":danger-full-access"),
    ):
        allowed = requirements.get(field)
        if isinstance(allowed, dict):
            permitted = bool(allowed.get(value))
        else:
            permitted = allowed is None or value in allowed
        if not permitted:
            raise ValueError(f"Managed Codex requirements ({field}) exclude {value}")


def install_helpers(auth_dir: Path, tokens: dict[str, str]) -> bool:
    """Reconcile the private caller helpers without rewriting matching files."""
    auth_dir.mkdir(mode=0o700, exist_ok=True)
    metadata = auth_dir.stat()
    if (
        auth_dir.is_symlink()
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
    ):
        raise ValueError(
            "Codex mcp-auth must be a private directory owned by this user"
        )
    changed = False
    for name, token in tokens.items():
        path = auth_dir / f"{name}-caller"
        header = json.dumps({"Authorization": f"Bearer {token}"}) + "\n"
        changed |= write_if_changed(path.with_suffix(".json"), header.encode(), 0o600)
        changed |= write_if_changed(path, b'#!/bin/sh\nexec cat -- "$0.json"\n', 0o700)
    return changed


async def discover(
    process: asyncio.subprocess.Process, request_id: int, thread: str, name: str
) -> dict:
    """Read a server's tool catalog and wait for startup to settle."""
    deadline = monotonic() + 30
    while True:
        snapshot = await rpc(
            process,
            request_id,
            "mcpServerStatus/list",
            {"threadId": thread, "serverName": name, "detail": "toolsAndAuthOnly"},
        )
        row: dict = next(
            (entry for entry in snapshot["data"] if entry["name"] == name), {}
        )
        state = row.get("runtimeStatus")
        if state not in {"notStarted", "starting"} or monotonic() >= deadline:
            return row
        await asyncio.sleep(1)


def check_installed_credentials(servers: dict, codex_home: Path, tokens: dict) -> None:
    """Check effective helper paths and credentials against their source."""
    check_private_auth(servers)
    for name, token in tokens.items():
        helper = codex_home / "mcp-auth" / f"{name}-caller"
        current = servers.get(name, {})
        if current.get("http_headers_helper") != str(helper):
            raise ValueError(f"Unexpected effective {name} header helper")
        headers = json.loads(helper.with_suffix(".json").read_bytes())
        if headers != {"Authorization": f"Bearer {token}"}:
            raise ValueError(
                f"Installed {name} credential differs from the private source"
            )
    if servers["grafana"].get("http_headers", {}).get("Host") != GRAFANA_HOST:
        raise ValueError("Grafana is missing its expected static Host header")


async def probe(
    process: asyncio.subprocess.Process, request_id: int, thread: str, name: str
) -> None:
    """Validate one live connection and run its specified read-only call."""
    expected_urls = URL_ONLY_SERVERS | PRIVATE_ENDPOINTS
    row = await discover(process, request_id, thread, name)
    if row.get("httpUrl") != expected_urls[name]:
        raise ValueError("expected endpoint is missing from this session")
    if name in PRIVATE_ENDPOINTS and row.get("authStatus") in {
        "bearerToken",
        "oAuth",
        "notLoggedIn",
    }:
        raise ValueError("another credential is configured or cached")
    if row.get("runtimeStatus") != "connected" or row.get("serverCapabilities") is None:
        state = row.get("runtimeStatus") or "unavailable"
        raise ValueError(f"initialization state is {state}")
    tools = row.get("tools", {})
    tool, arguments = READ_ONLY_PROBES[name]
    if tool not in tools:
        raise ValueError(f"initialized, but did not discover {tool}")
    result = await rpc(
        process,
        request_id + 1,
        "mcpServer/tool/call",
        {"threadId": thread, "server": name, "tool": tool, "arguments": arguments},
    )
    if result.get("isError") or not (
        result.get("content") or result.get("structuredContent")
    ):
        raise ValueError(
            f"initialized and discovered {len(tools)} tools, but {tool} failed"
        )
    print(f"{name}: initialized, {len(tools)} tools discovered, {tool} succeeded")


async def verify(codex_home: Path, tokens: dict[str, str]) -> bool:
    """Report verification results from a fresh ephemeral Codex thread."""
    passed = True
    async with codex_app_server(codex_home) as process:
        config = await rpc(process, 2, "config/read", {"includeLayers": False})
        servers = config["config"].get("mcp_servers", {})
        check_installed_credentials(servers, codex_home, tokens)
        started = await rpc(process, 3, "thread/start", {"ephemeral": True})
        thread = started["thread"]["id"]
        for index, name in enumerate(READ_ONLY_PROBES):
            try:
                await probe(process, 4 + 2 * index, thread, name)
            except (ValueError, TimeoutError) as error:
                print(f"{name}: {error or 'Codex request timed out'}")
                passed = False
    return passed


def main() -> None:
    """Run the installer or the live verifier."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("secrets_checkout", type=Path, nargs="?")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--verify", action="store_true", help="Test the installed connections"
    )
    modes.add_argument(
        "--workflow-only",
        action="store_true",
        help="Install guidance and defaults only",
    )
    args = parser.parse_args()
    if args.workflow_only == (args.secrets_checkout is not None):
        parser.error("Provide a secrets checkout for MCP setup or use --workflow-only")
    os.umask(0o077)
    codex_home = Path(
        os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
    ).resolve()
    try:
        tokens = None if args.workflow_only else load_tokens(args.secrets_checkout)
        codex_home.mkdir(parents=True, exist_ok=True)
        if not os.access(codex_home, os.W_OK):
            raise PermissionError(f"Codex home is read-only: {codex_home}")
        if args.verify:
            assert tokens is not None
            raise SystemExit(0 if asyncio.run(verify(codex_home, tokens)) else 1)
        changed = asyncio.run(install(codex_home, tokens))
    except (OSError, ValueError, TimeoutError) as error:
        operation = "verification" if args.verify else "setup"
        raise SystemExit(f"Pleiades MCP {operation} failed: {error}") from None
    if changed:
        print("Pleiades Codex setup updated. Start a new Codex session to use it.")
    else:
        print("NOOP: Pleiades Codex setup already matches.")


if __name__ == "__main__":
    main()
