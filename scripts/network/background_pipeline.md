# Background + foreground pipeline (spike, 2026-11-26)

Status: **city** = has run city-wide; **test** = 8 test quadrants only; **proposed** = not built.
Changes agreed on 2026-11-26: `both_ends_same_polygon` is no longer a class (those segments are
`both_ends_inside`, connected); steps F and G are merged so there is one drop and one snap.

```mermaid
flowchart TD
    subgraph A["A. Inputs"]
        A1[("Raw IDECA MVI")]
        A2[("POT arterial polygons")]
        A3[("Cleaned foreground")]
        A4[("UAECD lots 2026-10")]
    end

    subgraph B["B. Classify background · city"]
        B1["Polygons: fill holes, grow 1 m, merge.<br/>Keep polygons with ≥ 10 m of foreground, and every interchange"]
        B2["Raw MVI to intersection-to-intersection segments"]
        B3{"Class of each segment"}
    end

    subgraph C["C. Connect to the foreground · city"]
        C1["Cut candidates where they enter the merged polygon (mvi_cut)"]
        C2["Each inside end, first rule that applies:<br/>touches → to_junction → paired → extend (ANCHO, 20-200 m) → fallback (≤ 200 m) → none"]
        C3["Connectors that cross: stop at the crossing, move it onto the foreground"]
    end

    subgraph D["D. Pre-neatnet network · city (bg-v4-city_pre)"]
        D1["Foreground + outside/through MVI + mvi_cut + connectors"]
        D2["Node, merge into segments, dedupe (< 5 cm, same ends ≤ 0.5 m)"]
        D3[("bg-v4-city_pre.parquet")]
    end

    subgraph E["E. Private blocks · city"]
        E1["Lots LOTDISTRIT = 0, merged by MANZCODIGO, shrunk 1 m"]
    end

    subgraph F["F. Clean with neatnet, foreground restored · city (bg-v4-city)"]
        F1["Mark attachment nodes: background ends on the foreground"]
        F2["neatnet: mask = blocks only, artifact_threshold 7.489, consolidation 10 m"]
        F3["Drop foreground stand-ins, any tag:<br/>tagged fg, or ≥ 80% within 12 m of the foreground"]
        F4["Cut what is left within 2 m of the foreground; drop pieces < 5 m"]
        F5["Put the original foreground back"]
        F6["ONE snap: every junction that lost a line, and every cut end:<br/>marked node ≤ 25 m → nearest foreground point ≤ 25 m → flagged failed"]
        F6b["Streets that now cross the restored foreground (not in pre): split there, overshoot dropped"]
        F7["Node; merge chains over the whole network (fg + bg chain = mixed); slivers < 1 m towards the fg end; dedupe"]
        F8["Flag for review: ghosts 50-80% within 12 m, crossings with no junction, failed snaps"]
    end

    OUT[("Network version + metrics")]

    A1 --> B2
    A2 --> B1
    A3 --> B1
    B1 --> B3
    B2 --> B3
    B3 -- "inside" --> X1["Removed"]
    B3 -- "outside, through" --> D1
    B3 -- "one_end_inside, both_ends_inside" --> C1
    C1 --> C2 --> C3 --> D1
    A3 --> D1
    D1 --> D2 --> D3
    A4 --> E1
    D3 --> F1 --> F2
    E1 --> F2
    F2 --> F3 --> F4 --> F5 --> F6 --> F6b --> F7 --> F8 --> OUT
    A3 --> F5
    F1 -. "marked nodes" .-> F6
```

Notes

- The POT polygons steer only classification and connection (B, C); since v2 they are not in
  neatnet's mask.
- Dropped versions: v0 (neatnet's automatic threshold), v1 (polygons in the mask), v3 (polygons
  minus strips), "fg wins", neatnet per quadrant.
- Scripts: `background_classify.py` (B), `background_connect.py` (C), `background_assemble.py`
  `prepare` (D), `background_pre.py` (B to D, saved), `v2fg_test.py` (F, test version), `background_v2fg.py` (F, city).
