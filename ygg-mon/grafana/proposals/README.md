# Review-only Home Assistant operations panels

The active Grafana provider polls `dashboards/`, which is bind-mounted from the GitOps checkout. This directory is outside that mount. Merging this proposal only publishes the patch for review.

After separate approval for provisioning, apply the patch in a source branch and review a new activation PR. Rebase the patch if the active dashboard has moved. Verify the panel queries, original fourteen panels, dashboard UID and current datasource binding before publishing. Roll back by reverting the activation change. Confirm the next provisioning poll and UI version, since a Git revert alone establishes only the source revision.
