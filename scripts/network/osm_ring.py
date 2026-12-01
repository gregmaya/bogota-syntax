"""Spike: network v3 = network v2 inside Bogotá + cleaned OSM outside it (2026-11-30).

    uv run python scripts/network/osm_ring.py [mask]       # mask: thin (default, v3) | none

"buildings" (OSM building points, from a script since removed) was tried and rejected: it
moved much more of the ring than "thin" (ADR-0014).

Goal (Gregorio, 2026-11-30): the ring only has to give inner segments close-to-correct
weights. No islands outside Bogotá, little distortion, few neatnet changes to justify.

1. OSM over the OSM cleaning area (stitch extent outside Bogotá + 500 m), as ADR-0007.
2. Mask: OSM street faces that hold at least one OSM building (scripts/network/osm_buildings.py),
   shrunk 1 m, so neatnet cannot collapse a real block. Same idea as the UAECD blocks in v2.
3. neatnet with that mask, the v2 threshold (7.489) and consolidation (10 m).
4. ADR-0007 join (join.stitch): OSM cut at the Bogotá boundary, loose OSM ends joined to
   v2 within 25 m. v2 is kept whole inside Bogotá.
5. Islands: OSM and connector lines outside the main piece are dropped (listed).

Writes data/scratch/osm_ring/<name>_{cleaned,stitched,dropped,mask}.parquet and <name>.json.
"""

import json
import sys
import time
import warnings
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from bogota_syntax.clean import label_pieces, prepare  # noqa: E402
from bogota_syntax.join import lines_only, stitch  # noqa: E402

D = ROOT / "data/scratch/osm_ring"
P = {"artifact_threshold": 7.489, "consolidation_m": 10.0, "shrink_m": 1.0, "snap_m": 40.0,
     "candidate_max_m": 40.0, "moved_m": 5.0, "step_m": 10.0, "thin_m": 15.0}  # fmt: skip


def faces_with_buildings(lines: gpd.GeoDataFrame, pts: gpd.GeoDataFrame, shrink: float):
    """Street faces (polygonized lines) holding at least one building point, shrunk."""
    faces = shapely.get_parts(shapely.polygonize(lines.geometry.values))
    fi, _ = shapely.STRtree(faces).query(pts.geometry.values, predicate="within")[::-1]
    keep = faces[np.unique(fi)]
    out = gpd.GeoDataFrame(geometry=shapely.buffer(keep, -shrink), crs=lines.crs)
    return out[~out.is_empty].reset_index(drop=True), len(faces)


