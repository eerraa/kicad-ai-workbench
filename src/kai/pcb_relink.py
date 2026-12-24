"""Recovery of missing schematic links (`kai pcb relink`): a preview, then a digest-bound repair on an edit copy.

`kai pcb sync` matches footprints by KIID_PATH alone and refuses one that lost it (reference_collision). relink offers
such a footprint the schematic instance of its reference only when that is unique on both sides, value, FPID, pin
numbers and the net of every physical pad are equal, and procurement fields and sheet do not conflict. A net name that
KiCad derived from a pin follows the reference and proves nothing: there another pin on the net has to agree. A link that
is present is never replaced. The repair goes through pcb_build.build (delta operation footprint_link), which checks on the
saved and reloaded copy that nothing but path, sheetname and sheetfile changed.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import contextlib
from dataclasses import dataclass
from pathlib import Path
import re

from . import core, edit, library, pcb_build, pcb_io, pcb_sync
from .job_inputs import digest
from .kicad_backend import get_backend
from .library import _children
from .pcb_contract import DELTA_SCHEMA, ContractError
from .run import Run, _ref
from .schematic import lookup_lcsc, lookup_manufacturer, lookup_mpn

PROCUREMENT = {"mpn": lookup_mpn, "lcsc": lookup_lcsc, "manufacturer": lookup_manufacturer}
AUTOMATIC_NET = re.compile(r"(?:^|/)(?:Net|unconnected)-\(")  # named by KiCad after a pin: Net-(D1-A)
NOT_ABOUT_NETS = {"value_mismatch", "fpid_mismatch", "procurement_conflict", "sheet_conflict"}


@dataclass(frozen=True)
class RelinkPlan:
    selector: str
    schematic: Path
    tree_root: Path
    schematic_hashes: dict
    delta: dict
    candidates: list
    rejected: list
    linked: int
    allow_missing_outline: bool
    digest: str | None  # None without a candidate


def preview_line(plan: RelinkPlan, run: Run, label: str, continue_edit: bool) -> str:
    """The last line of a preview: what is left to decide, and the next command."""
    def listed(names: list, most: int = 10) -> str:
        return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")

    causes, unclear, followers, harmless = [], [], [], 0
    for r in plan.rejected:
        kinds = [x["kind"] for x in r["reasons"]]
        text = f'{r["ref"]} ({", ".join(kinds)}' + (f'; may be {listed(r["may_be"], 3)}' if r["may_be"] else "") + (
            ", then its old link must go too)" if r["may_be"] and "incompatible_link" in kinds else ")")
        if r["blocks_sync"]:
            (followers if kinds == ["neighbour_rejected"] else causes).append(text)
        elif r["may_be"] or not {"duplicate_board_reference", "instance_already_linked"}.isdisjoint(kinds):
            unclear.append(text)
        else:
            harmless += 1
    left = ""
    if causes or followers:
        left += f"Still blocking sync: {listed(causes or followers)}" + (
            f"; {len(followers)} more depend on rejected neighbours. " if causes and followers else ". ")
    if unclear:
        left += f"Sync leaves these as they are and may add their parts a second time: {listed(unclear)}. "
    if plan.digest is None:
        if not left:
            return "preview only, nothing to repair" + (
                f": sync leaves the {harmless} rejected footprint(s) alone" if harmless else "")
        copy = "the edit copy" if continue_edit else f"an edit copy (kai edit {run.path.name} {label} --prepare)"
        return (f"preview only: no footprint qualifies. {left}Correct what is wrong on {copy}, then preview again with "
                + command(run, label, True))
    guessed = listed([c["ref"] for c in plan.candidates if c["evidence"]["only_reference_decides_between"]])
    return ("preview only: review every candidate. "
            + (f"Only the reference decides between equal parts for {guessed}. " if guessed else "")
            + left + f"Repair exactly this plan with {command(run, label, continue_edit)} --apply {plan.digest}")


def command(run: Run, label: str, continue_edit: bool) -> str:
    return f"kai pcb relink {run.path.name} {label}" + (" --continue" if continue_edit else "")


def _atom(form: list, head: str) -> str:
    return next((c[1] for c in _children(form, head) if len(c) > 1), "")


def _property(form: list, *names: str) -> str:
    return next((c[2] for c in _children(form, "property") if len(c) > 2 and c[1] in names), "")


def _top_level_sheets(pro: Path) -> list[str]:
    try:
        schematic = (core.read_json(pro) or {}).get("schematic") or {}
        return [str(sheet.get("filename")) for sheet in schematic.get("top_level_sheets") or []]
    except (ValueError, AttributeError) as exc:
        raise pcb_io.PCBIOError("/project", f"unreadable {pro.name}: {exc}") from exc


def symbol_instances(sch: Path) -> dict:
    """{reference: [(unit, KIID_PATH)]} of every symbol in every sheet instance below `sch`.

    KiCad's netlist cannot show this: it merges the units of a reference and keeps only one of several multi-unit parts
    that share a reference."""
    found, parsed = defaultdict(list), {}

    def instance(symbol: list, path: str) -> list:
        """The instance KiCad 10 uses: the last one saved for `path`, whatever its project, or else its first one."""
        saved = {}
        for form in (p for block in _children(symbol, "instances") for project in _children(block, "project")
                     for p in _children(project, "path")):
            saved.pop(form[1].lower(), None)
            saved[form[1].lower()] = form
        return saved.get(path) or next(iter(saved.values()), symbol)

    def visit(path: Path, prefix: str, above: tuple):
        if path in above:
            return
        if path not in parsed:
            parsed[path] = library.parse_sexpr(library._read_text(path))[0]
        root = "/" + _atom(parsed[sch], "uuid").lower()
        for symbol in _children(parsed[path], "symbol"):
            here = instance(symbol, root + prefix)
            ref = _atom(here, "reference") or _property(symbol, "Reference")
            found[ref].append((_atom(here, "unit"), f"{prefix}/{_atom(symbol, 'uuid').lower()}"))
        for sheet in _children(parsed[path], "sheet"):
            visit(_ref(path.parent, _property(sheet, "Sheetfile", "Sheet file")),
                  f"{prefix}/{_atom(sheet, 'uuid').lower()}", (*above, path))

    visit(sch, "", ())
    return dict(found)


def _net_agrees(net: str, expected: str) -> bool:
    """KiCad appends _N to the net name of an unused pin's further pads."""
    return net == expected or (expected.startswith("unconnected-(")
                               and re.fullmatch(re.escape(expected) + r"_\d+", net) is not None)


