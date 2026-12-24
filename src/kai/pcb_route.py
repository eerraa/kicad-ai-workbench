"""Grid routing engine for `kai route --engine grid --jobs FILE`: board rules, obstacles, the declared-order job
runner and the routing candidate (kai.route-jobs/1, kailib.pcb_route_spec).

Public API (callers own the run lock; kailib.routing's `kai route --engine grid` adds the critical-net and
off-board controls and makes the candidate):
  load_jobs(path) -> dict                          strict JSON (duplicate keys, NaN refused), checked in form
  prepare(run, doc, *, timeout=600) -> Plan
      everything before routing: hashes, the run's policy, the registered native route kernel
      (core.native_kernel), work/'s canonical geometry (P2, complete, both fill states), KiCad's rule values
      (scripts/pcb_rule_ops.py), the board's custom rules, selector resolution (pcb_route_spec.resolve), rule
      floors, custom rules the router cannot honour (_check_rules, _check_physical) and grid budgets. Raises
      ContractError (the job
      file or the board refuses it; PCBIOError and pcb_build.BuildError are kinds of it) or
      core.NativeKernelError; it writes only a private tmp/ folder, which it removes.
  route_candidate(run, plan, out_pcb, folder, *, timeout) -> dict
      runs the jobs once each in declared order (run_job: each job's routed copper is an obstacle for the later
      ones), validates every path as swept copper, and only when every job routed applies exactly that copper
      and the jobs' removals (candidate_delta) through P8's mutation primitives (pcb_build.extract_source,
      check_delta, apply_and_verify) to a new board in tmp/, which then replaces out_pcb (the candidate's
      mirrored board). Returns the route record for candidate.json: ok, per-job reports, removed and added
      UUIDs; an incomplete job set or a failed application is ok false with the reports, out_pcb untouched.
  Rules(ops, custom) / parse_rules(text) / evaluate / matches   effective rules for the router's own copper
  Board(geometry, rules) / Grid / Job                           obstacles, the kernel problem, path checks

Effective rules. KiCad 10.0.7's Python API exposes no DRC engine (BOARD_DESIGN_SETTINGS.m_DRCEngine and
MINOPTMAX are opaque), but BOARD_CONNECTED_ITEM.GetOwnClearance(layer) is KiCad's own evaluation for one item.
pcb_rule_ops.py calls it on a copy of the board without its .kicad_dru (only implicit rules), so for two copper
items KiCad's implicit clearance is the item override when one has it, else the larger own clearance of the
two. Custom rules are then evaluated here in KiCad's order (drc_engine.cpp EvalRules: the last matching rule
wins; a matching custom clearance or hole clearance rule replaces the implicit value, the board minimum
included; conditions are commutative over A and B) with three-valued logic over the constructs listed in
_PROPERTIES/_FUNCTIONS, whose KiCad semantics were checked against GetOwnClearance on KiCad 10.0.7 (string
comparisons are case-insensitive with * and ? wildcards). The router uses the largest value any undetermined
rule could give: a rule that raises a constraint applies whenever its condition cannot be ruled out, one that
lowers it only when its condition is evaluated exactly. A rule of a constraint the router does not model that
may apply to its copper, or one it cannot read, refuses the job set. Implicit diff-pair gap and net-tie
reductions are never applied (larger values only). Netclass track width and via sizes are floors as well as
defaults: a job may only be wider or larger. Edge clearance is evaluated on no layer, as KiCad's edge test
does (UNDEFINED_LAYER: a layer-limited rule may apply anywhere). Physical clearances (physical_clearance,
physical_hole_clearance) hold whatever the nets, connected copper included, and against Edge.Cuts shapes,
which pierce every layer: the router keeps them from other nets' copper and drills, its own net's copper and
plated drills and the board edge (from the widest Edge.Cuts stroke); where it cannot (copper the job touches:
its own tracks and vias, its start and goal items, its net's zones; items on the tech layers a via's drill
pierces) one that may apply refuses the job (_check_physical).

Obstacles. From the canonical geometry: other nets' pad and via copper per layer (saved and refilled states,
grown by the extraction tolerance: KiCad tessellates inside the true shape), tracks and exact arcs, copper
graphics; the job net's own copper where a physical clearance may apply; every drill of another net or without
plating (circles and slots; an oblong NPTH drill also at edge clearance, which KiCad 10.0.7 checks it with as
board edge: the larger value holds whichever check a KiCad version applies); the board outline with its
cut-outs; Margin shapes (pcb_rule_ops) at edge clearance; rule areas that forbid tracks or vias; policy and job
keepouts; earlier jobs' copper. Zone fills of other nets are not obstacles: kai's DRC refills zones, and they
clear around new copper. A grid cell is blocked when the router's copper centred there would come closer to an
obstacle than the required clearance plus g/sqrt(2) (g/2 without diagonals): then every move between unblocked
cells keeps the clearance along its whole length. Each returned path is converted to segments and vias at
KiCad nanometres and checked again exactly against every obstacle, and its own vias against each other (hole
to hole, physical clearances), before it is used. The route's one deadline (--timeout) also bounds building
each job's grid and checking its path: a job it ends is reported as deadline.

Sensitive groups (policy and job file, pcb_route_spec.sensitive_groups). No routed copper may make a crossing:
for a group, copper of a net that is neither a group net nor a reference net overlapping with positive area
(1 nm margin) the group's copper projected from another copper layer. So for a job whose net is neither one of
a group's nets nor one of its reference nets, the group's copper (pads, tracks, arcs, vias, copper graphics,
zone fills in both states, earlier jobs' copper) is projected onto every other copper layer and the job's
track and via copper may not overlap it; for a job on a group net, every such other net's copper (the no-net ""
included) on another copper layer is kept clear the same way; in both layer directions, on the grid and in the
exact validation. Direction masks serve only the style angle (90: orthogonal moves) and the endpoints' exits;
keep-outs and projections block cells.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import math
from pathlib import Path
import re
import time

import numpy as np
import shapely
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from . import core, pcb_io
from .pcb_contract import ContractError
from .pcb_route_spec import (DIRECTIONS, effective_policy, octilinear, resolve, sensitive_groups, validate_jobs,
                             whole_nm)


MODEL_VERSION = "kai.route-grid/1"
RULE_OPS = core.OPS.with_name("pcb_rule_ops.py")
EPS = 1e-6  # 1 nm margin on every required distance: KiCad compares whole nanometres
SCALE = 10_000  # kernel cost units per mm (track length, via and bend costs)


# --------------------------------------------------------------------------
# custom rules (.kicad_dru), three-valued
# --------------------------------------------------------------------------

def _or(a, b):
    return True if a is True or b is True else (None if a is None or b is None else False)


def _and(a, b):
    return False if a is False or b is False else (None if a is None or b is None else True)


def _not(a):
    return None if a is None else not a


def _sexpr(text: str):
    """Top-level s-expressions of a rules file: lists of atoms (str) and strings (('str', value))."""
    token = re.compile(r'\s+|#[^\n]*|\(|\)|"((?:[^"\\]|\\.)*)"|[^\s()"#]+')
    stack, pos = [[]], 0
    while pos < len(text):
        m = token.match(text, pos)
        if m is None:
            raise ContractError("/rules", f"unterminated string in the custom rules at character {pos}")
        pos, tok = m.end(), m.group(0)
        if tok.isspace() or tok.startswith("#"):
            continue
        if tok == "(":
            stack.append([])
        elif tok == ")":
            if len(stack) == 1:
                raise ContractError("/rules", "unbalanced parentheses in the custom rules")
            top = stack.pop()
            stack[-1].append(top)
        elif tok.startswith('"'):
            stack[-1].append(("str", re.sub(r"\\(.)", r"\1", m.group(1))))
        else:
            stack[-1].append(tok)
    if len(stack) != 1:
        raise ContractError("/rules", "unbalanced parentheses in the custom rules")
    return stack[0]


_UNITS = {"mm": 1.0, "mil": 0.0254, "mils": 0.0254, "in": 25.4, "um": 0.001}


def _value(token, path):
    m = re.fullmatch(r"([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)([a-z]*)", token if isinstance(token, str) else "")
    if not m or m.group(2) not in ("", *_UNITS):
        raise ContractError(path, f"cannot read the rule value {token!r}")
    return float(m.group(1)) * _UNITS.get(m.group(2) or "mm")


# Constraints the router models; constraints that never limit where new copper goes; everything else refuses.
PAIR = ("clearance", "hole_clearance", "edge_clearance", "hole_to_hole", "physical_clearance",
        "physical_hole_clearance")
UNARY = ("track_width", "connection_width", "via_diameter", "hole_size", "annular_width")
IGNORED = ("silk_clearance", "courtyard_clearance", "text_height", "text_thickness", "thermal_relief_gap",
           "thermal_spoke_width", "zone_connection", "min_resolved_spokes", "solder_mask_expansion",
           "solder_paste_abs_margin", "solder_paste_rel_margin", "bridged_mask")
DISALLOW_TRACK = {"track"}
DISALLOW_VIA = {"via", "through_via", "blind_via", "buried_via", "micro_via"}


@dataclass
class Rule:
    name: str
    index: int
    constraints: list  # [(type, {"min"/"opt"/"max": mm} or set of disallowed kinds, None if unreadable)]
    condition: object  # parsed expression, None = unconditional, "unknown" = unreadable
    layer: object      # None = every layer, else a layer-test string
    problems: list = field(default_factory=list)


def parse_rules(text: str) -> list:
    """Custom rules of a .kicad_dru text, in file order. A form or value the router cannot read is kept as a
    problem of its rule (it refuses the job set only if the rule may apply); a malformed file raises."""
    if "${" in text:
        raise ContractError("/rules", "text variables in the custom rules are not evaluated by the router")
    rules = []
    for form in _sexpr(text):
        if not isinstance(form, list) or not form or form[0] not in ("version", "rule"):
            raise ContractError("/rules", f"unknown top-level form in the custom rules: {form!r:.80}")
        if form[0] == "version":
            continue
        if len(form) < 2:
            raise ContractError("/rules", "rule without a name")
        name = form[1][1] if isinstance(form[1], tuple) else str(form[1])
        rule = Rule(name, len(rules), [], None, None)
        for part in form[2:]:
            if not isinstance(part, list) or not part:
                rule.problems.append(f"unreadable form {part!r:.60}")
                continue
            head = part[0]
            if head == "constraint" and len(part) >= 2 and isinstance(part[1], str):
                kind, values = part[1], {}
                if kind == "disallow":
                    values = {a for a in part[2:] if isinstance(a, str)}
                    if len(values) != len(part) - 2:
                        rule.problems.append("unreadable disallow constraint")
                else:
                    for arg in part[2:]:
                        if isinstance(arg, list) and len(arg) == 2 and arg[0] in ("min", "opt", "max"):
                            try:
                                values[arg[0]] = _value(arg[1], f"/rules/{name}")
                            except ContractError as exc:
                                rule.problems.append(exc.reason)
                        elif kind in IGNORED:
                            continue
                        else:
                            rule.problems.append(f"unread option {arg!r:.60} of {kind}")
                rule.constraints.append((kind, values))
            elif head == "condition" and len(part) == 2 and isinstance(part[1], tuple):
                rule.condition = _parse_expression(part[1][1])
            elif head == "layer" and len(part) == 2:
                rule.layer = part[1][1] if isinstance(part[1], tuple) else part[1]
            elif head == "severity":
                continue  # the router honours a rule whatever its severity (larger values only)
            else:
                rule.problems.append(f"unread rule form {head!r}")
        rules.append(rule)
    return rules


# Expression: or/and/not over comparisons and calls on A/B (KiCad's PCB expression language, a subset).
_TOKEN = re.compile(r"\s*(?:(\|\||&&|==|!=|<=|>=|[!<>(),.])|'((?:[^'\\]|\\.)*)'|\"((?:[^\"\\]|\\.)*)\"|"
                    r"([A-Za-z_][A-Za-z0-9_]*)|([-+]?(?:\d+\.?\d*|\.\d+)[A-Za-z]*))")


def _parse_expression(text):
    """AST of a condition, or "unknown" when the router cannot parse it (always undetermined)."""
    tokens, pos = [], 0
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            if text[pos:].strip() == "":
                break
            return "unknown"
        pos = m.end()
        if m.group(1):
            tokens.append(("op", m.group(1)))
        elif m.group(2) is not None or m.group(3) is not None:
            tokens.append(("str", m.group(2) if m.group(2) is not None else m.group(3)))
        elif m.group(4):
            tokens.append(("id", m.group(4)))
        else:
            tokens.append(("num", m.group(5)))
    tokens.append(("end", None))
    at = [0]

    def peek():
        return tokens[at[0]]

    def take(kind=None, value=None):
        tok = tokens[at[0]]
        if (kind and tok[0] != kind) or (value and tok[1] != value):
            raise ValueError(tok)
        at[0] += 1
        return tok

    def expr():
        node = conj()
        while peek() == ("op", "||"):
            take()
            node = ("or", node, conj())
        return node

    def conj():
        node = neg()
        while peek() == ("op", "&&"):
            take()
            node = ("and", node, neg())
        return node

    def neg():
        if peek() == ("op", "!"):
            take()
            return ("not", neg())
        left = primary()
        if peek()[0] == "op" and peek()[1] in ("==", "!=", "<", ">", "<=", ">="):
            op = take()[1]
            return ("cmp", op, left, primary())
        return left

    def primary():
        tok = peek()
        if tok == ("op", "("):
            take()
            node = expr()
            take("op", ")")
            return node
        if tok[0] in ("str", "num"):
            take()
            return (tok[0], tok[1])
        if tok[0] == "id" and tok[1] in ("A", "B", "AB"):
            who = take()[1]
            take("op", ".")
            name = take("id")[1]
            if peek() == ("op", "("):
                take()
                args = []
                while peek() != ("op", ")"):
                    args.append(take()[1] if peek()[0] in ("str", "num") else take("x"))
                    if peek() == ("op", ","):
                        take()
                take("op", ")")
                return ("call", who, name, tuple(args))
            return ("prop", who, name)
        raise ValueError(tok)

    try:
        node = expr()
        take("end")
        return node
    except ValueError:
        return "unknown"


def _wild(pattern, value):
    """KiCad's string ==: case-insensitive, * and ? wildcards in the literal (checked on KiCad 10.0.7)."""
    if value is None or "*" in value or "?" in value:
        return None
    rx = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(rx, value, re.IGNORECASE | re.DOTALL) is not None


