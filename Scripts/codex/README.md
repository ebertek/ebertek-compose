# Codex setup on Pleiades

Run the setup as `d` on Pleiades with Codex 0.177.1 or later and Python 3.11 or
later. Pass the path to the reviewed `ebertek-compose-secrets` source checkout.
See that repository's README for the credential sources.

```bash
python3 Scripts/codex/setup_pleiades_mcp.py /path/to/ebertek-compose-secrets
```

Run the same command after restoring the operator's source checkouts and
installing Codex. Keep the private operations checkout at
`~/GitHub/ygg-ops`. The installer adds conditional Ygg guidance to the global
`AGENTS.md` and any nonempty global `AGENTS.override.md`. It sets local
Codex defaults to full access and approval policy `never` through the Codex
config API, using the existing sandbox or permissions-profile format.

To reconcile just the global instructions and defaults:

```bash
python3 Scripts/codex/setup_pleiades_mcp.py --workflow-only
```

Both modes respect `CODEX_HOME` (defaults to `~/.codex`). A matching setup
reports `NOOP`. Start a fresh Codex session after a change. Managed
requirements and higher-priority session and project configuration still
apply.

The full installer updates the user configuration through Codex. It adds OpenAI Docs
and Home Assistant when absent and configures the existing private listeners.
It preserves existing tool selections and disabled entries. Caller headers are
installed under `$CODEX_HOME/mcp-auth` (`~/.codex/mcp-auth` by default) with
owner-only permissions. The private checkout supplies both caller tokens on
each run.

| Codex entry           | Endpoint                            | Authentication                |
| --------------------- | ----------------------------------- | ----------------------------- |
| `openaiDeveloperDocs` | `https://developers.openai.com/mcp` | Public documentation          |
| `homeassistant`       | `https://hass.ebi.nu/api/mcp`       | Existing Home Assistant OAuth |
| `grafana`             | `http://10.4.21.103:8000/mcp`       | Grafana MCP caller token      |
| `yggflare`            | `http://127.0.0.1:8788/mcp`         | Yggflare `codex` principal    |

Grafana uses the static `Host: localhost:8000` header expected by the existing
listener allowlist. Codex reserves `Host` in helper output, so the helper only
supplies the caller's `Authorization` header. The Grafana server continues to
set the available read-only tools. Yggflare stays on loopback and uses the
existing scoped `codex` principal.

## Verify from Codex

Run the same installer with `--verify` as `d` on Pleiades. It checks the
effective authentication settings, opens a fresh ephemeral Codex thread, and
reports initialization, discovery and one read-only tool call per connection.

```bash
python3 Scripts/codex/setup_pleiades_mcp.py --verify /path/to/ebertek-compose-secrets
```

Explicit bearer configuration and cached OAuth grants can take precedence over
the private header helpers. The installer stops on an explicit credential
override. If the verifier reports a stale OAuth grant for a private listener,
clear the affected entry with `codex mcp logout grafana` or
`codex mcp logout yggflare` and verify again. Home Assistant uses its own OAuth
grant. On a headless host, run the verifier before invoking either logout
command. The verifier can use the installed helpers even when the OS keyring
cannot process an OAuth logout.

For an interactive check, start `codex --no-daemon` and use `/mcp` followed by
these calls.

- OpenAI Docs: search for `Codex MCP` with `search_openai_docs`.
- Home Assistant: query loaded `mcp_server` config entries. On a fresh host
  without the local OAuth grant, use `codex mcp login homeassistant` and sign in
  with the existing authorized Home Assistant account.
- Grafana: call `list_datasources` and check for a successful response through
  the configured Grafana service account.
- Yggflare: call `get_yggflare_health` and check that `tools/list` reflects the
  deployed `codex` principal. See the private repository's README if the bearer
  is rejected.

`codex mcp list` confirms local registration. Use the tool response to confirm
that the connection and upstream service work.
