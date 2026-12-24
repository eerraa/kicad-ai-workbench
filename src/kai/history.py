"""Accepting candidates, snapshots, rollback and optimisation with automatic rollback."""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from .core import (copy_file, die, fresh_output, inside_unlinked, now, print_json, read_json, remove_file,
                   sha256_file, write_json)
from .run import Run, _plain_rel, _walk
from .board import arc_nets, board_facts, compute_metrics, critical_set, load_facts
from .check_inputs import digest
from .routing import (_drc_inputs, _load_candidates, baseline_dir, baseline_record, candidate_paths,
                      make_candidate)
from .acceptance import acceptance_gate, drc_regressions, gate_summary  # noqa: F401  drc_regressions: re-export


def _net_cost(metrics: dict, nets: set, via_mm: float) -> dict:
    length = sum(metrics["per_net"].get(n, {}).get("length", 0.0) for n in nets)
    vias = sum(metrics["per_net"].get(n, {}).get("vias", 0) for n in nets)
    return {"length": round(length, 3), "vias": vias, "cost": round(length + via_mm * vias, 3)}


def accept_candidate(run: Run, cand: dict, reason: str, gate: dict) -> dict:
    """Copy the board the acceptance gate judged into work/ (snapshot first)."""
    from .route_source import refuse_board_adoption
    refuse_board_adoption(cand)
    pf, pcb = run.project_files("work"), Path(gate["cand_pcb"])
    if sha256_file(pcb) != gate["cand_pcb_sha256"]:
        die(f"the candidate board changed during the acceptance check ({pcb}); accept it again")
    if run.work_pcb_unjournaled():
        die("the work PCB changed outside kai during the acceptance check; investigate first")
    snap_dir = run.path / "snapshots" / f"{len(run.meta['accepted']) + 1:03d}-before-{cand['id']}"
    if os.path.lexists(snap_dir) or os.path.lexists(snapshot_sidecar(snap_dir)):
        die(f"snapshot already exists (left by an earlier failure?): {snap_dir}; inspect it before accepting")
    snap_dir.mkdir(parents=True)  # a new folder (exist_ok=False)
    copy_file(pf["pcb"], snap_dir / pf["pcb"].name)
    copy_file(pcb, pf["pcb"])
    entry = {"candidate": cand["id"], "snapshot": str(snap_dir), "at": now(), "reason": reason}
    run.meta["accepted"].append(entry)
    run.save()
    run.record_work_pcb()
    run.journal("accept", **entry)
    return entry


def _candidate_rules_stale(run: Run, cand_dir: Path) -> list[str]:
    pf = run.project_files("work")
    name = run.meta["project_name"]
    cand_proj = cand_dir / "project" / run.meta["project_rel_dir"]
    stale = []
    for ext in (".kicad_pro", ".kicad_dru"):
        w, c = pf["dir"] / f"{name}{ext}", cand_proj / f"{name}{ext}"
        wh = sha256_file(w) if w.is_file() else None
        ch = sha256_file(c) if c.is_file() else None
        if wh != ch:
            stale.append(f"{name}{ext}")
    return stale


def _gate_candidate(run: Run, cand: dict, targets: set, *, check_rules: bool = True) -> dict:
    """acceptance_gate for a routing candidate: only its board is adopted, so work's project rules apply."""
    from .route_source import refuse_board_adoption
    refuse_board_adoption(cand)
    ev = cand["evaluation"]
    cand_dir, pcb = candidate_paths(run, cand)
    if check_rules and cand.get("engine") != "grid":
        if stale := _candidate_rules_stale(run, cand_dir):
            die(f"candidate {cand['id']} was evaluated under different project rules than work/ "
                f"({', '.join(stale)}); run `kai reevaluate {run.path.name} {cand['id']}` before accepting")
    # The baseline is made with the KiCad installed now: stored DRC counts of another one do not compare with it.
    own = _drc_inputs(run, cand_dir / "project")
    same = own is not None and ev.get("inputs_sha256") == digest(own)
    return acceptance_gate(run, run.reports / f"acceptance-{cand['id']}", cand_pcb=pcb, cand_ev=ev if same else None,
                           integrity=ev["integrity"], targets=targets)


