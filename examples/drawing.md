# Create an editable 2D drawing

Run these commands from the repository root with a build that lists `--create` in `maiyulao-cad schema annotate`.

```sh
maiyulao-cad annotate --create examples/apartment.json -o apartment.dwg --json
maiyulao-cad render apartment.dwg -o plan.jpg --theme dark --max-px 1000 --max-kb 96
maiyulao-cad measure apartment.dwg --loops --layer AREA --json
```

The [apartment](apartment.json) has a 10,000 × 7,200 mm exterior outline. Its AREA layer measures 72 m² including walls. Measuring every layer would also include furniture and other closed geometry. Six linear dimensions come from the specified coordinates. They check internal consistency only. They cannot validate a real site measurement.

Use a new path ending in `.dwg` or `.dxf`. Use `--create -` to read JSON from stdin. To revise a plan, change the input and choose a new output path. For review notes on existing files use the separate `annotate <source> -o <copy> --note ...` mode.

## MCP and Python

Call `cad_annotate` with these arguments to draw a 4 × 3 m outline with a width dimension.

```json
{
  "out": "outline.dxf",
  "create": {
    "units": "mm",
    "layers": [{"name": "AREA", "color": 4}],
    "dimension_height": 120,
    "entities": [
      {"type": "rect", "layer": "AREA", "from": [0,0], "to": [4000,3000]},
      {"type": "dimension", "axis": "x", "from": [0,0], "to": [4000,0], "offset": -450}
    ]
  }
}
```

The CLI file contains just the object inside `create`. Python accepts that same object as a dictionary.

```python
import json
from pathlib import Path
from cadpeek import create_drawing

spec = json.loads(Path("examples/apartment.json").read_text(encoding="utf-8"))
print(create_drawing(spec, "apartment.dxf"))
```

## Move a single block reference

Query the source again for each revision. The snapshot identifies the document contents. The handle identifies one placement, even if several placements share a block definition. This example picks the door by its original position in the sample, then moves just that symbol by 300 mm.

```python
import json
from pathlib import Path
from cadpeek import block_instances, edit_drawing

source = Path("apartment.dwg")
query = block_instances(source, layout="Model", auto_rotate=False)
door, = [i for i in query["instances"] if i["raw_block_name"] == "Door900"
         and (i["x"], i["y"]) == (3900, 180)]
spec = {
    "snapshot_version": query["snapshot_version"],
    "operations": [{"op": "move_insert", "handle_hex": door["handle_hex"],
                    "block": door["raw_block_name"], "delta": [300, 0]}],
}
Path("moves.json").write_text(json.dumps(spec), encoding="utf-8")
print(edit_drawing(source, spec, "moved.dwg"))
```

The CLI accepts the same specification as a file or via `--edit -` on stdin.

```sh
maiyulao-cad query apartment.dwg --instances --layout Model --no-rotate --json
maiyulao-cad annotate apartment.dwg --edit moves.json -o moved-cli.dwg --json
maiyulao-cad render moved-cli.dwg --bbox 3310,-250,5710,1310 -o door.jpg --max-px 800
```

For MCP, call `cad_query` with `file`, `instances: true` and `layout: "Model"`. Pass the specification as the inline `edit` argument of `cad_annotate` with `file` and a fresh `out` of the same format. See `schema annotate` for `edit_schema`.

Use 1–1,024 distinct top-level Model INSERT handles per request. Supply a nonzero world XY displacement in drawing units. Disable automatic UCS rotation when deriving a displacement from query coordinates. Nested, dynamic, array, attributed, linked, tilted and locked targets are unsupported, as are drawings with external references. A stale snapshot or a failed operation stops the batch before publication. Re-query after an input change.

Check `changes` and `readback_verified`, then inspect the rendered result. The writer checks selected native properties after reopening the file. This check cannot certify every third-party CAD property or design constraint. The example deliberately leaves the wall opening in place. With `associations_updated: false`, the moved door no longer fits that opening. Review the surrounding geometry before using the result.

## Geometry

Set `units` to `mm`, `cm`, `m`, `in` or `ft`. Points use Model XY coordinates in those units. Angles run counterclockwise from positive X in degrees. The optional `layer` defaults to `0`. Declare other layers with a unique name and an AutoCAD color index from 1 to 255.

| type | Required fields | Details |
| --- | --- | --- |
| line | from, to | Distinct endpoints |
| rect | from, to | Opposite corners of an axis-aligned closed polyline |
| polyline | points | Set `closed: true` for a loop and omit the repeated last point |
| circle | center, radius | Positive radius |
| arc | center, radius, start_deg, end_deg | Counterclockwise sweep, less than a full turn |
| text | at, value, height | Single line, optional rotation_deg |
| insert | at, block | Optional rotation_deg and positive uniform scale |
| dimension | from, to, axis, offset | For x, dimension line y = from.y + offset. For y, line x = from.x + offset |

Define reusable blocks in `blocks` with `name` and a nonempty `entities` list relative to [0,0]. Put inserts and dimensions directly in the top-level `entities`. Dimensions are editable linear entities with cached display geometry. They have no associative constraint to other entities. Set `dimension_height` in drawing units to control the label size.

The CLI accepts up to 16 MiB of JSON. A plan may contain up to 50,000 input entities including definitions, 1,024 layers, 1,024 blocks and 1,024 dimensions. Repeated inserts count toward the expansion limit. Creation checks the saved file before publishing it. `readback_verified` reports that check. Inspect and render the file to verify the intended geometry and label placement.
