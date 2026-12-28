"""kai - KiCad schematic verification and routing workbench.

Deterministic steps (copying, ERC, netlist, DRC, routing, metrics, integrity
checks, snapshots and rollback) operate on isolated design copies. Use `doctor --quick`
to check the installation, data paths and platform capabilities before starting.
Only `source-apply` writes back to originals. On Windows, preview the approved scope
with `--dry-run` and supply the reviewed hash with `--plan SHA256`. Linux refuses both.

    kai start <project.kicad_pro | library> [--name N] [--profile P] [--new] [--with-3d]   # resume or create a run
    kai start <source> --new --successor-of RUN --reason TEXT   # fresh run after a recorded shared publication
    kai init <project.kicad_pro | library> [--name NAME] [--profile NAME] [--with-3d]
    kai libcheck <run> [--project PATH ...] [--erc]   # library scopes; optional consumer ERC original vs work
    kai campaign <campaign.json>                       # state and next command of several runs of one change
    kai impact <run> [WORK_FILE ...] [--project PATH ...]   # projects and runs a change of source files reaches
    kai erc|netlist|happy|drc|facts <run>
    kai classify <run>                      # propose critical nets (AI reviews)
    kai gate <run> --status PASS|CONDITIONAL|BLOCKED --reason TEXT
    kai route <run> [--nets A,B] [--label L] [--angle 90|45] [--no-fanout]   # Freerouting candidate
    kai route <run> --engine grid --jobs FILE [--grid-effort N] [--label L]   # grid candidate from validated routing jobs
    kai compare <run> [CANDIDATE ...]
    kai inefficiency <run> [--candidate ID]
    kai optimize <run> --nets A,B
    kai accept <run> <candidate> | kai rollback <run> [--to SNAPSHOT]
    kai place <run> <label> --spec placement.json [--continue]   # placement on scratch/edit/<label>, then check
    kai fillet <run> <label> [--radius R]            # 90-degree corner fillets on scratch/edit/<label>, then check
    kai edit <run> <label> --prepare|--check|--apply --reason TEXT   # manual edits via a scratch copy
    kai cli [--timeout S] <run> [--] <kicad-cli arguments>   # kicad-cli on work/ or scratch/ inputs; new outputs only in scratch/
    kai export <run> <kind> [--label L]                # manufacturing outputs -> exports/<label>/ (see `kai export --help`)
    kai pcb <subcommand> <run> ...                     # PCB geometry, diagnostics, build, sync (see `kai pcb --help`)
    kai rules refresh <run>                            # adopt user-edited source .kicad_pro/.kicad_dru as baseline (CLI only)
    kai advisory <run>                      # check analyzer findings against geometry of the same board
    kai evidence <run> [<run> ...] [--items] # ordinary, strict, excluded and labelled evidence side by side
    kai evidence <run> --since <run>        # new and gone strict DRC findings against another run of the board
    kai disposition <run> ID --as retained|explained|to-measure --reason TEXT --author NAME   # no verdict changes
    kai disposition <run> --batch FILE [--record SHA256]   # preview decisions for many findings, then record them all
    kai final <run> | kai report <run> | kai status <run> | kai doctor [--quick]
    kai pdftotext [-f FIRST] [-l LAST] [-layout] FILE [-|OUT]   # extract PDF text for datasheet quotes
    kai list [--stale-days 14]                         # runs, size, activity, gate, verdict (never deletes)
    kai close <run> --status done|blocked|abandoned [--reason TEXT] [--keep PATH ...]   # archive, verify, delete

A library target is a .kicad_sym file, a .pretty folder, or a folder of libraries without a .kicad_pro.
A library run takes libcheck (--erc compares consuming projects), final, status, verify-source, profile and close; commands that need a project
(erc, drc, route, edit, export, ...) refuse it.

Commands that take a run hold <run>/.kai-lock while they run. Use --wait-lock SECONDS before or after the
subcommand for bounded contention waiting; the default refuses a known live holder immediately
(read-only `status`, `evidence` and `list` never wait).
"""
# The docstring above is the --help text.
from __future__ import annotations

import argparse
import math
import os
import sys

from .core import die
from .run import Run
from .lifecycle import cmd_close, cmd_list, cmd_start, refuse_if_closing, run_lock
from . import cli_result, core, jobs, library, pcb, platform_support, portable
from .project import cmd_init, cmd_profile, cmd_verify_source
from .schematic import (
    cmd_context, cmd_datasheets, cmd_diff, cmd_erc, cmd_happy, cmd_netlist, cmd_pins, cmd_review_merge,
)
from .board import cmd_classify, cmd_drc, cmd_facts
from .routing import cmd_compare, cmd_inefficiency, cmd_reevaluate, cmd_refine, cmd_route
from .history import cmd_accept, cmd_optimize, cmd_rollback
from .edit import cmd_edit, cmd_place
from .fillet import cmd_fillet
from .kicli import cmd_cli
from .export import KINDS, cmd_export
from .report import cmd_bench_prep, cmd_doctor, cmd_final, cmd_gate, cmd_report, cmd_status


# --------------------------------------------------------------------------

def _wait_seconds(text: str) -> float:
    try:
        seconds = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected finite nonnegative lock-wait seconds") from None
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("expected finite nonnegative lock-wait seconds")
    return seconds