def _sheet_agrees(board: str, schematic: str) -> bool:
    """Older boards hold a sheet's own name instead of its path, and "Root" for the root sheet."""
    schematic = schematic.strip("/")
    if board.startswith("/"):
        return board.strip("/") == schematic
    return ("" if board == "Root" else board) == schematic.rsplit("/", 1)[-1]


def _compare(fp: dict, comp: dict, nets: dict, copper: set, members: _Members) -> tuple[dict, list]:
    """(evidence that agrees, reasons against the match) for one footprint and one component."""
    reasons = []
    if fp["value"] != comp["value"]:
        reasons.append({"kind": "value_mismatch", "board": fp["value"], "schematic": comp["value"]})
    if fp["fpid"] != comp["footprint"] or not fp["fpid"]:
        reasons.append({"kind": "fpid_mismatch", "board": fp["fpid"], "schematic": comp["footprint"]})

    pins = set(nets) | set(comp.get("unit_pins") or ())
    numbers = {p["number"] for p in fp["pads"] if p["number"] and p["id"].lower() in copper}
    if numbers != pins:
        reasons.append({"kind": "pin_set_mismatch", "only_on_board": sorted(numbers - pins),
                        "only_in_schematic": sorted(pins - numbers)})
    if several := {pin: sorted(names) for pin, names in nets.items() if len(names) > 1}:
        reasons.append({"kind": "ambiguous_pin_net", "pins": several})
    differing, renamed = [], []
    for pad in fp["pads"]:
        if pad["number"] in several or pad["number"] and pad["number"] not in pins:
            continue  # named above
        expected = next(iter(nets.get(pad["number"], ("",))))
        on_copper = pad["id"].lower() in copper  # KiCad gives other pads no net
        if not _net_agrees(pad["net"], expected) and (pad["net"] or on_copper):
            (renamed if members.renamed(pad["net"], expected) else differing).append(
                {"id": pad["id"], "number": pad["number"], "board": pad["net"], "schematic": expected})
    if differing:
        reasons.append({"kind": "pad_net_mismatch", "pads": differing})

    fields = {name: field["text"] for name, field in fp["fields"].items()}
    agreed, missing, conflicts = {}, {}, {}
    for name, lookup in PROCUREMENT.items():
        board, schematic = lookup(fields), lookup(comp["fields"], comp.get("properties"))
        if board and schematic and board != schematic:
            conflicts[name] = {"board": board, "schematic": schematic}
        elif board and schematic:
            agreed[name] = board
        elif board or schematic:
            missing[name] = "schematic" if board else "board"
    if conflicts:
        reasons.append({"kind": "procurement_conflict", "fields": conflicts})

    sheet = {"sheetname": fp.get("sheetname", ""), "sheetfile": fp.get("sheetfile", "")}
    name, file = pcb_sync._desired_sheet_meta(comp)
    if (sheet["sheetname"] and not _sheet_agrees(sheet["sheetname"], name)
            or sheet["sheetfile"] and sheet["sheetfile"] != file):
        reasons.append({"kind": "sheet_conflict", "board": sheet, "schematic": {"sheetname": name, "sheetfile": file}})
    return {"value": fp["value"], "fpid": fp["fpid"], "pins": len(pins), "pads": len(fp["pads"]),
            "renamed_nets": renamed, "procurement": agreed, "procurement_missing_on": missing}, reasons


