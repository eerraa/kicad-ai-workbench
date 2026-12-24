# Project profiles

`kai init` selects the profile specified by `--profile`, otherwise the first matching `match` glob in `profiles/local/*.json` then `profiles/*.json`, falling back to `default`. It stores the merged profile in `run.json` under `profile` and combines notes in `<run>/profile-notes.md`. Reapply with `kai profile <run> [--set <name>]`.

| Key | Meaning |
|---|---|
| `extends` | Parent name. Apply the parent first, then child overrides. |
| `match` | Automatic selection globs against the project stem (e.g. `board.kicad_pro` matches as `board`). |
| `design_policy` | `provisional` or `frozen`. Follow [design policy](runs.md#design-policy) for modifications, firmware impact and contracts. |
| `context_skip_refs` | Reference regex for components omitted from individual listings in `kai context`. |
| `critical.extra` | Additional critical-net rules `[{category, net_regex, pin_regex}]`. |
| `critical.ignore_regex` | Net regex excluded from automatic critical classification. |
| `notes` | Markdown file in this folder. Read the resulting notes at run start. |
| `style` | Optional routing style. A child's value replaces the entire parent style. If absent throughout the chain, use `style` in `kai.settings.json` (machine default, same format). If neither exists, geometry is unconstrained by style. Explicit `null` disables style even with machine defaults. Neither `default` nor `keyboard` sets it. Check effective `style` and origin in `kai start` and `kai status`. |
| `style.angle` | `90` (horizontal and vertical only) or `45` (also diagonals). Default `--angle` for `kai route` and `kai optimize`, written as DSN `snap_angle`. |
| `style.fillet_radius_mm` | Optional positive default radius in millimeters for `kai fillet`. |
| `jlcpcb.rotations` | CPL rotation and XY center offsets for `kai export <run> jlcpcb`. Use `[{pattern, offset_deg, bottom_offset_deg?, bottom_mirror?, offset_x_mm?, offset_y_mm?}]` or `{pattern: offset_deg\|{...}}`. Precedence runs from CLI `--rotations` to profile to built-in table. `offset_x_mm` and `offset_y_mm` default to `0.0` in local Y-up footprint coordinates (Top `0°`, `+X` right, `+Y` up, matching Gerber/CPL and Fabrication Toolkit `Delta X/Y`). Apply footprint rotation `raw_rot` and `B.Cu` X mirroring to obtain `Mid X` and `Mid Y`. |
| `assembly` | Optional mounted envelopes, part heights and power loops for `kai pcb assembly`, terminals for `kai pcb lands`. A child's list replaces the parent's list of the same name. See [assembly envelopes](#assembly-envelopes). |
| `assembly_layout` | Optional name of the declared assembly layout, such as the switch option that is fitted. The KiCad files do not hold it, so kai only records it. `kai evidence` shows it, and [labels](release.md#evidence-view-and-labels) given under another name expire. `null` removes a parent's name. |

## Assembly envelopes

```json
"assembly": {
  "heights": [{"footprint": "Capacitor_SMD:C_0402_1005Metric", "height_mm": 0.55, "basis": "datasheet, maximum"},
              {"ref": "J2", "height_mm": 8.5, "back_height_mm": 1.9, "basis": "drawing"}],
  "plugs": [{"name": "USB-C", "ref": "J1", "side": "same", "polygon": [[-6.2, 4], [6.2, 4], [6.2, 30], [-6.2, 30]],
             "z_mm": [-1.7, 4.8], "clearance_mm": 0.5, "basis": "cable drawing"}],
  "probes": [],
  "height_limits": [{"name": "case", "side": "B", "polygon": null, "max_mm": 2.5, "basis": "case CAD"}],
  "power_loops": [{"name": "buck input", "pads": [{"ref": "C1", "pad": "1"}, {"ref": "U1", "pad": "2"},
                                                  {"ref": "U1", "pad": "3"}, {"ref": "C1", "pad": "2"}]}],
  "exposed_pads": [{"ref": "U1", "pad": "33"}],
  "terminals": [{"name": "shell tab", "ref": "J1", "pad": "MP", "side": "same",
                 "polygon": [[-4.9, 1.2], [-3.9, 1.2], [-3.9, 2.8], [-4.9, 2.8]], "basis": "connector drawing"}]
}
```

- State every list except the optional `exposed_pads` and `terminals`. An empty list says that there is none. A missing list keeps the check incomplete.
- `heights`: `height_mm` above the part's own board surface, `back_height_mm` for leads, pins and posts beyond the other surface. They stand at the drilled pads and the courtyard on that side, so a body through a cutout needs a courtyard there. `ref` wins over `footprint`. Use 0 where nothing stands, such as fiducials and bare pads. `basis` names the source of every dimension.
- `plugs` and `probes`: `polygon` is in the frame of footprint `ref` as the footprint editor shows it (mm, y down) and contains the mated body with its insertion travel. `z_mm` counts from the board surface outwards. A negative value reaches into the board, which makes the board edge an obstacle. `side` is `same` or `opposite` to the footprint. A probe also needs a pad of its footprint under it. Its optional `contacts` lists the pad numbers it must reach. Any that is not under it is a conflict.
- `height_limits`: `polygon` in board coordinates, or `null` for the whole side `F` or `B`.
- `power_loops`: at least four pads in loop order. Consecutive pads share a net (routed leg) or a component.
- `exposed_pads`: pads whose solder paste, hole gap and via filling are measured through KiCad, as `{"ref", "pad"}` or `{"uuid"}`.
- `terminals`: solder faces of part terminals for `kai pcb lands`, each on the pads numbered `pad` of footprint `ref`, or of every `footprint` of that name (`ref` wins). `polygon` and `side` are as for `plugs`, taken from the part drawing, not from the pad.
- Unknown fields and invalid values refuse the profile. Reapply the profile to a run after changing it.

## Routing style

- Straight tracks must follow multiples of `angle`. Arcs must form tangent fillets on 90° bends, spanning 90° with both endpoint tangents at multiples of `angle` and continuing tangentially into same-net, same-layer tracks. A segment ending at the center of a same-net, same-layer pad of a footprint rotated off the 45° grid may also follow the footprint angle plus a multiple of `angle`.
- `kai accept`, `kai optimize` and `kai edit --apply` block style violations in added or changed copper and report the rest as diagnostics. `kai compare` shows `style_violations` per candidate.
- To pick up profile or `kai.settings.json` style changes, reapply `kai profile <run> --set <current-profile>`. Use the last name in `profile` from `kai status`. Omitting `--set` repeats automatic selection and may change a profile originally specified with `--profile`.

## Storage and authorship

- Track only general profiles (`default`, `keyboard`). Keep product profiles containing design details and private paths under ignored `profiles/local/`. Optionally maintain them in the product repository.
- Limit `notes` to workbench policy, style, board-specific routing details and approved exceptions. Link to the product repository’s owner documents for repository paths, branches, design contracts and pin data.
- Keep run and session history in separate files such as `<profile>-history.md` outside `notes` to avoid obsolete instructions in `profile-notes.md`.
- `kai start` and `kai profile` report missing local absolute paths in `<run>/profile-notes.md` through `warnings` and stderr.