def _grid_effort(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("expected an integer in 1..8") from None
    if not (1 <= value <= 8):
        raise argparse.ArgumentTypeError("expected an integer in 1..8")
    return value


def _lock_wait_options(parser, *, inherited=False):
    parser.add_argument("--wait-lock", type=_wait_seconds, metavar="SECONDS",
                        default=argparse.SUPPRESS if inherited else 0,
                        help="wait at most SECONDS for the run lock (default 0: refuse immediately)")
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for child in set(action.choices.values()):
                _lock_wait_options(child, inherited=True)


def _cmd_pdftotext(a) -> int:
    from . import pdfshim
    fwd: list[str] = []
    if a.first is not None:
        fwd.extend(["-f", str(a.first)])
    if a.last is not None:
        fwd.extend(["-l", str(a.last)])
    if a.layout:
        fwd.append("-layout")
    if a.quiet:
        fwd.append("-q")
    if a.nopgbrk:
        fwd.append("-nopgbrk")
    if a.raw:
        fwd.append("-raw")
    fwd.append(a.file)
    if a.output is not None:
        fwd.append(a.output)
    return pdfshim.pdftotext_main(fwd)


class _Parser(argparse.ArgumentParser):
    """argparse whose usage errors keep their message for `kai --json`; subparsers inherit the class."""

    def error(self, message):
        try:
            super().error(message)
        except SystemExit as exc:
            exc.message = message
            raise


class _Batch(argparse.Action):
    """disposition --batch FILE: the file names the findings and decisions the other arguments require."""

    def __call__(self, parser, namespace, value, option_string=None):
        setattr(namespace, self.dest, value)
        for action in parser._actions:
            if action.dest in ("id", "category", "reason", "author"):
                action.required = False


def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    argv = sys.argv[1:] if argv is None else argv
    parser = build_parser()
    if cli_result.wanted(argv):
        return cli_result.run(parser, argv, _invoke)
    return _invoke(parser.parse_args(argv), argv)


def build_parser() -> argparse.ArgumentParser:
    from . import __version__
    p = _Parser(prog="kai", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"kai {__version__}")
    p.add_argument("--json", dest="machine", action="store_true",
                   help="before the command: print exactly one kai.cli-result/1 JSON envelope on stdout (same exit code)")
    p.add_argument("--plan-only", action="store_true",
                   help="block accept, optimize, rollback, close, bench-prep, disposition except a --batch preview, "
                        "edit --apply, gate PASS, rules refresh, integrate install/uninstall and source-apply without "
                        "--dry-run. Other commands can still write run data.")
    sub = p.add_subparsers(dest="cmd", required=True)

    with3d = ("library runs: also copy 3D model files (.step/.wrl/...); by default they stay in the source "
              "(only read) and model references resolve there")
    s = sub.add_parser("init", help="copy a KiCad project or library into a new run (original is only read)")
    s.add_argument("project", help="a .kicad_pro (or a folder with exactly one), a .kicad_sym, a .pretty folder or "
                                   "a folder of libraries")
    s.add_argument("--name")
    s.add_argument("--profile", help="profile name (default: first profile whose 'match' fits, else 'default')")
    s.add_argument("--with-3d", action="store_true", help=with3d)
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("start", help="resume the most recent run of a project or library, or create one (prints "
                                     "the context)",
                       description="Finds runs whose source (source_project, or source_library for a library "
                                   "target: a .kicad_sym, a .pretty folder or a folder of libraries) is this path "
                                   "and resumes the most recently active one (listing the others); otherwise, or "
                                   "with --new, creates a run like `kai init`. Prints run, kind, profile, "
                                   "design_policy, gate (projects), inventory (libraries), recent journal events, "
                                   "a suggested next step, stale flag and whether the source still exists.")
    s.add_argument("project", help="project or library target")
    s.add_argument("--name", help="run name for a new run")
    s.add_argument("--profile", help="profile for a new run (default: auto-match)")
    s.add_argument("--new", action="store_true", help="always create a new run")
    s.add_argument("--successor-of", metavar="RUN",
                   help="with --new: record that this run follows RUN of the same source after another run's recorded "
                        "publication changed that source; nothing is inherited, RUN is only read, and an unexplained "
                        "source change or a conflicting unpublished edit refuses")
    s.add_argument("--reason", metavar="TEXT", help="with --successor-of: why a successor is needed (recorded)")
    s.add_argument("--with-3d", action="store_true", help=with3d)
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("libcheck", help="library run: load, references, changes vs original, file format",
                       description="Checks a library run's work libraries: every library loads in the installed "
                                   "KiCad (kicad-cli sym/fp export svg on scratch copies, failing ones narrowed "
                                   "down to symbols/footprints), symbol Footprint fields and footprint 3D model "
                                   "paths in library and consuming-project scopes (new/pre-existing; partial "
                                   "resolution is a portability warning). Discovers projects via lib tables "
                                   "below the source root's parent; --project adds other projects. Checks symbols/"
                                   "footprints/other files changed vs original, and source file formats vs the "
                                   "installed KiCad. Writes reports/libcheck.json and libcheck.md; exit 1 when a "
                                   "library fails to load or a new reference resolves nowhere. --erc additionally "
                                   "compares ERC library findings against original/work libraries using only "
                                   "scratch copies; writes reports/library-impact.json and .md, exits 1 if "
                                   "a comparison cannot complete (not for ordinary ERC findings).")
    s.add_argument("run")
    s.add_argument("--project", action="append", default=[], metavar="PATH",
                   help="also check this .kicad_pro or single-project folder (repeatable; saved for final)")
    s.add_argument("--erc", action="store_true",
                   help="compare each consumer's ERC library/footprint-link findings: original versus work")
    s.set_defaults(fn=library.cmd_libcheck)

    s = sub.add_parser("profile", help="(re)apply a project profile to a run")
    s.add_argument("run")
    s.add_argument("--set", help="profile name (default: auto-match by project name)")
    s.set_defaults(fn=cmd_profile)

    for name, fn, extra in (("erc", cmd_erc, True), ("netlist", cmd_netlist, False), ("drc", cmd_drc, True),
                            ("facts", cmd_facts, False)):
        s = sub.add_parser(name)
        s.add_argument("run")
        s.add_argument("--target", default="work", choices=["work", "original"])
        s.add_argument("--force", action="store_true", help="ignore cached result")
        if extra:
            s.add_argument("--limit", type=int, default=40)
        if name == "erc":
            s.add_argument("--strict", action="store_true",
                           help="diagnostic ERC on a scratch copy with every ignored rule raised to warning")
        if name == "drc":
            s.add_argument("--strict", action="store_true",
                           help="diagnostic DRC of work on a scratch copy with every ignored check raised to error; "
                                "cached until an input changes, never the final or gate DRC")
        s.set_defaults(fn=fn)

    s = sub.add_parser("context", help="compact pin->net review context (instead of the raw netlist)")
    s.add_argument("run")
    s.add_argument("--target", default="work", choices=["work", "original"])
    s.add_argument("--skip-refs", default=None,
                   help="regex of references to omit (default: the run profile's context_skip_refs; '' = none)")
    s.set_defaults(fn=cmd_context)

    s = sub.add_parser("pins", help="pin->net table for references (datasheet comparison)")
    s.add_argument("run")
    s.add_argument("refs", help="comma-separated references, e.g. U1,U3")
    s.add_argument("--target", default="work", choices=["work", "original"])
    s.set_defaults(fn=cmd_pins)

    s = sub.add_parser("datasheets", help="download/cache datasheets (manufacturer URLs first) into the run")
    s.add_argument("run")
    s.add_argument("--refs", help="limit to these references")
    s.add_argument("--refresh", action="store_true")
    s.set_defaults(fn=cmd_datasheets)

    s = sub.add_parser("happy", help="run kicad-happy analyzers on the run copy")
    s.add_argument("run")
    s.add_argument("--target", default="work", choices=["work", "original"])
    s.add_argument("--no-pcb", action="store_true")
    s.add_argument("--top", type=int, default=40)
    s.set_defaults(fn=cmd_happy)

    from . import review_plan
    review_plan.add_parser(sub)
    s = sub.add_parser("review-merge", help="merge deep-review parts and verify citations with the gate")
    s.add_argument("run")
    s.add_argument("--plan-id", help="merge only the named review plan's assigned submissions")
    s.set_defaults(fn=cmd_review_merge)

    s = sub.add_parser("diff", help="connectivity diff original vs work schematic (after edits)")
    s.add_argument("run")
    s.add_argument("--json", action="store_true", help="emit structured JSON instead of the legacy text summary")
    s.set_defaults(fn=cmd_diff)

    s = sub.add_parser("verify-source", help="prove the user's original files are unchanged",
                       description="Exit 0 only when every copied file is still what the run copied, so 1 also after an "
                                   "approved source-apply that replaced one. source_state tells identical, "
                                   "approved_changes, drift and unverifiable apart.")
    s.add_argument("run")
    s.set_defaults(fn=cmd_verify_source)

    s = sub.add_parser("classify", help="propose critical nets (USB/RF/clock/switching/power)")
    s.add_argument("run")
    s.add_argument("--overwrite", action="store_true")
    s.set_defaults(fn=cmd_classify)

    s = sub.add_parser("bench-prep", help="benchmark only: remove all tracks and vias from the work PCB",
                       description="Benchmark only. Remove all tracks and vias from the work PCB. "
                                   "Zones and footprints remain. Requires an explicit benchmark request.")
    s.add_argument("run")
    s.add_argument("--i-understand-this-is-a-benchmark", action="store_true")
    s.set_defaults(fn=cmd_bench_prep)

    s = sub.add_parser("gate", help="record the schematic verification gate")
    s.add_argument("run")
    s.add_argument("--status", required=True, choices=["PASS", "CONDITIONAL", "BLOCKED"])
    s.add_argument("--reason", required=True)
    s.set_defaults(fn=cmd_gate)

    def routing_opts(sp, default_timeout, engines=("freerouting",)):
        sp.add_argument("--engine", default="freerouting", choices=list(engines),
                        help="freerouting (default)" + (", or grid: the job file's validated jobs in declared order "
                                                        "on the pinned native grid router (needs --jobs, --connect or --intent)"
                                                        if "grid" in engines else ""))
        sp.add_argument("--label", default="")
        sp.add_argument("--passes", type=int, default=100, help="freerouting max passes")
        sp.add_argument("--threads", type=int, default=0, help="freerouting optimizer threads (0=default)")
        sp.add_argument("--timeout", type=int, default=default_timeout)
        sp.add_argument("--angle", type=int, choices=[90, 45],
                        help="trace angle written into the DSN (snap_angle): 90 = 0/90-degree tracks only, 45 = also "
                             "diagonals (default: the run profile's style angle; without one the DSN states none "
                             "and Freerouting routes at 45 degrees)")

    s = sub.add_parser("route", help="create a routing candidate (never touches work/ until accepted)")
    s.add_argument("run")
    routing_opts(s, 1800, ("freerouting", "grid"))
    s.add_argument("--board", default="work", metavar="work|edit:LABEL",
                   help="source project revision; edit-based results become a new checked edit, never work/")
    s.add_argument("--jobs", help="--engine grid: kai.route-jobs/1 or /2 job file bound to the selected board, project, rules "
                                  "and the run's routing policy (src/kai/pcb_route_spec.py); refused before any "
                                  "routing when stale, unknown, ambiguous or weaker than the policy")
    s.add_argument("--connect", action="append", nargs=2, metavar=("START", "GOAL"),
                   help="--engine grid: compile local connection intent between REF.PAD or exact UUID endpoints "
                        "into a validated kai.route-jobs/1 file in scratch/pcb/ (repeatable)")
    s.add_argument("--intent", metavar="INTENT.json",
                   help="--engine grid: kai.route-intent/1 intent file inside the run, compiled into kai.route-jobs/1")
    s.add_argument("--margin", type=float, default=None,
                   help="--connect/--intent: local bounding-box margin around endpoints in mm (default 5.0)")
    s.add_argument("--pitch", type=float, default=None,
                   help="--connect/--intent: routing grid pitch in mm (default 0.05)")
    s.add_argument("--layers", type=lambda s: [x for x in s.split(",") if x], default=None, metavar="L1,L2",
                   help="--connect/--intent: comma-separated copper routing layers (default: board layers, <=4 with vias)")
    s.add_argument("--via", type=int, default=None, metavar="N",
                   help="--connect/--intent: max vias per connection (default 2; 0 disables vias)")
    s.add_argument("--width", type=float, default=None, metavar="MM",
                   help="--connect/--intent: track width override in mm (default: netclass width)")
    s.add_argument("--grid-effort", type=_grid_effort, default=None, metavar="N",
                   help="--engine grid only: budget multiplier 1..8 (default 1) scaling max cells, "
                        "labels/queue (clamped to 2 GiB / 32M), and shared expansions")
    s.add_argument("--nets", help="rip up and re-route only these nets; everything else stays fixed")
    s.add_argument("--exclude", help="extra nets to leave unrouted")
    s.add_argument("--allow-critical", action="store_true")
    s.add_argument("--allow-offboard", action="store_true",
                   help="also route nets that reach pads outside Edge.Cuts (normally a placement blocker)")
    s.add_argument("--no-fanout", action="store_true",
                   help="pass --router.fanout.enabled=false to Freerouting (--engine freerouting only)")
    s.set_defaults(fn=cmd_route)

    s = sub.add_parser("refine", help="derive a candidate with router debris (dangling/violating new copper) removed")
    s.add_argument("run")
    s.add_argument("candidate")
    s.add_argument("--max-iter", type=int, default=5)
    s.set_defaults(fn=cmd_refine)

    s = sub.add_parser("reevaluate", help="re-judge a candidate against the current work project files")
    s.add_argument("run")
    s.add_argument("candidate")
    s.set_defaults(fn=cmd_reevaluate)

    s = sub.add_parser("compare", help="compare candidates with the current work PCB")
    s.add_argument("run")
    s.add_argument("candidates", nargs="*")
    s.add_argument("--explain", action="store_true", help="recheck copies and report diagnostic deltas as JSON")
    s.add_argument("--edit", action="append", default=[], metavar="LABEL",
                   help="include a prepared PCB edit in --explain (repeatable)")
    s.add_argument("--pads", nargs=2, metavar="REF.PAD", help="compare pad-center distance in --explain")
    s.add_argument("--objective", action="append", choices=("track_length", "vias", "segments", "pad_distance_mm"),
                   help="minimize a Pareto objective in --explain (repeatable, default length, vias and requested pad distance)")
    s.add_argument("--no-overlay", action="store_true", help="skip automatic comparison images in --explain")
    s.set_defaults(fn=cmd_compare)

    s = sub.add_parser("inefficiency", help="rank non-critical nets by detour/vias/segments")
    s.add_argument("run")
    s.add_argument("--candidate")
    s.add_argument("--detour", type=float, default=1.6)
    s.add_argument("--vias-per-connection", type=float, default=1.0)
    s.add_argument("--jogs-per-10mm", "--segments-per-10mm", dest="segments_per_10mm", type=float, default=6.0,
                   help="flag nets with more jogs (direction changes: every arc, and every point where two tracks "
                        "meet at an angle) per 10 mm; nets with arcs are listed under arc_nets_flagged, not "
                        "proposed (re-routing replaces their arcs)")
    s.add_argument("--top", type=int, default=20)
    s.set_defaults(fn=cmd_inefficiency)

    s = sub.add_parser("optimize", help="re-route nets; accept strict improvements, else roll back")
    s.add_argument("run")
    s.add_argument("--nets", required=True)
    routing_opts(s, 600)
    s.add_argument("--min-gain", type=float, default=0.02)
    s.add_argument("--via-mm", type=float, default=2.0, help="length penalty per via in the cost")
    s.add_argument("--allow-user-copper", action="store_true",
                   help="permit rerouting original copper on the selected nets with explicit user approval")
    s.set_defaults(fn=cmd_optimize)

    s = sub.add_parser("accept", help="promote a candidate PCB into work/ (snapshot first)")
    s.add_argument("run")
    s.add_argument("candidate")
    s.add_argument("--reason", required=True)
    s.add_argument("--allow-drc-regression", action="store_true",
                   help="accept although DRC/connectivity got worse (reason is recorded)")
    s.set_defaults(fn=cmd_accept)

    s = sub.add_parser("edit", help="manual edit via scratch/edit/<label>: prepare, check vs work/, apply with snapshot",
                       description="Manual edits (placement, rules, keepouts, footprint variants) go through a copy "
                                   "in <run>/scratch/edit/<label>/; work/ changes only with --apply.")
    s.add_argument("run")
    s.add_argument("label", help="edit name (letters, digits, _ - and inner dots; case-insensitive; not a "
                                 "Windows device name such as CON/NUL/COM1); recorded as candidate manual:<label>")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--prepare", action="store_true", help="copy the work project into scratch/edit/<label>/")
    g.add_argument("--check", action="store_true",
                   help="compare the copy with work/ (files, PCB changes, DRC, outline) -> reports/edit-<label>.json "
                        "(records the copy's file hashes)")
    g.add_argument("--apply", action="store_true",
                   help="apply exactly the checked copy: refuses if the copy changed since --check, work/ changed "
                        "since --prepare or work files are missing from the copy; snapshots the replaced files "
                        "(always .kicad_pcb/.kicad_pro/.kicad_dru), copies all-or-nothing and records it")
    s.add_argument("--force", action="store_true", help="with --prepare: discard an existing copy of this label")
    s.add_argument("--reason", help="required with --apply (user approval / rationale)")
    s.add_argument("--strict", action="store_true",
                   help="with --check/--apply: refuse new DRC identities and routing-policy findings")
    s.add_argument("--allow-open", action="append", default=[], metavar="NET",
                   help="with --strict: allow new unconnected items only on this exact net (repeatable)")
    s.set_defaults(fn=cmd_edit)

    s = sub.add_parser("place", help="apply a placement spec to a new scratch edit copy and check it",
                       description="Prepares scratch/edit/<label>/, moves footprints per the spec with pcbnew and "
                                   "runs `kai edit --check`. work/ is unchanged; after approval run "
                                   "`kai edit <run> <label> --apply --reason ...`.")
    s.add_argument("run")
    s.add_argument("label")
    s.add_argument("--spec", required=True,
                   help='JSON {"REF": [x_mm, y_mm, rotation_deg, "F"|"B"], ...}; unknown refs are an error. '
                        "A relative path not found from the current folder is taken from the run folder")
    s.add_argument("--force", action="store_true", help="discard an existing scratch/edit/<label>/ copy")
    s.add_argument("--continue", dest="continue_edit", action="store_true",
                   help="apply placement to an existing unapplied scratch/edit/<label>/ copy")
    s.set_defaults(fn=cmd_place)

    s = sub.add_parser("fillet", help="fillet 90-degree track corners on a new scratch edit copy and check it",
                       description="Prepares scratch/edit/<label>/ and, on its board, replaces each 90-degree corner "
                                   "between two straight segments of one net, layer and width with a tangent arc of "
                                   "centreline radius R (shrunk to fit short legs down to --min-radius, else left "
                                   "sharp). Critical nets (critical-nets.json), locked tracks, corners at a via or "
                                   "pad, corners whose arc would end on a via or pad of the net or come closer to "
                                   "other-net copper than its clearance are left sharp, and so are corners with a "
                                   "leg off the run profile style's angle grid (off_angle). After filleting, the "
                                   "edit gate's strict DRC (checks the project ignores raised to error) runs on the "
                                   "copy (up to 3 rounds): a corner whose arc or legs show up in a violation the "
                                   "copy did not have before is left sharp (drc_violation). Stored "
                                   "zone fills are not rewritten (DRC refills in memory). Runs `kai edit --check` "
                                   "and prints counts of "
                                   "corners filleted, shrunk and left sharp by reason. work/ is unchanged; after "
                                   "approval run `kai edit <run> <label> --apply --reason ...`.")
    s.add_argument("run")
    s.add_argument("label")
    s.add_argument("--radius", type=float,
                   help="centreline radius in mm (default: the run profile's style fillet_radius_mm)")
    s.add_argument("--min-radius", type=float, default=0.05,
                   help="smallest radius a corner with short legs may get, mm (default 0.05)")
    s.add_argument("--force", action="store_true", help="discard an existing scratch/edit/<label>/ copy")
    s.set_defaults(fn=cmd_fillet)

    s = sub.add_parser("rollback", help="restore work/ to the state before an accepted change "
                                        "(default: newest not yet reverted)",
                       description="Restores every file a snapshot holds and deletes the files (and now-empty "
                                   "folders) its edit added (tracked for `kai edit --apply` snapshots; older manual "
                                   "snapshots only warn about project files they lack). Without --to it reverts "
                                   "the newest accepted change not yet reverted. --to N reverts every not-yet-"
                                   "reverted snapshot from the newest down to N, so later edits are undone too. "
                                   "Each rollback records the positions it reverted; they are skipped later and "
                                   "--to an already-reverted snapshot is refused. Changes reverted by rollbacks "
                                   "recorded before this tracking are treated as live (with a warning). After "
                                   "--to original, a plain rollback is refused until something new is accepted; "
                                   "use --to N. Limits: changes made outside kai and "
                                   "files a snapshot does not hold are not reverted; accepted[] keeps its "
                                   "entries (the rollback is recorded in run.json and journal.jsonl).")
    s.add_argument("run")
    s.add_argument("--to", help="snapshot prefix (e.g. 001) or 'original' (original restores the PCB only)")
    s.add_argument("--reason", default="")
    s.set_defaults(fn=cmd_rollback)

    s = sub.add_parser("cli", help="run kicad-cli on the run (read/export subcommands; new outputs in scratch/)",
                       usage="kai cli [-h] [--timeout S] <run> [--] <kicad-cli arguments...>",
                       description="Runs kicad-cli 10 through kai with the run's work project folder as cwd and the "
                                   "run's KiCad config/cache/temp folders. Everything after the run goes to "
                                   "kicad-cli (a leading -- is optional and dropped; PowerShell drops it anyway), so "
                                   "kai's own --timeout comes before the run. Allowed: version, sch erc, sch export "
                                   "*, pcb drc, pcb export *, pcb render, fp export svg, sym export svg (not "
                                   "upgrade, jobset or drc --save-board; change work/ with `kai edit`). Inputs must "
                                   "lie below <run>/work/ or <run>/scratch/ and not be hard links. Outputs "
                                   "(-o/--output, drill --report-path, required with --generate-report, VRML "
                                   "--models-dir) must lie below <run>/scratch/ and be new: a file that does not "
                                   "exist, or a new or empty folder (exports/ is written only by `kai export`). No "
                                   "link or junction on the way; no '$', '%', leading '~', NTFS stream or device "
                                   "name in paths. Option values (also as --opt=value) must not be empty or start "
                                   "with '-' unless numeric; -D must not set KIPRJMOD or a path. Relative paths are "
                                   "taken from the cwd (--models-dir from the output's folder) and passed as "
                                   "absolute paths. The call is journaled; the exit code is kicad-cli's (2 when kai "
                                   "refuses, with nothing run).")
    s.add_argument("--timeout", type=int, default=1800,
                   help="seconds before kicad-cli is stopped (exit 124); goes before the run")
    s.add_argument("run")
    s.add_argument("args", nargs=argparse.REMAINDER, metavar="KICAD_CLI_ARG",
                   help="everything after the run: the kicad-cli arguments (a leading -- is dropped)")
    s.set_defaults(fn=cmd_cli)

    s = sub.add_parser("export", help="manufacturing outputs into exports/<label>/ with manifest.json",
                       description="Thin recipes over `kai cli`: gerbers (board plot settings + drill), pos, bom, "
                                   "sch-pdf, pcb-pdf, step, jlcpcb (gerbers+drill zip, BOM, CPL with origin & "
                                   "rotation table) from the work project. manifest.json records commands, "
                                   "kicad-cli version, output and work-file SHA-256, gate, latest final verdict and "
                                   "release_status: VERIFIED only when the gate is PASS (hash-bound), the latest "
                                   "kai final is PASS, the work files still match the hashes that final recorded, "
                                   "no work-changing event came after it and every export step succeeded; otherwise "
                                   "UNVERIFIED EXPERIMENT. An existing label is never overwritten.")
    s.add_argument("run")
    s.add_argument("kind", choices=KINDS)
    s.add_argument("--label", help="export folder name (default: <timestamp>-<kind>)")
    s.add_argument("--rotations", metavar="ROTATIONS.json",
                   help="jlcpcb only: run-local JSON rotation/XY offset table overriding built-in/profile rules")
    s.add_argument("--smd-only-bom", action="store_true",
                   help="jlcpcb only: limit BOM CSV to BOM-eligible parts present in the SMT CPL (excludes THT/non-CPL parts)")
    s.add_argument("--timeout", type=int, default=1800, help="seconds per kicad-cli step")
    s.set_defaults(fn=cmd_export)

    pcb.add_parser(sub)
    jobs.add_parser(sub)

    from .source_apply import cmd_source_apply
    s = sub.add_parser("source-apply", help="apply exact checked work files to originals with approval and backups")
    s.add_argument("run")
    s.add_argument("files", nargs="+", metavar="WORK_FILE", help="exact work-relative or absolute work file paths")
    s.add_argument("--approval", required=True, help="the user's explicit approval text for these source files")
    s.add_argument("--dry-run", action="store_true", help="show the checked plan without writing anything")
    s.add_argument("--plan", metavar="SHA256",
                   help="require the recomputed plan_sha256 under lock to match this dry-run plan hash before applying")
    s.add_argument("--accept-final-fail", metavar="TEXT", help="user's decision accepting reported design failures; "
                   "never bypasses source integrity, rule relaxation, or failed/unchecked library references")
    s.set_defaults(fn=cmd_source_apply)
    LIBRARY_OK.add("source-apply")
    READ_ONLY.add("source-apply")  # owns its lock so --dry-run creates no lock file

    from .impact import cmd_impact
    s = sub.add_parser("impact", help="read-only: projects and runs a change of source files reaches (JSON)",
                       description="Lists, for the named work files (default: every work file that differs from the "
                                   "source), the changed symbols and footprints, the projects whose schematics or "
                                   "boards use them, and the other runs that copied the same source files. Consumers "
                                   "are found by the canonical path their own library tables lead to. Approves "
                                   "nothing; exit 1 when something could not be checked.")
    s.add_argument("run")
    s.add_argument("files", nargs="*", metavar="WORK_FILE", help="exact work-relative or absolute work file paths")
    s.add_argument("--project", action="append", default=[], metavar="PATH",
                   help="also check this .kicad_pro or single-project folder (repeatable)")
    s.set_defaults(fn=cmd_impact)
    LIBRARY_OK.add("impact")
    READ_ONLY.add("impact")

    from .campaign import cmd_campaign
    s = sub.add_parser("campaign", help="read-only: state and next command of several runs of one change (JSON)",
                       description="Reads a kai.campaign/1 file (units with run or start, publish, needs) and derives "
                                   "each unit's state from its run, final and publication records. It starts, "
                                   "publishes and approves nothing and stores nothing.")
    s.add_argument("spec", metavar="CAMPAIGN.json", help="UTF-8 JSON file or - for stdin")
    s.set_defaults(fn=cmd_campaign)

    from .rules import cmd_rules_refresh
    s = sub.add_parser("rules", help="project rule baseline management (CLI only)")
    rsub = s.add_subparsers(dest="rules_cmd", required=True)
    rr = rsub.add_parser("refresh",
                         help="adopt user-edited source .kicad_pro/.kicad_dru into rules-baseline/ and work/")
    rr.add_argument("run")
    rr.set_defaults(fn=cmd_rules_refresh)

    from .advisory import cmd_advisory
    s = sub.add_parser("advisory", help="check the analyzer's keepout, courtyard and unrouted-net findings against "
                                        "kai geometry of the same board (after `kai happy`)")
    s.add_argument("run")
    s.add_argument("--geometry", metavar="FILE", help="kai pcb dump output of the current work board "
                                                      "(default: extract it now)")
    s.set_defaults(fn=cmd_advisory)

    from .evidence import ONLY, cmd_evidence
    s = sub.add_parser("evidence", help="read-only view of ordinary, strict, excluded, ignored, advisory and labelled "
                                        "evidence, each current, stale or not run")
    s.add_argument("run")
    s.add_argument("more", nargs="*", metavar="RUN", help="further runs, one entry each, with totals")
    s.add_argument("--items", action="store_true",
                   help="also list the findings with the id kai disposition takes, those that need a decision first; "
                        "contradicted findings and unjudged analyzer info entries are only counted (not_listed)")
    s.add_argument("--only", action="append", choices=ONLY, metavar="STATE",
                   help="list only items of this state, label or severity (repeatable, implies --items): "
                        + ", ".join(ONLY))
    s.add_argument("--since", metavar="RUN", help="compare the saved strict DRC with that of another run of the same "
                                                  "board: new and gone findings by check and items")
    s.add_argument("--template", action="store_true",
                   help="print the findings without a current label (or those of --only) as a batch file for kai "
                        "disposition --batch, with empty category, author and reason")
    s.set_defaults(fn=cmd_evidence)

    from .dispositions import BATCH_SCHEMA, CATEGORIES, cmd_disposition
    s = sub.add_parser("disposition", help="record the user's label for one finding of `kai evidence --items`, or for "
                                           "many with --batch; it expires when an input of the finding changes and "
                                           "changes no verdict",
                       usage="kai disposition RUN ID --as CATEGORY --reason TEXT --author NAME\n"
                             "       kai disposition RUN --batch FILE [--record SHA256]")
    s.add_argument("run")
    s.add_argument("id", metavar="ID")
    s.add_argument("--batch", action=_Batch, metavar="FILE",
                   help=f"{BATCH_SCHEMA} file, in the current directory or in the run (- for stdin; start with kai "
                        "evidence --template): check every row and show what would be recorded; writes nothing")
    s.add_argument("--record", metavar="SHA256",
                   help="with --batch: record all rows at once if this is the batch_sha256 the preview of the file "
                        "printed; repeating it changes nothing")
    s.add_argument("--as", dest="category", required=True, choices=tuple(CATEGORIES),
                   help="; ".join(f"{name}: {what}" for name, what in CATEGORIES.items()))
    s.add_argument("--reason", required=True, help="why, or what remains to be measured")
    s.add_argument("--author", required=True, help="who decided it")
    s.set_defaults(fn=cmd_disposition)

    for name, fn in (("final", cmd_final), ("report", cmd_report), ("status", cmd_status)):
        s = sub.add_parser(name)
        s.add_argument("run")
        if name == "status":
            view = s.add_mutually_exclusive_group()
            view.add_argument("--next", action="store_true", help="read-only next actions and missing evidence (JSON)")
            view.add_argument("--history", type=int, metavar="N", help="last 1..100 run journal events (no arguments)")
            view.add_argument("--calls", action="store_true", help="redacted local diagnostic calls for this run")
            s.add_argument("--limit", type=int, help="limit --calls to 1..200 records (default 20)")
            s.add_argument("--tool-name", help="filter --calls by exact diagnostic name")
            s.add_argument("--call-status", choices=("ok", "error"), help="filter --calls by execution status")
            s.add_argument("--focus", choices=("schematic", "placement", "routing", "library"),
                           help="prioritize relevant observations without changing prerequisites")
        s.set_defaults(fn=fn)

    s = sub.add_parser("list", help="list runs with size, last activity, gate, final verdict, lock (never deletes)")
    s.add_argument("--stale-days", type=int, default=14, help="flag runs inactive for more than this many days")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("close", help="archive a run (project, records, exports/) to archive/<run>/, verify every "
                                     "hash, then delete the run",
                       description="Builds archive/<run>/ (project/, records/, changes.json, evidence/datasheets/, "
                                   "exports/ (every kai export with its manifest.json), kept/, close.json with every "
                                   "file's SHA-256), re-hashes it and deletes the run "
                                   "only when everything matches; on any error the run is kept. Rollback ends: "
                                   "snapshots and candidates are not archived.")
    s.add_argument("run")
    s.add_argument("--status", required=True, choices=["done", "blocked", "abandoned"])
    s.add_argument("--reason", default="")
    s.add_argument("--keep", action="extend", nargs="+", default=[], metavar="PATH",
                   help="extra files/folders inside the run to archive under kept/ (e.g. scratch results)")
    s.set_defaults(fn=cmd_close)

    from . import integrate
    integrate.add_parser(sub)

    s = sub.add_parser("doctor", help="check the toolchain (--quick skips launching KiCad and artifact scanning)")
    s.add_argument("--quick", action="store_true",
                   help="fast read-only check reporting version, install/tool paths, and skill-CLI hash alignment")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("pdftotext", help="extract PDF page text using pypdf with an optional PyMuPDF fallback")
    s.add_argument("-f", dest="first", type=int, default=None, metavar="FIRST", help="first 1-based page")
    s.add_argument("-l", dest="last", type=int, default=None, metavar="LAST", help="last 1-based page")
    s.add_argument("-layout", action="store_true", help="preserve physical page layout (pypdf only)")
    s.add_argument("-q", dest="quiet", action="store_true", help="accepted for poppler compatibility")
    s.add_argument("-nopgbrk", action="store_true", help="accepted for poppler compatibility")
    s.add_argument("-raw", action="store_true", help="accepted for poppler compatibility")
    s.add_argument("file", help="input PDF file path")
    s.add_argument("output", nargs="?", default=None, help="output text file path or '-' for stdout")
    s.set_defaults(fn=_cmd_pdftotext)

    _lock_wait_options(p)
    return p


def _invoke(a, argv) -> int:
    platform_support.require_command(a)
    plan_only = bool(getattr(a, "plan_only", False) or os.environ.get("KAI_PLAN_ONLY") == "1")
    preview = a.cmd == "disposition" and a.batch is not None and a.record is None
    if plan_only and (
        a.cmd in ("accept", "close", "optimize", "rollback", "bench-prep")
        or (a.cmd == "disposition" and not preview)
        or (a.cmd == "edit" and getattr(a, "apply", False))
        or (a.cmd == "gate" and getattr(a, "status", None) == "PASS")
        or (a.cmd == "rules" and getattr(a, "rules_cmd", None) == "refresh")
        or (a.cmd == "integrate" and getattr(a, "integrate_cmd", None) in ("install", "uninstall"))
        or (a.cmd == "source-apply" and not getattr(a, "dry_run", False))
    ):
        die(f"plan-only mode (KAI_PLAN_ONLY=1 / --plan-only) blocks `kai {a.cmd}`; "
            "run outside plan-only mode after explicit user review")
    if core.PORTABLE:
        read_only = (a.cmd in READ_ONLY or a.cmd == "list" or preview
                     or (a.cmd == "job" and a.job_cmd in ("schema", "validate", "list", "status"))
                     or (a.cmd == "doctor" and a.quick)
                     or (a.cmd == "integrate" and a.integrate_cmd == "status"))
        portable.prepare(core.PORTABLE, read_only=read_only)
    ref = getattr(a, "run", None)
    if ref is None:
        return a.fn(a)
    run = Run.resolve(ref)
    a.run_path = run.path
    if a.cmd == "status":
        if a.focus and not a.next:
            die("--focus requires --next")
        if a.calls:
            from .diagnostic_calls import cmd_calls
            return cmd_calls(run, a)
        if any(v is not None for v in (a.limit, a.tool_name, a.call_status)):
            die("--limit, --tool-name and --call-status require --calls")
        if a.next:
            from .guidance import cmd_next
            return cmd_next(run, a.focus)
        if a.history is not None:
            from .guidance import cmd_history
            return cmd_history(run, a.history)
    fn = a.fn
    from . import dispatch
    if a.cmd == "libcheck":
        dispatch.validate_run_kind(run, "library", "kai libcheck", use_die=True)
    elif run.kind == "library":
        if a.cmd in LIBRARY_ROUTED:
            fn = LIBRARY_ROUTED[a.cmd]
        elif a.cmd not in LIBRARY_OK:
            dispatch.validate_run_kind(run, "project", f"kai {a.cmd}", use_die=True)
    if a.cmd in READ_ONLY or preview:
        return fn(a)
    command = " ".join(["kai", *argv])
    with run_lock(run.path, command, wait_timeout=a.wait_lock):
        if a.cmd != "close":
            refuse_if_closing(run.path)  # read after taking the lock: close records it while holding the lock
        if a.cmd in ("erc", "netlist", "drc"):
            platform_support.require_check_cli()
        return fn(a)


READ_ONLY = {"status", "evidence"}  # never take or wait for the run lock
# Library runs: commands with a library implementation, and project commands that work on any run.
LIBRARY_ROUTED = {"status": library.cmd_status, "final": library.cmd_final}
LIBRARY_OK = {"libcheck", "verify-source", "profile", "close"}
