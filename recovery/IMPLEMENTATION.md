# Recovery implementation and acceptance

This file records the recovery requirement and its source-owned implementation
gates. Operational inventories, backup destinations, credentials and detailed
evidence belong in the private repository. Do not mark live gates complete from
source changes alone.

## Source tooling

- [x] Record recovery of Pleiades and hc after total local-disk loss as a project
      requirement, with public/private source separation and independent backups.
- [x] Add metadata-only inventory tooling for containers, volumes, filesystems,
      host units, package versions and image identities.
- [x] Add a strict coverage audit that treats missing data and unverified recovery
      evidence as blockers.
- [x] Package the cgroup collector with the monitoring Compose stack, including
      metrics storage initialization and an explicit legacy migration path.
- [ ] Pass the relevant CI gates on the proposed source revision.
- [ ] Merge the public and private changes and verify generated-source/Resource
      Sync propagation separately from live deployment.

## Authoritative inventory

- [x] Capture both live host inventories and store them privately.
- [ ] Compare actual workloads with all declared stacks, optional profiles,
      independent repositories, host services, timers and cron jobs.
- [ ] Classify every bind source and named volume. Include read-only application
      data, local-only images, keys and state outside the main Docker directories.
- [ ] Capture or encode required host configuration, ownership, boot/mount ordering,
      firewall/SSH policy, agents and hardware dependencies.
- [ ] Establish the independent recovery credential kit and verify access without
      either production host or its identity/control-plane services.

## Backups and retained recovery points

- [ ] Set the acceptable recovery point age, retention and recovery-time objective
      per data class; retain these policy decisions in the private manifests.
- [ ] Implement application-consistent backup coverage for every required Pleiades
      data source, preserving existing Yggflare and Komodo backup ownership.
- [ ] Verify hc database consistency, application configuration and named-volume
      coverage, preserving Healthchecks encryption and historic decryption.
- [ ] Include host configuration, Periphery/Komodo keys and recovery metadata.
- [ ] Verify scheduled production results, independent destination readback and
      version history. Do not change the source of an existing mirror to cover a
      different host.
- [ ] Verify that a retained recovery copy survives host-side deletion, including
      deletion through writable network shares and available pruning credentials.
- [ ] Restore each supported application data class into isolated storage and
      retain private integrity/functionality evidence.

## Repeatable host recovery

- [ ] Implement Ubuntu/Pleiades and AlmaLinux/hc provisioning against the captured
      facts, with all nonsecret logic in this repository.
- [x] Add an independent bootstrap for staged unit materialization and a
      coverage-gated Periphery and Komodo Core start on an isolated target.
- [x] Add private bundle assembly, an isolated-host preflight, and a
      documented hc install-only rehearsal with repeat-install verification.
- [x] Add an offline signed RPM preparation path, an evidence-recording
      hc install-only runner, and in-memory Healthchecks snapshot readback.
- [ ] Verify independent availability of approved package and native binary
      sources, isolated workload inputs, and application-consistent recovery
      artifacts. Rehearse the full control-plane restore before resuming management.
- [ ] Automate credentials/configuration materialization, UID/GID ownership,
      verified external mounts and initial host job installation.
- [ ] Implement resumable stages and checks that reject a mismatched or live target.
- [ ] Rehearse a replacement Pleiades and a replacement hc with production writers
      isolated. Record elapsed recovery time and manual-interaction count.
- [ ] Verify the cgroup container and retire its recognized legacy host timer only
      after the replacement metrics and per-container coverage are confirmed.

Complete recovery remains unverified until the live and rehearsal gates above
are supported by evidence. This backlog must not be replaced with a blanket
"backups configured" or "Compose deployed" completion claim.