def cmd_accept(a) -> int:
    run = Run.resolve(a.run)
    cand = _load_candidates(run, [a.candidate])
    if not cand:
        die(f"candidate not found: {a.candidate}")
    cand = cand[0]
    from .route_source import refuse_board_adoption
    refuse_board_adoption(cand)
    ev = cand.get("evaluation") or {}
    if not cand["route"].get("ok") or not ev.get("integrity", {}).get("ok"):
        die("candidate failed routing or integrity checks; it cannot be accepted")
    if run.work_pcb_unjournaled():
        die("the work PCB changed outside kai since the last accept/rollback; investigate first")
    gate = _gate_candidate(run, cand, set(cand.get("ripup_nets", [])))
    if gate["blocking"]:
        die("the acceptance gate refuses this candidate (no flag overrides this): " + "; ".join(gate["blocking"])
            + f" (details: {run.reports / ('acceptance-' + cand['id']) / 'acceptance.json'})")
    regressions = gate["regressions"]
    if regressions and not a.allow_drc_regression:
        die("candidate is worse than the current board: " + "; ".join(regressions)
            + " (use --allow-drc-regression only with an explicit, reviewed reason)")
    reason = a.reason + (f" [accepted despite: {'; '.join(regressions)}]" if regressions else "")
    print_json({**accept_candidate(run, cand, reason, gate), "acceptance": gate_summary(gate)})
    return 0


# Snapshot layout: files of the work project directory are stored flat, relative to it
# (as accept always wrote them). Manual-edit snapshots written by `kai edit --apply` also
# get a sidecar <snapshot>.json next to the folder holding the exact snapshot->work mapping
# and the work files the edit added (deleted again on rollback). Files outside the project
# directory go under a prefix no stored project path uses. Older snapshots have no sidecar;
# their outside files live under LEGACY_OUTSIDE/<work-relative path>.
LEGACY_OUTSIDE = "_work"
OUTSIDE_PREFIX = "_outside"


def snapshot_layout(run: Run, work_rels) -> dict:
    """snapshot-relative path -> work-relative path for new snapshots."""
    prefix = run.meta["project_rel_dir"].rstrip("/") + "/"
    inside = {r[len(prefix):]: r for r in work_rels if r.startswith(prefix)}
    out = OUTSIDE_PREFIX
    while any(s.split("/")[0] == out for s in inside):
        out += "_"
    return {**inside, **{f"{out}/{r}": r for r in work_rels if not r.startswith(prefix)}}


def snapshot_target(run: Run, snap_rel: str) -> Path:
    """Work file of a snapshot file in the legacy (sidecar-less) layout."""
    parts = Path(snap_rel).parts
    if parts[0] == LEGACY_OUTSIDE:
        return run.tree("work").joinpath(*parts[1:])
    return run.project_files("work")["dir"].joinpath(*parts)


def snapshot_sidecar(snap: Path) -> Path:
    return snap.parent / f"{snap.name}.json"


def snapshot_name(entry) -> str:
    """The folder name of an accepted[] entry's snapshot: only the last part of the recorded path is used (the
    recorded path itself is never looked at; it may name another location, a moved run, or a UNC host)."""
    raw = entry.get("snapshot") if isinstance(entry, dict) else None
    name = re.split(r"[\\/]", raw.rstrip("\\/"))[-1] if isinstance(raw, str) else None
    if not name or not _plain_rel(name):
        die(f"accepted entry names no usable snapshot folder: {raw!r}")
    return name


def snapshot_dir(run: Run, entry: dict) -> Path:
    """The entry's snapshot: a real folder directly in <run>/snapshots/, no link or junction on the way."""
    p = run.path / "snapshots" / snapshot_name(entry)
    if not inside_unlinked(p, run.path) or not p.is_dir():
        die(f"snapshot not found as a folder in {run.path / 'snapshots'} (or a link/junction on the way): {p.name}")
    return p


