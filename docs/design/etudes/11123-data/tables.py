# SPDX-License-Identifier: AGPL-3.0-only
"""Tables of study #11123, recomputed from a Codex context corpus.

    ameesh context corpus export --out codex-7d.json --harness codex \\
        --since 2026-12-18T01:27:23Z --until 2026-12-25T01:27:23Z
    ameesh cost turns --since 2026-12-18T01:27:23Z --limit 5000 --json \\
        > turns.json
    python3 -I tables.py codex-7d.json turns.json

The corpus is the read-only `ameesh-context-corpus/1` export (#5134); the
ledger file supplies `usd`, `work_item_id`, the raw `session` and the turn
kind, joined by `source.ledger_id`. Only ledger turns referenced by the
corpus are counted, so probes and later turns do not enter.

Quantiles use the order statistic `floor(p * n / 100)` (1-based), clamped to
the sample; `C_last` values `null` are excluded (one interrupted turn here).

Threshold simulation: a session is affected when at least one of its rev 9
turns (`policy.contract_revision == 9`, after #10958) ends with
`C_last >= trigger`; the trigger is the cap minus the existing 5 % rotation
headroom (`CONTEXT_ROTATION_HEADROOM`, #7825). Turns "after first crossing"
are the turns following that first crossing in the same observed session:
their input is what a rotation at the crossing could have altered. The gross
upper bound is their ledger cost; the conservative estimate assigns each of
them a fresh session baseline of `C0` tokens (28 k, as observed on fresh
Codex sessions), saves the over-baseline fraction of its carried context
(`1 - C0 / previous_C_last`), and subtracts a summary turn per affected
session (`SUMMARY_TURN_USD`, measured on old rotations).
"""
import json
import sys
import time

C0 = 28000
CAPS = (80000, 100000, 120000, 150000)
SUMMARY_TURN_USD = 0.017
REV9_START = 9


def val(row, key):
    return (row.get(key) or {}).get("value")


def pct(values, p):
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    index = int(p * len(values) / 100) - 1
    index = max(0, min(len(values) - 1, index))
    return values[index]


def qrow(values, ps=(50, 75, 90, 95, 99)):
    return " ".join("p%d=%d" % (p, pct(values, p)) for p in ps)