class _Members:
    """Which pins share a net on the board and in the schematic, to judge automatic nets, whose names prove nothing.

    A linked footprint counts as its component, whatever reference it shows. Any other is known by its id, and `fits`
    {footprint id: references} says which components it may stand for."""

    def __init__(self, nl: dict, footprints: list, copper: set, linked: dict):
        self.linked, self.pads = set(linked.values()), {}  # pads: footprint id -> {(number, net)}
        self.board, self.schematic, self.nets = defaultdict(set), defaultdict(set), defaultdict(set)
        for fp in footprints:
            numbered = {(p["number"], p["net"]) for p in fp["pads"] if p["number"] and p["id"].lower() in copper}
            self.pads[fp["id"]] = numbered
            for number, net in numbered:
                self.board[net].add((linked.get(fp["id"], fp["id"]), number))
        for net in nl["nets"]:
            for node in net["nodes"]:
                self.schematic[net["name"]].add((node["ref"], node["pin"]))
                self.nets[node["ref"], node["pin"]].add(net["name"])
        self.board_pins = set().union(*self.board.values())
        self.automatic = {net for net in (*self.board, *self.schematic) if AUTOMATIC_NET.search(net)}
        self._linked_pins = {}

    def linked_pins(self, board_net: str, net: str) -> tuple:
        """The pins of linked parts (on both nets, on `board_net` alone, on `net` alone), without those that the other
        side does not have at all."""
        if (board_net, net) not in self._linked_pins:
            here, there = ({m for m in side.get(name, ()) if m[0] in self.linked}
                           for side, name in ((self.board, board_net), (self.schematic, net)))
            self._linked_pins[board_net, net] = (here & there, {m for m in here - there if m in self.nets},
                                                 (there - here) & self.board_pins)
        return self._linked_pins[board_net, net]

    def renamed(self, board_net: str, net: str) -> bool:
        """Whether an automatic net has only another name: a linked part has the same pin on it on both sides."""
        return bool({board_net, net} & self.automatic and self.linked_pins(board_net, net)[0])

    def net_pairs(self, fp_id: str, ref: str) -> set:
        """{(board net, schematic net)} of the pins of a footprint and a component, where a name is automatic."""
        return {(board_net, net) for number, board_net in self.pads[fp_id] if board_net
                for net in self.nets.get((ref, number), ()) if {board_net, net} & self.automatic}

    def contradictions(self, fp_id: str, ref: str, fits: dict, known: set) -> dict:
        """{board net: (pins on the board, pins in the schematic)} of the nets that contradict the footprint being `ref`.

        One other part has to agree on a net: a linked one if any can be compared there, else one that `fits`. Parts
        that are not `known` say nothing."""
        found = {}
        for board_net, net in sorted(self.net_pairs(fp_id, ref)):
            both, left, right = self.linked_pins(board_net, net)
            if not (both or left or right):
                here, there = self.board[board_net], self.schematic[net]
                both = any(p == pin and name != ref and name in fits.get(other, ())
                           for other, pin in here if other != fp_id for name, p in there)
                if not both:
                    left = {m for m in here if m[0] != fp_id and m[0] in known}
                    right = {m for m in there if m[0] != ref and m[0] in known}
            if not both and (left or right):
                found[board_net] = left, right
        return found

    def settle(self, fits: dict, known: set) -> dict:
        """Take from `fits` every reference that the nets contradict until the rest agrees. Returns what contradicted
        it, by footprint id. Rounds keep a cause apart from what only follows from it."""
        taken, pairs = {}, {(fp_id, ref) for fp_id, refs in fits.items() for ref in refs}
        while found := {pair: nets for pair in pairs if (nets := self.contradictions(*pair, fits, known))}:
            for (fp_id, ref), nets in found.items():
                fits[fp_id].remove(ref)
                taken[fp_id] = nets
            pairs = {(other, name) for board_net, net in set().union(*(self.net_pairs(*pair) for pair in found))
                     for other, pin in self.board[board_net] if other in fits
                     for name, p in self.schematic[net] if p == pin and name in fits[other]}  # only these can change
        return taken


