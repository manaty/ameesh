# Deployed components

A release is not one thing installed in one place. On a team's hosts it is
several **components**, each installed by its own path: the runtime the
agents' runner uses, the runtime of the staging executor, a service that
starts and stops virtual machines, a few administrator-owned helper scripts,
the runtime of a developer's workstation. The staging run proves that the main
runtime moved to the new release; it says nothing about the others.

Before 2.27 such a gap — a helper still two releases behind, a workstation
that came back online with an old version — was found by a person reading
reports. Since 2.29, ameesh declares the components, probes them, reports the
gaps and opens the work to close them.

!!! note "Introduced in 2.27 – 2.29"
    The registry and the probes arrived in 2.27.3 and 2.27.4, the report in
    2.28.0, the deployment lots in 2.29.0 and the deployment holds in 2.29.4.
    The report is always available. The parts that write (lots and holds)
    stay in observation until the project's canon declares the `deployed`
    block described below.

## 1. A registry of components

Each project declares its components in a versioned file of its repository
(schema `ameesh-deployed-components/1`; ameesh's own is
`deploy/components.json`). For each component the registry gives:

| Field | Meaning |
|---|---|
| `name` | the component |
| `host_classes` | the kinds of hosts that carry it (agent hosts, server, workstation) |
| `placement` | how it gets installed: by the staging run, by an administrator's action, or on the workstation |
| `executor` | who is responsible for that installation path |
| `probe` | a fixed command, run without a shell, that reads the installed version |
| `proof`, `evidence` | what the probe returns and which shared record confirms it |
| `requires` | dependencies on other components (minimum version, accepted range) |

The engine contains no host name: which hosts exist, and which class each
belongs to, comes from the Host cards of the [canon](canon.md).

## 2. Version probes in host health

Each host's health reading (`ameesh doctor`) now includes the version of
every declared component. The **version** of a component is the release commit it was
installed from:

- for a runtime, the commit its installed environment declares;
- for an administrator-owned helper, the fingerprint of the installed file,
  matched against the same file in a release. The helper is read as text and
  **never executed**; an expiry date written in it is read the same way.

A probe that fails, a fingerprint no release carries, or a commit absent from
the history gives *inconclusive*. It never counts as up to date.

## 3. The host × component report

```
ameesh staging-components [--json] [--no-local]
```

The report compares, for every host × component pair, the observed version
with the release that is active on staging, and gives one of five states:

| State | Meaning |
|---|---|
| up to date | the observed version contains the active release |
| behind | the version is known but older; the report gives the age of the gap, counted from the activation of the oldest missing release |
| incompatible | a declared dependency is proven out of range |
| due soon | an expiry date written in a helper is close or passed |
| inconclusive | no observation, a failed probe, an unknown version, or the active release changed while reading |

Evidence comes from the shared journal (the staging attestation, the periodic
tick of the staging executor and of the virtual-machine service) and, for the
host that runs the command, from its local probes; `--no-local` uses the
shared evidence only. For a component proven by a running process, both the
running version and the installed one are kept and compared, so a freshly
installed link never hides a process still running the old release.

The report is an observation. It holds nothing back: not staging, not a
release, not a packet.

**Required hosts.** Some hosts may legitimately be behind: a workstation that
is switched off, a server on which the team has no administrator rights.
Their gap is shown but never counted.

## 4. A lot per host × component

```
ameesh staging-components --reconcile [--dry-run]
```

When a gap lasts longer than the bound of its installation path, ameesh opens
a lot for it. The lot is identified by a *fingerprint* — the host and the
component, without the expected version — so a new release updates the open
lot instead of opening a second one. It is assigned to the executor declared
for the installation path, and it is closed by the probe, when the host shows
a version that satisfies the active release. An inconclusive reading closes
nothing, and an unstable one does nothing.

A helper whose expiry date is close is routed to the project's pilot instead:
extending a deadline is a human decision, not the executor's.

The bounds come from the `deployed` block of the project's canon policy. All
three are required when the block is present:

```yaml
deployed:
  staging_missed_releases: 2     # staging path: active releases missed in a row
  root_age_seconds: 86400        # administrator path: age since activation on staging
  poste_missed_releases: 3       # workstation path: active releases missed in a row
```

(The values above are examples.) Without the block, `--reconcile` opens no
lot and the report stays an observation. On agent hosts a timer runs the
reconciliation every ten minutes; each host reconciles only its own pairs,
where its local probe is the authority, plus a fixed share of the hosts that
have no reconciler of their own.

## 5. From changed paths to components

A second file (schema `ameesh-deployed-paths/1`; `deploy/deployed-paths.json`
in ameesh) maps repository paths to the components they end up in. With it,
ameesh knows which components a merged change touches. A rule with an empty
component list declares paths that no component installs (documentation,
tests). The rules are conservative: a rename counts for the old and the new
path, a deletion touches the component of its path, and a path no rule covers
is reported as unknown and makes the result inconclusive — the engine never
guesses its component.

## 6. "Delivered" but not yet deployed

A lot is `delivered` when its release is active on staging. If its change
touches a component installed *outside* staging, the lot also carries a
**deployment hold** per such component, shown as `hold_undeployed` in
`ameesh debit`. No new state is added to the [work lifecycle](work-lifecycle.md),
and the hold never waits for a human. It is lifted automatically by the first
of these outcomes:

1. the probe shows, on every required host, a version that contains the
   change;
2. the component has no required host — then no hold is set at all;
3. the probe stays inconclusive beyond the bound: the hold is lifted with the
   trace "installation not verified";
4. the gap reaches the bound: the hold is lifted and its note names the host ×
   component lot that now carries the installation.

So a lot never waits beyond the bound of its installation path, and a lot that
only touches components installed by staging is unchanged.

## See also

- [Releases and staging](../guides/releases-and-staging.md) for the path a
  change takes before it reaches a host.
- [Runner and leases](runner-and-leases.md#host-resources-and-back-pressure)
  for host health.
- The design study, in French:
  [`docs/design/etudes/versionnement-agents.md`](https://github.com/manaty/ameesh/blob/main/docs/design/etudes/versionnement-agents.md).
