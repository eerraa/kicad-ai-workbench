"""Prepare exact-UUID copper locks without reserializing geometry or changing work.

This is a prepared manual edit, not an acceptance bypass. The caller must still
check and apply the copy through kai edit; no unlock operation is exposed.
"""
from __future__ import annotations

import copy
import hashlib
import re
from uuid import UUID

from . import core, edit, pcb_io
from .library import SexprError, parse_sexpr
from .pcb_contract import ContractError


def _ids(values):
    if not isinstance(values, list) or not values:
        raise ContractError("/ids", "expected a non-empty array of exact copper UUIDs")
    out = []
    for i, value in enumerate(values):
        try:
            normalized = str(UUID(value))
        except (ValueError, TypeError, AttributeError):
            raise ContractError(f"/ids/{i}", "expected a full UUID") from None
        if normalized != value.lower() or normalized in out:
            raise ContractError(f"/ids/{i}", "expected a unique full UUID")
        out.append(normalized)
    return out


def _lock_bytes(data, ids):
    """Splice only lock forms; keep every other byte, including line endings."""
    try:
        text = data.decode("utf-8")
        root, spans = parse_sexpr(text)
    except (UnicodeDecodeError, SexprError) as exc:
        raise ContractError("/board", f"invalid KiCad board: {exc}") from None
    if not root or root[0] != "kicad_pcb":
        raise ContractError("/board", "expected a kicad_pcb")
    occurrences = {}

    def collect(node):
        for child in node:
            if isinstance(child, list):
                if len(child) == 2 and child[0] == "uuid" and isinstance(child[1], str):
                    occurrences[child[1].lower()] = occurrences.get(child[1].lower(), 0) + 1
                collect(child)

    collect(root)
    children = [(i, node) for i, node in enumerate(root) if isinstance(node, list)]
    targets = {}
    for (index, node), span in zip(children, spans):
        if node and node[0] in ("segment", "arc", "via"):
            identities = [c[1].lower() for c in node if isinstance(c, list)
                          and len(c) == 2 and c[0] == "uuid" and isinstance(c[1], str)]
            if len(identities) == 1:
                targets[identities[0]] = (index, node, span)
    for uid in ids:
        if occurrences.get(uid, 0) > 1:
            raise ContractError("/ids", f"ambiguous UUID: {uid}")
        if uid not in targets:
            raise ContractError("/ids", f"not an existing board track, arc or via: {uid}")
    patches, changed, expected = [], [], copy.deepcopy(root)
    for uid in ids:
        index, node, (start, end) = targets[uid]
        locks = [(i, c) for i, c in enumerate(node) if isinstance(c, list) and c and c[0] == "locked"]
        if len(locks) > 1 or any(c not in (["locked", "yes"], ["locked", "no"]) for _, c in locks):
            raise ContractError("/board", f"unsupported lock form on {uid}")
        if locks and locks[0][1] == ["locked", "yes"]:
            continue
        if locks:
            fragment = text[start:end]
            _, nested = parse_sexpr(fragment)
            list_children = [c for c in node if isinstance(c, list)]
            slot = next(j for j, c in enumerate(list_children) if c and c[0] == "locked")
            a, b = nested[slot]
            patches.append((start + a, start + b, "(locked yes)"))
            expected[index][locks[0][0]] = ["locked", "yes"]
        else:
            patches.append((end - 1, end - 1, " (locked yes)"))
            expected[index].append(["locked", "yes"])
        changed.append(uid)
    for start, end, replacement in sorted(patches, reverse=True):
        text = text[:start] + replacement + text[end:]
    if parse_sexpr(text)[0] != expected:
        raise ContractError("/board", "lock edit changed unexpected board content")
    return text.encode("utf-8"), changed


def prepare_locks(run, label, ids, board_sha256):
    ids = _ids(ids)
    if not isinstance(board_sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", board_sha256):
        raise ContractError("/board_sha256", "expected the current work board SHA-256")
    board = run.project_files("work")["pcb"]
    hashes = pcb_io.input_hashes(run, board)
    if hashes["board"] != board_sha256.lower():
        raise ContractError("/board_sha256", "stale work board hash")
    before = board.read_bytes()
    if hashlib.sha256(before).hexdigest() != hashes["board"]:
        raise ContractError("/board_sha256", "work board changed while preparing locks")
    after, changed = _lock_bytes(before, ids)
    prepared = edit.edit_prepare(run, label)
    target = prepared["pcb"]
    if target.read_bytes() != before or pcb_io.input_hashes(run, board) != hashes:
        raise ContractError("/board_sha256", "work board changed while preparing the edit copy")
    core.write_bytes(target, after)
    result = {"pcb": str(target), "input_hashes": hashes, "requested": ids, "changed": changed,
              "already_locked": [uid for uid in ids if uid not in changed],
              "board_sha256": core.sha256_file(target), "checked": False, "applied": False}
    core.write_json(edit._edit_root(run, label) / "lock-selection.json", result)
    return result