def _member_reasons(nets: dict, refs: dict) -> list:
    """The reasons for one footprint of _Members.settle; `refs` holds the reference of every footprint id."""
    mismatch, unproved = [], []
    for net, sides in nets.items():
        board, schematic = ({f"{refs.get(who, who)}.{pin}" for who, pin in side} for side in sides)
        if board != schematic:
            mismatch.append({"net": net, "only_on_board": sorted(board - schematic),
                             "only_in_schematic": sorted(schematic - board)})
        if both := sorted(board & schematic):  # the same pin on both sides, but of a footprint rejected itself
            unproved.append({"net": net, "pins": both})
    return ([{"kind": "net_members_mismatch", "nets": mismatch}] if mismatch else []) + (
        [{"kind": "neighbour_rejected", "nets": unproved}] if unproved else [])


def _may_be(reasons: list) -> bool:
    """Whether nothing but automatic net names, which follow the reference, speaks against a match."""
    return all(r["kind"] == "pad_net_mismatch" and all(
        not p["board"] or AUTOMATIC_NET.search(p["board"]) or AUTOMATIC_NET.search(p["schematic"]) for p in r["pads"])
        for r in reasons)


def _equal_instances(nl: dict, loose: list, members: _Members, nets: dict, copper: set) -> dict:
    """{reference: references, its own included} of unlinked parts that fit each other's place as well if the reference
    says nothing: another instance for the same footprint, or another footprint for the same instance."""
    def plain(name: str) -> str:
        return "Net-(" if name in members.automatic else name

    alike, equal_parts, fits = defaultdict(list), {}, {}
    for comp in nl["components"]:  # grouped by all that _compare reads, since boards hold hundreds of equal parts
        if not comp["exclude_from_board"] and comp["ref"] not in members.linked:
            pins = sorted((pin, sorted(map(plain, names))) for pin, names in nets.get(comp["ref"], {}).items())
            alike[comp["value"], comp["footprint"], repr((
                pins, comp.get("unit_pins"), pcb_sync._desired_sheet_meta(comp),
                [lookup(comp["fields"], comp.get("properties")) for lookup in PROCUREMENT.values()]))].append(comp)
    for fp in loose:
        if fp["board_only"] or fp["path"].strip("/"):
            continue
        fields = {name: field["text"] for name, field in fp["fields"].items()}
        key = repr((fp["value"], fp["fpid"], fp.get("sheetname"), fp.get("sheetfile"),
                    sorted((p["number"], plain(p["net"]), p["id"].lower() in copper) for p in fp["pads"]),
                    [lookup(fields) for lookup in PROCUREMENT.values()]))
        if key not in equal_parts:
            equal_parts[key] = {comp["ref"] for (value, fpid, _), comps in alike.items()
                                if (value, fpid) == (fp["value"], fp["fpid"])
                                and _may_be(_compare(fp, comps[0], nets.get(comps[0]["ref"], {}), copper, members)[1])
                                for comp in comps}
        fits[fp["id"]] = set(equal_parts[key])
    members.settle(fits, {who for fp_id, found in fits.items() if found for who in (fp_id, *found)})
    equal = defaultdict(set)
    for fp in loose:
        for ref in fits.get(fp["id"], set()) - {fp["ref"]}:
            equal[fp["ref"]] |= {fp["ref"], ref}
            equal[ref] |= {fp["ref"], ref}
    return equal