def _exact(pattern, value):
    """A function argument compared with unknown case and wildcard handling: decided only when obvious."""
    if value is None or any(c in pattern + value for c in "*?"):
        return None
    if pattern == value:
        return True
    return None if pattern.casefold() == value.casefold() else False


_TYPE = {"track": "Track", "arc": "Track", "via": "Via", "pad": "Pad", "zone": "Zone", "graphic": "Graphic"}
_PAD_TYPE = {"smd": "SMD", "thru_hole": "Through-hole"}


def _property(item, name):
    """(present, value) of a property: value None = present but undetermined; absent items compare unequal."""
    kind = item["kind"]
    if kind == "wild":
        return True, None
    if kind == "noncopper":  # any item the router does not model, on a known non-copper layer
        return True, item["layer"] if name == "Layer" else None
    if name == "Type":
        return True, _TYPE.get(kind)
    if name == "NetName":
        return True, item.get("net") if kind not in ("text", "edge") else None
    if name == "Layer":
        return True, item.get("layer")
    if name == "Pad_Type":
        return (True, _PAD_TYPE.get(item.get("attribute"))) if kind == "pad" else (False, None)
    if name == "Via_Type":
        return (True, "Through" if item.get("via_type") == "through" else None) if kind == "via" else (False, None)
    return True, None


def _netclass_match(item, pattern, *, exact):
    """NetClass == / hasNetclass match the effective (composite) name or any constituent; hasExactNetclass
    only the effective name (checked on KiCad 10.0.7 with a 'Wide,Default' composite)."""
    name, parts = item.get("netclass"), item.get("constituents")
    if name is None:
        return None
    if exact:
        return _exact(pattern, name)
    found = [_wild(pattern, name)] + ([None] if parts is None else [_wild(pattern, p) for p in parts])
    return True if True in found else (None if None in found else False)


def _call(item, name, args):
    if item is None:
        return False
    if item["kind"] == "wild":
        return None
    if name in ("hasNetclass", "hasExactNetclass") and len(args) == 1:
        return _netclass_match(item, args[0], exact=name == "hasExactNetclass")
    if name == "memberOfFootprint" and len(args) == 1:
        if item.get("footprint_unknown"):
            return None
        owner = item.get("footprint")
        return False if owner is None else _exact(args[0], owner)
    if name == "isPlated" and not args:
        if item["kind"] == "pad":
            return item.get("attribute") == "thru_hole"
        return {"via": True, "track": False, "arc": False}.get(item["kind"])
    if name == "inDiffPair" and len(args) == 1:
        # KiCad couples nets named <base>+/<base>- or <base>P/<base>N; a net without such a suffix and partner
        # is in no pair. Which pair base names a pattern selects is left undetermined.
        net, nets = item.get("net"), item.get("board_nets")
        m = re.fullmatch(r"(.*)([+\-PN])", net or "")
        if net is None or nets is None:
            return None
        if not m or m.group(1) + {"+": "-", "-": "+", "P": "N", "N": "P"}[m.group(2)] not in nets:
            return False
        return None
    return None


def evaluate(node, a, b):
    """Three-valued value of a condition AST with A = a and B = b (b None: no second item)."""
    if node is None:
        return True
    if node == "unknown":
        return None
    op = node[0]
    if op == "or":
        return _or(evaluate(node[1], a, b), evaluate(node[2], a, b))
    if op == "and":
        return _and(evaluate(node[1], a, b), evaluate(node[2], a, b))
    if op == "not":
        return _not(evaluate(node[1], a, b))
    if op == "call":
        who = {"A": a, "B": b}.get(node[1], "AB")
        return None if who == "AB" else _call(who, node[2], node[3])
    if op == "cmp":
        cmp, left, right = node[1], node[2], node[3]
        if right[0] == "prop" and left[0] == "str":
            left, right = right, left
        if cmp not in ("==", "!=") or left[0] != "prop" or right[0] != "str" or left[1] not in ("A", "B"):
            return None
        item = a if left[1] == "A" else b
        if item is None:
            return False  # KiCad: a B reference without a second item compares false (== and !=)
        if left[2] == "NetClass":
            hit = _netclass_match(item, right[1], exact=False)
        else:
            present, value = _property(item, left[2])
            if not present:
                return False if cmp == "==" else None
            hit = _wild(right[1], value)
        return hit if cmp == "==" else _not(hit)
    return None  # a bare property, number or string: no boolean meaning the router can rely on


def matches(rule, a, b, layer, *, pair):
    """Whether `rule` applies to the item pair (pair) or to `a` alone, on `layer`; three-valued."""
    if rule.layer is None:
        on = True
    elif rule.layer in ("outer", "inner"):
        if not layer:
            on = None
        elif rule.layer == "outer":
            on = layer in ("F.Cu", "B.Cu")
        else:
            on = re.fullmatch(r"In[1-9][0-9]*\.Cu", layer) is not None
    elif re.fullmatch(r"(F|B|In[1-9][0-9]*)\.Cu", rule.layer or ""):
        on = (layer == rule.layer) if layer else None
    else:
        on = None
    cond = evaluate(rule.condition, a, b)
    if pair and b is not None:
        cond = _or(cond, evaluate(rule.condition, b, a))
    return _and(on, cond)


WILD = {"kind": "wild"}  # an item whose every property is undetermined: "may this rule apply at all?"


