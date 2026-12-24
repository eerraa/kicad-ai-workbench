"""Routed copper paths from chosen pads: first contact, trunk, vias, detour, stubs, before/after (diagnostic).

Public API:
  path(geometry, spec, *, fills, base=None, out_dir=None, budgets=Budgets())
      -> P1 result envelope, schema_version kai.pcb-path-result/1
  Board(geometry, fills, clock, budgets).leg(source, target) -> one pad-to-pad leg, for other diagnostics; geometry
      is a pcb_query.load() result with COPPER_KINDS, source and target are pad UUIDs of one net

Spec kai.pcb-path/1: {"schema", "sources": [selector], "targets": "other_components" | [selector],
"groups": [{"name", "sources": [selector]}] (optional; group sources are measured too)}. A selector is
{"ref", "pad"} or {"uuid"}; several pads sharing a reference and number are accepted only as one land, i.e. when
their copper touches. Listed targets apply to the sources on their net.

Length convention (CONVENTION, repeated in every result): pad position to pad position along track centrelines.
length_mm is centreline length; each track's stored length is the authority and a part of a track counts by its
parameter fraction, so the parts of a net add up to its stored track total. travel_mm is the straight distance
between a centreline and the position of the pad or via it enters, between touching pads and vias, and across
off-centre joints (off_centre_mm, the part between tracks whose centrelines do not meet). total_mm is their sum and
is what the shortest path minimizes; a layer change adds a transition and no length.

Graph per net, from the pieces and the contact distance of pcb_connectivity: tracks join where their centrelines
meet (stored geometry, exact arcs) or come within the tolerance; tracks whose strokes merely touch are joined at
their nearest points unless the copper already links those points within the two track widths (a rounded corner is
no shortcut). Zone fills and copper graphics have no centreline: they end a path, never carry a length. The
graph's components must equal pcb_connectivity's; a difference makes the result incomplete.

Per source: every target is "routed" (measured), "area" (joined only through zone or graphic copper: no length;
area_entry is the nearest point where tracks reach such copper) or "unreached". first_contact is the routed target
with the smallest (total, transitions, UUID). trunk is the path to the first branch, the last point every path from
the source to every routed target passes (null for fewer than two targets). loops counts the closed loops of the
source's track, pad and via copper (holes of the merged copper per layer plus cycles through barrels); alternatives
is true when that copper has loops or meets area copper, i.e. the shortest path is not the only one. stubs are dead ends
without a pad or area copper, left out when their ends lie inside other copper. Pads of the source's own component
are listed apart and are never a first contact unless named as targets.

With base, source pads are matched by UUID and three paths are given: the base's first contact, the new one, and
the new path to the base's first-contact pad, with the movement of the pads between the boards. A listed target
the base does not have on the source's net is "absent" there.

summary.board gives the track length and via count of the whole board, for the base and the difference too.
out_dir receives highlight.json (and base-highlight.json): the first-contact paths, labelled with net and pads, for
pcb_render's highlight.
Nothing here sets a gate, verdict, ranking or release status.
"""
from __future__ import annotations

from collections import defaultdict
import heapq
import math
from pathlib import Path

import shapely
from shapely.geometry import Point, Polygon
from shapely.ops import nearest_points
from shapely.strtree import STRtree

from .pcb_connectivity import _Find, _analyse, _pieces
from .pcb_contract import ContractError, _list, _object, _text, _uuid
from .pcb_diff import _arc
from .pcb_query import (COPPER_KINDS, FILL_STATES, Budgets, Incomplete, centreline, check_budgets, execute, load,
                        polygons, quad_segs, resolve)
from .pcb_render import write_highlight


SCHEMA = "kai.pcb-path/1"
VERSION = "kai.pcb-path-result/1"
CONVENTION = ("pad position to pad position along track centrelines (length_mm, stored track lengths); straight copper "
              "travel inside pads and vias and across off-centre joints is separate (travel_mm); total_mm is their "
              "sum; layer changes add no length")
EPS = 1e-6  # mm: the stored coordinate grid; closer points are one point
AREAS = ("zones", "copper_graphics")
WINDOW_MARGIN = 1.0  # mm around the drawn paths in data.window


# --- exact centreline geometry ---

def _at(track, t):
    """Point at parameter fraction t of a track, stored endpoints exact."""
    if t in (0.0, 1.0):
        return tuple(track["end" if t else "start"])
    (sx, sy), (ex, ey) = track["start"], track["end"]
    if track["kind"] == "segment":
        return sx + t * (ex - sx), sy + t * (ey - sy)
    (cx, cy), radius, sweep = _arc(track)
    angle = math.atan2(sy - cy, sx - cx) + t * sweep
    return cx + radius * math.cos(angle), cy + radius * math.sin(angle)


def _project(track, p):
    """(parameter fraction, distance) of the centreline point nearest to p."""
    (sx, sy), (ex, ey) = track["start"], track["end"]
    if track["kind"] == "segment":
        dx, dy = ex - sx, ey - sy
        t = ((p[0] - sx) * dx + (p[1] - sy) * dy) / (dx * dx + dy * dy)
    else:
        (cx, cy), _, sweep = _arc(track)
        turn = math.atan2(p[1] - cy, p[0] - cx) - math.atan2(sy - cy, sx - cx)
        t = (turn if sweep > 0 else -turn) % math.tau / abs(sweep)
        if t > 1:
            t = float(math.dist(p, track["end"]) < math.dist(p, track["start"]))
    t = max(0.0, min(1.0, t))
    if t * track["length"] <= EPS or (1 - t) * track["length"] <= EPS:
        t = float(t > 0.5)
    return t, math.dist(p, _at(track, t))


