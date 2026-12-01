"""Spike: neatnet one quadrant at a time, from a saved pre-neatnet network.

Each quadrant (an area the foreground encloses) gets its own neatnet run, so neatnet's
automatic artefact threshold adapts to that quadrant's fabric instead of the whole city's.

    uv run python scripts/network/background_quadrant_neat.py <version> [pre_name] [key=value ...]
    uv run python scripts/network/background_quadrant_neat.py bg-q0 bg-v0-city select=reviewed

Inputs (data/scratch/networks/): <pre_name>_pre.parquet, <pre_name>_merged.parquet
(background_pre.py) and quadrants_2026-11-26.parquet (a snapshot of Gregorio's reviewed
quadrants layer; the edit GeoPackage is never read here).

Parameters:
    select      reviewed (review != 'todo'), all, or qids joined by '+' (e.g. 5+10+12)
    min_mvi_km  quadrants with less raw MVI than this are left as they are (5)
    consolidation_m  neatnet consolidation_tolerance (10)

Per selected quadrant: the lines whose midpoint lies within the quadrant (grown 0.5 m),
foreground ring included, go to neatnet with the merged arterial polygons as exclusion
mask. Output lines whose midpoint lies inside the quadrant (shrunk 0.5 m) replace the
input lines inside it; lines on the edge (the foreground) stay as they were. Roundabouts in
the foreground are therefore not collapsed in this spike.

Output (EPSG:9377), data/scratch/networks/:
    <version>.parquet   whole network: pre-neatnet everywhere except the selected quadrants;
                        source, detail, _status, qid (quadrant neatnet ran in), length_m
    <version>_quadrants.csv  per quadrant: FAI threshold (the one neatnet's automatic
                        detection finds, or none), lines in/out, seconds, mvi_changed_share
                        for the pre-neatnet network, bg-v0-city and this version
"""

import sys
import time
import warnings
from pathlib import Path

import geopandas as gpd
import neatnet
import numpy as np
import pandas as pd
import shapely

ROOT = Path(__file__).resolve().parents[2]
NET_DIR = ROOT / "data/scratch/networks"
QUAD = NET_DIR / "quadrants_2026-11-26.parquet"
REF = ROOT / "data/labels/bg-v0-city_reference.parquet"
DEFAULTS = {"select": "reviewed", "min_mvi_km": 5.0, "consolidation_m": 10.0}
EDGE_M = 0.5
STEP_M, NEAR_M, GROW_M = 5.0, 2.0, 1.0  # as in scripts/network/quadrants.py


def sample(lines: np.ndarray, step: float):
    """Points every `step` m along each line (centred), and the length each stands for."""
    L = shapely.length(lines)
    n = np.maximum(np.ceil(L / step).astype(int), 1)
    owner = np.repeat(np.arange(len(lines)), n)
    frac = (np.concatenate([np.arange(k) for k in n]) + 0.5) / np.repeat(n, n)
    return shapely.line_interpolate_point(lines[owner], frac, normalized=True), (L / n)[owner]


def mvi_samples(quads: np.ndarray):
    """Raw MVI outside the arterial polygons (grown 1 m), sampled; with each point's quadrant."""
    polys = gpd.read_parquet(ROOT / "data/interim/sdp_red_infraestructura_vial.parquet")
    pmask = shapely.union_all(shapely.buffer(shapely.make_valid(polys.geometry.values), GROW_M))
    shapely.prepare(pmask)
    mvi = gpd.read_parquet(ROOT / "data/interim/ideca_malla_vial.parquet").explode(
        ignore_index=True
    )
    mg = shapely.force_2d(mvi.geometry.values[mvi.geom_type.values == "LineString"])
    pts, w = sample(mg, STEP_M)
    out = ~shapely.covers(pmask, pts)
    pts, w = pts[out], w[out]
    pi, qi = shapely.STRtree(quads).query(pts, predicate="within")
    return pts[pi], w[pi], qi


def changed_share(net: np.ndarray, pts, w, qi, n_q: int) -> np.ndarray:
    near = np.zeros(len(pts), bool)
    near[np.unique(shapely.STRtree(net).query(pts, predicate="dwithin", distance=NEAR_M)[0])] = True
    tot = np.bincount(qi, weights=w, minlength=n_q)
    lost = np.bincount(qi, weights=w * ~near, minlength=n_q)
    return np.where(tot > 0, lost / np.maximum(tot, 1e-9), np.nan)


