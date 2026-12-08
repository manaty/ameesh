# Ameesh Gallery for Claude Code

`/gallery` opens a read-only dashboard with personal decisions, active lots and
roadmap milestones. Expand a row for the next documented action, a deadline or
a GitHub issue link. Switch views and projects without reloading. Opening the
panel and pressing **Actualiser** each read one fresh snapshot.

## Use an installed release

The wheel installs the mod under `share/ameesh/claude-gallery` in the same
Python installation as the CLI. In that environment, run:

```sh
gallery_dir="$(python -c 'from pathlib import Path; import sysconfig; print(Path(sysconfig.get_path("data")) / "share" / "ameesh" / "claude-gallery")')"
claude --plugin-dir "$gallery_dir"
```

Use the Python interpreter and `ameesh` executable from the same environment.
For a checkout, load the mod directly as described below.

## Run from a checkout

Install or build the Ameesh CLI from this revision using the normal installation
procedure for your mesh. Check that `ameesh gallery` prints a JSON snapshot
from your own terminal. Then, from the root of this clone:

```sh
claude --plugin-dir ./extras/claude-gallery
```

Enter `/gallery` in Claude Code. Use Claude Code 2.1.337 or later, with mods
enabled. For a text-only summary, use one of these commands:

```text
/gallery texte
/gallery texte active nexlink
/gallery texte roadmap ameesh
```

With Claude Remote Control the graphical pane is drawn on the session's host.
The text command returns display-only output without asking Claude to rephrase
it. Its visibility in Remote Control depends on the client's support for mod
command replies. The snapshot is also available from the CLI on that host.

Personal decisions come from the verified human session. A bound agent has a
view of its declared projects and its own assigned work. It cannot read a
human's private decision queue through this command. Approvals still use the
existing Ameesh decision/signature flow. Roadmap counts distinguish
closed work from observed milestones. The dashboard displays recorded workflow stages and CI results for the current
recorded branch head. A passing run or a merge does not attest a deployment.

## Reuse on another instance

The UI and data adapter are independent. Use the **same mod** with the other
instance's installed `ameesh` command on `PATH` and its usual configuration.
Run the CLI on that instance first to check the identity and connection. The project
filter comes from the snapshot, so the mod does not contain any project names,
hostnames or credentials. Keep each deployment's usual CLI configuration and
session binding.

For a different dashboard surface, consume the `ameesh-gallery/1` JSON
from [the adapter](https://github.com/manaty/ameesh/blob/main/src/ameesh/gallery.py). It has a snapshot time, viewer,
counts by state, open lots, personal lot IDs, addressed decisions and linked
roadmap milestones. [The mod](hooks/register.js) shows how these fields become
tabs, expandable rows and a text summary. It executes the CLI with a fixed
argument list, keeps the snapshot in session memory and displays a local error
if a refresh fails.

## Verify

```sh
node --test extras/claude-gallery/gallery.test.mjs
python -m unittest tests.test_gallery
```

The Node test uses synthetic data and a simulated mod host. The Python tests
cover selection and permissions without a live database.
