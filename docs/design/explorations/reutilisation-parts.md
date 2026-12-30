---
type: Exploration
status: exploration
title: "Reusing green parts across a packet recomposition"
---

# Reusing green parts across a packet recomposition

## Problem

When a deterministic red names a faulty lot during a packet's full CI, the
carrier is recomposed without that lot. The new head has a new tree, so the
whole suite runs again. The only reuse that exists today (#5729,
`scripts/ci/qualified-tree.py`) covers an identical tree on the push of
`main`. Every part already green on the previous head is paid for twice,
even when removing the lot does not touch anything those parts load.

Canon §12 asks for "a full suite on the integrated tree, all parts green".
Skipping modules on a tree that differs from the one they ran on would
change the merge gate. That is for the owner to decide, not for the code.

Order of magnitude, from the jobs of the cancelled packet runs of 29/12
(GitHub API, `tests.yml`, branches `integration/**`; the `ci-cancel:` note
has counted them itself since #11477):

| cancelled run | carrier branch | green parts discarded |
| --- | --- | --- |
| 52490777246 | paquet-h-20261229-03 | 14 / 24 |
| 52523521750 | paquet-h-20261229-04 | 22 / 24 (two attempts) |
| 52587104491 | paquet-h-20261229-07 | 15 / 24 |
| 52635866349 | paquet-h-20261230-01 | 13 / 24 |

The other six cancellations of that day ended before any part concluded
(nothing to reuse). The four rows add up to 64 green parts, about 2,300
runner-minutes. A green full packet run took about 61 min of wall time that
day (median of eight), including about 6 min of setup before the parts.
If only the parts that were not green, plus the modules the removal
impacts, ran again, spread over the same runners, each recomposition would
save about (green / 24) × 55 min: 32 + 50 + 34 + 30 ≈ 2 h 25 of wall time
over the day. This is an upper bound. It assumes the removed lot impacts few
modules and the proof is readable every time.

## Intuitions

- The impact map already judges a lot's change (`classify` in
  `scripts/test-plan.py`, `sure` flag). Read from the old composed head to
  the new one, it would give the modules the removal can affect. The others
  (P3 with a sure judgement) are candidates for reuse.
- A candidate is reused only if its part concluded `success` in the run
  of the old head, and if that part's module list (read from that run's
  plan) contains it. A part that was still running, red or cancelled is
  never reused.
- The proof would belong in the `qualification` job, like #5729. It would be
  closed by default: a stale map, an unreadable plan or run, a new head that
  does not descend from the same target, a contract registry asking for a
  full suite, or any doubt gives `reuse=false` and the ordinary full suite.
- The recomposition already knows the old head and the removed units
  (`paquet-horaire` attempt marks). It could pass them to the run without
  the workflow trusting them: the proof recomputes the diff from the trees.
- Letting the current run finish before excluding (the pilot instruction
  since #11477) gives the reuse more green parts and names every faulty lot
  in one pass.

## Open questions

- Does canon §12 accept a merge gate made of parts green on a neighbouring
  tree, plus the impacted modules on the final tree? Or must the final
  tree keep a full suite at a later point (`main` push, nightly run)?
- Is the impact map's `sure` judgement, enough for a lot CI, enough for a
  packet gate, where it replaces the lots' own CIs?
- How should environment effects be treated? A removed unit can change
  what is installed on a runner (the patroni case of 29/12 polluted the
  tool cache), and the map does not see that.
- Which part of the reused run should the merge-gate check cite, so that an
  auditor can rebuild the chain old run → proof → new run?
- Should a reused run count as "full" for the release (§11 bis "tree of a
  green packet PR = green"), or only for the packet merge?

Existing context: [qualified tree on the push of main](../../../scripts/ci/qualified-tree.py),
[Process card §12](https://github.com/manaty/home/blob/main/processus/lots.md).
These references inform the question; they do not promote this card to a
study or to decided work.
