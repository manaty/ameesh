# SPDX-License-Identifier: AGPL-3.0-only
"""Read-only MCP access to the same host views as ``ameesh hosts --json``."""
import argparse
import sys

from . import config, db as db_mod, mcp_actions, mesh_cli


class Roster:
    server_name = "ameesh-hosts"

    def __init__(self, cfg, db):
        self.cfg, self.db = cfg, db

    def tools(self):
        return [{"name": "hosts", "description": "Read the host roster and presence.",
                 "inputSchema": {"type": "object", "properties": {},
                                 "additionalProperties": False}}]

    def call(self, name, arguments):
        if name != "hosts" or arguments not in ({}, None):
            return {"status": "refused", "reason": "unknown tool or invalid arguments"}
        return {"status": "confirmed", "hosts": mesh_cli.host_views(self.cfg, self.db, history=0)}


def main(argv):
    argparse.ArgumentParser(prog="ameesh mcp hosts").parse_args(argv)
    cfg = config.load()
    db = db_mod.open_db(cfg)
    try:
        mcp_actions.serve(Roster(cfg, db), sys.stdin, sys.stdout)
    finally:
        db.close()
    return 0