def moved_share(raw: gpd.GeoDataFrame, clean: gpd.GeoDataFrame, dist: float, step: float):
    """Share of raw length with no cleaned line within `dist` (sampled every `step` m)."""
    g = raw.geometry.values
    n = np.maximum((shapely.length(g) // step).astype(int), 1)
    owner = np.repeat(np.arange(len(g)), n)
    frac = np.concatenate([(np.arange(k) + 0.5) / k for k in n])
    pts = shapely.line_interpolate_point(g[owner], frac, normalized=True)
    near = shapely.STRtree(clean.geometry.values).query(pts, predicate="dwithin", distance=dist)
    ok = np.zeros(len(pts), bool)
    ok[np.unique(near[0])] = True
    w = shapely.length(g)[owner] / n[owner]
    return float(w[~ok].sum() / w.sum())


def main() -> None:
    import neatnet

    mask_kind = sys.argv[1] if len(sys.argv) > 1 else "thin"
    name = f"ring-{mask_kind}"
    ext = ROOT / "data/interim/extent"
    area = gpd.read_parquet(ext / "osm_clean_area.parquet").geometry.union_all()
    stitch_ext = gpd.read_parquet(ext / "stitch_extent.parquet").geometry.union_all()
    bogota = gpd.read_parquet(
        ROOT / "data/interim/ideca_limite_bogota.parquet"
    ).geometry.union_all()
    raw = prepare(gpd.read_parquet(ROOT / "data/interim/osm_vias.parquet"), area, "osm")
    raw["piece"] = label_pieces(raw)
    rec: dict = {"name": name, "params": P, "raw_lines": len(raw), "raw_km": raw.length.sum() / 1e3,
                 "raw_pieces": int(raw["piece"].nunique())}  # fmt: skip

    mask = None
    if mask_kind == "buildings":
        pts = gpd.read_parquet(D / "buildings.parquet")
        mask, n_faces = faces_with_buildings(raw, pts, P["shrink_m"])
        mask.to_parquet(D / f"{name}_mask.parquet")
        rec |= {"faces": n_faces, "faces_masked": len(mask)}
    elif mask_kind == "thin":
        # Protect every face at least thin_m wide (2A/P), so neatnet can only collapse
        # thin strips: the gap between two carriageways, slip-road triangles.
        faces = shapely.get_parts(shapely.polygonize(raw.geometry.values))
        width = 2 * shapely.area(faces) / shapely.length(faces)
        keep = shapely.buffer(faces[width >= P["thin_m"]], -P["shrink_m"])
        mask = gpd.GeoDataFrame(geometry=keep[~shapely.is_empty(keep)], crs=raw.crs)
        mask.to_parquet(D / f"{name}_mask.parquet")
        rec |= {"faces": len(faces), "faces_masked": len(mask)}

    t0 = time.time()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        neat = neatnet.neatify(
            raw.drop(columns="piece"),
            exclusion_mask=None if mask is None else mask.geometry,
            artifact_threshold=P["artifact_threshold"],
            consolidation_tolerance=P["consolidation_m"],
        )
    rec["neatnet_s"] = round(time.time() - t0)
    neat = lines_only(neat.reset_index(drop=True)).assign(source="osm")
    neat.to_parquet(D / f"{name}_cleaned.parquet")

    # Distortion, measured outside Bogotá only (the part that is kept).
    out_raw = lines_only(raw.clip(area.difference(bogota)))
    out_neat = lines_only(neat.clip(area.difference(bogota)))
    rec |= {
        "ring_raw_km": out_raw.length.sum() / 1e3,
        "ring_clean_km": out_neat.length.sum() / 1e3,
        "ring_moved_share": moved_share(out_raw, out_neat, P["moved_m"], P["step_m"]),
        "ring_new_km": out_neat.length[out_neat["_status"].eq("new")].sum() / 1e3,
        "ring_changed_km": out_neat.length[out_neat["_status"].ne("original")].sum() / 1e3,
    }

    v2 = gpd.read_parquet(ROOT / "data/processed/network_v2.parquet")
    res = stitch(v2, neat, bogota, stitch_ext.union(bogota), P["snap_m"], P["candidate_max_m"])
    net = res["network"]
    island = net["piece"].ne(0) & net["source"].isin(["osm", "connector"])
    dropped = net[island]
    net = net[~island].reset_index(drop=True)
    net["piece"] = label_pieces(net)
    net.to_parquet(D / f"{name}_stitched.parquet")
    dropped.to_parquet(D / f"{name}_dropped.parquet")
    for k in ("candidates", "unmatched_osm_ends"):
        res[k].to_parquet(D / f"{name}_{k}.parquet")
    cand = res["candidates"]
    rec |= {
        "osm_boundary_ends": len(res["osm_ends"]),
        "connectors": int((cand["accepted"] & (cand["length_m"] > 0)).sum()),
        "unmatched_osm_ends": len(res["unmatched_osm_ends"]),
        "islands_dropped_km": dropped.length.sum() / 1e3,
        "islands_dropped_pieces": int(dropped["piece"].nunique()),
        "pieces_after": int(net["piece"].nunique()),
        "osm_pieces_after": int(net.loc[net["source"].eq("osm"), "piece"].nunique()),
        "km_by_source": (net.length.groupby(net["source"]).sum() / 1e3).round(1).to_dict(),
    }
    rec = {k: round(v, 4) if isinstance(v, float) else v for k, v in rec.items()}
    (D / f"{name}.json").write_text(json.dumps(rec, indent=2, default=str))
    print(json.dumps({k: v for k, v in rec.items() if k != "params"}, indent=1, default=str))


if __name__ == "__main__":
    pd.set_option("display.width", 160)
    main()