def _sidecar(run: Run, snap: Path) -> dict | None:
    """The snapshot's sidecar, checked before anything is restored: `files` maps plain relative paths inside the
    snapshot to plain relative paths inside work/, and `added`/`created_dirs` list plain relative paths inside
    work/, with no link or junction on the way. Anything else refuses the rollback (exit 2, nothing written)."""
    path = snapshot_sidecar(snap)
    try:
        side = read_json(path)
    except (OSError, ValueError) as exc:
        die(f"snapshot sidecar {path.name} is unreadable ({exc}); nothing was restored")
    if side is None:
        return None
    work, bad = run.tree("work"), []
    files = side.get("files") if isinstance(side, dict) else None
    added = side.get("added", []) if isinstance(side, dict) else None
    dirs = side.get("created_dirs", []) if isinstance(side, dict) else None
    if not isinstance(files, dict):
        bad.append(f"files is not an object: {str(files)[:80]}")
        files = {}
    for s, r in files.items():
        if not (_plain_rel(s) and inside_unlinked(snap / s, snap)):
            bad.append(f"snapshot path {s!r}")
        if not (_plain_rel(r) and inside_unlinked(work / r, work)):
            bad.append(f"work path {r!r}")
    for what, rels in (("added", added), ("created_dirs", dirs)):
        if not isinstance(rels, list):
            bad.append(f"{what} is not a list: {str(rels)[:80]}")
            continue
        bad += [f"{what} entry {r!r}" for r in rels if not (_plain_rel(r) and inside_unlinked(work / r, work))]
    if bad:
        die(f"snapshot sidecar {path.name} names paths that are not plain relative paths inside work/ or the "
            f"snapshot (or is malformed); nothing was restored: {'; '.join(bad[:5])}")
    return {"files": files, "added": added, "created_dirs": dirs}


def snapshot_plan(run: Run, snap: Path) -> tuple:
    """(restore pairs, work files to delete, work dirs to remove if empty, warnings) for one snapshot."""
    side, work, pf = _sidecar(run, snap), run.tree("work"), run.project_files("work")
    if side:
        pairs = [(snap / s, work / r) for s, r in sorted(side["files"].items())]
        missing = [str(s) for s, _ in pairs if not s.is_file()]
        if missing:
            die(f"snapshot is incomplete: {missing}")
        return pairs, [work / r for r in side["added"]], side["created_dirs"], []
    links: list = []
    pairs = [(f, snapshot_target(run, f.relative_to(snap).as_posix())) for f in sorted(_walk(snap, links))]
    bad = [str(p) for p in links] + [str(d) for _, d in pairs if not inside_unlinked(d, work)]
    if bad:
        die(f"snapshot {snap.name} holds links or maps outside work/; nothing was restored: {bad[:5]}")
    held = {d for _, d in pairs}
    lacking = [p.relative_to(work).as_posix()
               for p in (pf["pcb"], pf["pro"], pf["dir"] / f"{run.meta['project_name']}.kicad_dru")
               if p.exists() and p not in held] if "-before-manual-" in snap.name else []
    warn = [f"{snap.name} predates add-tracking and lacks {lacking}: if that edit changed or added them, "
            "they were not restored or removed; check them by hand"] if lacking else []
    return pairs, [], [], warn


def _remove_empty_dirs(work: Path, rels) -> list:
    """Remove the given work-relative dirs (deepest first) when they exist, are empty and are real folders inside
    work/ (no link or junction on the way, itself included)."""
    gone = []
    for rel in sorted(rels, key=lambda r: (-r.count("/"), r)):
        d = work / rel
        try:
            if _plain_rel(rel) and inside_unlinked(d, work) and d.is_dir() and not any(d.iterdir()):
                d.rmdir()
                gone.append(rel)
        except OSError:
            pass
    return gone


def _atomic_copy(src: Path, dst: Path) -> None:
    """Copy src over dst, writable, through a fresh temp sibling (dst is never half-written, and a link planted at
    dst is replaced, never written through): core.copy_file. os.replace, as before: a read-only or locked dst
    fails the copy, which edit --apply then undoes."""
    copy_file(src, dst, replace=os.replace)


