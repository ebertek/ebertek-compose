"""Install the Pleiades MCP client entries into the local Codex user config."""

import argparse
import asyncio
import json
import os
import re
import tempfile
from pathlib import Path

URL_ONLY_SERVERS = {
    "homeassistant": "https://hass.ebi.nu/api/mcp",
    "openaiDeveloperDocs": "https://developers.openai.com/mcp",
}
PRIVATE_ENDPOINTS = {
    "grafana": "http://10.4.21.103:8000/mcp",
    "yggflare": "http://127.0.0.1:8788/mcp",
}
GRAFANA_HOST = "localhost:8000"


def load_tokens(secrets: Path) -> dict[str, str]:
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


def write_private(path: Path, contents: str, mode: int) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def prepare_servers(servers: dict, auth_dir: Path) -> dict:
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


async def send(process, request: dict) -> None:
    process.stdin.write((json.dumps(request) + "\n").encode())
    await process.stdin.drain()


async def rpc(process, request_id: int, method: str, params: dict) -> dict:
    await send(process, {"id": request_id, "method": method, "params": params})
    while line := await asyncio.wait_for(process.stdout.readline(), timeout=20):
        response = json.loads(line)
        if response.get("id") == request_id:
            if "error" in response:
                error = response["error"]
                code = (error.get("data") or {}).get("config_write_error_code")
                raise ValueError(f"Codex {method} failed ({code or error['code']})")
            return response["result"]
    raise ValueError(f"Codex app server stopped during {method}")


async def install(codex_home: Path, tokens: dict[str, str]) -> None:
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
        config = await rpc(process, 2, "config/read", {"includeLayers": True})
        user_layer = next(
            layer for layer in config["layers"] if layer["name"]["type"] == "user"
        )
        servers = user_layer["config"].get("mcp_servers", {})
        auth_dir = codex_home / "mcp-auth"
        updated = prepare_servers(servers, auth_dir)

        auth_dir.mkdir(mode=0o700, exist_ok=True)
        stat = auth_dir.stat()
        if auth_dir.is_symlink() or stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            raise ValueError(
                "Codex mcp-auth must be a private directory owned by this user"
            )
        for name, token in tokens.items():
            path = auth_dir / f"{name}-caller"
            write_private(
                path.with_suffix(".json"),
                json.dumps({"Authorization": f"Bearer {token}"}) + "\n",
                0o600,
            )
            write_private(path, '#!/bin/sh\nexec cat -- "$0.json"\n', 0o700)

        edits = [
            {
                "keyPath": f"mcp_servers.{name}",
                "mergeStrategy": "replace",
                "value": entry,
            }
            for name, entry in updated.items()
            if entry != servers.get(name)
        ]
        if edits:
            await rpc(
                process,
                3,
                "config/batchWrite",
                {"edits": edits, "expectedVersion": user_layer["version"]},
            )
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("secrets_checkout", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    codex_home = Path(
        os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))
    ).resolve()
    try:
        tokens = load_tokens(args.secrets_checkout)
        codex_home.mkdir(parents=True, exist_ok=True)
        if not os.access(codex_home, os.W_OK):
            raise PermissionError(f"Codex home is read-only: {codex_home}")
        asyncio.run(install(codex_home, tokens))
    except (OSError, ValueError, TimeoutError) as error:
        raise SystemExit(f"Pleiades MCP setup failed: {error}") from None
    print("Pleiades MCP client configuration ready. Verify in a new Codex session.")


if __name__ == "__main__":
    main()
