# Yggflare dashboard provisioning

The [Yggflare repository](https://github.com/ebertek/yggflare/blob/main/dashboards/yggflare.json) owns the dashboard.
The [update workflow](../../.github/workflows/yggflare-dashboard.yml) checks it daily and can be dispatched manually.
It renders the reviewed upstream JSON and records the originating commit in [yggflare-source.txt](yggflare-source.txt).
An update goes through a Compose pull request and the normal GitOps rollout.
The job uses the existing GitOps credential for pull request creation and requires it to have access to this repository.

The production dashboard keeps UID `yggflare-monitoring`.
The generator resolves the upstream Prometheus import placeholder to the existing provisioned datasource UID.
Grafana polls the mounted directory every 30 seconds.

Before the first rollout, export the current dashboard for rollback.
Review the generated JSON, confirm the datasource UID in the target Grafana organization, and approve the Compose deployment separately.
After rollout, check the existing dashboard URL, panel count, status colors, and live Prometheus data.
Make dashboard edits upstream. To roll back a dashboard change, deploy a reviewed revert of its generated JSON and source revision.