def match(nl: dict, instances: dict, geometry: dict, sync_meta: dict) -> tuple[list, list, int]:
    """(candidates, rejected footprints, number already linked) from the netlist, symbol_instances, the board's
    canonical geometry and its sync metadata."""
    components, owners = defaultdict(list), defaultdict(set)
    units = defaultdict(set)  # as owners, with the units on other sheets, which KiCad's netlist leaves out
    for comp in nl["components"]:
        components[comp["ref"]].append(comp)
        for path in comp["kiid_paths"]:
            owners[path.lower()].add(comp["ref"])
            units[path.lower()].add(comp["ref"])
    for ref, placed in instances.items():
        for _unit, path in placed:
            units[path].add(ref)
    nets = defaultdict(lambda: defaultdict(set))
    for net in nl["nets"]:
        for node in net["nodes"]:
            nets[node["ref"]][node["pin"]].add(net["name"])
    footprints, by_path = defaultdict(list), defaultdict(list)
    for fp in sync_meta["footprints"]:
        footprints[fp["ref"]].append(fp["id"])
        by_path[fp["path"].lower()].append(fp["id"])
    copper = {p["id"].lower() for p in geometry["pads"]}

    def instance(fp: dict, own: list) -> dict | None:
        """Why `fp` cannot be tied to one schematic instance at all."""
        placed = {path for _, path in instances.get(fp["ref"], [])}
        paths = {p.lower() for comp in own for p in comp["kiid_paths"]}
        if fp["path"].strip("/"):
            return {"kind": "incompatible_link", "path": fp["path"], "schematic_paths": sorted(paths)}
        if fp["board_only"]:
            return {"kind": "board_only"}
        if not own:
            return {"kind": "no_schematic_component"}
        if len(footprints[fp["ref"]]) > 1:
            return {"kind": "duplicate_board_reference", "ids": sorted(footprints[fp["ref"]])}
        if len(own) > 1 or max(Counter(unit for unit, _ in instances.get(fp["ref"], [])).values(), default=0) > 1:
            return {"kind": "ambiguous_schematic_reference", "paths": sorted(paths | placed)}
        if own[0]["exclude_from_board"]:
            return {"kind": "excluded_from_board"}
        if not own[0]["kiid_path"] or not paths <= placed:
            return {"kind": "missing_instance_path", "paths": sorted(paths)}
        if shared := sorted({ref for path in placed for ref in units[path]} - {fp["ref"]}):
            return {"kind": "ambiguous_instance_path", "refs": shared}
        if taken := sorted(uid for path in placed for uid in by_path.get(path, ())):
            return {"kind": "instance_already_linked", "ids": taken}
        return None

    refs = {fp["id"]: fp["ref"] for fp in sync_meta["footprints"]}
    linked = {fp["id"]: next(iter(found)) for fp in sync_meta["footprints"]
              if len(found := units.get(fp["path"].lower(), ())) == 1}
    members = _Members(nl, sync_meta["footprints"], copper, linked)
    loose = sorted((fp for fp in sync_meta["footprints"] if fp["path"].lower() not in owners),
                   key=lambda f: (f["ref"], f["id"]))
    evidence, reasons, by_reference = {}, {}, {}
    for fp in loose:
        own = components.get(fp["ref"], [])
        if reason := instance(fp, own):
            reasons[fp["id"]] = [reason]
        else:
            evidence[fp["id"]], reasons[fp["id"]] = _compare(fp, own[0], nets.get(fp["ref"], {}), copper, members)
        if own and fp["id"] not in linked and fp["ref"] not in members.linked:  # an edited value moves no pin
            by_reference[fp["id"]] = {fp["ref"]} if {r["kind"] for r in reasons[fp["id"]]} <= NOT_ABOUT_NETS else set()
    known = {*by_reference, *(refs[fp_id] for fp_id in by_reference)}  # a part on one side only says nothing
    for fp_id, found in members.settle(by_reference, known).items():
        reasons[fp_id] += _member_reasons(found, refs)

    equal = _equal_instances(nl, loose, members, nets, copper)
    unmatched = {comp["ref"]: comp for comp in nl["components"] if not comp["exclude_from_board"]
                 and not any(path.lower() in by_path for path in comp["kiid_paths"])}
    repaired = {fp["ref"] for fp in loose if not reasons[fp["id"]]}

    def may_be(fp: dict) -> list:
        """Other parts still without a footprint that `fp` could be under an old reference: those with its footprint
        name, and with its value too if there are any."""
        same = [] if fp["board_only"] else [
            comp for ref, comp in unmatched.items() if ref not in repaired and ref != fp["ref"]
            and comp["footprint"].rpartition(":")[2] == fp["fpid"].rpartition(":")[2]]
        return sorted(comp["ref"] for comp in [c for c in same if c["value"] == fp["value"]] or same)
    candidates, rejected = [], []
    for fp in loose:
        if reasons[fp["id"]]:
            rejected.append({"ref": fp["ref"], "id": fp["id"], "blocks_sync": fp["ref"] in unmatched,
                             "may_be": may_be(fp), "reasons": reasons[fp["id"]]})
            continue
        [comp] = components[fp["ref"]]
        name, file = pcb_sync._desired_sheet_meta(comp)
        candidates.append({
            "ref": fp["ref"], "id": fp["id"], "locked": fp["locked"],
            "evidence": evidence[fp["id"]] | {"only_reference_decides_between": sorted(equal.get(fp["ref"], ()))},
            "before": {"path": fp["path"], "sheetname": fp.get("sheetname", ""), "sheetfile": fp.get("sheetfile", "")},
            "after": {"path": comp["kiid_path"], "sheetname": name, "sheetfile": file}})
    return candidates, rejected, len(sync_meta["footprints"]) - len(loose)


