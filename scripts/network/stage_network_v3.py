"""Spike: stage network v3 = v2 inside Bogotá + the cleaned OSM ring (2026-12-01).

    uv run python scripts/network/stage_network_v3.py [seam_name]     # default ring-thin_seam

Input: data/scratch/osm_ring/<seam_name>.parquet (scripts/network/osm_ring.py, then osm_seam.py).
1. Segments under 0.5 m collapsed (network.collapse_short), as v1 and v2 for cityseer.
2. Columns: segment_id, length_m, source (fg, mvi, mvi_cut, connector, neatnet_new from v2;
   osm; mixed = a chain of OSM and v2 lines), detail (v2) or highway (OSM), bent_m (how far
   an OSM end moved to meet v2), piece, in_main, is_loop.
3. urbano: the segment's midpoint lies in the SDP urban perimeter. This is exactly the live
   rule of `centrality --area city`, so urbano == live. The atlas colours urbano segments
   and greys the rest (Sumapaz, eastern hills, the OSM ring).
4. boundary_dist_m: in v3, the distance to the edge of the network (stitch extent united
   with Bogotá), not to the Bogotá limit as in v1/v2: the ring removes that edge effect.

Output: data/processed/network_v3.parquet (EPSG:9377) and network_v3.json.
"""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import geopandas as gpd
import numpy as np
import shapely

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from bogota_syntax.clean import label_pieces  # noqa: E402
from bogota_syntax.network import collapse_short, segment_id  # noqa: E402

D = ROOT / "data/scratch/osm_ring"
MIN_SEGMENT_M = 0.5


def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else "ring-thin_seam"
    net = gpd.read_parquet(D / f"{name}.parquet").reset_index(drop=True)
    n0 = len(net)
    net = collapse_short(net, MIN_SEGMENT_M).reset_index(drop=True)
    n_short = n0 - len(net)

    ext = ROOT / "data/interim/extent"
    stitch_ext = gpd.read_parquet(ext / "stitch_extent.parquet").geometry.union_all()
    bogota = gpd.read_parquet(
        ROOT / "data/interim/ideca_limite_bogota.parquet"
    ).geometry.union_all()
    urban = gpd.read_parquet(
        ROOT / "data/interim/sdp_perimetro_urbano.parquet"
    ).geometry.union_all()
    edge = stitch_ext.union(bogota).boundary

    seg = net
    seg["segment_id"] = segment_id(seg.geometry.values)
    dup = seg["segment_id"].duplicated()
    seg = seg[~dup].reset_index(drop=True)
    g = seg.geometry.values
    seg["length_m"] = shapely.length(g).round(2)
    s = shapely.get_coordinates(shapely.get_point(g, 0))
    e = shapely.get_coordinates(shapely.get_point(g, -1))
    seg["is_loop"] = np.all(np.abs(s - e) < 0.01, axis=1)
    seg["piece"] = label_pieces(seg)
    seg["in_main"] = seg["piece"].eq(0)
    mid = shapely.line_interpolate_point(g, 0.5, normalized=True)
    seg["urbano"] = shapely.within(mid, urban)
    seg["boundary_dist_m"] = shapely.distance(g, edge).round(1)
    seg["highway"] = seg["highway"].where(seg["source"].isin(["osm", "mixed"]))
    cols = ["segment_id", "length_m", "source", "detail", "highway", "bent_m", "piece", "in_main",
            "is_loop", "urbano", "boundary_dist_m", "geometry"]  # fmt: skip
    seg = seg[cols]
    out = ROOT / "data/processed/network_v3.parquet"
    seg.to_parquet(out)

    seam = json.loads((D / f"{name}.json").read_text())
    ring = json.loads((D / f"{name.removesuffix('_seam')}.json").read_text())
    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True
    )
    km = seg["length_m"].sum() / 1e3
    rec = {
        "version": "v3",
        "kind": "automated",
        "date": datetime.now().isoformat(timespec="seconds"),
        "git_commit": commit.stdout.strip(),
        "built_from": f"data/scratch/osm_ring/{name}.parquet",
        "pipeline": "v2 (network_v2.json) + OSM ring: scripts/network/osm_ring.py (thin mask), "
        "scripts/network/osm_seam.py (bend joins), scripts/network/stage_network_v3.py",
        "params_ring": ring["params"],
        "params_seam": seam["params"],
        "seam": {k: v for k, v in seam.items() if k not in ("params", "km_by_source")},
        "short_collapsed": int(n_short),
        "duplicate_ids_dropped": int(dup.sum()),
        "segments": len(seg),
        "segments_urbano": int(seg["urbano"].sum()),
        "km": round(float(km), 2),
        "km_urbano": round(float(seg.loc[seg["urbano"], "length_m"].sum() / 1e3), 2),
        "pieces": int(seg["piece"].nunique()),
        "main_piece_km_share": round(
            float(seg.loc[seg["in_main"], "length_m"].sum() / 1e3 / km), 4
        ),
        "km_by_source": (seg.groupby("source")["length_m"].sum() / 1e3).round(2).to_dict(),
        "boundary_dist_m": "distance to the network edge (stitch extent united with Bogotá)",
    }
    out.with_suffix(".json").write_text(json.dumps(rec, indent=2, default=str))
    print(
        json.dumps(
            {k: v for k, v in rec.items() if not k.startswith("params")}, indent=1, default=str
        )
    )


if __name__ == "__main__":
    main()