def cmd_rollback(a) -> int:
    """Return work/ to the state before an accepted change.

    Default: the newest accepted change not yet reverted. `--to N`: every not-yet-reverted
    snapshot from the newest down to N, so files changed by later edits are reverted too.
    Each rollback records the accepted[] positions it reverted ("reverted"); those are
    skipped afterwards, and `--to` an already-reverted snapshot is refused. Each snapshot
    restores every file it holds and deletes the files (and now-empty folders) its edit
    added (tracked since `kai edit --apply` writes a sidecar).
    `--to original` restores only the PCB from the original project.
    """
    run = Run.resolve(a.run)
    from .rules import RuleBaselineError, load_rules_baseline
    try:
        rules_base = load_rules_baseline(run)
    except RuleBaselineError as exc:
        die(f"rules baseline invalid: {exc}")
    pf, work = run.project_files("work"), run.tree("work")
    restored, removed, removed_dirs, warnings, used, chain = {}, set(), [], [], [], []
    history = run.meta.get("rollbacks", [])
    if any("reverted" not in rb for rb in history):
        warnings.append("earlier rollbacks predate position tracking; changes reverted by those older "
                        "rollbacks are treated as live and may be applied again by this rollback: check work/ "
                        "by hand")
    if a.to == "original":
        src = run.project_files("original")["pcb"]
        if not src.exists():
            die("the original project has no PCB; `--to original` has nothing to restore (use --to <snapshot>)")
        _atomic_copy(src, pf["pcb"])
        restored[pf["pcb"].relative_to(work).as_posix()] = str(src)
        idx = None
    else:
        acc = run.meta["accepted"]
        if not acc:
            die("nothing to roll back")
        reverted = {i for rb in history for i in rb.get("reverted", [])}
        live = [i for i in range(len(acc)) if i not in reverted]
        if a.to:
            idx = next((i for i, e in enumerate(acc) if snapshot_name(e).startswith(a.to)), None)
            if idx is None:
                die(f"snapshot not found: {a.to}")
            if idx in reverted:
                die(f"{snapshot_name(acc[idx])} was already reverted by an earlier rollback; "
                    "pick an earlier snapshot")
        else:
            last = history[-1] if history else {}
            if last.get("original") and last.get("accepted_count") == len(acc):
                die("the last rollback restored the original PCB and nothing was accepted since; a plain "
                    "rollback would move the PCB forward again. Use `--to N` to pick a snapshot explicitly")
            if not live:
                die("every accepted change was already reverted; nothing to roll back")
            idx = live[-1]
        if rules_base is not None and idx < rules_base["accepted_count"]:
            die(f"cannot roll back to {snapshot_name(acc[idx])} (position {idx + 1}): a rules refresh was recorded "
                f"after {rules_base['accepted_count']} accepted change(s) and rolling back past it would restore "
                "pre-refresh rules")
        chain = [i for i in reversed(live) if i >= idx]  # newest first, target last
        snaps = [snapshot_dir(run, acc[i]) for i in chain]
        plans = [(s, *snapshot_plan(run, s)) for s in snaps]
        if not any(pairs or added for _, pairs, added, _, _ in plans):
            die(f"snapshot holds no files: {snaps[-1]}")
        for snap, pairs, added, dirs, warn in plans:
            for s, d in pairs:
                _atomic_copy(s, d)
                restored[d.relative_to(work).as_posix()] = str(s)
            for d in added:
                rel = d.relative_to(work).as_posix()
                restored.pop(rel, None)
                if os.path.lexists(d) and not d.is_dir():
                    remove_file(d)  # the name only (checked inside work/ by snapshot_plan)
                    removed.add(rel)
            removed_dirs += _remove_empty_dirs(work, dirs)
            warnings += warn
            used.append(snap.name)
        target = snaps[-1]
        src = target / pf["pcb"].name if (target / pf["pcb"].name).exists() else target
    for w in warnings:
        print(f"[kai] WARNING: {w}", file=sys.stderr)
    rec = {"restored": sorted(restored), "removed": sorted(removed), "removed_dirs": removed_dirs,
           "snapshots": used, "position": idx, "reverted": chain, "original": a.to == "original",
           "accepted_count": len(run.meta["accepted"]), "warnings": warnings}
    run.meta.setdefault("rollbacks", []).append({"to": str(src), "at": now(), "reason": a.reason, **rec})
    run.save()
    run.record_work_pcb()
    run.journal("rollback", to=str(src), reason=a.reason, **rec)
    print_json({"restored_from": str(src), **rec})
    return 0


