# SPDX-License-Identifier: AGPL-3.0-only
"""#10071 — lire le journal de conversation de SON agent, de façon bornée.

  ameesh conversation tail [<agent>] [--kind KIND] [--go] [--grep TEXT]
                           [--limit N] [--since DURATION|DATE] [--json]

Le journal (L78, `conversation_log`) reste privé : une session d'agent ne lit
que SON journal, et seulement quand son nom est lié à cette session (bail
d'exécuteur ou `ameesh mail bind`). L'humain responsable ne lit que le journal
de son agent. Aucune écriture, aucune copie dans un fil de projet (#7668) :
les entrées rendues ne servent qu'à retrouver le `seq` d'un « go » à citer
(`--accord <agent>#<seq>`) ou à relire ses propres échanges.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time

from . import agent_names, config as config_mod, conversation, db as db_mod
from . import decisions, identity, progress, registry

#: le texte rendu est un extrait d'une ligne, jamais un flux de terminal
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
#: la sortie texte reste lisible ; le JSON garde l'extrait plus long du journal
DISPLAY_EXCERPT = 200


def _text(value, limit):
    text = _CONTROL.sub(" ", str(value or "").replace("\0", "\ufffd"))
    text = " ".join(text.split())
    return text[:limit] + ("…" if len(text) > limit else "")


def readable_agent(cfg, db, requested=None, *, session_reason=None, human=None) -> str:
    """Le journal que CETTE invocation peut lire, ou PermissionError.

    * Session d'agent : son propre journal seulement, sous un nom lié à la
      session (`runner` ou `session`) — jamais celui d'un autre, jamais une
      identité explicite héritée d'un shell.
    * Session humaine : le journal de l'agent dont l'humain est `responsible`.
    """
    reason = (session_reason or decisions.agent_session_reason)(cfg, db)
    if reason:
        binding = identity.resolve_binding(cfg, db)
        if not binding.ok or binding.source not in ("runner", "session"):
            raise PermissionError(
                "refused: %s; an agent reads only its own journal, from its bound "
                "session (unset AGENT_MAIL_NAME to read as the responsible human)"
                % reason)
        name = agent_names.resolve(requested or binding.name, db=db, cfg=cfg,
                                   operation="conversation.tail")
        if name != binding.name:
            raise PermissionError(
                "refused: agent %s reads only its own journal (asked for %s)"
                % (binding.name, name))
        return binding.name
    who = human if human is not None else decisions.current_human()
    if not requested:
        raise PermissionError(
            "refused: name the agent whose journal you read: "
            "ameesh conversation tail <agent>")
    name = agent_names.resolve(requested, db=db, cfg=cfg,
                               operation="conversation.tail")
    row = registry.get(db, name)
    if row is None:
        raise PermissionError("refused: unknown agent %s" % name)
    responsible = str(row.get("responsible") or "").strip()
    if not responsible or responsible != who:
        raise PermissionError(
            "refused: %s is not responsible for %s (responsible: %s)"
            % (who, name, responsible or "none"))
    return name


def _moment(ts) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts or 0)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ameesh conversation", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    p = sub.add_parser("tail", help="bounded tail of one agent's conversation journal")
    p.add_argument("agent", nargs="?", default=None,
                   help="agent whose journal is read (agent session: its own; "
                        "human: the agent they are responsible for)")
    p.add_argument("--kind", choices=sorted(conversation.KINDS), default=None,
                   help="only this entry kind (e.g. human_message)")
    p.add_argument("--go", action="store_true",
                   help="only messages that start with the explicit go word")
    p.add_argument("--grep", default=None, metavar="TEXT",
                   help="case-insensitive text contained in the message (512 max)")
    p.add_argument("--limit", type=int, default=20,
                   help="entries returned, newest kept (1..%d, default 20)"
                        % conversation.TAIL_LIMIT)
    p.add_argument("--since", default=None, metavar="DURATION|DATE",
                   help="start instant: a duration (90m, 16h, 7d) or an ISO date")
    p.add_argument("--json", action="store_true")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "tail":
        parser.print_help()
        return 2
    if not 1 <= args.limit <= conversation.TAIL_LIMIT:
        parser.error("--limit must be between 1 and %d" % conversation.TAIL_LIMIT)
    if args.grep is not None and len(args.grep) > 512:
        parser.error("--grep must be at most 512 characters")
    now = time.time()
    since = None
    if args.since is not None:
        try:
            since = progress.parse_since(args.since, now)
        except progress.ProgressError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
    cfg = config_mod.load()
    db = db_mod.open_db(cfg)
    try:
        agent = readable_agent(cfg, db, args.agent)
        view = conversation.tail(db, agent, limit=args.limit, kind=args.kind,
                                 since=since, go=args.go, grep=args.grep)
    except PermissionError as exc:
        print("ameesh conversation tail: %s" % exc, file=sys.stderr)
        return 2
    except ValueError as exc:
        print("ameesh conversation tail: %s" % exc, file=sys.stderr)
        return 2
    except db_mod.DbError:
        print("ameesh conversation tail: journal unavailable", file=sys.stderr)
        return 2
    finally:
        db.close()
    if args.json:
        print(json.dumps(view, ensure_ascii=False, sort_keys=True))
        return 0
    print("journal of %s: %d entr%s (scanned %d%s)" % (
        view["agent"], len(view["entries"]),
        "y" if len(view["entries"]) == 1 else "ies", view["scanned"],
        ", older entries not read" if view["more"] else ""))
    for entry in view["entries"]:
        print("%-7s %s  %-13s %-24s %s" % (
            "#%d" % entry["seq"], _moment(entry["ts"]), entry["kind"],
            _text(entry["author"], 24), _text(entry["text"], DISPLAY_EXCERPT)))
        if entry.get("accord"):
            print("        -> cite: --accord %s" % entry["accord"])
    return 0