def _crossings(a, b):
    """Points where the carriers (lines or circles) of two centrelines meet; parallel and concentric ones: none."""
    if a["kind"] == "arc" and b["kind"] == "segment":
        a, b = b, a
    if a["kind"] == "segment":
        (px, py), (dx, dy) = a["start"], (a["end"][0] - a["start"][0], a["end"][1] - a["start"][1])
        if b["kind"] == "segment":
            (qx, qy), (ex, ey) = b["start"], (b["end"][0] - b["start"][0], b["end"][1] - b["start"][1])
            cross = dx * ey - dy * ex
            roots = [((qx - px) * ey - (qy - py) * ex) / cross] if cross else []
        else:
            (cx, cy), radius, _ = _arc(b)
            square = dx * dx + dy * dy
            foot = ((cx - px) * dx + (cy - py) * dy) / square
            rest = radius * radius - math.dist((px + foot * dx, py + foot * dy), (cx, cy)) ** 2
            half = math.sqrt(rest / square) if rest >= 0 else None
            roots = [] if half is None else [foot - half, foot + half]
        return [(px + s * dx, py + s * dy) for s in roots]
    (ax, ay), ra, _ = _arc(a)
    (bx, by), rb, _ = _arc(b)
    gap = math.hypot(bx - ax, by - ay)
    if gap <= EPS or gap > ra + rb or gap < abs(ra - rb):
        return []
    ux, uy = (bx - ax) / gap, (by - ay) / gap
    along = (gap * gap + ra * ra - rb * rb) / (2 * gap)
    off = math.sqrt(max(0.0, ra * ra - along * along))
    return [(ax + along * ux - s * off * uy, ay + along * uy + s * off * ux) for s in (1, -1)]


def _points(track, t0, t1, tolerance):
    """Polyline of the part t0..t1 (either direction) of a centreline, chords within the tolerance."""
    steps = 1
    if track["kind"] == "arc":
        _, radius, sweep = _arc(track)
        steps = math.ceil(abs(sweep * (t1 - t0)) / (math.pi / 2) * quad_segs(radius, tolerance)) or 1
    return [_at(track, t0 + (t1 - t0) * i / steps if i < steps else t1) for i in range(steps + 1)]


def _outer(poly):
    return Polygon(poly.exterior)


# --- the graph of one net ---

