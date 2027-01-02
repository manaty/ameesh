---
type: Exploration
status: exploration
title: "Negotiated sharing of a machine between meshes"
---

# Negotiated sharing of a machine between meshes

This note is for the owner to validate before any code is written. It
describes the problem, the proposed mechanism, what it reuses and the
questions that remain open. It carries no lots. If the owner accepts it, a
decision records that, and a study then splits the work into lots.

## Problem

Some physical machines serve several organisations. The first real case is
the owner's HP laptop and `pc-smichea`, both used by the Osage mesh and the
manaty mesh (ameesh and Nexlink).
[Decision 0033](../decisions/0033-isolated-meshes-hosting-and-identity.md)
already settles identity and data: such a machine runs **two separate
meshes**, with two databases, two sets of runners, two sets of accounts and
no shared state.

What 0033 leaves open is the **capacity** of that machine. Today:

- Each mesh has its own `Host` fiche and its own `policy.lend`. Each sees the
  whole lendable capacity as if it were alone
  ([capacity guard contract](../../GARDE-DE-CAPACITE.md), section 3).
- The rule "with several fiches, the lowest cap of each key applies" covers
  several canons **of one mesh**. It does not split capacity between two
  meshes: both guests get the same cap, so together they can use twice that.
- Nothing arbitrates between them. They compete through the kernel
  scheduler, and the owner arbitrates by hand when one of them is starved.
