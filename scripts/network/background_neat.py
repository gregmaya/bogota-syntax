"""Spike: one city-wide neatnet run from a saved pre-neatnet network, cadastral blocks protected.

    uv run python scripts/network/background_neat.py <version> [pre_name] [key=value ...]
    uv run python scripts/network/background_neat.py bg-v1-city bg-v0-city

Inputs, data/scratch/: networks/<pre_name>_pre.parquet and _merged.parquet
(background_pre.py); blocks_lotdistrit0_2026-10.parquet: UAECD lots with LOTDISTRIT = 0
(private), dissolved by MANZCODIGO and shrunk 1 m (CC BY 4.0, UAECD; read from
../bogota-pop/data/interim/uaecd_lote/2026-10.parquet).

exclusion_mask = merged arterial polygons + blocks: a face that holds any part of a block
is never an artefact, so only faces empty of private lots can be collapsed.

Parameters:
    blocks              1 to use the blocks in the mask, 0 not (1)
    polygons            1 to use the merged arterial polygons in the mask, 0 not (1)
    artifact_threshold  neatnet's face artefact index threshold; 0 = its automatic one (7.489)
    consolidation_m     neatnet consolidation_tolerance (10)

Output, data/scratch/networks/: <version>.parquet (source, detail, _status, length_m),
<version>_quadrants.csv (mvi_changed_share per reviewed quadrant: pre, bg-v0-city, this),
<version>.json (params, timing, city mvi_changed_share, fg_moved_km, empty faces by width),
and a row in versions_neat.csv. The network carries qid (quadrant of the segment midpoint).
"""

import json
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path

import geopandas as gpd
import neatnet
import numpy as np
import pandas as pd
import shapely

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import background_quadrant_neat as bqn  # noqa: E402

ROOT = HERE.parents[1]
NET_DIR = ROOT / "data/scratch/networks"
BLOCKS = ROOT / "data/scratch/blocks_lotdistrit0_2026-10.parquet"
DEFAULTS = {"polygons": 1.0, "blocks": 1.0, "artifact_threshold": 7.489, "consolidation_m": 10.0}


def fg_moved_km(pre: gpd.GeoDataFrame, net: gpd.GeoDataFrame) -> float:
    """km of foreground (source fg in pre) with no line of `net` within 2 m."""
    fg = pre.geometry.values[(pre["source"] == "fg").values]
    pts, w = bqn.sample(fg, 2.0)
    near = np.zeros(len(pts), bool)
    near[
        np.unique(
            shapely.STRtree(net.geometry.values).query(pts, predicate="dwithin", distance=2.0)[0]
        )
    ] = True
    return round(float((w * ~near).sum() / 1e3), 2)


def empty_faces(net: gpd.GeoDataFrame) -> dict:
    """Faces of `net` touching no block (no private lot), counted by width 2*area/perimeter
    (m): the parallels and slivers left. Faces over 1 ha are left out (parks, rivers)."""
    faces = shapely.get_parts(shapely.polygonize(net.geometry.values))
    blocks = gpd.read_parquet(BLOCKS).geometry.values
    hit = np.zeros(len(faces), bool)
    hit[np.unique(shapely.STRtree(blocks).query(faces, predicate="intersects")[0])] = True
    f = faces[~hit]
    a = shapely.area(f)
    f, a = f[a < 1e4], a[a < 1e4]
    width = 2 * a / shapely.length(f)
    out = (
        pd.cut(pd.Series(width), [0, 4, 8, 15, 30, np.inf], right=False).value_counts().sort_index()
    )
    return {
        "faces": len(faces),
        "empty_lt_1ha": len(f),
        **{f"w_{k}": int(v) for k, v in out.items()},
    }


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    version = sys.argv[1]
    rest = sys.argv[2:]
    pre_name = rest.pop(0) if rest and "=" not in rest[0] else "bg-v0-city"
    p = dict(DEFAULTS)
    for kv in rest:
        k, v = kv.split("=", 1)
        if k not in p:
            sys.exit(f"unknown parameter {k}; known: {', '.join(p)}")
        p[k] = float(v)

    pre = gpd.read_parquet(NET_DIR / f"{pre_name}_pre.parquet").reset_index(drop=True)
    parts = []
    if p["polygons"]:
        parts.append(gpd.read_parquet(NET_DIR / f"{pre_name}_merged.parquet").geometry)
    if p["blocks"]:
        parts.append(gpd.read_parquet(BLOCKS).geometry)
    mask = pd.concat(parts, ignore_index=True) if parts else None
    thr = p["artifact_threshold"] or None

    t0 = time.time()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        neat = neatnet.neatify(
            pre,
            exclusion_mask=mask,
            artifact_threshold=thr,
            consolidation_tolerance=p["consolidation_m"],
        )
    t_neat = time.time() - t0
    neat = neat.reset_index(drop=True)
    neat["length_m"] = neat.length.round(2)
    q = gpd.read_parquet(bqn.QUAD).set_index("qid", drop=False)
    mid = shapely.line_interpolate_point(neat.geometry.values, 0.5, normalized=True)
    si, qj = shapely.STRtree(q.geometry.values).query(mid, predicate="within")
    neat["qid"] = pd.array([pd.NA] * len(neat), dtype="Int64")
    neat.loc[neat.index[si], "qid"] = q["qid"].values[qj]
    neat = neat[["source", "detail", "_status", "qid", "length_m", "geometry"]]
    neat.to_parquet(NET_DIR / f"{version}.parquet")

    # mvi_changed_share: reviewed quadrants, and the whole city.
    pts, w, qi = bqn.mvi_samples(q.geometry.values)
    ref = gpd.read_parquet(bqn.REF).geometry.values
    shares = {
        "pre": bqn.changed_share(pre.geometry.values, pts, w, qi, len(q)),
        "bg_v0": bqn.changed_share(ref, pts, w, qi, len(q)),
        "new": bqn.changed_share(neat.geometry.values, pts, w, qi, len(q)),
    }
    tot = np.bincount(qi, weights=w, minlength=len(q))
    city = {k: round(float(np.nansum(v * tot) / tot.sum()), 4) for k, v in shares.items()}
    rep = q[["qid", "mvi_km", "block_m2_p50", "review"]].copy()
    for k, v in shares.items():
        rep[f"share_{k}"] = v.round(3)
    rep = rep[rep["review"] != "todo"]
    rep.to_csv(NET_DIR / f"{version}_quadrants.csv", index=False)

    record = {
        "version": version,
        "date": datetime.now().isoformat(timespec="seconds"),
        "pre": pre_name,
        "params": p,
        "neatnet_s": round(t_neat, 1),
        "segments": len(neat),
        "km": round(float(neat.length.sum() / 1e3), 2),
        "status": neat["_status"].value_counts().to_dict(),
        "city_mvi_changed_share": city,
        "fg_moved_km": fg_moved_km(pre, neat),
        "empty_faces": {"pre": empty_faces(pre), "new": empty_faces(neat)},
    }
    (NET_DIR / f"{version}.json").write_text(json.dumps(record, indent=2, default=str))
    csv = NET_DIR / "versions_neat.csv"
    row = pd.json_normalize(record)
    if csv.exists():
        row = pd.concat([pd.read_csv(csv), row], ignore_index=True)
    row.to_csv(csv, index=False)
    print(json.dumps(record, indent=1, default=str))
    print(rep.to_string(index=False))


if __name__ == "__main__":
    main()