class _Net:
    """Weighted centreline graph of one net. Nodes are integers: track marks, and one node per touching group of a
    pad's or via's pieces on a layer; `same` contracts nodes at one point. Edges: (a, b, cost, transitions, step)."""

    def __init__(self, board, name):
        self.board, self.clock, self.name = board, board.clock, name
        self.tolerance, self.order = board.tolerance, board.order
        self.same, self.copper, self.full = _Find(), _Find(), _Find()
        self.where, self.owner = [], {}                      # node -> (position, layer); land node -> (kind, id)
        self.marks = defaultdict(dict)                       # track -> {parameter: node}
        self.edges, self.adjacent, self.pads = [], defaultdict(list), defaultdict(set)
        self.areas = []                                      # (node, area (kind, id, layer))
        self.inside = defaultdict(set)                       # track end or land node -> items whose copper holds it
        self._loops, self._stubs = {}, {}
        pieces = self.pieces = _pieces(board.sides, {name}, self.tolerance, board.budgets, True)
        self.tracks = {node[1]: item for node, kind, item, *_ in pieces if kind == "tracks"}
        self._build(pieces)
        self._verify(pieces)
        tracks = self.tracks.values()
        self.totals = {"track_length_mm": math.fsum(t["length"] for t in tracks), "tracks": len(self.tracks),
                       "arcs": sum(t["kind"] == "arc" for t in tracks),
                       "vias": len({node[1] for node, kind, *_ in pieces if kind == "vias"})}

    def _node(self, position, layer):
        self.where.append((tuple(position), layer))
        return self.same.root(len(self.where) - 1)

    def _mark(self, uid, t):
        marks = self.marks[uid]
        if t not in marks:
            marks[t] = self._node(_at(self.tracks[uid], t), self.tracks[uid]["layer"])
        return marks[t]

    def _contacts(self, pieces):
        join = 2 * self.tolerance
        for layer in self.order:
            index = [i for i, p in enumerate(pieces) if p[3] == layer]
            geoms = [pieces[i][4] for i in index]
            tree = STRtree(geoms)
            for a, geom in enumerate(geoms):
                near = tree.query(geom, predicate="dwithin", distance=join)
                self.clock.charge_pairs(len(near))
                yield from ((index[a], index[b]) for b in sorted(near.tolist()) if a < b)

    def _build(self, pieces):
        self.piece_node, barrels = [], defaultdict(dict)     # piece_node: the node of each piece
        for node, kind, item, layer, _, _, barrel in pieces:
            if kind == "tracks":
                n = self._mark(node[1], 0.0)
                self._mark(node[1], 1.0)
            elif kind in AREAS:
                n = self._node((math.nan, math.nan), layer)
            else:
                n = self._node(item["pos"], layer)
                self.owner[n] = (kind, item["id"].lower())
                if barrel:
                    barrels[self.owner[n]][layer] = n
            self.piece_node.append(n)
        land_track, land_land, track_track, area_any = set(), set(), [], []
        contacts = list(self._contacts(pieces))
        for i, j in contacts:  # the touching pieces of one item on a layer are one land
            a, b = self.piece_node[i], self.piece_node[j]
            if a in self.owner and self.owner.get(a) == self.owner.get(b):
                self.same.join(a, b)
        shapes = defaultdict(list)
        for i, piece in enumerate(pieces):
            if self.piece_node[i] in self.owner:
                shapes[self.same.root(self.piece_node[i])].append(_outer(piece[4]))
        shapes = {n: shapely.union_all(polys) for n, polys in shapes.items()}
        for i, j in contacts:
            kinds = pieces[i][1], pieces[j][1]
            a, b = (self.same.root(self.piece_node[k]) for k in (i, j))
            if kinds[0] in AREAS or kinds[1] in AREAS:
                area_any.append((i, j) if kinds[0] in AREAS else (j, i))
            elif kinds == ("tracks", "tracks"):
                track_track.append((pieces[i][0][1], pieces[j][0][1]))
            elif "tracks" in kinds:
                land_track.add((b, pieces[i][0][1]) if kinds[0] == "tracks" else (a, pieces[j][0][1]))
            elif a != b:
                land_land.add((min(a, b), max(a, b)))
        lines, links, loose = {}, [], []
        for uid, track in self.tracks.items():
            lines[uid] = centreline(track, self.tolerance, self.board.budgets)
        for land, uid in sorted(land_track):
            self.clock.check()
            links.append(self._enter(land, uid, lines[uid], shapes[land]))
        for a, b in sorted(land_land):
            links.append((a, b, {"kind": "travel", "in": self.owner[a], "to_item": self.owner[b]}))
        for a, b in track_track:
            self.clock.check()
            self._meet(a, b, lines, links, loose)
        area_links = []
        for i, j in area_any:
            self.clock.check()
            area_links += [(i, n) for n in self._area_nodes(pieces[i], j, lines)]
        for a, b, step in links:
            self._link(a, b, step)
        for uid, marks in self.marks.items():
            track = self.tracks[uid]
            for (t0, a), (t1, b) in zip(sorted(marks.items()), sorted(marks.items())[1:]):
                length = (t1 - t0) * track["length"]
                if length <= EPS:
                    self.same.join(a, b)
                self.edges.append((a, b, length, 0, {"kind": "track", "id": uid, "t": (t0, t1)}))
        for (kind, uid), layers in barrels.items():
            nodes = sorted(layers.items(), key=lambda e: self.order.index(e[0]))
            for k, (upper, a) in enumerate(nodes):
                for lower, b in nodes[k + 1:]:
                    self.edges.append((a, b, 0.0, 1, {"kind": "transition", "by": (kind, uid),
                                                      "layers": (upper, lower)}))
        self._index()
        accepted = [(a, b) for a, b, limit in loose
                    if self.same.root(b) not in self._search([a], limit)[0]]
        for a, b in accepted:  # judged against the centreline graph alone, so their order does not matter
            self._link(a, b, {"kind": "off_centre"})
        self._index()
        for a, b, *_ in self.edges:
            self.copper.join(self.same.root(a), self.same.root(b))
            self.full.join(self.same.root(a), self.same.root(b))
        for n, owner in self.owner.items():
            if owner[0] == "pads":
                self.pads[owner[1]].add(self.same.root(n))
        for i, n in area_links:
            self.full.join(self.same.root(self.piece_node[i]), self.same.root(n))
            if not math.isnan(self.where[n][0][0]):
                _, kind, item, layer, *_ = pieces[i]
                self.areas.append((self.same.root(n), {"kind": kind, "id": item["id"], "layer": layer}))

    def _enter(self, land, uid, line, shape):
        """Link of a track to a pad or via: from its centreline point nearest to the position, inside the copper."""
        track, centre, join = self.tracks[uid], self.where[land][0], 2 * self.tolerance
        t, away = _project(track, centre)
        if away <= track["width"] / 2:
            self.inside[land].add(("tracks", uid))
        if shape.distance(Point(_at(track, t))) > join:
            inside = line.intersection(shape)
            q = (nearest_points(line, shape) if inside.is_empty else nearest_points(inside, Point(centre)))[0]
            t, _ = _project(track, q.coords[0])
        for end in (0.0, 1.0):
            if shape.distance(Point(_at(track, end))) <= join:
                self.inside[self.marks[uid][end]].add(self.owner[land])
        return land, self._mark(uid, t), {"kind": "travel", "in": self.owner[land]}

    def _meet(self, a, b, lines, links, loose):
        """Joints of two touching tracks: where the centrelines meet, else the candidates of a stroke contact."""
        ta, tb = self.tracks[a], self.tracks[b]
        reach, close, near = (ta["width"] + tb["width"]) / 2 + 2 * self.tolerance, [], []
        for uid, other, flip in ((a, b, False), (b, a, True)):
            for end in (0.0, 1.0):
                t, d = _project(self.tracks[other], _at(self.tracks[uid], end))
                if d <= self.tracks[other]["width"] / 2:
                    self.inside[self.marks[uid][end]].add(("tracks", other))
                if d <= reach:
                    (close if d <= self.tolerance else near).append((t, end) if flip else (end, t))
        for p in _crossings(ta, tb):
            (t, d), (u, e) = _project(ta, p), _project(tb, p)
            if max(d, e) <= EPS:
                close.append((t, u))
        for t, u in close:
            links.append((self._mark(a, t), self._mark(b, u), {"kind": "off_centre"}))
        if close:
            return
        if not near:
            p, _ = nearest_points(lines[a], lines[b])
            t, _ = _project(ta, p.coords[0])
            near = [(t, _project(tb, _at(ta, t))[0])]
        # A turn of up to 180 degrees is at most pi/2 times its chord, and the chord at most `reach`.
        loose += [(self._mark(a, t), self._mark(b, u), ta["width"] + tb["width"]) for t, u in near]

    def _area_nodes(self, area, j, lines):
        """Nodes where a piece meets area copper: a land, another area, or the ends of a track's parts inside it."""
        if self.pieces[j][1] != "tracks":
            return [self.piece_node[j]]
        uid = self.pieces[j][0][1]
        inside = lines[uid].intersection(area[4])
        parts = [g for g in getattr(inside, "geoms", [inside]) if not g.is_empty]
        points = [p.coords[k] for p in parts for k in (0, -1)] or [nearest_points(lines[uid], area[4])[0].coords[0]]
        return [self._mark(uid, _project(self.tracks[uid], p)[0]) for p in points]

    def _link(self, a, b, step):
        gap = math.dist(self.where[a][0], self.where[b][0])
        if gap <= EPS:
            self.same.join(a, b)
        else:
            self.edges.append((a, b, gap, 0, step))

    def _index(self):
        self.adjacent.clear()
        for k, (a, b, cost, hops, _) in enumerate(self.edges):
            a, b = self.same.root(a), self.same.root(b)
            if a != b:
                self.adjacent[a].append((b, cost, hops, k))
                self.adjacent[b].append((a, cost, hops, k))

    def _verify(self, pieces):
        """The graph must split the net exactly as pcb_connectivity does; no shorter answer otherwise."""
        components, _ = _analyse(pieces, self.tolerance, self.clock, self.board.refs, self.order)
        roots = defaultdict(set)
        for piece, node in zip(pieces, self.piece_node):
            roots[piece[0]].add(self.full.root(self.same.root(node)))
        sets = [set().union(*(roots[n] for n in c["_nodes"])) for c in components]
        if any(len(s) != 1 for s in sets) or len(set().union(*sets)) != len(sets):
            raise Incomplete(f"/nets/{self.name}", "the path graph and pcb connectivity disagree on the components")

    # --- searches ---

    def _search(self, starts, limit=math.inf):
        """({node: (total, transitions)}, {node: (previous node, edge)}) of the shortest paths from the starts."""
        best, previous, heap = {}, {}, [(0.0, 0, n, None) for n in {self.same.root(n) for n in starts}]
        heapq.heapify(heap)
        while heap:
            cost, hops, node, via = heapq.heappop(heap)
            if node in best:
                continue
            best[node], previous[node] = (cost, hops), via
            for other, extra, more, k in self.adjacent[node]:
                if other not in best and cost + extra <= limit:
                    heapq.heappush(heap, (cost + extra, hops + more, other, (node, k)))
            if len(best) % 256 == 0:
                self.clock.check()
        return best, previous

    def _route(self, previous, node):
        """Steps (edge, forward) from the search's start to a node."""
        out = []
        while previous[node] is not None:
            node, k = previous[node]
            out.append((self.edges[k], self.same.root(self.edges[k][0]) == node))
        return out[::-1]

    def _describe(self, route):
        """Lengths, transitions, steps and the drawn polyline of a route."""
        steps, line = [], []
        for (a, b, cost, _, step), forward in route:
            a, b = (a, b) if forward else (b, a)
            entry = {"kind": step["kind"]}
            if step["kind"] == "track":
                t0, t1 = step["t"] if forward else step["t"][::-1]
                points = _points(self.tracks[step["id"]], t0, t1, self.tolerance)
                entry.update(id=self.tracks[step["id"]]["id"], layer=self.where[a][1])
                if steps and steps[-1].get("id") == entry["id"] and steps[-1]["to"] == list(points[0]):
                    steps[-1].update(to=list(points[-1]), length_mm=steps[-1]["length_mm"] + cost)
                    line += points[1:]
                    continue
            elif step["kind"] == "transition":
                upper, lower = step["layers"] if forward else step["layers"][::-1]
                steps.append({"kind": "transition", "by": self._item(step["by"]), "from": upper, "to": lower})
                continue
            else:
                points = [self.where[a][0], self.where[b][0]]
                entry["layer"] = self.where[a][1]
                if "in" in step:
                    entry["in"] = [self._item(step[key]) for key in ("in", "to_item") if key in step]
            entry.update({"from": list(points[0]), "to": list(points[-1]), "length_mm": cost})
            steps.append(entry)
            line += points if not line or line[-1] != points[0] else points[1:]
        sums = {kind: math.fsum(s["length_mm"] for s in steps if s["kind"] == kind)
                for kind in ("track", "travel", "off_centre")}
        travel = sums["travel"] + sums["off_centre"]
        transitions = [s for s in steps if s["kind"] == "transition"]
        return {"length_mm": sums["track"], "travel_mm": travel, "off_centre_mm": sums["off_centre"],
                "total_mm": sums["track"] + travel, "transitions": len(transitions),
                "vias": sum(s["by"]["kind"] == "vias" for s in transitions), "steps": steps,
                "polyline": [list(p) for p in line]}

    def _item(self, key):
        return {"kind": key[0], "id": self.board.sides[key[0]][key[1]][0]["id"]}

    def _branch(self, starts, targets):
        """Last node on every path from the starts to every target; None when that is the source itself."""
        order, seen, stack = [], {-1}, [(-1, iter(sorted(starts)))]
        while stack:  # post-order of a depth-first walk below a virtual root (-1) joining the starts
            node, todo = stack[-1]
            step = next((n for n in todo if n not in seen), None)
            if step is None:
                order.append(stack.pop()[0])
            else:
                seen.add(step)
                stack.append((step, iter([n for n, *_ in self.adjacent[step]])))
        rank = {n: i for i, n in enumerate(order)}
        parent, changed = {-1: -1}, True
        while changed:  # Cooper, Harvey, Kennedy: iterate immediate dominators to their fixed point
            changed = False
            self.clock.check()
            for node in order[-2::-1]:
                known = [n for n, *_ in self.adjacent[node] if n in parent] + ([-1] if node in starts else [])
                new = known[0]
                for other in known[1:]:
                    while new != other:
                        while rank[new] < rank[other]:
                            new = parent[new]
                        while rank[other] < rank[new]:
                            other = parent[other]
                if parent.get(node) != new:
                    parent[node], changed = new, True
        common = None
        for target in targets:
            chain = [target]
            while chain[-1] != -1:
                chain.append(parent[chain[-1]])
            passed = set(chain)
            common = chain if common is None else [n for n in common if n in passed]
        return None if common[0] == -1 else common[0]

    def loops(self, root):
        """Closed loops of the track, pad and via copper of one graph component."""
        if root not in self._loops:
            layers, barrels = defaultdict(list), defaultdict(list)
            for (node, kind, _, layer, geom, _, barrel), n in zip(self.pieces, self.piece_node):
                if kind not in AREAS and self.copper.root(self.same.root(n)) == root:
                    layers[layer].append(_outer(geom).buffer(self.tolerance))  # closes the contact distance
                    if barrel:
                        barrels[layer].append((node, layers[layer][-1]))
            count, find, vertices = 0, _Find(), {node for found in barrels.values() for node, _ in found}
            for layer, shapes in layers.items():
                self.clock.check()
                merged = shapely.union_all(shapes)
                polys = list(getattr(merged, "geoms", [merged]))
                vertices.update(("copper", layer, i) for i in range(len(polys)))
                count += sum(len(p.interiors) for p in polys)
                tree = STRtree(polys)
                for node, shape in barrels[layer]:
                    for i in tree.query(shape, predicate="intersects").tolist():
                        count += 1
                        find.join(node, ("copper", layer, i))
            self._loops[root] = count - len(vertices) + len({find.root(v) for v in vertices})
        return self._loops[root]

    def stubs(self, root):
        """Dead ends of one graph component that hold no pad and meet no area copper, trimmed repeatedly."""
        if root in self._stubs:
            return self._stubs[root]
        whole = _Find()  # a via or pad is one place across its layers
        for a, b, _, _, step in self.edges:
            if step["kind"] == "transition":
                whole.join(self.same.root(a), self.same.root(b))

        def place(node):
            return whole.root(self.same.root(node))
        links, fixed = defaultdict(lambda: defaultdict(list)), {place(n) for n, _ in self.areas}
        fixed.update(place(n) for nodes in self.pads.values() for n in nodes)
        for k, (a, b, *_) in enumerate(self.edges):
            a, b = place(a), place(b)
            if a != b and self.copper.root(self.same.root(self.edges[k][0])) == root:
                links[a][b].append(k)
                links[b][a].append(k)
        holders = defaultdict(set)  # items whose copper holds a place's track end or via centre; vias at a place
        for n, items in self.inside.items():
            holders[place(n)] |= items
        vias = defaultdict(set)
        for n, (kind, uid) in self.owner.items():
            if kind == "vias":
                vias[place(n)].add(uid)
        ends = {n for n in links if len(links[n]) == 1 and n not in fixed}
        removed, groups, todo = {}, _Find(), sorted(ends)  # removed: node -> (neighbour, edges between them)
        while todo:
            node = todo.pop()
            removed[node], = links.pop(node).items()
            other = removed[node][0]
            del links[other][node]
            if len(links[other]) == 1 and other not in fixed:
                todo.append(other)
        for node, (other, _) in removed.items():
            if other in removed:
                groups.join(node, other)
        members = defaultdict(list)
        for node in removed:
            members[groups.root(node)].append(node)
        out = []
        for nodes in members.values():
            edges = [self.edges[k] for n in nodes for k in removed[n][1]]
            tracks = {e[4]["id"] for e in edges if e[4]["kind"] == "track"}
            inside = {("tracks", t) for t in tracks} | {("vias", v) for n in nodes for v in vias[n]}
            tips = [n for n in nodes if n in ends]
            if all(holders[n] - inside for n in tips):
                continue
            anchor, = (removed[n][0] for n in nodes if removed[n][0] not in removed)
            out.append({"length_mm": math.fsum(e[2] for e in edges if e[4]["kind"] == "track"),
                        "from": list(self.where[anchor][0]), "ends": sorted(list(self.where[n][0]) for n in tips),
                        "layers": [l for l in self.order if l in {self.tracks[t]["layer"] for t in tracks}],
                        "tracks": sorted(self.tracks[t]["id"] for t in tracks),
                        "vias": sorted(self._item(key)["id"] for key in inside if key[0] == "vias")})
        self._stubs[root] = sorted(out, key=lambda s: (-s["length_mm"], s["from"]))
        return self._stubs[root]

    # --- measurements ---

    def measure(self, sources, targets):
        """Paths from one land (pad UUIDs) to each target pad UUID of the same net."""
        starts = sorted({n for uid in sources for n in self.pads.get(uid, ())})
        if not starts:
            raise ContractError("/sources", f"pad {sources[0]} has no copper in the selected fill state")
        best, previous = self._search(starts)
        root, whole = self.copper.root(starts[0]), {self.full.root(n) for n in starts}
        roots = {self.copper.root(n) for n in starts}
        rows, routed = [], {}
        for uid in targets:
            nodes = sorted((round(best[n][0], 9), best[n][1], n) for n in self.pads.get(uid, ()) if n in best)
            row = {"pad": self.board.pad(uid)}
            if nodes:
                routed[uid] = nodes[0][2]
                found = self._describe(self._route(previous, routed[uid]))
                start = found["polyline"][0] if found["polyline"] else row["pad"]["pos"]
                straight = math.dist(start, row["pad"]["pos"])
                row.update(status="routed", straight_mm=straight,
                           detour=found["total_mm"] / straight if straight > EPS else None, **found)
            else:
                area = any(self.full.root(n) in whole for n in self.pads.get(uid, ()))
                row.update(status="area" if area else "unreached", total_mm=None,
                           reason="carried by zone or graphic copper" if area else "no copper connection")
            rows.append(row)
        rows.sort(key=lambda r: (r["total_mm"] is None, round(r["total_mm"] or 0, 9), r.get("transitions", 0),
                                 r["pad"]["id"].lower()))
        trunk = None
        if len(routed) > 1:
            node = self._branch(starts, list(routed.values()))
            trunk = self._describe(self._route(previous, starts[0] if node is None else node))
            position, layer = self.where[starts[0] if node is None else node]
            trunk = {k: trunk[k] for k in ("length_mm", "travel_mm", "total_mm", "transitions", "vias")}
            trunk["branch"] = {"pos": list(position), "layer": layer}
        entries = sorted((best[n], sorted(area.items()), n) for n, area in self.areas if n in best)
        entry = None
        if entries:
            (_, _), area, node = entries[0]
            found = self._describe(self._route(previous, node))
            entry = {**dict(area), "pos": list(self.where[node][0]),
                     **{k: found[k] for k in ("length_mm", "travel_mm", "total_mm", "transitions", "vias")}}
        loops = sum(self.loops(r) for r in roots)
        return {"targets": rows, "trunk": trunk, "loops": loops, "alternatives": bool(loops or entries),
                "area_entry": entry, "stubs": [s for r in sorted(roots) for s in self.stubs(r)]}