def fai_threshold(lines: gpd.GeoDataFrame):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            t = neatnet.FaceArtifacts(lines).threshold
        return None if t is None else round(float(t), 3)
    except Exception:
        return None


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
        p[k] = v if isinstance(p[k], str) else float(v)

    pre = gpd.read_parquet(NET_DIR / f"{pre_name}_pre.parquet").reset_index(drop=True)
    merged = gpd.read_parquet(NET_DIR / f"{pre_name}_merged.parquet").geometry
    q = gpd.read_parquet(QUAD).set_index("qid", drop=False)
    if p["select"] == "reviewed":
        sel = q.index[q["review"] != "todo"]
    elif p["select"] == "all":
        sel = q.index
    else:
        sel = pd.Index([int(x) for x in p["select"].split("+")])
    run = [i for i in sel if q.at[i, "mvi_km"] >= p["min_mvi_km"]]
    print(f"{len(sel)} quadrants selected, {len(run)} with >= {p['min_mvi_km']} km MVI")

    g = pre.geometry.values
    mid = shapely.line_interpolate_point(g, 0.5, normalized=True)
    mtree = shapely.STRtree(mid)
    replaced = np.zeros(len(pre), bool)
    outs, rows = [], []
    for i in run:
        Q = q.at[i, "geometry"]
        idx_in = mtree.query(shapely.buffer(Q, EDGE_M), predicate="contains")
        inner = shapely.buffer(Q, -EDGE_M)
        sub = pre.iloc[np.sort(idx_in)]
        t0 = time.time()
        thr = fai_threshold(sub)
        try:
            neat = neatnet.neatify(
                sub, exclusion_mask=merged, consolidation_tolerance=p["consolidation_m"]
            )
            err = ""
        except Exception as ex:
            neat, err = None, f"{type(ex).__name__}: {ex}"[:200]
        dt = time.time() - t0
        n_out = 0
        if neat is not None:
            nm = shapely.line_interpolate_point(neat.geometry.values, 0.5, normalized=True)
            keep = neat[shapely.within(nm, inner)].copy()
            keep["qid"] = i
            outs.append(keep)
            n_out = len(keep)
            replaced[idx_in[shapely.within(mid[idx_in], inner)]] = True
        rows.append({"qid": i, "fai_threshold": thr, "lines_in": len(sub), "lines_out": n_out,
                     "neat_s": round(dt, 1), "error": err})  # fmt: skip
        print(f"qid {i}: threshold {thr}, {len(sub)} -> {n_out} lines, {dt:.1f} s {err}")

    rest_lines = pre[~replaced].assign(_status="pre", qid=pd.NA)
    net = gpd.GeoDataFrame(
        pd.concat([rest_lines, *outs], ignore_index=True), geometry="geometry", crs=pre.crs
    )
    net["length_m"] = net.length.round(2)
    net = net[["source", "detail", "_status", "qid", "length_m", "geometry"]]
    net.to_parquet(NET_DIR / f"{version}.parquet")

    # mvi_changed_share for the selected quadrants: pre-neatnet, bg-v0-city, this version.
    qs = q.loc[list(sel)]
    pts, w, qi = mvi_samples(qs.geometry.values)
    rep = pd.DataFrame(rows).set_index("qid").reindex(qs.index)
    rep["mvi_km"] = qs["mvi_km"]
    rep["block_m2_p50"] = qs["block_m2_p50"]
    for col, lines in (("share_pre", g), ("share_bg_v0", gpd.read_parquet(REF).geometry.values),
                       ("share_new", net.geometry.values)):  # fmt: skip
        rep[col] = changed_share(lines, pts, w, qi, len(qs)).round(3)
    rep["review"] = qs["review"]
    rep.to_csv(NET_DIR / f"{version}_quadrants.csv")
    with pd.option_context("display.width", 200):
        print(rep.drop(columns=["error"]).to_string())
    print(f"city-wide FAI threshold on the pre network: {fai_threshold(pre)}")
    print(f"wrote {NET_DIR / version}.parquet, {version}_quadrants.csv")


if __name__ == "__main__":
    main()