def cmd_optimize(a) -> int:
    """Re-route selected nets; accept only strict improvements, otherwise discard (rollback)."""
    run = Run.resolve(a.run)
    if banner := run.gate_banner():
        print(f"[kai] {banner}", file=sys.stderr)
    nets = set(filter(None, a.nets.split(",")))
    crit = nets & critical_set(run)
    if crit:
        die(f"critical nets cannot be optimized automatically: {sorted(crit)}")
    orig = board_facts(run.project_files("original")["pcb"],
                       fresh_output(run.reports / "facts-original.json", run.path))
    user_copper = sorted({t["net"] for t in orig["tracks"] + orig["vias"] if t["net"] in nets})
    if user_copper and not a.allow_user_copper:
        die(f"nets carry copper drawn in the original board (user work): {user_copper}; "
            "pass --allow-user-copper only with the user's approval")
    base = baseline_record(run)
    work_facts = load_facts(baseline_dir(run) / "facts-work.json", run.project_files("work")["pcb"])
    base_metrics = compute_metrics(work_facts, run.project_files()["pro"])
    before = _net_cost(base_metrics, nets, a.via_mm)
    # named explicitly, so allowed; but the DSN round trip re-routes them with straight segments only
    arcs = sorted(nets & arc_nets(work_facts))
    if arcs:
        print(f"[kai] WARNING: named net(s) with arcs (drawn arcs or fillets) are re-routed with straight "
              f"segments; their arcs will be replaced: {arcs}", file=sys.stderr)
    notes = {"arc_nets_replaced": arcs} if arcs else None
    cand = make_candidate(run, a.engine, a.label or "opt", nets, set(), a, notes=notes)
    decision = {"nets": sorted(nets), "before": before, "candidate": cand["id"], **(notes or {})}
    reasons = []
    if not cand["route"].get("ok"):
        reasons.append("router failed")
    else:
        ev = cand["evaluation"]
        cand_dir, _ = candidate_paths(run, cand)
        after = _net_cost(read_json(cand_dir / "metrics.json"), nets, a.via_mm)
        decision["after"] = after
        gate = _gate_candidate(run, cand, nets, check_rules=False)
        decision["acceptance"] = gate_summary(gate)
        reasons += gate["blocking"] + gate["regressions"]  # integrity issues lead the blocking reasons
        new_warn = sorted(t for t, n in ev["drc"]["by_type"].items()
                          if t.startswith("warning:") and n > base["evaluation"]["drc"]["by_type"].get(t, 0))
        if new_warn:
            reasons.append(f"DRC warning types increased: {new_warn}")
        if after["cost"] > before["cost"] * (1 - a.min_gain):
            reasons.append(f"no gain: cost {before['cost']} -> {after['cost']} (needs >{a.min_gain:.0%})")
    if reasons:
        decision.update({"result": "ROLLED_BACK", "reasons": reasons})
        run.meta.setdefault("rejected", []).append({"candidate": cand["id"], "at": now(), "reasons": reasons})
        run.save()
        run.journal("optimize-rollback", **decision)
    else:
        entry = accept_candidate(run, cand, f"optimize {sorted(nets)}: {before} -> {decision['after']}", gate)
        decision.update({"result": "ACCEPTED", "snapshot": entry["snapshot"]})
        run.journal("optimize-accept", **decision)
    write_json(run.path / "candidates" / cand["id"] / "decision.json", decision)
    print_json(decision)
    return 0