# --- boards, selectors and the command ---

class Board:
    """Path measurements on one loaded geometry; the graph of a net is built on first use."""

    def __init__(self, geometry, fills, clock, budgets):
        self.sides, self.clock, self.budgets = resolve(geometry, fills, "geometry"), clock, budgets
        self.tolerance, self.order = geometry["provenance"]["tolerance"], geometry["layers"]
        self.refs = {fp["id"].lower(): fp["ref"] for fp in geometry["footprints"]}
        self._nets = {}

    def net(self, name):
        if name not in self._nets:
            self.clock.check()
            self._nets[name] = _Net(self, name)
        return self._nets[name]

    def item(self, uid):
        found = self.sides["pads"].get(uid.lower())
        if found is None:
            raise ContractError("/pad", f"{uid} is no copper pad of the geometry")
        return found[0]

    def pad(self, uid):
        item = self.item(uid)
        return {"id": item["id"], "ref": self.refs.get(item["footprint"].lower()), "number": item["number"],
                "net": item["net"], "pos": item["pos"], "layers": item["layers"]}

    def leg(self, source, target):
        """One routed leg between two pads (UUIDs) of a net: a target row of the result (status "routed" with
        length_mm, travel_mm, total_mm, transitions, steps and polyline, or "area"/"unreached" without a length)
        plus loops and alternatives."""
        net = self.item(source)["net"]
        if self.item(target)["net"] != net:
            raise ContractError("/pad", "a leg joins two pads of one net")
        found = self.net(net).measure([source.lower()], [target.lower()])
        return {**found["targets"][0], "loops": found["loops"], "alternatives": found["alternatives"]}

    def select(self, selector, path):
        """UUIDs of the one land a selector names."""
        if "uuid" in selector:
            uids = [selector["uuid"].lower()]
            if uids[0] not in self.sides["pads"]:
                raise ContractError(path, "UUID does not identify an extracted copper pad")
            return tuple(uids)
        uids = sorted(uid for uid, (item, _) in self.sides["pads"].items() if item["number"] == selector["pad"]
                      and self.refs.get(item["footprint"].lower()) == selector["ref"])
        if not uids:
            raise ContractError(path, f"no copper pad {selector['ref']}.{selector['pad']}")
        joined, copper = _Find(), {u: self.sides["pads"][u][1] for u in uids}
        for i, a in enumerate(uids):
            for b in uids[i + 1:]:
                shapes = [[shapely.union_all(polygons(copper[u][l])) for u in (a, b)]
                          for l in copper[a] if copper[a][l] and copper[b].get(l)]
                if self.item(a)["net"] == self.item(b)["net"] and any(
                        p.distance(q) <= 2 * self.tolerance for p, q in shapes):
                    joined.join(a, b)
        if len({joined.root(u) for u in uids}) != 1:
            raise ContractError(path, f"{selector['ref']}.{selector['pad']} names {len(uids)} pads that do not form "
                                      "one land; select a UUID")
        return tuple(uids)


