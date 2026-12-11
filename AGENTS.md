# Agent Instructions

This file is the repository-specific operating guide for AI assistants and
other automated contributors. Follow the user's requested scope, inspect the
current files before editing, and distinguish source-code changes from live
infrastructure operations. For security reporting, also read [SECURITY.md](SECURITY.md).

## Repository and deployment architecture

- **`ebertek/ebertek-compose` (this repository):** public source of Docker
  Compose stacks, scripts, Komodo resource definitions, nonsecret configuration,
  and CI workflows. Make changes here through reviewed branches/PRs.
- **`ebertek/ebertek-compose-secrets`:** separate private source of sensitive
  deployment configuration. Do not assume it can be read or written from this
  repository or from an assistant's GitHub permissions.
- **`ebertek/ygg-compose`:** a merged GitOps deployment repository assembled
  from the public and private sources. On Pleiades, it is checked out at
  `/home/docker/ygg-compose`. **It is not an editable source checkout.**
  Never edit tracked files in it, generate commits there, or assume separate
  public/private source clones exist on Pleiades.
- **Runtime commands on Pleiades must use `/home/docker/ygg-compose`**, not
  `/home/docker/ebertek-compose` or a presumed source-repository checkout.
  Scripts run against the merged public/private configuration. Commit code
  changes to `ebertek-compose`, and private inventory/secret changes to
  `ebertek-compose-secrets`; let GitOps merge them before runtime use.
- Komodo manages stacks across `pleiades.ygg.nu`, `ygg.ebi.nu`, and
  `hc.ebi.nu`. Stack ownership, servers, run directories, schedules, and
  GitOps actions are defined in [`komodo/resources.toml`](komodo/resources.toml).
  Do not assume all services run on the same host.
- Successful CI on a push to `main` can trigger a dispatch to the merged
  repository through [`.github/workflows/trigger-ygg.yml`](.github/workflows/trigger-ygg.yml).
  Source merging, deployment checkout updates, Komodo resource synchronization,
  and container recreation are **distinct steps**. A changed Compose label does
  not reach a running container until that service is redeployed.

Use explicit paths, users, and hosts in instructions. `~` changes meaning
under `sudo -s`: `/root` is not `/home/docker`. The Yggflare service is deployed independently from this repository.

## Change discipline

- Favor minimal changes, preserve established names, settings, and comments,
  and avoid sweeping refactors or unrelated reformatting.
- Do not deploy stacks, restart services, modify DNS/Access/Tunnels, update
  secrets, or execute destructive commands without explicit authorization.
  A request to change repository files is **not** permission for a production
  apply.
- For each change, identify its source owner and how it reaches production.
  Never write private configuration to this public repository.
- If a workflow cannot be validated locally, state precisely what remains
  unverified. Don't call a check green merely because it should pass.
- Do not create placeholder credentials, guessed resource IDs, fabricated
  service names, or speculative configuration entries.

## Docker Compose and networking

- Preserve anchors, profiles, external networks, static IP/MAC/IPv6 addresses,
  NFS dependencies, mount paths, restart policies, healthchecks, limits, and
  existing reverse-proxy middleware unless the task requires changing them.
- Never remove a persistent volume, database, or service data directory as a
  cleanup shortcut. Verify network reachability and dependencies before
  suggesting stack recreation.
- Respect image tag and digest pinning, Renovate restrictions, and upstream
  version semantics. Verify healthcheck commands exist in the target image,
  especially for Alpine/minimal/distroless images.
- For services exposed through Traefik, check the actual router
  ``Host(`hostname`)`` expression, entrypoint, TLS, middleware, and service
  port. Traefik accepts quoted `Host()` arguments; malformed rules must
  raise validation errors, not silently vanish from Cloudflare discovery.
- Public `*.ebi.nu` hostnames normally require `cf.access: "true"` and
  ordered `cf.access.policies` labels. Preserve the intended policy order;
  never infer that a named `bypass` policy is safe without inspecting its
  match conditions.

## Cloudflare and network inventory ownership

