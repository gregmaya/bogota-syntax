# Network v2 and v3 pipeline

The scripts that built network v2 (2026-11-26) and v3 (2026-12-01), kept as they ran.
ADR-0014 records the method and the choices. They began as sandbox spikes, which is why each
docstring says "Spike". Outputs go to `data/scratch/` and, at the staging step,
`data/processed/network_vN.{parquet,json}`. Each JSON records parameters, git commit and counts.

Run from the repository root, in this order.

## v2: IDECA Malla Vial background joined to the cleaned SDP foreground

Needs `data/processed/foreground.parquet` (`bogota-syntax foreground`), the UAECD lots
(`data/scratch/blocks_lotdistrit0_2026-10.parquet`) and the reviewed quadrants snapshot
(`data/scratch/networks/quadrants_2026-11-26.parquet`). Steps B-F are drawn in
`background_pipeline.md`.

```bash
uv run python scripts/network/background_pre.py bg-v4-city city      # B-D: classify, connect
uv run python scripts/network/background_v2fg.py bg-v4-city bg-v4-city  # E-F: blocks, neatnet, fg restored
uv run python scripts/network/stage_network_v2.py bg-v4-city          # -> network_v2
```

`background_classify.py`, `background_connect.py`, `background_assemble.py`, `background_neat.py`
and `background_quadrant_neat.py` are modules the three steps import.

## v3: v2 plus an OSM ring to the urban perimeter + 10 km

Needs network v2, `data/interim/osm_vias.parquet` and the stitch extent (`bogota-syntax extent`).

```bash
uv run python scripts/network/osm_ring.py thin              # clean the OSM ring (thin-face mask)
uv run python scripts/network/osm_seam.py ring-thin         # bend OSM ends onto v2, merge, drop OSM islands
uv run python scripts/network/stage_network_v3.py           # -> network_v3, with urbano and boundary_dist_m
uv run bogota-syntax centrality --area city --network v3   # -> centrality_city_v3 (~15 min)
uv run bogota-syntax publish                                # -> data/processed/etapas/
```