def check_selectors(value, path):
    """Structural check of a nonempty list of pad selectors."""
    if not _list(value, path):
        raise ContractError(path, "expected at least one pad")
    for i, selector in enumerate(value):
        where = f"{path}/{i}"
        if isinstance(selector, dict) and "uuid" in selector:
            _object(selector, where, ("uuid",))
            _uuid(selector["uuid"], where + "/uuid")
        else:
            _object(selector, where, ("ref", "pad"))
            for key in ("ref", "pad"):
                _text(selector[key], f"{where}/{key}")


def validate_spec(spec):
    """Structural check of a kai.pcb-path/1 specification (module docstring)."""
    _object(spec, "/spec", ("schema", "targets"), ("sources", "groups"))
    if spec["schema"] != SCHEMA:
        raise ContractError("/spec/schema", f"expected {SCHEMA}")
    if "sources" not in spec and not spec.get("groups"):
        raise ContractError("/spec/sources", "expected sources or groups")
    if "sources" in spec:
        check_selectors(spec["sources"], "/spec/sources")
    if spec["targets"] != "other_components":
        check_selectors(spec["targets"], "/spec/targets")
    names = set()
    for i, group in enumerate(_list(spec.get("groups", []), "/spec/groups")):
        _object(group, f"/spec/groups/{i}", ("name", "sources"))
        _text(group["name"], f"/spec/groups/{i}/name")
        if group["name"] in names:
            raise ContractError(f"/spec/groups/{i}/name", "duplicate group name")
        names.add(group["name"])
        check_selectors(group["sources"], f"/spec/groups/{i}/sources")
    return spec