def make_plan(selector: str, schematic: Path, tree_root: Path, schematic_hashes: dict, hashes: dict, candidates: list,
              rejected: list, linked: int, *, allow_missing_outline: bool) -> RelinkPlan:
    delta = {"schema": DELTA_SCHEMA, "input_hashes": hashes, "new_nets": [],
             "operations": [{"op": "footprint_link", "id": c["id"], **c["after"]} for c in candidates]}
    bound = {"selector": selector, "schematic_hashes": schematic_hashes, "delta": delta, "candidates": candidates,
             "rejected": rejected}
    return RelinkPlan(selector, schematic, tree_root, schematic_hashes, delta, candidates, rejected, linked,
                      allow_missing_outline, digest(bound) if candidates else None)


def plan_relink(run: Run, label: str, *, continue_edit: bool = False, timeout: float = 600.0) -> RelinkPlan:
    """The plan for the current files of work/ or, with continue_edit, of the edit copy; writes only below tmp/."""
    selector, tree_root, _proj, sch, pcb, pro = pcb_sync._resolve_sync_files(run, label, continue_edit=continue_edit)
    if len(tops := _top_level_sheets(pro)) > 1:
        raise pcb_io.PCBIOError("/schematic", f"the project has several top-level sheets ({', '.join(tops)}), and "
                                "relink reads only the one named after the project; restore the links in KiCad")
    hashes = pcb_io.input_hashes(run, pcb)
    schematic_hashes, outside = pcb_sync._schematic_hierarchy_hashes(sch, tree_root)
    if outside:
        raise pcb_io.PCBIOError("/schematic", f"missing, linked or outside-tree sheets: {outside}")
    temp = pcb_io.allocate_temp(run, "pcb-relink")
    try:
        nl = pcb_sync._export_fresh_netlist(sch, temp, timeout)
        board, _, geometry = pcb_build.extract_source(run, pcb, hashes, temp, timeout, allow_missing_outline=True)
        meta = temp / "sync-meta.json"
        pcb_build._check_backend(get_backend().sync_meta(board, meta, timeout=pcb_sync._allowance(timeout)),
                                 "sync-meta", temp / "sync-meta.log")
        found = match(nl, symbol_instances(sch), geometry, core.read_json(meta))
    except (OSError, library.SexprError) as exc:
        raise pcb_io.PCBIOError("/schematic", f"unreadable input: {exc}") from exc
    finally:
        with contextlib.suppress(Exception):
            core.remove_tree(temp, run.path)
    return make_plan(selector, sch, tree_root, schematic_hashes, hashes, *found,
                     allow_missing_outline=bool(geometry["unsupported"]))