- `slot_reservations` (#5601) reserves agent slots for a project **inside**
  one mesh. It cannot see the other mesh's agents.

## Proposed mechanism

### 1. The machine holds the register, not the meshes

Neither mesh owns a shared machine, so the register cannot live in either
database, or it would become the bridge 0033 forbids. The register lives on
the machine and is kept by its **guard** (`ameesh guard` on Linux, the
Nexlink Compute runner on a device). The guard already measures, decides and
enforces for one guest. It becomes the single writer for N guests.

The machine's responsible human writes a **machine charter**, extending
`policy.lend` from one guest to several:

```yaml
policy:
  lend:
    cpu_max: 6
    memory_max: 20GiB
    disk_max: 120GiB
    windows: ["mon-fri 19:00-08:00 Europe/Paris", "sat-sun"]
    reclaim: { memory_available_min: 6GiB, cpu_pressure_max: 20% }
    guests:                          # absent: a single guest, as today
      osage:
        guaranteed: { cpu: 2, memory: 6GiB, agents: 1 }
        max:        { cpu: 4, memory: 14GiB, agents: 3 }
        windows: ["sat-sun"]         # optional, within the machine's windows
      manaty:
        guaranteed: { cpu: 2, memory: 6GiB, agents: 1 }
        max:        { cpu: 5, memory: 16GiB, agents: 4 }
    reservation_max_seconds: 14400   # longest single reservation
```

The values above are only an illustration. `canon check` refuses a charter
whose guarantees add up to more than the offer, or whose `max` exceeds the
offer. As today, the charter fails closed: if it cannot be read, the machine
lends nothing. Each mesh's `Host` fiche carries **only its own entry**, and
`ameesh hosts` reports any gap with the charter, as it already does for
`lend`.

### 2. One slice, one user and one gate per guest

Each guest gets its own slice (`ameesh-guest-<guest>.slice`), its own Unix
user (the multi-tenant shared host of #7106, one user per tenant) and its own
gate (`/run/ameesh-gate/<guest>/state.json` and `ack.json`). The kernel
enforces the charter, not the guests' goodwill:

- the guarantee uses `memory.min` or `memory.low` and `cpu.weight` in
  proportion to the guaranteed shares;
- the maximum uses `cpu.max`, `memory.max` and the guest's `max_concurrent`;
- the application always wins (principle 1 of the contract). On `pc-smichea`
  and on the HP, "the application" is the owner's own use of the machine:
  above every guest.

The state and ack formats of `ameesh-host-state/1` do not change: one
document per guest, `caps` carrying that guest's share. The only addition is
a new reason, `reclaimed` (the contract admits any reason text).

### 3. Reservations with a time limit

A mesh asks its guard for a reservation by writing a request in its own gate
directory:
`{guest, cpu, memory, agents, start_ts, end_ts, class, reason}`.

- `class` is `normal` or `incident`. An incident reservation points to a
  P1 incident in the requesting mesh, by opaque reference only.
- `end_ts - start_ts` is at most `reservation_max_seconds`. A reservation can
  be renewed, but never silently extended.
- The guard accepts, shortens or refuses, writes its answer with
  `accepted_ts`, and publishes it in the register. An expired reservation
  lapses without any action.
- A reservation is never needed up to the guarantee. Without a reservation,
  a guest keeps its guarantee. A reservation buys capacity above the
  guarantee and up to `max`, for a known period.

### 4. Lending the unused, and taking it back cleanly

Any guaranteed capacity a guest does not use goes to the other guests as a
**loan**, marked as such in the register. When the owner of the guarantee
needs it back, the borrower goes down the existing tiers of the contract:
reduce, then freeze (CPU only), then `draining` with `drain_seconds`
(reason `reclaimed`), then stop. A turn stops at a safe point and gives back
its leases. Nothing new is needed on the guest side: the classic executor
already obeys `draining` (contract, section 8.1).

### 5. Order when requests conflict

When the charter cannot satisfy every demand, the guard decides in this
order, and writes the rule it applied in the register:

1. **the guarantee**: no guest ever goes below its guarantee to serve
   another;
2. **the incident**: an `incident` reservation goes ahead of a `normal` one,
   within a per-guest incident allowance set in the charter, so that
   "incident" cannot become the default class;
3. **the earliest accepted date**: between two reservations of the same
   class, the one accepted first keeps its place;
4. **past consumption**: if requests arrive together, the guest that used
   less above its guarantee over a sliding window goes first.

If these four rules still leave a tie, or a guest disputes a decision, the
guard escalates to the **machine's responsible human**, through each mesh's
own channel. It is the only case where a human is asked.

### 6. What one mesh sees of the other

The guard publishes a **projection** of the register, readable by every
guest (`/run/ameesh-gate/register.json`). It contains guest names, amounts,
windows, classes (guarantee, reservation, loan, incident), states and the
rule applied. It contains no agent names, lots, repositories, prompts,
paths, accounts or secrets. Each guest's `ameesh hosts` shows that
projection next to its own state. No mesh writes in another mesh's
database, and no mesh reads another mesh's files: the slices, users and
`ProtectProc=invisible` of the contract keep it that way (study
[l159](../etudes/l159-capacite-des-hotes.md), section 3).

### 7. What is never shared

The register counts machine resources only: CPU, memory, disk, agent slots
and time windows. AI provider accounts, subscriptions, API keys and token
budgets are excluded. They stay with each organisation and each human
(0033 §3, account rule #240225), and the register never carries or balances
them.

### 8. Intermittent machines

Both machines of the first case are intermittent (#5207). A guarantee only
holds while the machine is on and within its windows. A reservation that
falls while the machine is off lapses, and it is not carried over. A
draining machine (shutdown, battery, owner pause) drains every guest at
once, with the reasons the contract already defines.

## What is reused

| Existing piece | Role here |
|---|---|
| `policy.lend`, `capacity_guard.parse_lend` | the offer, extended with `guests` |
| `ameesh-host-state/1`, `ameesh-host-ack/1`, reclaim tiers | one gate per guest, unchanged formats |
| `ameesh guard` (L159e), Nexlink Compute runner | single writer of the register |
| shared multi-tenant host (#7106) | one Unix user per guest |
| `slot_reservations` (#5601) | same shape for agent slots, between meshes instead of projects |
| `intermittent` (#5207), `volatile` (L112) | guarantees that follow the machine's presence |
| `ameesh hosts` | display of the projection and of the charter gap |

## How this reads against decision 0033

In this design the machine becomes a neutral resource layer under both
meshes. The projection of the register is the only state both meshes read,
and it belongs to the machine, not to either mesh. Nothing leaves one mesh
for the other: no identity, no data, no message. This is a reading of 0033
§1, not an amendment, but it needs the owner's confirmation, because §1
says "no state is shared".

## Open questions for the owner

- **0033**: is the projection of the register, written by the machine and
  read by both guests, acceptable under §1? Or should 0033 get an explicit
  amendment?
- **Where the charter lives**: as a local file on the machine signed by its
  responsible human? Or as a `Host` fiche in a canon of its own (the
  machine's responsible human), which each mesh imports read-only?
- **First values** for the HP and `pc-smichea`: guarantees, maximums and
  windows for Osage and manaty, and the longest reservation.
- **Incidents**: who may declare an incident reservation, and how large the
  per-guest allowance is.
- **Past consumption**: the length of the sliding window.
- **Osage**: does the Osage mesh run ameesh (so the same guest code), or
  another executor that would follow only the contract and its golden sets?
- **The HP's system**: Linux (`ameesh guard`) or Windows or macOS (Nexlink
  Compute runner)? This decides which guard implements the register first.
- **Arbiter of last resort**: is it always the machine's responsible human,
  or can they name a deputy for it (0033 §7)?