SUMS = ("length_mm", "travel_mm", "total_mm", "transitions", "vias")


def _measure(board, source, listed):
    """Result entry of one source land on one board; listed is None (other components) or target UUIDs."""
    net = board.item(source[0])["net"]
    footprints = {board.item(uid)["footprint"].lower() for uid in source}
    own, other = [], []
    for uid, (item, _) in sorted(board.sides["pads"].items()):
        if item["net"] == net and uid not in source:
            (own if item["footprint"].lower() in footprints else other).append(uid)
    targets = other if listed is None else [uid for uid in own + other if uid in listed]
    found = board.net(net).measure(source, targets)
    first = next((row for row in found["targets"] if row["status"] == "routed"), None)
    found["targets"] = [{k: v for k, v in row.items() if k not in ("steps", "polyline")} for row in found["targets"]]
    return {"source": [board.pad(uid) for uid in source], "net": net, "first_contact": first, **found,
            "same_component_pads": [board.pad(uid) for uid in own if uid not in targets]}


def _moved(a, b):
    """Displacement of a pad between two boards."""
    return {"dx_mm": b["pos"][0] - a["pos"][0], "dy_mm": b["pos"][1] - a["pos"][1],
            "distance_mm": math.dist(a["pos"], b["pos"])}


def _compare(old, new, entry, source, listed):
    """Base side of one source: its first contact there, and the new path to that same pad."""
    present = [uid for uid in source if uid in old.sides["pads"]]
    if len(present) != len(source) or len({old.item(uid)["net"] for uid in present}) != 1:
        return {"status": "source_absent", "reason": "the base board does not have this source land"}
    base = _measure(old, source, listed)
    if listed is not None:
        shown = {row["pad"]["id"].lower() for row in base["targets"]}
        base["targets"] += [{"pad": row["pad"], "status": "absent", "total_mm": None,
                             "reason": "the base board has no such pad on the source's net"}
                            for row in entry["targets"] if row["pad"]["id"].lower() not in shown]
    out = {"status": "measured", "net": base["net"], "source": base["source"],
           "source_moved": _moved(base["source"][0], entry["source"][0]),
           **{k: base[k] for k in ("first_contact", "trunk", "loops", "alternatives", "area_entry", "stubs")},
           "targets": base["targets"], "same_contact": None, "contact_moved": None, "first_contact_changed": None}
    if base["first_contact"] is not None:
        contact = base["first_contact"]["pad"]["id"].lower()
        now = entry["first_contact"]
        out["first_contact_changed"] = now is None or now["pad"]["id"].lower() != contact
        if contact not in new.sides["pads"] or new.item(contact)["net"] != entry["net"]:
            out["same_contact"] = {"status": "absent", "reason": "the new board has no such pad on the source's net"}
        else:
            out["same_contact"] = new.net(entry["net"]).measure(source, [contact])["targets"][0]
            out["contact_moved"] = _moved(base["first_contact"]["pad"], new.pad(contact))
    return out