class Rules:
    """Effective rule values for the router's own copper (module docstring).

    ops: pcb_rule_ops.py's output (KiCad's board minimums, effective netclasses, own clearances on a board
    copy without custom rules, overrides, item properties); custom: parse_rules() of the board's .kicad_dru.
    Item property dicts: {"kind": pad|track|arc|via|zone|graphic|text|edge, "net", "netclass",
    "constituents", "layer" (single-layer items), "attribute" (pads), "via_type", "footprint"}.
    """

    def __init__(self, ops: dict, custom: list):
        self.ops, self.custom = ops, custom
        self.board = ops["board"]
        self.names = set(ops["netclass_names"])

    # --- item properties ---------------------------------------------------
    def netclass(self, net):
        record = self.ops["netclasses"].get(net)
        if record is None:
            return None, None
        name = record["name"]
        parts = name.split(",")
        return name, parts if all(p in self.names for p in parts) else None

    def props(self, uid, kind, net, *, layer=None):
        rec = self.ops["items"].get(uid.lower()) if uid else None
        name, parts = self.netclass(net)
        out = {"kind": kind, "net": net, "netclass": name, "constituents": parts, "layer": layer,
               "footprint": rec and rec.get("footprint"), "uid": uid, "board_nets": self.ops["netclasses"]}
        if rec:
            out["attribute"] = rec.get("attribute")
            out["via_type"] = rec.get("via_type")
            out["footprint_uuid"] = rec.get("footprint_uuid")
            out["net_tie_pad_groups"] = rec.get("net_tie_pad_groups", [])
        return out

    def new_track(self, net, layer):
        return self.props(None, "track", net, layer=layer)

    def new_via(self, net, kind):
        props = self.props(None, "via", net)
        props["via_type"] = "through" if kind == "through" else "blind_buried"
        return props

    # --- KiCad's implicit values -------------------------------------------
    def own_new(self, net, layer, *, via=False):
        return self.ops["new"][net]["via" if via else "track"][layer]

    def _own(self, item, layer):
        if item.get("uid") is None:  # another job's routed copper: a new item of its net
            return self.own_new(item["net"], layer, via=item["kind"] == "via")
        rec = self.ops["items"].get(item["uid"].lower())
        if rec is None:
            raise ContractError("/rules", f"KiCad reported no rule values for item {item['uid']}")
        return rec["own"].get(layer) if rec["connected"] else None

    def _override(self, item):
        rec = self.ops["items"].get(item["uid"].lower()) if item.get("uid") else None
        return (rec or {}).get("override") or 0  # KiCad ignores a zero override

    # --- custom rules ------------------------------------------------------
    def _last(self, kind, key, a, b, layer, *, pair, base):
        """The largest value KiCad's last matching rule of `kind` (with `key`) could give; base if none."""
        found = []
        for rule in reversed(self.custom):
            values = [v for k, v in rule.constraints if k == kind and isinstance(v, dict) and key in v]
            if not values:
                continue
            m = matches(rule, a, b, layer, pair=pair)
            if m is False:
                continue
            found.append(values[-1][key])
            if m is True:
                return found
        return found + ([base] if base is not None else [])

    def pair(self, kind, new, other, layer):
        """Required clearance (mm) of a copper/hole pair: kind clearance, hole_clearance, edge_clearance or
        hole_to_hole. KiCad takes a clearance override (pad or footprint local clearance, never below the
        board minimum) before any rule; the router also keeps the implicit and custom-rule value then, and the
        physical clearance rules always (larger values only)."""
        b = self.board
        if kind in ("clearance", "hole_clearance"):
            floor = b["min_clearance"] if kind == "clearance" else b["hole_clearance"]
            if kind == "clearance":
                own = [self._own(new, layer), self._own(other, layer) if other.get("kind") != "edge" else None]
                base = max(v for v in own if v is not None)
            else:
                base = floor
            values = self._last(kind, "min", new, other, layer, pair=True, base=base)
            values += self._last("physical_" + kind, "min", new, other, layer, pair=True, base=0.0)
            override = max(self._override(new), self._override(other))
            if override:
                values.append(max(override, floor))
            return max(values)
        base = b["edge_clearance"] if kind == "edge_clearance" else b["hole_to_hole"]
        return max(self._last(kind, "min", new, other, layer, pair=True, base=base))

    def physical(self, kind, new, other, layer):
        """physical_clearance (kind clearance) or physical_hole_clearance (kind hole_clearance) of a pair: KiCad
        checks them whatever the nets, connected copper included; 0.0 when no rule may set one."""
        return max(self._last("physical_" + kind, "min", new, other, layer, pair=True, base=0.0))

    def limits(self, kind, new, layer):
        """(floor, ceiling) of a unary constraint for a new item: track_width, connection_width,
        via_diameter, hole_size or annular_width; ceiling None when no rule may set a maximum."""
        b = self.board
        base = {"track_width": b["min_track_width"], "connection_width": b["min_connection_width"],
                "via_diameter": b["min_via_diameter"], "hole_size": b["min_through_drill"],
                "annular_width": b["min_annular_width"]}[kind]
        floor = max(self._last(kind, "min", new, None, layer, pair=False, base=base))
        ceilings = self._last(kind, "max", new, None, layer, pair=False, base=None)
        return floor, (min(ceilings) if ceilings else None)

    def refusals(self, new, layer, *, via=False):
        """Why custom rules stop the router's copper `new` (a track, or with `via` a via) on `layer`: rules it
        cannot read or does not model that may apply, and disallow rules that may forbid it."""
        out = []
        for rule in self.custom:
            for kind, values in rule.constraints:
                if kind in IGNORED:
                    continue
                pair_rule = kind in PAIR
                m = matches(rule, new, WILD if pair_rule else None, layer, pair=pair_rule)
                if m is False:
                    continue
                if rule.problems:
                    out.append(f"custom rule {rule.name!r} may apply and cannot be read: {rule.problems}")
                elif kind == "disallow":
                    hit = values & (DISALLOW_VIA | {"hole"} if via else DISALLOW_TRACK)
                    if hit:
                        out.append(f"custom rule {rule.name!r} may disallow {sorted(hit)} here")
                elif kind not in PAIR and kind not in UNARY:
                    out.append(f"custom rule {rule.name!r} constrains {kind}, which the router does not model")
        return out


# --------------------------------------------------------------------------
# obstacles from canonical geometry
# --------------------------------------------------------------------------

ROUND = 1 / math.cos(math.pi / 64)  # a 16-segment quarter circle buffer, grown to contain the true circle


@dataclass
class Copper:
    """Copper of one item on one layer: within `reach` of `core` (polygon, centreline or centre point)."""
    uid: str | None   # None: copper an earlier job routed
    net: str
    layer: str
    core: object
    reach: float
    props: dict


@dataclass
class Hole:
    """A drill: within `reach` of `core` (centre point, or a slot's centre segment), through `layers`. oblong:
    an NPTH pad drill whose sizes differ, which KiCad also checks as board edge (milling, edge_clearance)."""
    uid: str | None
    net: str
    plated: bool
    layers: tuple
    core: object
    reach: float
    props: dict
    oblong: bool = False


def _shape(polygons):
    parts = [Polygon(p["outer"], p["holes"]) for p in polygons]
    if any(not p.is_valid for p in parts):
        raise ContractError("/geometry", "invalid polygon topology; no silent geometry repair")
    return unary_union(parts) if parts else None


def _states(item, layer):
    """Every extracted copper state of a pad or via on `layer` (saved and refilled when both were taken)."""
    states = [item["copper"].get(layer)]
    by_fill = item.get("copper_by_fill") or {}
    states += [s.get(layer) for s in by_fill.values() if s is not None]
    return [_shape(s) for s in states if s]


def _arc_line(track, sagitta):
    """Polyline inscribed in an arc's centreline (vertices on it, chords within `sagitta`); the true arc lies
    within `sagitta` of it."""
    a, b, c = track["start"], track["mid"], track["end"]
    bx, by, cx, cy = b[0] - a[0], b[1] - a[1], c[0] - a[0], c[1] - a[1]
    cross = bx * cy - by * cx
    ux = ((bx * bx + by * by) * cy - (cx * cx + cy * cy) * by) / (2 * cross)
    uy = (bx * (cx * cx + cy * cy) - cx * (bx * bx + by * by)) / (2 * cross)
    radius = math.hypot(ux, uy)
    start = math.atan2(-uy, -ux)
    mid = (math.atan2(by - uy, bx - ux) - start) % math.tau
    end = (math.atan2(cy - uy, cx - ux) - start) % math.tau
    sweep = end if mid < end else end - math.tau
    step = 2 * math.acos(max(-1.0, 1 - min(sagitta, radius) / radius))
    n = max(2, math.ceil(abs(sweep) / step))
    points = [(a[0] + ux + radius * math.cos(start + k * sweep / n), a[1] + uy + radius * math.sin(start + k * sweep / n))
              for k in range(n + 1)]
    points[0], points[-1] = tuple(a), tuple(c)
    return LineString(points)


def _drill(drill):
    x, y = drill["pos"]
    w, h = drill["size"]
    if w == h:
        return Point(x, y), w / 2
    half = abs(w - h) / 2
    ends = [(-half, 0), (half, 0)] if w > h else [(0, -half), (0, half)]
    rot = math.radians(drill["rotation"])  # KiCad: positive turns counter-clockwise on screen (y down)
    c, s = math.cos(rot), math.sin(rot)
    return LineString([(x + px * c + py * s, y - px * s + py * c) for px, py in ends]), min(w, h) / 2


class Board:
    """Every obstacle of work/'s board (canonical geometry, both fill states) with its rule properties, the edge
    model beyond the outline (rules.ops["edges"]: the widest Edge.Cuts stroke and the Margin shapes) and every
    copper zone's fills."""

    def __init__(self, geometry: dict, rules: Rules):
        self.geometry, self.rules = geometry, rules
        self.layers = list(geometry["layers"])
        self.tolerance = geometry["provenance"]["tolerance"]
        tol = self.tolerance
        self.items = {i["id"].lower(): (kind, i) for kind in ("pads", "tracks", "vias", "zones", "copper_graphics")
                      for i in geometry.get(kind, [])}
        self.copper, self.holes, self.areas, self.zones = [], [], [], []
        for pad in geometry["pads"]:
            single = pad["layers"][0] if len(pad["layers"]) == 1 else None
            props = rules.props(pad["id"], "pad", pad["net"], layer=single)
            props["attribute"] = pad["kind"]
            for layer in pad["layers"]:
                shapes = _states(pad, layer)
                if shapes:
                    self.copper.append(Copper(pad["id"], pad["net"], layer, unary_union(shapes), tol, props))
            if pad["drill"] is not None:
                core, radius = _drill(pad["drill"])
                w, h = pad["drill"]["size"]
                self.holes.append(Hole(pad["id"], pad["net"], pad["plated"], tuple(self.layers), core, radius, props,
                                       oblong=pad["kind"] == "np_thru_hole" and w != h))
        sagitta = min(tol, 0.0005)
        for track in geometry["tracks"]:
            props = rules.props(track["id"], track["kind"] if track["kind"] == "arc" else "track", track["net"],
                                layer=track["layer"])
            if track["kind"] == "arc":
                core, reach = _arc_line(track, sagitta), track["width"] / 2 + sagitta
            else:
                core, reach = LineString([track["start"], track["end"]]), track["width"] / 2
            self.copper.append(Copper(track["id"], track["net"], track["layer"], core, reach, props))
        for via in geometry["vias"]:
            props = rules.props(via["id"], "via", via["net"])
            for layer in via["layers"]:  # P2's copper per layer: a padstack may be larger off its top layer
                shapes = _states(via, layer)
                if shapes:
                    self.copper.append(Copper(via["id"], via["net"], layer, unary_union(shapes), tol, props))
            self.holes.append(Hole(via["id"], via["net"], True, tuple(via["layers"]), Point(via["pos"]),
                                   via["drill"] / 2, props))
        for art in geometry.get("copper_graphics", []):
            shape = _shape(art["polygons"])
            if shape is not None:
                props = rules.props(art["id"], "graphic" if art["kind"] == "shape" else "text", art["net"],
                                    layer=art["layer"])
                self.copper.append(Copper(art["id"], art["net"], art["layer"], shape, tol, props))
        for zone in geometry["zones"]:
            outline = _shape(zone["outline"])
            if zone["rule_area"]:
                if outline is not None and (zone["rules"]["tracks"] or zone["rules"]["vias"]):
                    self.areas.append({"id": zone["id"], "layers": tuple(zone["layers"]), "shape": outline,
                                       "tracks": zone["rules"]["tracks"], "vias": zone["rules"]["vias"]})
            else:
                self.zones.append(zone)
        self.outline = _shape(geometry["outline"])
        if self.outline is None:
            raise ContractError("/geometry/outline", "the board has no outline; edge clearance cannot be kept")

        # Zone fills (both states united) count for sensitive projections only, never as clearance obstacles:
        # kai's DRC refills zones.
        self.fills = []
        for zone in self.zones:
            for layer in zone["layers"]:
                polygons = [p for state in zone["fills"].values() if state for p in state.get(layer, [])]
                if polygons:
                    self.fills.append(Copper(zone["id"], zone["net"], layer, _shape(polygons), 0.0,
                                             self.zone_props(zone)))
        # KiCad's edge clearance test also keeps copper off Margin shapes, drawn with their stroke (pcb_rule_ops).
        edges = rules.ops["edges"]
        self.edge_stroke = edges["stroke_max"]
        self.margins = []
        for margin in edges["margins"]:
            shape = _shape(margin["polygons"])
            if shape is None:
                raise ContractError("/rules/edges", f"Margin shape {margin['id']} has no area (zero stroke and no "
                                                    "fill): the router cannot keep edge clearance from it")
            self.margins.append({"kind": "margin", "id": margin["id"], "shape": shape, "props": {
                "kind": "graphic", "net": None, "netclass": None, "constituents": None, "layer": "Margin",
                "footprint": margin["footprint"], "uid": margin["id"]}})

    def zone_props(self, zone):
        single = zone["layers"][0] if len(zone["layers"]) == 1 else None
        return self.rules.props(zone["id"], "zone", zone["net"], layer=single)