The standalone [Yggflare](https://github.com/ebertek/yggflare) project owns
Cloudflare API reconciliation, Access policy updates, DNS/Tunnel inspection,
LAN device discovery, and inventory monitoring. This repository only supplies
Compose labels and other deployment source; it does **not** run a Cloudflare
controller or network-audit service.

- Desired Access state is declared by Traefik Host rules with `cf.access` and
  ordered `cf.access.policies` labels. Preserve policy order and final denial
  when editing these labels.
- Do not assume a changed Compose file has reached the deployed read-only
  source mount until GitOps merge/pull is complete.
- Yggflare reads the merged Compose definitions without modifying them.
  The device inventory and Cloudflare token are maintained separately.
- Never enable competing Cloudflare writers; follow Yggflare's own
  documentation for dry-run verification, guarded apply, and recovery.
- Removing a service or a label does not authorize deleting live Access, DNS
  or Tunnel resources. Review deletion manually.

## Komodo, GitOps and shell scripts

- Review the relevant `komodo/resources.toml` action or procedure before
  changing schedules, server targets, terminal commands, execution order, or
  permissions. A Resource Sync definition is not proof that the action has
  been imported or run successfully.
- Distinguish a read-only audit from an action that applies changes. Preserve
  current safety gates, locks, exit-status propagation, and explicit opt-ins.
- The GitHub source API may create files as nonexecutable (`100644`). Shell
  entrypoints with a shebang must have executable Git mode (`100755`) where
  required by CI. Check `git ls-files -s` rather than removing shebangs just
  to satisfy an executable-bit lint rule.
- Use `set -Eeuo pipefail` where appropriate, quote expansions, and never
  echo tokens or full secret-bearing environment/configuration dumps.

## Security rules

- Follow [`SECURITY.md`](SECURITY.md). Never paste, commit, log, or reproduce
  credentials, private keys, API tokens, webhook URLs, cookies or private
  deployment secrets. Treat runtime credential files as sensitive even when
  located inside a merged checkout.
- The public repository must not contain private-repo file contents, secret
  state files, Terraform state, credential-bearing snapshots, or live API
  responses with sensitive fields.
- Apply least privilege to GitHub Actions, containers, Docker socket access,
  API tokens, Komodo terminals, and SSH. Do not weaken existing Access,
  Keycloak, Traefik, or network controls for convenience.
- Do not log sensitive payloads when debugging failures. Prefer resource
  counts, schema keys, status codes, and redacted diagnostics.
- Trivy's configured scans are currently scheduled/manual and use
  `exit-code: "0"`; a successful security workflow alone is **not** proof
  that there are no vulnerabilities. Review actual findings.

## Formatting and validation before pushing

Use [`.editorconfig`](.editorconfig), the existing formatter configuration,
and [`.github/workflows/lint.yml`](.github/workflows/lint.yml).
YAML/JSON/JavaScript/Markdown use two spaces; shell uses tabs (width four).
Do not suppress linters without a documented reason.

### YAML style

- Keep YAML mappings alphabetically ordered by key as the normal convention,
  including Compose service names, top-level sections, service properties,
  environment variables, labels, networks, volumes, secrets, configs, and nested
  mappings. Apply the same convention to other YAML configuration where safe.
- Keep shared extension/anchor definitions at the top, before their aliases,
  and YAML merge keys (`<<`) first within their mappings. Preserve any other
  ordering required by YAML parsing, the consuming application, or established
  configuration semantics.
- Do not alphabetize sequences blindly. Preserve order-sensitive lists, such as
  Access policies, Traefik middleware chains, commands, workflow steps, and
  ordered rules. Sort only lists whose order is known to be immaterial.
- In Compose environment mappings, use double-quoted string values, including
  booleans, numbers, empty strings, paths, URLs, and variable substitutions
  (for example, `"true"`, `"8080"`, `""`, and `"${VARIABLE:-default}"`).
  Escape embedded quotes and backslashes as necessary without changing the
  effective value. Preserve intentional null/pass-through entries or other
  syntax with different semantics. Do not quote typed non-environment YAML
  values merely for consistency.
- Keep comments with the settings they explain. Use consistent two-space
  indentation, readable spacing, and the repository's configured formatter.
  Avoid redundant comments, unnecessary blank lines, and unrelated changes.
- Apply these conventions to new and edited mappings; do not reformat entire
  unrelated files unless explicitly requested. For a formatting-only change,
  verify that values, anchors, references, and order-sensitive sequences retain
  their meaning.

**Run local checks before committing or opening a PR whenever tooling is
available.** Repeatedly using a slow Super-Linter CI job as an iterative
formatter is avoidable. Prefer running the configured Black, Ruff, Pylint,
shfmt, ShellCheck and Prettier checks on changed files; inspect their current
versions/settings rather than guessing at defaults. At minimum, run relevant
commands such as:

```bash
docker compose -f ygg-arr/compose.yaml config --quiet
npx prettier --check AGENTS.md SECURITY.md
git diff --check
git diff --stat
```

Additional relevant CI gates include Super-Linter, Docker Compose config
checks, Renovate validation, and the scheduled/manual security workflow.
Some Compose checks require environment variables or external files; don't
invent them when absent. Offline unit tests do **not** replace a GET-only
production preflight or an explicitly approved live write test.

## Recovery completeness

Pleiades and hc must be recoverable after complete loss of their local disks
with very few operator interactions. Follow [the recovery contract](recovery/README.md).

- Keep nonsecret implementation and configuration in this repository and sensitive
  configuration in `ebertek-compose-secrets`. The merged `ygg-compose` remains a
  deployment artifact. Application databases and mutable data require independent,
  versioned, encrypted backups; putting Compose in Git does not preserve that data.
- A new service, timer, host prerequisite, persistent mount, secret, or generated
  credential must have a declared provisioning and recovery path. Do not introduce
  an undocumented manual installation step after deployment.
- Include necessary host configuration and boot dependencies in repeatable host
  provisioning. Preserve justified mount, networking, and recovery independence;
  replacing every use of systemd is not itself the recovery objective.
- Inventory actual running and stopped workloads, host services, bind mounts,
  named volumes, image identities, and backup dependencies. Treat source-only
  inventories as candidates until reconciled with the host.
- Keep runtime inventories, recovery evidence, private configuration, and sensitive
  diagnostics in the private repository or protected backup storage. Public reports
  contain sanitized outcomes and references, never private file contents.
- An unknown data source, untested restore, or recovery credential available only
  on the failed machines is an open recovery blocker. Do not label a host recovered
  or recoverable solely because a deployment, backup command, or CI job succeeded.
- Recovery must be executable while Komodo is unavailable. Rehearsals use isolated
  storage and networking, and establish recovery of application data as well as
  container startup.

## Completion and handoff

- Report source paths changed, rationale, security/runtime implications,
  tests actually run, and any missing validations.
- Distinguish GitHub PR creation, passing CI, merging, merged-repo sync,
  Komodo Resource Sync, and live deployment; none automatically proves the
  later step happened.
- Provide concrete, idempotent verification commands using the correct user
  and paths. Do not ask users to edit `ygg-compose` tracked files.
- When a deployment is already healthy, prefer observation and rollback
  planning to speculative extra infrastructure changes.