def main(corpus_path, ledger_path):
    rows = [json.loads(line) for line in open(corpus_path, encoding="utf-8")
            if line.strip()]
    document = json.load(open(ledger_path, encoding="utf-8"))
    ledger = {turn["id"]: turn for turn in document.get("turns", [])}

    def turn_of(row):
        return ledger.get(row["source"].get("ledger_id"), {})

    def usd(row):
        return float(turn_of(row).get("usd") or 0.0)

    def input_tokens(row):
        return int((row.get("legacy") or {}).get("input_tokens") or 0)

    rev8 = [r for r in rows if r["policy"]["contract_revision"] <= 8]
    rev9 = [r for r in rows if r["policy"]["contract_revision"] >= REV9_START]

    print("window %s..%s: %d turns, %d sessions, %d agents (%s)" % (
        time.strftime("%Y-%m-%dT%H:%M:%SZ",
                      time.gmtime(min(r["started_ts"] for r in rows))),
        time.strftime("%Y-%m-%dT%H:%M:%SZ",
                      time.gmtime(max(r["ended_ts"] for r in rows))),
        len(rows), len({r["session"] for r in rows}),
        len({r["agent"] for r in rows}),
        ", ".join(sorted({r["agent"] for r in rows}))))
    print("input %d tokens, ledger cost %.2f USD" % (
        sum(input_tokens(r) for r in rows),
        sum(usd(r) for r in rows)))

    print("\n0. contract revisions")
    for name, group in (("rev<=8", rev8), ("rev9", rev9)):
        print("%s: turns %d, sessions %d, input %d, usd %.2f, "
              "rotations %d, compactions %d, duration closes %d" % (
                  name, len(group), len({r["session"] for r in group}),
                  sum(input_tokens(r) for r in group),
                  sum(usd(r) for r in group),
                  sum(1 for r in group if r["decision"].get("rotation")),
                  sum(1 for r in group if r["decision"].get("compacted")),
                  sum(1 for r in group if (r["decision"].get("close") or {})
                      .get("kind") == "duration")))

    print("\n1. C_last distribution (tokens)")
    print("all: %s max=%d n=%d" % (
        qrow([val(r, "C_last") for r in rows]),
        max(v for v in (val(r, "C_last") for r in rows) if v is not None),
        sum(1 for r in rows if val(r, "C_last") is not None)))
    print("rev9: %s max=%d n=%d" % (
        qrow([val(r, "C_last") for r in rev9]),
        max(v for v in (val(r, "C_last") for r in rev9) if v is not None),
        sum(1 for r in rev9 if val(r, "C_last") is not None)))
    for threshold in (95000, 142500, 190000):
        high = [r for r in rev9 if (val(r, "C_last") or 0) >= threshold]
        print("rev9 C_last >= %d: %d turns in %d sessions" % (
            threshold, len(high), len({r["session"] for r in high})))

    print("\n2. threshold simulation (rev9)")
    sessions = {}
    for row in rev9:
        sessions.setdefault(row["session"], []).append(row)
    for rows_session in sessions.values():
        rows_session.sort(key=lambda r: r["started_ts"])
    total_input = sum(input_tokens(r) for r in rev9)
    total_usd = sum(usd(r) for r in rev9)
    for cap in CAPS:
        trigger = cap - int(cap * 0.05)
        affected = []
        for rows_session in sessions.values():
            crossed = False
            previous = None
            for row in rows_session:
                if crossed:
                    affected.append((row, previous))
                if (val(row, "C_last") or 0) >= trigger:
                    crossed = True
                previous = row
        crossing_sessions = [
            rs for rs in sessions.values()
            if any((val(r, "C_last") or 0) >= trigger for r in rs)]
        gross = sum(usd(r) for r, _ in affected)
        conservative = 0.0
        for row, previous in affected:
            carried = val(previous, "C_last") or 0
            if carried <= C0:
                continue
            conservative += usd(row) * (carried - C0) / carried
        net = conservative - SUMMARY_TURN_USD * len(crossing_sessions)
        affected_input = sum(input_tokens(r) for r, _ in affected)
        print("cap %6d trigger %6d: sessions %2d, turns>=trigger %2d, "
              "affected turns %2d, input %.1fM (%.1f%%), gross %.2f USD "
              "(%.1f%%), net~%.2f USD" % (
                  cap, trigger, len(crossing_sessions),
                  sum(1 for r in rev9 if (val(r, "C_last") or 0) >= trigger),
                  len(affected), affected_input / 1e6,
                  100.0 * affected_input / total_input if total_input else 0,
                  gross, 100.0 * gross / total_usd if total_usd else 0,
                  net))

    print("\n3. largest turns (rev9, by input)")
    ranked = sorted(rev9, key=lambda r: -input_tokens(r))[:8]
    for row in ranked:
        previous = None
        for other in sessions[row["session"]]:
            if other["started_ts"] >= row["started_ts"]:
                break
            previous = other
        turn = turn_of(row)
        print("turn %s lot %s agent %s kind %s: input %.2fM usd %.2f, "
              "C_last %d, steps %s, preceding C_last %s" % (
                  row["source"]["ledger_id"], turn.get("work_item_id"),
                  row["agent"], turn.get("turn"), input_tokens(row) / 1e6,
                  usd(row), val(row, "C_last") or 0,
                  (row.get("counts") or {}).get("steps"),
                  val(previous, "C_last") if previous else None))

    print("\n4. most expensive sessions (rev9, by input)")
    for session, rows_session in sorted(
            sessions.items(),
            key=lambda item: -sum(input_tokens(r) for r in item[1]))[:8]:
        lots = sorted({turn_of(r).get("work_item_id") for r in rows_session
                       if turn_of(r).get("work_item_id") is not None})
        print("session %s: turns %d, input %.1fM, usd %.2f, max C_last %d, "
              "lots %s" % (
                  session, len(rows_session),
                  sum(input_tokens(r) for r in rows_session) / 1e6,
                  sum(usd(r) for r in rows_session),
                  max((val(r, "C_last") or 0) for r in rows_session), lots))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: tables.py corpus.jsonl turns.json")
    main(sys.argv[1], sys.argv[2])