def relink(run: Run, label: str, *, continue_edit: bool = False, apply: str | None = None,
           timeout: float = 600.0) -> tuple[RelinkPlan, pcb_build.Build | None]:
    """The plan and, with the digest of a previewed plan in `apply`, the build that repaired the edit copy with it."""
    pcb_io._label(label)
    edit._refuse_applied(run, label)
    if not continue_edit:
        pcb_build.refuse_existing_copy(run, label)  # before the review of a plan that --apply would refuse
    plan = plan_relink(run, label, continue_edit=continue_edit, timeout=timeout)
    if apply is None:
        return plan, None
    again = f"preview again and review it: {command(run, label, continue_edit)}"
    if plan.digest is None or apply.lower() != plan.digest:
        raise ContractError("/apply", "the current board, project, rules and schematic do not give this plan; " + again)

    def unchanged():
        if pcb_sync._schematic_hierarchy_hashes(plan.schematic, plan.tree_root) != (plan.schematic_hashes, []):
            raise pcb_build.BuildError("/schematic", "the schematic changed during the repair; " + again)
    return plan, pcb_build.build(run, label, plan.delta, continue_edit=continue_edit, timeout=timeout, sync_mode=True,
                                 allow_missing_outline=plan.allow_missing_outline, pre_publish_check=unchanged)