def _total(rows):
    """Sums over sources; null unless every source has a routed path."""
    routed = [r for r in rows if r is not None and r["status"] == "routed"]
    return {"sources": len(rows), "routed": len(routed),
            **{k: (math.fsum(r[k] for r in routed) if len(routed) == len(rows) else None) for k in SUMS[:3]},
            **{k: (sum(r[k] for r in routed) if len(routed) == len(rows) else None) for k in SUMS[3:]}}


def _board_total(geometry):
    return {"track_length_mm": math.fsum(t["length"] for t in geometry["tracks"]), "vias": len(geometry["vias"])}


def _highlight(entries):
    paths = [e["first_contact"] for e in entries]
    ids = {p["pad"]["id"] for p in paths}
    ids.update(step["by"]["id"] for p in paths for step in p["steps"] if step["kind"] == "transition")
    drawn = [(e, p["pad"], p["polyline"]) for e, p in zip(entries, paths) if len(p["polyline"]) > 1]
    return {"ids": sorted(ids), "polylines": [line for _, _, line in drawn],
            "labels": [f"{e['net']} {e['source'][0]['ref']}.{e['source'][0]['number']} to {pad['ref']}.{pad['number']}"
                       for e, pad, _ in drawn]}


def path(geometry, spec, *, fills, base=None, out_dir=None, budgets=Budgets()) -> dict:
    """Measure the paths a specification asks for, optionally against a base board (module docstring)."""
    if fills not in FILL_STATES:
        raise ContractError("/parameters/fills", "expected 'saved' or 'refilled'")
    validate_spec(spec)
    if out_dir is not None and not Path(out_dir).is_dir():
        raise ContractError("/parameters/out_dir", "expected an existing folder")
    parameters = {"fills": fills, "spec": spec, "base": base is not None, "budgets": check_budgets(budgets)}

    def compute(clock, hashes, warnings):
        g = load(geometry, "geometry", COPPER_KINDS, hashes, budgets)
        before = None if base is None else load(base, "base", COPPER_KINDS, hashes, budgets)
        for role, side in (("geometry", g), ("base", before)):
            if side is not None and side["provenance"]["simulated_removals"]:
                warnings.append(f"{role} is counterfactual (simulated removals)")
        if before is not None:
            for a, b, key in ((g["provenance"], before["provenance"], "tolerance"),
                              (g["provenance"], before["provenance"], "kicad_version"), (g, before, "frame")):
                if a[key] != b[key]:
                    raise ContractError("/base/" + key, f"the boards differ in {key}; not comparable on equal terms")
        new = Board(g, fills, clock, budgets)
        old = None if before is None else Board(before, fills, clock, budgets)
        groups = {None: [new.select(s, f"/spec/sources/{i}") for i, s in enumerate(spec.get("sources", []))]}
        for i, group in enumerate(spec.get("groups", [])):
            groups[group["name"]] = [new.select(s, f"/spec/groups/{i}/sources/{k}")
                                     for k, s in enumerate(group["sources"])]
        for name, lands in groups.items():
            if len({uid for land in lands for uid in land}) != sum(map(len, lands)):
                raise ContractError("/spec/sources" if name is None else "/spec/groups", "a source is listed twice")
        sources = list(dict.fromkeys(land for lands in groups.values() for land in lands))
        listed = None
        if spec["targets"] != "other_components":
            nets, listed = {new.item(land[0])["net"] for land in sources}, set()
            for i, selector in enumerate(spec["targets"]):
                land = new.select(selector, f"/spec/targets/{i}")
                if new.item(land[0])["net"] not in nets:
                    raise ContractError(f"/spec/targets/{i}", "the target is on no source's net")
                listed.update(land)
        entries = {}
        for land in sources:
            clock.check()
            entry = entries[land] = _measure(new, land, listed)
            if old is not None:
                entry["base"] = _compare(old, new, entry, land, listed)

        def sums(lands):
            rows = [entries[land] for land in lands]
            out = {"first_contact": _total([r["first_contact"] for r in rows])}
            if old is not None:
                out["base_first_contact"] = _total([r["base"].get("first_contact") for r in rows])
                out["same_contact"] = _total([r["base"].get("same_contact") for r in rows])
            return out
        nets = sorted({e["net"] for e in entries.values()})
        data = {"convention": CONVENTION, "tolerance": new.tolerance, "fills": fills,
                "sources": list(entries.values()),
                "groups": [{"name": name, **sums(lands)} for name, lands in groups.items() if name is not None],
                "nets": {n: new.net(n).totals for n in nets}}
        drawn = [[e for e in entries.values() if e["first_contact"]]]
        if old is not None:
            measured = [e["base"] for e in entries.values() if e["base"]["status"] == "measured"]
            data["base_nets"] = {n: old.net(n).totals for n in sorted({b["net"] for b in measured})}
            drawn.append([b for b in measured if b["first_contact"]])
        points = [p for paths in drawn for e in paths for p in e["first_contact"]["polyline"]]
        data["window"] = None if not points else [
            min(x for x, _ in points) - WINDOW_MARGIN, min(y for _, y in points) - WINDOW_MARGIN,
            max(x for x, _ in points) + WINDOW_MARGIN, max(y for _, y in points) + WINDOW_MARGIN]
        totals = {"geometry": _board_total(g)}
        if before is not None:
            totals["base"] = _board_total(before)
            totals["difference"] = {k: v - totals["base"][k] for k, v in totals["geometry"].items()}
        data["summary"] = {"convention": CONVENTION, "sources": len(entries), **sums(sources), "board": totals,
                           "window": data["window"],
                           "unreached": sum(r["status"] == "unreached" for e in entries.values() for r in e["targets"]),
                           "area": sum(r["status"] == "area" for e in entries.values() for r in e["targets"]),
                           "with_alternatives": sum(e["alternatives"] for e in entries.values())}
        if out_dir is not None:
            data["files"] = []
            for name, paths in zip(("highlight.json", "base-highlight.json"), drawn):
                data["files"].append(write_highlight(out_dir, _highlight(paths), name))
        return data
    return execute(VERSION, __file__, parameters, budgets, compute)
