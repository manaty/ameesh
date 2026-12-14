# SPDX-License-Identifier: AGPL-3.0-only
"""#7894, #10456: send a short-pass report only on a new gap.

The auditor supplies the stable observations and judges whether an action is
due. Code compares them with the last *sent* report, never the last passage.
A gap is new when the debit turns red, a wait id or an alert id appears, or
the idle threshold is crossed upward; a disappearance and a return to green
are quiet. The journal keeps no report body or free text, only the digest and
the stable identifiers/states needed for that comparison.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from . import config, db as db_mod, events, identity, mail, registry, storage

EVENT = "auditor.report"
SKIPPED = "auditor.report_skipped"


def fingerprint(state: dict) -> str:
    """Validate the explicit observation contract; ignore order, not changes."""
    if not isinstance(state, dict) or set(state) != {
            "debit_check", "waits", "alerts", "idle_over_threshold"}:
        raise ValueError("state requires debit_check, waits, alerts, idle_over_threshold")
    if type(state["debit_check"]) is not int or state["debit_check"] not in (0, 2):
        raise ValueError("debit_check must be 0 or 2; unreadable debit cannot be quiet")
    if type(state["idle_over_threshold"]) is not bool:
        raise ValueError("idle_over_threshold must be boolean")
    for key in ("waits", "alerts"):
        if not isinstance(state[key], list):
            raise ValueError("%s must be a list" % key)
    for wait in state["waits"]:
        if (not isinstance(wait, dict) or set(wait) != {"id", "pilot", "gesture"}
                or any(not isinstance(v, str) or not v.strip() for v in wait.values())):
            raise ValueError("each wait requires nonempty string id, pilot, gesture")
    if any(not isinstance(v, str) or not v.strip() for v in state["alerts"]):
        raise ValueError("alert ids must be nonempty strings")
    normalized = dict(state)
    normalized["waits"] = sorted(
        {json.dumps(w, sort_keys=True, ensure_ascii=False) for w in state["waits"]})
    normalized["alerts"] = sorted(set(state["alerts"]))
    return hashlib.sha256(json.dumps(normalized, sort_keys=True,
                                     ensure_ascii=False).encode()).hexdigest()


def comparison(state: dict) -> dict:
    """The stable observations that tell a new gap from a disappearance.

    Only identifiers and states are kept: a wait keeps its id, never its
    pilot or gesture, so a known wait that changes hands is not a new gap.
    """
    return {
        "debit_check": state["debit_check"],
        "wait_ids": sorted({wait["id"] for wait in state["waits"]}),
        "alert_ids": sorted(set(state["alerts"])),
        "idle_over_threshold": state["idle_over_threshold"],
    }


def sent_baseline(data) -> dict:
    """The last sent report's comparable observations; unknown fields are None.

    Events written before #10456 carry only the fingerprint: an unreadable or
    missing field is treated as unknown, so a current gap is reported once and
    the new baseline then carries the stable identifiers.
    """
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, dict):
        data = {}
    debit = data.get("debit_check")
    if type(debit) is not int or debit not in (0, 2):
        debit = None
    idle = data.get("idle_over_threshold")
    if type(idle) is not bool:
        idle = None
    stable = {}
    for key in ("wait_ids", "alert_ids"):
        value = data.get(key)
        stable[key] = (value if isinstance(value, list)
                       and all(isinstance(v, str) for v in value) else None)
    return {"debit_check": debit, "wait_ids": stable["wait_ids"],
            "alert_ids": stable["alert_ids"], "idle_over_threshold": idle}


def new_gap(state: dict, baseline: dict) -> str | None:
    """The reason of the first gap absent from the last sent report, if any."""
    current = comparison(state)
    if current["debit_check"] == 2 and baseline["debit_check"] != 2:
        return "debit"
    for key in ("wait_ids", "alert_ids"):
        seen = baseline[key]
        if seen is None:
            if current[key]:
                return "changed"
        elif set(current[key]) - set(seen):
            return "changed"
    if current["idle_over_threshold"] and baseline["idle_over_threshold"] is not True:
        return "changed"
    return None


def publish(db, *, agent: str, recipient: str, state: dict, body: str,
            status: str, activity: bool = False, needs_action: bool = False,
            summary: str | None = None) -> dict:
    digest = fingerprint(state)
    if not body.strip() or not status.strip():
        raise ValueError("body and status must be nonempty")
    if summary not in (None, "daily", "weekly"):
        raise ValueError("summary must be daily or weekly")
    key = "%s:%s" % (agent, recipient)
    previous = storage.of(db).events.recent_type(EVENT, None, 1, object=key)
    baseline = sent_baseline(previous[0].get("data", {}) if previous else {})
    reason = ("summary" if summary else "action" if needs_action else
              "activity" if activity else new_gap(state, baseline) or "quiet")
    result = {"fingerprint": digest, "reason": reason, "summary": summary,
              "decision": "skipped" if reason == "quiet" else "sent"}
    result.update(comparison(state))
    if reason != "quiet":
        message = mail.send(db, agent, recipient, body, kind="event",
                            payload={"info": not needs_action})
        if message is None:
            raise RuntimeError("report mail was not deposited")
        result["mail_id"] = message
    events.record(db, SKIPPED if reason == "quiet" else EVENT, key, **result)
    registry.set_status_text(db, agent, status)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ameesh auditor report")
    parser.add_argument("--recipient", required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--body-file", type=Path, required=True)
    parser.add_argument("--status", required=True)
    parser.add_argument("--activity", action="store_true",
                        help="a level-1 gesture or proposal was made this passage")
    parser.add_argument("--needs-action", action="store_true",
                        help="recipient must act; wake them instead of sending info")
    parser.add_argument("--summary", choices=("daily", "weekly"))
    args = parser.parse_args(argv)
    try:
        state = json.loads(args.state_file.read_text())
        fingerprint(state)
        body = args.body_file.read_text()
        cfg = config.load()
        db = db_mod.connect(cfg)
        try:
            db_mod.require_schema(db, defer=True)
            agent = identity.require_bound(cfg, db, what="auditor report").name
            result = publish(db, agent=agent, recipient=args.recipient, state=state,
                             body=body, status=args.status, activity=args.activity,
                             needs_action=args.needs_action, summary=args.summary)
            print(json.dumps(result, sort_keys=True))
        finally:
            db.close()
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(1, "auditor report: %s\n" % exc)
    return 0