# --------------------------------------------------------------------------
# one job's grid
# --------------------------------------------------------------------------

def _nm(mm) -> int:
    return round(mm * 1e6)


def kicad_mm(nm: int) -> float:
    """mm value that becomes exactly `nm` in KiCad, whether it is rounded (pcb_build) or truncated (FromMM)."""
    return (nm + (0.25 if nm >= 0 else -0.25)) / 1e6


class Grid:
    """Nodes origin + k * pitch inside the job region, in KiCad nanometres; arrays are [layer, row, column]."""

    def __init__(self, job, layers):
        self.pitch = _nm(job["grid"]["pitch"])
        self.ox, self.oy = (_nm(v) for v in job["grid"]["origin"])
        x0, y0, x1, y1 = (_nm(v) for v in job["region"])
        self.i0, self.j0 = -((self.ox - x0) // self.pitch), -((self.oy - y0) // self.pitch)
        self.i1, self.j1 = (x1 - self.ox) // self.pitch, (y1 - self.oy) // self.pitch
        self.width, self.height = self.i1 - self.i0 + 1, self.j1 - self.j0 + 1
        self.layers = list(layers)
        if self.width < 1 or self.height < 1:
            raise ContractError("/grid", "the job region holds no grid node")
        self.xs = np.array([(self.ox + (self.i0 + i) * self.pitch) / 1e6 for i in range(self.width)])
        self.ys = np.array([(self.oy + (self.j0 + j) * self.pitch) / 1e6 for j in range(self.height)])
        self.box = (self.xs[0], self.ys[0], self.xs[-1], self.ys[-1])

    @property
    def cells(self):
        return len(self.layers) * self.width * self.height

    def node(self, row, col):
        """(x_nm, y_nm) of a node."""
        return self.ox + (self.i0 + col) * self.pitch, self.oy + (self.j0 + row) * self.pitch

    def index(self, x_nm, y_nm):
        """(row, col) of an exact node, None when the point is no node of this grid."""
        dx, dy = x_nm - self.ox, y_nm - self.oy
        if dx % self.pitch or dy % self.pitch:
            return None
        col, row = dx // self.pitch - self.i0, dy // self.pitch - self.j0
        return (row, col) if 0 <= row < self.height and 0 <= col < self.width else None

    def near(self, geom, distance):
        """Boolean [row, col] mask of nodes closer than `distance` to `geom` (exact shapely distance), with the
        row/column slices it covers; None when no node can be that close."""
        x0, y0, x1, y1 = geom.bounds
        c0 = max(0, int(np.searchsorted(self.xs, x0 - distance, "left")))
        c1 = min(self.width, int(np.searchsorted(self.xs, x1 + distance, "right")))
        r0 = max(0, int(np.searchsorted(self.ys, y0 - distance, "left")))
        r1 = min(self.height, int(np.searchsorted(self.ys, y1 + distance, "right")))
        if c0 >= c1 or r0 >= r1:
            return None
        xx, yy = np.meshgrid(self.xs[c0:c1], self.ys[r0:r1])
        dist = shapely.distance(geom, shapely.points(xx, yy))
        return (slice(r0, r1), slice(c0, c1)), dist < distance

    def inside(self, geom):
        """Boolean [row, col] mask of nodes strictly inside `geom`."""
        xx, yy = np.meshgrid(self.xs, self.ys)
        return shapely.contains_xy(geom, xx, yy)


def _mark(mask, grid, geom, distance):
    hit = grid.near(geom, distance)
    if hit is not None:
        (rows, cols), near = hit
        mask[rows, cols] |= near


# Edge.Cuts shapes as KiCad's edge and physical clearance tests see them; any of them may belong to a footprint.
EDGE = {"kind": "edge", "net": None, "netclass": None, "constituents": None, "layer": "Edge.Cuts",
        "footprint": None, "footprint_unknown": True, "uid": None}
# Tech layers a via's drill pierces beyond copper (KiCad's physical clearance test): items there are not modelled.
TECH_LAYERS = {"F.Cu": ("F.Adhes", "F.Paste", "F.SilkS", "F.Mask", "F.CrtYd"),
               "B.Cu": ("B.Adhes", "B.Paste", "B.SilkS", "B.Mask", "B.CrtYd")}


class RouteDeadline(Exception):
    """The route's time budget ran out while a job's grid was built or its path checked."""
BITS_90 = 0x55  # E, N, W, S


def _bits(names):
    return sum(1 << DIRECTIONS.index(n) for n in names)


def _opposite(bits):
    return sum(1 << ((d + 4) % 8) for d in range(8) if bits >> d & 1)


def via_annulus(x, y, diameter, drill, tolerance):
    """Declared copper of a new via on each layer (P8 add_via): circles inscribed within a quarter of the
    extraction tolerance, so they match KiCad's own tessellation (inside by at most the tolerance)."""
    def ring(radius):
        n = max(16, math.ceil(math.pi / math.acos(1 - min(tolerance / 4, radius) / radius)))
        return [[round(x + radius * math.cos(math.tau * k / n), 9), round(y + radius * math.sin(math.tau * k / n), 9)]
                for k in range(n)]
    return [{"outer": ring(diameter / 2), "holes": [ring(drill / 2)]}]


@dataclass
class Routed:
    """Copper every routed job added, as obstacles for later jobs and as the delta's additions."""
    copper: list = field(default_factory=list)
    holes: list = field(default_factory=list)
    segments: list = field(default_factory=list)  # (job id, net, layer, (x_nm, y_nm), (x_nm, y_nm), width)
    vias: list = field(default_factory=list)      # (job id, net, (x_nm, y_nm), diameter, drill, layers, kind)


class Job:
    """One resolved job on its grid: obstacles, the kernel problem, path conversion and exact validation."""

    def __init__(self, spec: dict, board: Board, plan, routed: Routed, deadline: float = math.inf):
        self.spec, self.board, self.plan, self.deadline = spec, board, plan, deadline
        self.net, self.width = spec["net"], spec["width"]
        self.grid = Grid(spec, spec["layers"])
        self.diagonal = plan.style_angle != 90
        self.delta = self.grid.pitch / 1e6 / (math.sqrt(2) if self.diagonal else 2)
        removed = plan.removed
        self.copper = [c for c in board.copper if (c.uid or "").lower() not in removed] + list(routed.copper)
        self.holes = [h for h in board.holes if (h.uid or "").lower() not in removed] + list(routed.holes)
        self.via, self.via_layers, self.via_kind = spec["via"], (), None
        if self.via is not None:
            first, last = (board.layers.index(n) for n in self.via["layers"])
            self.via_layers = tuple(board.layers[first:last + 1])
            self.via_kind = "through" if self.via_layers == tuple(board.layers) else "blind_buried"
        self._cache = {}

    def tick(self):
        """Raise RouteDeadline once the route's time budget (time.monotonic() seconds) has run out."""
        if time.monotonic() > self.deadline:
            raise RouteDeadline()

    # --- obstacle distances --------------------------------------------------
    def _near_box(self, geom, distance):
        x0, y0, x1, y1 = self.grid.box
        g0, g1, g2, g3 = geom.bounds
        return not (g2 < x0 - distance or g0 > x1 + distance or g3 < y0 - distance or g1 > y1 + distance)

    def _hole_need(self, new, h, layers):
        """Required distance (mm) between the copper `new` on `layers` and the drill `h`, None when it may touch
        it: hole clearance from drills of other nets or without plating (an unplated pad's shape off its copper
        is its drill: physical clearance too; an oblong NPTH drill is board edge too: edge clearance, evaluated
        on no layer as KiCad does), a physical hole clearance from plated drills of the job's net."""
        rules = self.board.rules
        if h.net != self.net or not h.plated:
            need = max(rules.pair("hole_clearance", new, h.props, layer) for layer in layers)
            if not h.plated:
                need = max(need, *(rules.physical("clearance", new, h.props, layer) for layer in layers))
            if h.oblong:
                need = max(need, rules.pair("edge_clearance", new, h.props, None))
            return need
        need = max(rules.physical("hole_clearance", new, h.props, layer) for layer in layers)
        return need if need > 0 else None

    def track_obstacles(self, layer):
        """[(core, required distance of the track centreline)] on `layer`, plus the board edge: other nets' copper
        at clearance, the job net's own copper at physical clearance (prepare() refuses the copper a job touches
        when one may apply), drills, Margin shapes at edge clearance, rule areas and keep-outs."""
        rules, new, w = self.board.rules, self.board.rules.new_track(self.net, layer), self.width / 2
        tol = self.board.tolerance
        out = []
        for c in self.copper:
            self.tick()
            if c.layer != layer:
                continue
            if c.net != self.net:
                out.append((c.core, rules.pair("clearance", new, c.props, layer) + w + c.reach, c))
            elif (need := rules.physical("clearance", new, c.props, layer)) > 0:
                out.append((c.core, need + w + c.reach, c))
        for h in self.holes:
            self.tick()
            if layer in h.layers and (need := self._hole_need(new, h, (layer,))) is not None:
                out.append((h.core, need + w + h.reach, h))
        for margin in self.board.margins:
            out.append((margin["shape"], rules.pair("edge_clearance", new, margin["props"], None) + w + tol, margin))
        for area in self.board.areas:
            if area["tracks"] and layer in area["layers"]:
                out.append((area["shape"], w, area))
        for keepout in self.plan.keepouts(self.spec):
            if layer in keepout["layers"]:
                out.append((keepout["shape"], w, keepout))
        # Edge clearance from the outline's centreline, evaluated on no layer (KiCad: UNDEFINED_LAYER); physical
        # clearance from the stroked Edge.Cuts shapes, which pierce every copper layer.
        edge = rules.pair("edge_clearance", new, EDGE, None)
        if (physical := rules.physical("clearance", new, EDGE, layer)) > 0:
            edge = max(edge, physical + self.board.edge_stroke / 2)
        return out, edge + w + tol

    def via_obstacles(self):
        """[(core, required distance of the via centre)] over the via's whole span, plus the board edge: as
        track_obstacles() for the via's copper and its drill, hole to hole from every drill."""
        rules, net, half, drill = self.board.rules, self.net, self.via["diameter"] / 2, self.via["drill"] / 2
        new, span, tol = rules.new_via(net, self.via_kind), self.via_layers, self.board.tolerance
        out = []
        for c in self.copper:
            self.tick()
            if c.layer not in span:
                continue
            if c.net != net:
                need = max(rules.pair("clearance", new, c.props, c.layer) + half,
                           rules.pair("hole_clearance", new, c.props, c.layer) + drill)
            else:
                physical = rules.physical("clearance", new, c.props, c.layer)
                hole = rules.physical("hole_clearance", new, c.props, c.layer)
                need = max(physical + half if physical > 0 else 0, hole + drill if hole > 0 else 0)
                if not self.plan.policy["via_in_pad"] and c.props["kind"] == "pad":
                    need = max(need, half)  # no via in a pad of its own net (policy via_in_pad)
                if need <= 0:
                    continue
            out.append((c.core, need + c.reach, c))
        for h in self.holes:
            self.tick()
            need = rules.pair("hole_to_hole", new, h.props, None) + drill
            layers = [layer for layer in span if layer in h.layers]
            if layers and (copper := self._hole_need(new, h, layers)) is not None:
                need = max(need, copper + half)
            out.append((h.core, need + h.reach, h))
        for margin in self.board.margins:
            out.append((margin["shape"], rules.pair("edge_clearance", new, margin["props"], None) + half + tol,
                        margin))
        for area in self.board.areas:
            if area["vias"] and set(area["layers"]) & set(span):
                out.append((area["shape"], half, area))
        for keepout in self.plan.keepouts(self.spec):
            if keepout["vias"] and set(keepout["layers"]) & set(span):
                out.append((keepout["shape"], half, keepout))
        # The drill pierces tech layers too: physical clearances to Edge.Cuts are evaluated on no layer.
        edge = rules.pair("edge_clearance", new, EDGE, None) + half
        if (physical := rules.physical("clearance", new, EDGE, None)) > 0:
            edge = max(edge, physical + half + self.board.edge_stroke / 2)
        if (physical := rules.physical("hole_clearance", new, EDGE, None)) > 0:
            edge = max(edge, physical + drill + self.board.edge_stroke / 2)
        return out, edge + tol

    # --- sensitive groups ----------------------------------------------------
    def sensitive(self):
        """[(copper, group id, member)] near the job's grid: copper whose projection on any other copper layer
        the job's copper may not overlap with positive area, in either role of a crossing. For a group the job's
        net is in (member): every net's copper that is neither a group net nor a reference net, the no-net ""
        included; for a group the job's net is neither in nor a reference net of: the group's copper. Copper:
        pads, tracks, arcs, vias, copper graphics, zone fills (both states) and earlier jobs' copper."""
        if "sensitive" not in self._cache:
            grow = self.delta + EPS + max(self.width / 2, self.via["diameter"] / 2 if self.via else 0)
            out = []
            for group in self.plan.groups:
                nets, exempt = set(group["nets"]), set(group["nets"]) | set(group["reference_nets"])
                member = self.net in nets
                if not member and self.net in exempt:
                    continue
                for c in self.copper + self.board.fills:
                    self.tick()
                    if (c.net not in exempt if member else c.net in nets) and self._near_box(c.core, c.reach + grow):
                        out.append((c, group["id"], member))
            self._cache["sensitive"] = out
        return self._cache["sensitive"]

    @staticmethod
    def _crossing(what, c, group, member):
        if member:
            return f"{what} puts sensitive group {group!r} copper over {_name(c)} on {c.layer}"
        return f"{what} overlaps the projection of sensitive group {group!r}: {_name(c)} on {c.layer}"

    def projection(self, half, extra, layers):
        """{layer: bool [row, col]}: nodes where copper of half-width `half` centred on `layer` (grown by
        `extra`) would overlap the projection of sensitive() copper from another layer."""
        g = self.grid
        masks = {layer: np.zeros((g.height, g.width), bool) for layer in layers}
        for c, _, _ in self.sensitive():
            self.tick()
            hit = g.near(c.core, half + c.reach + EPS + extra)
            if hit is not None:
                (rows, cols), near = hit
                for layer in layers:
                    if layer != c.layer:
                        masks[layer][rows, cols] |= near
        return masks

    # --- the kernel problem ----------------------------------------------------
    def _cached(self, key, build):
        if key not in self._cache:
            obstacles, edge = build()
            grow = self.delta + EPS
            self._cache[key] = ([(c, n, s) for c, n, s in obstacles if self._near_box(c, n + grow)], edge)
        return self._cache[key]

    def tracks_on(self, layer):
        return self._cached(layer, lambda: self.track_obstacles(layer))

    def vias_at(self):
        return self._cached("via", self.via_obstacles)

    def endpoint_shape(self, end, layer):
        """Copper of an endpoint item on `layer` in every extracted state, None where a state has none: a
        track starting (ending) at a node inside it connects in either fill state."""
        kind, item = self.board.items[end["item"].lower()]
        if kind == "tracks":
            if item["layer"] != layer:
                return None
            if item["kind"] == "arc":
                sagitta = min(self.board.tolerance, 0.0005)
                return _arc_line(item, sagitta).buffer(item["width"] / 2 - sagitta - EPS)
            return LineString([item["start"], item["end"]]).buffer(item["width"] / 2 - EPS)
        states = [item["copper"]] + [s for s in (item.get("copper_by_fill") or {}).values() if s is not None]
        polygons = [s.get(layer) for s in states]
        if not all(polygons):
            return None
        shape = _shape(polygons[0])
        for other in polygons[1:]:
            shape = shape.intersection(_shape(other))
        return shape

    def problem(self):
        """(RouteProblem, None) for the kernel, or (None, reason) when the job has no free start or goal."""
        from .pcb_route_native import MAX_COST, NO_START, NONE, RouteProblem
        g, half, delta = self.grid, self.width / 2, self.delta
        L, H, W = len(g.layers), g.height, g.width
        inside = g.inside(self.board.outline)
        boundary = self.board.outline.boundary
        blocked = np.zeros((L, H, W), bool)
        for k, layer in enumerate(g.layers):
            obstacles, edge = self.tracks_on(layer)
            for core_, need, _ in obstacles:
                self.tick()
                _mark(blocked[k], g, core_, need + EPS + delta)
            blocked[k] |= ~inside
            _mark(blocked[k], g, boundary, edge + EPS + delta)
        projection = self.projection(half, delta, g.layers)
        for k, layer in enumerate(g.layers):
            blocked[k] |= projection[layer]
        # Direction masks: the run's style angle (90: orthogonal moves only) and the endpoints' exits.
        allowed = np.full((L, H, W), 0xFF if self.diagonal else BITS_90, np.uint8)
        starts = np.full((L, H, W), NO_START, np.int8)
        goals = np.zeros((L, H, W), bool)
        exits = _bits(self.spec["start"]["exit"])
        arrivals = _opposite(_bits(self.spec["goal"]["exit"]))
        for k, layer in enumerate(g.layers):
            for end, bits, target in ((self.spec["start"], exits, starts), (self.spec["goal"], arrivals, goals)):
                shape = self.endpoint_shape(end, layer)
                if shape is None or shape.is_empty:
                    continue
                cells = g.inside(shape)
                allowed[k][cells] &= np.uint8(bits)
                target[k][cells & ~blocked[k]] = NONE if target is starts else True
        self.endpoint_diagnostics = {}
        for name, target in (("start", starts != NO_START), ("goal", goals)):
            nodes, free, blockers = 0, int(target.sum()), set()
            evidence = []
            truncated = False
            for k, layer in enumerate(g.layers):
                self.tick()
                shape = self.endpoint_shape(self.spec[name], layer)
                if shape is None or shape.is_empty:
                    continue
                cells = g.inside(shape)
                nodes += int(cells.sum())
                if free:
                    continue
                for core_, need, obstacle in self.tracks_on(layer)[0]:
                    self.tick()
                    uid = getattr(obstacle, "uid", None)
                    if uid is None or any(e["item"] == uid and e["layer"] == layer for e in evidence):
                        continue
                    hit = g.near(core_, need + EPS + delta)
                    if hit is not None:
                        slices, mask = hit
                        if (cells[slices] & mask).any():
                            if len(evidence) < 32:
                                blockers.add(uid)
                                exact = g.near(core_, need + EPS)
                                required_nodes = 0
                                if exact is not None:
                                    es, em = exact
                                    required_nodes = int((cells[es] & em).sum())
                                evidence.append({
                                    "item": uid, "net": getattr(obstacle, "net", None), "layer": layer,
                                    "required_clearance_mm": need - half - obstacle.reach,
                                    "trace_half_width_mm": half, "obstacle_reach_mm": obstacle.reach,
                                    "geometry_tolerance_mm": self.board.tolerance,
                                    "numeric_epsilon_mm": EPS, "grid_guard_mm": delta,
                                    "required_model_blocked_nodes": required_nodes,
                                    "guarded_blocked_nodes": int((cells[slices] & mask).sum()),
                                    "source": "KiCad item/board clearances and applicable custom rules",
                                    "footprint": obstacle.props.get("footprint"),
                                    "footprint_uuid": obstacle.props.get("footprint_uuid"),
                                    "net_tie_pad_groups": obstacle.props.get("net_tie_pad_groups", []),
                                    "limitation": "reach includes obstacle geometry/tolerance; sampled nodes only"})
                            else:
                                truncated = True
            self.endpoint_diagnostics[name] = {
                "item": self.spec[name]["item"], "grid_nodes": nodes, "free_nodes": free,
                "cause": "available" if free else ("blocked_grid_nodes" if nodes else "no_grid_nodes"),
                "blocker_uuids": sorted(blockers), "blockers": evidence, "blockers_truncated": truncated,
                "net": self.net, "layers": list(g.layers)}
        if not (starts != NO_START).any():
            return None, "no free grid node inside the start item's copper on the job's layers"
        if not goals.any():
            return None, "no free grid node inside the goal item's copper on the job's layers"
        costs, pitch = self.spec["costs"], g.pitch / 1e6
        soft = np.zeros((L, H, W), np.int64)
        for area in costs["areas"]:
            cells = g.inside(Polygon(area["polygon"]["outer"], area["polygon"]["holes"]))
            for k, layer in enumerate(g.layers):
                if layer in area["layers"]:
                    soft[k][cells] += round(area["per_mm"] * pitch * SCALE)
        steps = []
        for layer in g.layers:
            factor = 1 + costs["layers"].get(layer, 0)
            steps.append(tuple(max(1, min(MAX_COST, round(length * SCALE * factor)))
                               for length in (pitch, pitch * math.sqrt(2))))
        bends = tuple(None if costs[key] is None else min(MAX_COST, round(costs[key] * SCALE)) for key in
                      ("bend_45", "bend_90", "bend_135"))
        via_cells, kinds = np.zeros((H, W), np.uint8), ()
        if self.via is not None:
            index = [k for k, layer in enumerate(g.layers) if layer in self.via_layers]
            cost = min(MAX_COST, round(costs["via"] * SCALE))
            kinds = tuple((a, b, cost) for i, a in enumerate(index) for b in index[i + 1:])
            refused = ~inside
            obstacles, edge = self.vias_at()
            for core_, need, _ in obstacles:
                self.tick()
                _mark(refused, g, core_, need + EPS)
            _mark(refused, g, boundary, edge + EPS)
            for mask in self.projection(self.via["diameter"] / 2, 0.0, self.via_layers).values():
                refused |= mask
            via_cells[~refused] = (1 << len(kinds)) - 1
        problem = RouteProblem(blocked=blocked, allowed=allowed, soft_cost=np.minimum(soft, MAX_COST).astype(np.uint32),
                               starts=starts, goals=goals, via_cells=via_cells, via_kinds=kinds,
                               step_costs=tuple(steps), bend_costs=bends,
                               max_vias=0 if self.via is None else self.via["max"])
        return problem, None

    # --- the returned path -----------------------------------------------------
    def convert(self, steps):
        """Octilinear segments [(layer, (x, y), (x, y))] and via positions [(x, y)] of a kernel path, in KiCad
        nanometres: straight runs merge, consecutive layer changes at one node are one via."""
        g = self.grid
        segments, vias = [], []
        anchor = prev = steps[0]
        heading = None
        for step in steps[1:]:
            if step.layer != prev.layer:
                if (step.y, step.x) != (prev.y, prev.x):
                    raise ValueError("a layer change moves to another node")
                if (anchor.y, anchor.x) != (prev.y, prev.x):
                    segments.append((g.layers[prev.layer], g.node(anchor.y, anchor.x), g.node(prev.y, prev.x)))
                if not vias or vias[-1] != g.node(prev.y, prev.x) or heading is not None:
                    vias.append(g.node(prev.y, prev.x))
                anchor, heading = step, None
            else:
                d = octilinear((prev.x, prev.y), (step.x, step.y))
                if d is None or max(abs(step.x - prev.x), abs(step.y - prev.y)) != 1:
                    raise ValueError("a move is not one step in one of the eight directions")
                if heading is not None and d != heading:
                    segments.append((g.layers[prev.layer], g.node(anchor.y, anchor.x), g.node(prev.y, prev.x)))
                    anchor = prev
                heading = d
            prev = step
        if (anchor.y, anchor.x) != (prev.y, prev.x):
            segments.append((g.layers[prev.layer], g.node(anchor.y, anchor.x), g.node(prev.y, prev.x)))
        return segments, vias

    def validate(self, segments, vias, ends):
        """Problems of the converted copper against the exact obstacles (swept track copper, via copper and
        drill over the whole span, board edge) and of its ends ((layer, (x, y)) of the path's first and last
        node) in the start and goal items' copper; [] when it may be used."""
        problems, boundary, outline = [], self.board.outline.boundary, self.board.outline
        slack = 1e-9  # float slack (1 pm), far below the 1 nm margin EPS every check adds
        for end, (layer, point), name in ((self.spec["start"], ends[0], "start"), (self.spec["goal"], ends[1], "goal")):
            shape = self.endpoint_shape(end, layer)
            if shape is None or not shape.contains(Point(point[0] / 1e6, point[1] / 1e6)):
                problems.append(f"the path's {name} is not inside the {name} item's copper")
        sensitive = self.sensitive()
        for layer, a, b in segments:
            self.tick()
            line = LineString([(a[0] / 1e6, a[1] / 1e6), (b[0] / 1e6, b[1] / 1e6)])
            obstacles, edge = self.tracks_on(layer)
            for core_, need, src in obstacles:
                self.tick()
                gap = shapely.distance(line, core_)
                if gap < need + EPS - slack:
                    problems.append(f"segment {a}-{b} on {layer} is {gap:.6f} mm from {_name(src)}, "
                                    f"needs {need + EPS:.6f}")
            if not outline.covers(line) or shapely.distance(line, boundary) < edge + EPS - slack:
                problems.append(f"segment {a}-{b} on {layer} is closer to the board edge than {edge + EPS:.6f}")
            for c, group, member in sensitive:
                self.tick()
                if c.layer != layer and shapely.distance(line, c.core) < self.width / 2 + c.reach + EPS - slack:
                    problems.append(self._crossing(f"segment {a}-{b} on {layer}", c, group, member))
        obstacles, edge = self.vias_at() if vias else ([], 0)
        for x, y in vias:
            self.tick()
            point = Point(x / 1e6, y / 1e6)
            for core_, need, src in obstacles:
                self.tick()
                gap = shapely.distance(point, core_)
                if gap < need + EPS - slack:
                    problems.append(f"via at ({x}, {y}) is {gap:.6f} mm from {_name(src)}, needs {need + EPS:.6f}")
            if not outline.covers(point) or shapely.distance(point, boundary) < edge + EPS - slack:
                problems.append(f"via at ({x}, {y}) is closer to the board edge than {edge + EPS:.6f}")
            for c, group, member in sensitive:
                self.tick()
                if (any(layer != c.layer for layer in self.via_layers)
                        and shapely.distance(point, c.core) < self.via["diameter"] / 2 + c.reach + EPS - slack):
                    problems.append(self._crossing(f"via at ({x}, {y})", c, group, member))
        if len(set(vias)) != len(vias):
            problems.append("the path places two vias at one position")
        problems += self._own_vias(sorted(set(vias)), slack)
        return problems

    def _own_vias(self, vias, slack):
        """Problems between the path's own vias: hole to hole, and the physical clearances of copper (KiCad
        checks them whatever the nets) between two of them."""
        if len(vias) < 2:
            return []
        rules, half, drill = self.board.rules, self.via["diameter"] / 2, self.via["drill"] / 2
        new = rules.new_via(self.net, self.via_kind)
        needs = [("hole to hole", rules.pair("hole_to_hole", new, new, None) + 2 * drill)]
        if (physical := rules.physical("clearance", new, new, None)) > 0:
            needs.append(("physical clearance", physical + 2 * half))
        if (physical := rules.physical("hole_clearance", new, new, None)) > 0:
            needs.append(("physical hole clearance", physical + half + drill))
        problems = []
        for i, (x0, y0) in enumerate(vias):
            for x1, y1 in vias[i + 1:]:
                self.tick()
                gap = math.dist((x0, y0), (x1, y1)) / 1e6
                problems += [f"vias at ({x0}, {y0}) and ({x1}, {y1}) are {gap:.6f} mm apart, {what} needs "
                             f"{need + EPS:.6f}" for what, need in needs if gap < need + EPS - slack]
        return problems

    def commit(self, segments, vias, routed: Routed):
        """Add validated copper to `routed`: obstacles for later jobs and the candidate's additions."""
        rules, net = self.board.rules, self.net
        for layer, a, b in segments:
            line = LineString([(a[0] / 1e6, a[1] / 1e6), (b[0] / 1e6, b[1] / 1e6)])
            routed.copper.append(Copper(None, net, layer, line, self.width / 2, rules.new_track(net, layer)))
            routed.segments.append((self.spec["id"], net, layer, a, b, _nm(self.width)))
        for x, y in vias:
            point, props = Point(x / 1e6, y / 1e6), rules.new_via(net, self.via_kind)
            for layer in self.via_layers:
                routed.copper.append(Copper(None, net, layer, point, self.via["diameter"] / 2, props))
            routed.holes.append(Hole(None, net, True, self.via_layers, point, self.via["drill"] / 2, props))
            routed.vias.append((self.spec["id"], net, (x, y), _nm(self.via["diameter"]), _nm(self.via["drill"]),
                                self.via_layers, self.via_kind))


def _name(src):
    """Short description of an obstacle for reports."""
    if isinstance(src, (Copper, Hole)):
        what = "drill" if isinstance(src, Hole) else f"{src.props['kind']} copper"
        return f"{what} {src.uid} ({src.net or 'no net'})" if src.uid else f"routed {what} ({src.net})"
    if src.get("kind") == "margin":
        return f"Margin shape {src['id']}"
    return f"keep-out {src.get('id', '')}".strip()


# --------------------------------------------------------------------------
# plan: everything bound and checked before routing
# --------------------------------------------------------------------------

@dataclass
class Plan:
    """What prepare() bound and checked; route_candidate() routes it."""
    doc: dict          # the job file as given
    resolved: dict     # its resolved, hash-bound form (kept with the candidate)
    effective: dict    # pcb_route_spec.effective_policy() of the run
    hashes: dict       # work/'s board/project/rules hashes
    geometry: dict     # work/'s canonical geometry, both fill states
    rules: Rules
    board: Board
    kernel: dict       # the registered native route kernel (core.native_kernel)
    removed: set       # lowercase UUIDs of the copper the jobs remove
    groups: list       # sensitive groups every job obeys (pcb_route_spec.sensitive_groups)
    selector: str = "work"
    source_revision: dict | None = None
    grid_effort: int = 1

    @property
    def policy(self):
        return self.effective["policy"]

    @property
    def style_angle(self):
        return self.effective["style_angle"]

    def keepouts(self, spec):
        """Policy and job keep-outs as {id, layers, vias, shape}; vias: vias are kept out too."""
        return [{"id": k.get("id", f"job {spec['id']}"), "layers": tuple(k["layers"]), "vias": k["vias"],
                 "shape": Polygon(k["polygon"]["outer"], k["polygon"]["holes"])}
                for k in self.policy["keepouts"] + spec["keepouts"]]


def load_jobs(path) -> dict:
    """A kai.route-jobs/1 file read strictly (duplicate keys and NaN/Infinity refused) and checked in form."""
    from .pcb_build import load_delta
    return validate_jobs(load_delta(path))


def _cleanup(run, folder, primary):
    """Remove a private tmp/ folder; a failure becomes a note on the active error, else raises."""
    try:
        core.remove_tree(folder, run.path)
    except Exception as exc:
        if primary is None:
            raise
        primary.add_note(f"temporary files were not removed: {folder} ({exc})")


def _rule_values(run, source_board: Path, hashes: dict, nets, layers, tolerance, folder: Path, timeout) -> dict:
    """pcb_rule_ops.py's output for a copy of the board and its project without its custom rules; Margin shapes
    polygonized at the canonical geometry's `tolerance`."""
    from .kicad_backend import get_backend
    from .pcb_build import _backend_call
    folder.mkdir()
    board = folder / source_board.name
    core.copy_file(source_board, board)
    if hashes["project"] is not None:
        core.copy_file(source_board.with_suffix(".kicad_pro"), board.with_suffix(".kicad_pro"))
    request, out = folder / "request.json", folder / "rules.json"
    core.write_json(request, {"input_hashes": {"board": hashes["board"], "project": hashes["project"]},
                              "nets": sorted(nets), "layers": list(layers), "tolerance": tolerance})
    _backend_call(lambda **kw: get_backend().eval_rules(board, request, out, **kw),
                  folder, "rules", timeout)
    return core.read_json(out)


def _whole(value, path):
    if not whole_nm(value):
        raise ContractError(path, "expected a whole number of nanometres (KiCad stores nanometres)")


def _check_rules(resolved: dict, rules: Rules, layers: list, *, grid_effort: int = 1):
    """Refuse widths and via sizes below what the board's rules require (above a rule
    maximum), custom rules the router cannot honour and grids over the kernel budget."""
    from .pcb_route_native import effort_budgets
    budget = effort_budgets(grid_effort).max_cells
    for i, job in enumerate(resolved["jobs"]):
        p, net = f"/jobs/{i}", job["net"]
        _whole(job["width"], p + "/width")
        for layer in job["layers"]:
            new = rules.new_track(net, layer)
            for kind in ("track_width", "connection_width"):
                floor, ceiling = rules.limits(kind, new, layer)
                if job["width"] < floor - 1e-9 or (ceiling is not None and job["width"] > ceiling + 1e-9):
                    raise ContractError(p + "/width", f"{kind} on {layer} must lie in [{floor}, {ceiling}] mm")
            if refused := rules.refusals(new, layer):
                raise ContractError(p + "/layers", f"on {layer}: " + "; ".join(refused))
        via = job["via"]
        if via is not None:
            _whole(via["diameter"], p + "/via/diameter")
            _whole(via["drill"], p + "/via/drill")
            first, last = (layers.index(n) for n in via["layers"])
            span = layers[first:last + 1]
            kind = "through" if span == layers else "blind_buried"
            if len([n for n in job["layers"] if n in span]) > 4:
                raise ContractError(p + "/via/layers", "at most 4 job layers in a via span (8 layer pairs)")
            new = rules.new_via(net, kind)
            for layer in span:
                for kind_, value in (("via_diameter", via["diameter"]), ("hole_size", via["drill"]),
                                     ("annular_width", (via["diameter"] - via["drill"]) / 2)):
                    floor, ceiling = rules.limits(kind_, new, layer)
                    if value < floor - 1e-9 or (ceiling is not None and value > ceiling + 1e-9):
                        raise ContractError(p + "/via", f"{kind_} on {layer} must lie in [{floor}, {ceiling}] mm")
                if refused := rules.refusals(new, layer, via=True):
                    raise ContractError(p + "/via", f"on {layer}: " + "; ".join(refused))
        grid = Grid(job, job["layers"])
        if grid.cells > budget:
            raise ContractError(p + "/grid", f"{grid.cells} grid cells, over the kernel budget of {budget}; "
                                             "use a smaller region or a coarser pitch")


def _check_physical(resolved: dict, rules: Rules, board: Board):
    """Refuse a job when a custom physical clearance rule may apply where the router cannot keep it. KiCad checks
    physical clearances whatever the nets, connected copper included (drc_test_provider_physical_clearance.cpp,
    10.0.7): the job's touching tracks and vias, the start and goal items it connects to and its net's zones,
    which refill over its copper, cannot keep one; nor can the router see the items on the tech layers a via's
    drill pierces. Own-net copper it need not touch is an obstacle at the physical clearance (Job)."""
    layers = board.layers
    for i, job in enumerate(resolved["jobs"]):
        net = job["net"]

        def refuse(where):
            raise ContractError(f"/jobs/{i}", f"a custom physical clearance rule may apply between {where}, "
                                              "which the router cannot keep")
        zones = [z for z in board.zones if z["net"] == net]
        for layer in job["layers"]:
            track = rules.new_track(net, layer)
            if rules.physical("clearance", track, track, layer) > 0:
                refuse(f"the job's own touching tracks on {layer}")
            for end, name in ((job["start"], "start"), (job["goal"], "goal")):
                for c in board.copper:
                    if ((c.uid or "").lower() == end["item"].lower() and c.layer == layer
                            and rules.physical("clearance", track, c.props, layer) > 0):
                        refuse(f"the job's copper and its {name} item {end['item']} on {layer}, which it touches")
            for z in zones:
                if layer in z["layers"] and rules.physical("clearance", track, board.zone_props(z), layer) > 0:
                    refuse(f"the job's copper and its net's zone {z['id']} on {layer}, which refills over it")
        if job["via"] is None:
            continue
        first, last = (layers.index(n) for n in job["via"]["layers"])
        span = layers[first:last + 1]
        via = rules.new_via(net, "through" if span == layers else "blind_buried")
        for kind in ("clearance", "hole_clearance"):
            for layer in span:
                if layer in job["layers"] and rules.physical(kind, via, rules.new_track(net, layer), layer) > 0:
                    refuse(f"the job's own vias and the tracks they connect on {layer}")
                for z in zones:
                    if layer in z["layers"] and rules.physical(kind, via, board.zone_props(z), layer) > 0:
                        refuse(f"the job's vias and its net's zone {z['id']} on {layer}, which refills over them")
            for tech in (t for layer in dict.fromkeys((span[0], span[-1])) for t in TECH_LAYERS.get(layer, ())):
                other = {"kind": "noncopper", "net": None, "netclass": None, "constituents": None, "layer": tech,
                         "footprint": None, "footprint_unknown": True, "uid": None}
                if rules.physical(kind, via, other, tech) > 0:
                    refuse(f"the job's vias and non-copper items on {tech}, which the router does not model")


def prepare(run, doc: dict, *, timeout: float = 600, selector: str = "work", grid_effort: int = 1) -> Plan:
    """Bind and check a job file against the run before any routing (module docstring)."""
    from .pcb_build import extract_source
    from .pcb_route_native import check_grid_effort
    from .profiles import run_profile, run_style
    grid_effort = check_grid_effort(grid_effort)
    validate_jobs(doc)
    effective = effective_policy(run_profile(run), run_style(run))
    from . import route_source
    _, board, revision = route_source.select(run, selector)
    hashes = pcb_io.input_hashes(run, board)
    for role in ("board", "project", "rules"):  # refused here already, before KiCad runs
        claim = doc["input_hashes"][role]
        if (claim.lower() if claim else None) != hashes[role]:
            raise ContractError("/input_hashes/" + role, f"stale input hash: {selector} has {hashes[role]}")
    kernel = core.native_kernel("route")
    temp = pcb_io.allocate_temp(run, "pcb-route-plan")
    primary = None
    try:
        (temp / "geometry").mkdir()
        source_board, _, geometry = extract_source(run, board, hashes, temp / "geometry", timeout, fills="both")
        for i, job in enumerate(doc["jobs"]):
            if not job["net"] or job["net"] not in geometry["nets"]:
                raise ContractError(f"/jobs/{i}/net", "unknown net (or the unconnected net)")
        ops = _rule_values(run, source_board, hashes, {job["net"] for job in doc["jobs"]}, geometry["layers"],
                           geometry["provenance"]["tolerance"], temp / "rules", timeout)
        known = {key.lower() for key in ops["items"]}
        missing = [item["id"] for kind in ("pads", "tracks", "vias", "copper_graphics", "zones")
                   for item in geometry[kind] if item["id"].lower() not in known]
        if missing:
            raise ContractError("/rules", f"KiCad reported no rule values for {len(missing)} item(s), "
                                          f"e.g. {missing[0]}")
        text = source_board.with_suffix(".kicad_dru").read_text(encoding="utf-8") if hashes["rules"] else ""
        rules = Rules(ops, parse_rules(text))
        netclasses = {net: {key: nc[key] for key in ("track_width", "via_diameter", "via_drill")}
                      for net, nc in ops["netclasses"].items()}
        resolved = resolve(doc, geometry=geometry, effective=effective, input_hashes=hashes, netclasses=netclasses)
        _check_rules(resolved, rules, geometry["layers"], grid_effort=grid_effort)
        groups = sensitive_groups(effective, resolved)
        model = Board(geometry, rules)
        _check_physical(resolved, rules, model)
    except BaseException as exc:
        primary = exc
        raise
    finally:
        _cleanup(run, temp, primary)
    removed = {uid.lower() for job in resolved["jobs"] for uid in job["remove"]}
    route_source.check(run, revision)
    return Plan(doc=doc, resolved=resolved, effective=effective, hashes=hashes, geometry=geometry, rules=rules,
                board=model, kernel=kernel, removed=removed, groups=groups, selector=selector,
                source_revision=revision, grid_effort=grid_effort)


# --------------------------------------------------------------------------
# declared-order runner and the candidate board
# --------------------------------------------------------------------------

def run_job(spec: dict, plan: Plan, routed: Routed, work: Path, deadline: float, *,
            max_expansions: int | None = None) -> dict:
    """Route one resolved job once; on success its validated copper is added to `routed`. Returns the job's
    report: status routed, or no_endpoint / the kernel's no_path, budget_exceeded, deadline, invalid_input /
    invalid_path (the path failed the exact check or the via limit), with a reason."""
    from .pcb_route_native import effort_budgets, route
    started = time.monotonic()
    job = Job(spec, plan.board, plan, routed, deadline)
    entry = {"id": spec["id"], "net": spec["net"], "cells": job.grid.cells, "pitch": spec["grid"]["pitch"]}
    budgets = effort_budgets(plan.grid_effort, cells=job.grid.cells, plane=job.grid.width * job.grid.height,
                             timeout_s=max(0.001, deadline - started), max_expansions=max_expansions)
    entry.update(input_hashes=dict(plan.hashes), endpoints={k: spec[k]["item"] for k in ("start", "goal")},
                 bounds={"region": list(spec["region"]), "layers": list(spec["layers"]),
                         "origin": list(spec["grid"]["origin"]), "width": spec["width"],
                         "via": spec["via"], "grid_effort": plan.grid_effort,
                         "max_cells": budgets.max_cells,
                         "max_queue": budgets.max_queue, "max_labels": budgets.max_labels,
                         "max_expansions": budgets.max_expansions, "max_bytes": budgets.max_bytes,
                         "max_path": budgets.max_path, "timeout_s": deadline - started})

    def done(status, **fields):
        classification = {"no_endpoint": "blocked_endpoints", "no_path": "constrained_grid_disconnection",
                          "budget_exceeded": "exhausted_limits", "deadline": "exhausted_limits",
                          "invalid_path": "invalid_result", "invalid_input": "invalid_input"}.get(status)
        preferred = plan.rules.ops["netclasses"].get(spec["net"], {}).get("track_width")
        deviation = preferred and abs(spec["width"] - preferred) > 1e-9
        if classification or deviation:
            required_limits = {
                layer: {kind: plan.rules.limits(kind, plan.rules.new_track(spec["net"], layer), layer)
                        for kind in ("track_width", "connection_width")}
                for layer in spec["layers"]}
            findings = [{
                "category": "hard_rule", "required_width_limits": required_limits,
                "source": "board minima and applicable custom min/max (not netclass defaults)",
                "evidence": "Preflight required dimension limits; not a claim of DRC failure",
                "approval_required": False,
                "options": ["Keep required limits, clearance, containment and strict DRC unchanged"]}]
            for name, end in getattr(job, "endpoint_diagnostics", {}).items():
                if end["free_nodes"]:
                    continue
                findings.append({
                    "category": "solver_model_limitation", "endpoint": name, "item": end["item"],
                    "net": spec["net"], "layers": spec["layers"], "input_hashes": dict(plan.hashes),
                    "current_settings": entry["bounds"], "pitch": entry["pitch"],
                    "evidence": end["cause"], "approval_required": True,
                    "options": ["Review a finer pitch or shifted grid origin within the cell budget",
                                "Review placement or a manual escape delta, then route --board edit:<label>"],
                    "limitations": "No impossibility or electrical safety proof; do not remove the grid guard"})
                endpoint = plan.rules.ops["items"].get(end["item"].lower(), {})
                kind, item = plan.board.items[end["item"].lower()]
                groups = endpoint.get("net_tie_pad_groups", [])
                owner = endpoint.get("footprint_uuid")
                for blocker in end["blockers"]:
                    if (groups and kind == "pads" and owner and blocker["footprint_uuid"] == owner
                            and any(item["number"] in [n.strip() for n in group.split(",")] for group in groups)):
                        findings.append({
                            "category": "solver_model_limitation", "topology": "declared_net_tie",
                            "endpoint": name, "item": end["item"], "blocker_item": blocker["item"],
                            "footprint": blocker["footprint"], "footprint_uuid": owner, "pad_groups": groups,
                            "evidence": "Endpoint belongs to an explicitly declared net-tie pad group; "
                                        "blocking artwork belongs to that footprint",
                            "limitations": "Declaration does not prove this graphic's contact topology or a safe landing",
                            "approval_required": True,
                            "options": ["Inspect terminal-local contact and make a bounded manual landing delta; "
                                        "compose via --board edit:<label> and strict acceptance; never merge nets "
                                        "or exempt all unnetted graphics"]})
            if preferred:
                findings.append({"category": "routing_preference", "endpoints": entry["endpoints"],
                                 "current_width_mm": spec["width"], "preferred_width_mm": preferred,
                                 "source": "netclass track_width", "approval_required": True,
                                 "options": ["Evaluate an explicit width within required_width_limits only after "
                                             "reviewing physical requirements; clearance and strict DRC still apply"]})
                findings.append({"category": "unknown_requirement",
                                 "evidence": "Grid geometry does not establish current, impedance or fabrication suitability",
                                 "approval_required": True,
                                 "options": ["Check documented physical requirements and critical-net approval before adoption"]})
            for finding in findings:
                finding.update(input_hashes=dict(plan.hashes), endpoints=entry["endpoints"],
                               current_settings=entry["bounds"], net=spec["net"], layers=spec["layers"])
            fields["diagnostics"] = {"classification": classification,
                                     "findings": findings,
                                     "required_width_limits": required_limits,
                                     "dimension_source": "board minima and applicable custom min/max; netclass is preference",
                                     "endpoints": getattr(job, "endpoint_diagnostics", {}),
                                     "blocker_scope": "existing copper/drills blocking actual endpoint grid nodes; "
                                                      "not a complete attribution of edge, keepout or projection masks",
                                     "scope": "this job's constrained grid, not a PCB impossibility proof"}
        return {**entry, "status": status, **fields, "elapsed_s": round(time.monotonic() - started, 3)}
    if started >= deadline:
        return done("deadline", reason="overall route deadline exhausted before this job")
    if max_expansions is not None and max_expansions <= 0:
        return done("budget_exceeded", reason="overall route expansion budget exhausted")
    try:
        problem, reason = job.problem()
    except RouteDeadline:
        return done("deadline", reason="the route's time budget ran out while this job's grid was built")
    if problem is None:
        return done("no_endpoint", reason=reason)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return done("deadline", reason="the route's time budget ran out before this job")
    result = route(problem, backend=plan.kernel, work=work,
                   budgets=replace(budgets, timeout_s=remaining))
    entry["expansions"] = result.expansions
    if result.status != "routed":
        return done(result.status, reason=(result.error or {}).get(
            "reason", "no path on this job's constrained grid under its layer, direction and physical via limits"))
    g = job.grid
    ends = tuple((g.layers[s.layer], g.node(s.y, s.x)) for s in (result.steps[0], result.steps[-1]))
    try:
        segments, vias = job.convert(result.steps)
    except ValueError as exc:
        return done("invalid_path", reason=str(exc))
    try:
        problems = job.validate(segments, vias, ends)
    except RouteDeadline:
        return done("deadline", reason="the route's time budget ran out while this job's path was checked")
    if spec["via"] is not None and len(vias) > spec["via"]["max"]:
        problems.append(f"{len(vias)} vias, more than the job's maximum {spec['via']['max']}")
    if problems:
        return done("invalid_path", reason="; ".join(problems[:5]) + (f" (+{len(problems) - 5} more)"
                                                                      if len(problems) > 5 else ""))
    job.commit(segments, vias, routed)
    length = sum(math.dist(a, b) for _, a, b in segments) / 1e6
    return done("routed", cost=result.cost, segments=len(segments), vias=len(vias), length_mm=round(length, 6))


def candidate_delta(plan: Plan, routed: Routed) -> dict:
    """kai.pcb-delta/1 of the job set: remove the permitted copper, add every routed segment and via."""
    from .pcb_contract import DELTA_SCHEMA
    tolerance = plan.geometry["provenance"]["tolerance"]
    ops = [{"op": "remove", "id": uid} for job in plan.resolved["jobs"] for uid in job["remove"]]
    for _, net, layer, a, b, width in routed.segments:
        ops.append({"op": "add_segment", "item": {
            "net": net, "layer": layer, "kind": "segment", "start": [kicad_mm(a[0]), kicad_mm(a[1])],
            "end": [kicad_mm(b[0]), kicad_mm(b[1])], "width": kicad_mm(width)}})
    for _, net, (x, y), diameter, drill, layers, kind in routed.vias:
        copper = via_annulus(x / 1e6, y / 1e6, diameter / 1e6, drill / 1e6, tolerance)
        ops.append({"op": "add_via", "item": {
            "net": net, "pos": [kicad_mm(x), kicad_mm(y)], "kind": kind, "layers": list(layers),
            "diameter": kicad_mm(diameter), "drill": kicad_mm(drill), "copper": {l: copper for l in layers}}})
    return {"schema": DELTA_SCHEMA, "input_hashes": dict(plan.hashes), "new_nets": [], "operations": ops}


def route_candidate(run, plan: Plan, out_pcb: Path, folder: Path, *, timeout: float) -> dict:
    """Run the jobs in declared order and, only when every job routed, apply exactly their copper (module
    docstring) to out_pcb. folder: the candidate's private _route/ folder. Returns the route record."""
    from .pcb_build import BuildError, apply_and_verify, check_delta, extract_source
    from .pcb_geodesic import BackendError
    started = time.monotonic()
    deadline = started + timeout
    record = {"engine_model": MODEL_VERSION, "policy_sha256": plan.resolved["policy_sha256"],
              "kernel": {key: plan.kernel[key] for key in ("build_record", "build_record_sha256")},
              "sensitive": plan.groups, "jobs": []}
    ordered = plan.resolved["schema"] == "kai.route-jobs/2"
    orders = plan.resolved["orders"] if ordered else [[j["id"] for j in plan.resolved["jobs"]]]
    jobs = {j["id"]: j for j in plan.resolved["jobs"]}
    from .pcb_route_native import effort_budgets
    expansions_left = effort_budgets(plan.grid_effort).max_expansions
    if ordered:
        record.update(attempts=[], input_hashes=dict(plan.hashes),
                      budget={"max_expansions": expansions_left, "timeout_s": timeout,
                              "grid_effort": plan.grid_effort})
    work = folder / "kernel"
    work.mkdir()
    routed, failed = Routed(), []
    try:
        for index, order in enumerate(orders):
            routed, failed = Routed(), []
            record["jobs"] = []
            if ordered:
                from . import route_source
                attempt = {"attempt": index + 1, "order": list(order), "input_hashes": dict(plan.hashes),
                           "policy_sha256": plan.resolved["policy_sha256"],
                           "removals": sorted(plan.removed), "jobs": record["jobs"], "status": "running"}
                record["attempts"].append(attempt)
                route_source.check(run, plan.source_revision)
            for job_id in order:
                if ordered:
                    attempt["active_job"] = job_id
                entry = run_job(jobs[job_id], plan, routed, work, deadline,
                                **({"max_expansions": expansions_left} if ordered else {}))
                if ordered:
                    del attempt["active_job"]
                    entry.update(attempt=index + 1, order=list(order), input_hashes=dict(plan.hashes))
                    expansions_left -= entry.get("expansions") or 0
                if failed and entry["status"] == "routed":
                    entry["tentative"] = "an earlier job failed, so its copper was no obstacle here"
                record["jobs"].append(entry)
                if entry["status"] != "routed":
                    failed.append(f"{entry['id']}: {entry['status']} ({entry['reason']})")
                    if ordered:
                        attempt["status"] = entry["status"]
                        break
            if ordered:
                if not failed:
                    attempt["status"] = "routed"
                    record["selected_order"] = list(order)
                    break
                if entry["status"] not in ("no_path", "no_endpoint"):
                    break
            else:
                break
    except BackendError as exc:
        if ordered:
            attempt.update(status="backend_fault", error=str(exc))
        return {"ok": False, "error": f"native route kernel fault: {exc}", **record,
                "seconds": round(time.monotonic() - started, 1)}
    except ContractError as exc:  # a job the checks before routing let through: reported, never routed on
        if ordered:
            attempt.update(status="integrity_or_contract_fault", error=str(exc))
        return {"ok": False, "error": f"grid routing refused a job at {exc.path}: {exc.reason}", **record,
                "seconds": round(time.monotonic() - started, 1)}
    if failed:
        return {"ok": False, "error": "incomplete job set, no candidate board: " + "; ".join(failed), **record,
                "seconds": round(time.monotonic() - started, 1)}
    delta = candidate_delta(plan, routed)
    core.write_json(folder / "delta.json", delta)
    temp = pcb_io.allocate_temp(run, "pcb-route")
    def available():
        if ordered:
            left = deadline - time.monotonic()
            if left <= 0:
                raise ContractError("/deadline", "overall route deadline exhausted before publication")
            return left
        return timeout
    try:
        from . import route_source
        route_source.check(run, plan.source_revision)
        board = pcb_io.resolve_board(run, plan.selector, expected_hashes=plan.hashes)
        source_board, source_path, before = extract_source(run, board, plan.hashes, temp, available())
        order = check_delta(delta, before, input_hashes=plan.hashes)
        out_board = temp / "output" / board.name
        _, out_hashes, payload = apply_and_verify(run, source_board, source_path, before, delta, order, out_board,
                                                  temp, available())
        removed = sorted(c["id"] for c in payload["changes"] if c["after"] is None)
        added = sorted(c["id"] for c in payload["changes"] if c["before"] is None)
        if {uid.lower() for uid in removed} != plan.removed or len(added) != len(routed.segments) + len(routed.vias):
            raise BuildError("/changes", "the board does not hold exactly the routed copper and the removals")
        route_source.check(run, plan.source_revision)
        available()
        core.copy_file(out_board, out_pcb)
        if core.sha256_file(out_pcb) != out_hashes["board"]:
            raise BuildError("/candidate", "the candidate board differs from the verified board after the copy")
        core.write_json(folder / "delta-result.json", payload)
    except ContractError as exc:
        return {"ok": False, "error": f"applying the routed copper failed at {exc.path}: {exc.reason} "
                                      f"(files kept in {temp})", **record,
                "seconds": round(time.monotonic() - started, 1)}
    warnings = []
    try:
        core.remove_tree(temp, run.path)
    except Exception as exc:  # the candidate is verified; a leftover tmp/ folder never undoes it
        warnings.append(f"temporary files were not removed ({type(exc).__name__}: {exc}); remove {temp} by hand")
    return {"ok": True, **record, "removed": removed, "added": added, "warnings": warnings,
            "seconds": round(time.monotonic() - started, 1)}
