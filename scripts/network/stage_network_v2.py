"""Spike: stage network v2 from the automated run bg-v4-city (scripts/network/background_pipeline.md).

    uv run python scripts/network/stage_network_v2.py [run_name]      # default bg-v4-city

Versions (agreed 2026-11-26): whole numbers are automated runs, decimals are manual edits on
top (v2.1, v2.2 ...). v1 is data/processed/network.parquet (MVI only, ADR-0010), untouched.

Steps on data/scratch/networks/<run_name>.parquet:
1. Node every point where a background line crosses the foreground away from a line end
   (the `crossing_no_junction` flags): both lines are split there (decision 2026-11-26:
   all of them, bridges included, until the manual pass says otherwise).
2. Segments under 0.5 m collapsed (network.collapse_short), as v1 does for cityseer.
3. The columns v1 has that centrality and the atlas use: segment_id (network.segment_id),
   length_m, is_loop, piece, in_main (network.label_pieces), boundary_dist_m (distance to
   the Bogotá limit, edge effect, ADR-0010); plus source, detail, neatnet_status, qid.

Output: data/processed/network_v2.parquet (EPSG:9377) and network_v2.json (inputs,
parameters of the run, counts).
"""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
import shapely.ops

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "src"))
import background_v2fg as F  # noqa: E402

from bogota_syntax.clean import label_pieces  # noqa: E402
from bogota_syntax.network import collapse_short, segment_id  # noqa: E402

D = ROOT / "data/scratch/networks"
MIN_SEGMENT_M = 0.5


def node_at(net: gpd.GeoDataFrame, pts: np.ndarray) -> tuple[gpd.GeoDataFrame, int]:
    """Split every line that passes through one of `pts` (1 cm) at those points."""
    g = net.geometry.values
    li, pi = shapely.STRtree(pts).query(g, predicate="dwithin", distance=0.01)
    rows, split = [], np.unique(li)
    for i in split:
        mp = shapely.multipoints(pts[pi[li == i]])
        parts = shapely.get_parts(
            np.array(shapely.ops.split(shapely.snap(g[i], mp, 0.01), mp).geoms)
        )
        for part in parts[shapely.length(parts) > 0]:
            rows.append({**net.iloc[i].drop("geometry").to_dict(), "geometry": part})
    out = pd.concat([net.drop(index=net.index[split]), gpd.GeoDataFrame(rows, geometry="geometry", crs=net.crs)],
                    ignore_index=True)  # fmt: skip
    return gpd.GeoDataFrame(out, geometry="geometry", crs=net.crs), len(split)


def main() -> None:
    run = sys.argv[1] if len(sys.argv) > 1 else "bg-v4-city"
    net = gpd.read_parquet(D / f"{run}.parquet").reset_index(drop=True)
    cross = F.crossings(net)
    net, n_split = node_at(net, cross)
    left = F.crossings(net)

    boundary = gpd.read_parquet(
        ROOT / "data/interim/ideca_limite_bogota.parquet"
    ).geometry.union_all()
    # As v1 (network.finish, ADR-0009): cityseer drops segments under 0.5 m when it builds
    # its graph, so they are collapsed here and the two stay identical.
    n0 = len(net)
    net = collapse_short(net, MIN_SEGMENT_M)
    n_short = n0 - len(net)
    seg = net.rename(columns={"_status": "neatnet_status"}).reset_index(drop=True)
    seg["segment_id"] = segment_id(seg.geometry.values)
    dup = seg["segment_id"].duplicated()
    seg = seg[~dup].reset_index(drop=True)
    seg["length_m"] = seg.length.round(2)
    s = shapely.get_coordinates(shapely.get_point(seg.geometry.values, 0))
    e = shapely.get_coordinates(shapely.get_point(seg.geometry.values, -1))
    seg["is_loop"] = np.all(np.abs(s - e) < 0.01, axis=1)
    seg["piece"] = label_pieces(seg)
    seg["in_main"] = seg["piece"].eq(0)
    seg["boundary_dist_m"] = shapely.distance(seg.geometry.values, boundary.boundary).round(1)
    cols = ["segment_id", "length_m", "source", "detail", "neatnet_status", "piece", "in_main", "is_loop",
            "boundary_dist_m", "qid", "geometry"]  # fmt: skip
    seg = seg[cols]
    out = ROOT / "data/processed/network_v2.parquet"
    seg.to_parquet(out)

    run_rec = json.loads((D / f"{run}.json").read_text())
    pre_rec = json.loads((D / f"{run_rec['pre']}_pre.json").read_text())
    commit = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True
    )
    rec = {
        "version": "v2",
        "kind": "automated",
        "date": datetime.now().isoformat(timespec="seconds"),
        "git_commit": commit.stdout.strip(),
        "built_from": f"data/scratch/networks/{run}.parquet",
        "pipeline": "scripts/network/background_pipeline.md (B-F), then crossings noded",
        "params_pre": pre_rec["params"],
        "params_clean": run_rec["params"],
        "crossings_noded": int(len(cross)),
        "lines_split": int(n_split),
        "crossings_left": int(len(left)),
        "short_collapsed": int(n_short),
        "duplicate_ids_dropped": int(dup.sum()),
        "segments": len(seg),
        "km": round(float(seg["length_m"].sum() / 1e3), 2),
        "pieces": int(seg["piece"].nunique()),
        "main_piece_km_share": round(
            float(seg.loc[seg["in_main"], "length_m"].sum() / seg["length_m"].sum()), 4
        ),
        "dead_ends": F.dead_ends(seg),
        "km_by_source": (seg.groupby("source")["length_m"].sum() / 1e3).round(2).to_dict(),
    }
    out.with_suffix(".json").write_text(json.dumps(rec, indent=2, default=str))
    print(
        json.dumps(
            {k: v for k, v in rec.items() if not k.startswith("params")}, indent=1, default=str
        )
    )


if __name__ == "__main__":
    main()
