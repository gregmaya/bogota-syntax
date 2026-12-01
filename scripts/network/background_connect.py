"""Spike: connect background (raw MVI) segments to the cleaned foreground.

Reads data/scratch/background_classify.gpkg (run background_classify.py first). Nothing is
merged or consolidated yet. Run from QGIS with
    run("scripts/network/background_connect.py")
    run("scripts/network/background_connect.py", 30, 30, 1.0, 10, 15)
        # approach_m, cone_deg, reach_k, junction_m, pair_m

Reach per end = reach_k x width of the widest polygon holding the entry (`width_m` from
background_classify: ANCHO, else sqrt(area)), clamped to 20-200 m.

Every segment of class one_end_inside or both_ends_inside gives one connection end per
inside end. The end is moved back to where the segment enters the merged polygon (the
"entry"), and the street's direction is taken over `approach_m` before the entry.

Per end, both connectors are drawn (all EPSG:9377, metres):
    conn_ray      continue the street: rays at 0, +-5, ... +-cone_deg, the first ray (smallest
                  turn) that reaches the foreground within the reach, staying inside the polygon
    conn_nearest  straight to the nearest point of the foreground

Then each end gets one class, in this order:
    touches      the segment itself already reaches the foreground inside the polygon:
                 trim it at the first hit
    to_junction  the ray hit is within junction_m of an existing foreground junction
    paired       mutual-nearest ray hits within pair_m, streets pointing opposite ways
                 (>= 135 deg): one shared junction, projected onto the foreground
    extend       the ray hit itself
    extend_long  as extend, but only found at the 200 m safety reach
    fallback     no ray hit: nearest point within the reach (flagged)
    fallback_long  nearest point between the reach and 200 m (flagged)
    none         no foreground within 200 m at all

Last, connectors that cross or touch each other before reaching the foreground stop at
the crossing, which moves to its nearest foreground point (`crossing_id` on both).

Output: data/scratch/background_connect.gpkg, layers
    ends (at the entry), conn_ray, conn_nearest, conn_final, kept (candidate segments cut
    at the entry), junctions_new, junctions_fg, crossings (where connectors crossed),
    crossing_junctions (where those crossings moved to).
"""

import sys
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
import shapely.ops

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from bogota_syntax.foreground import junctions  # noqa: E402

DEFAULTS = {
    "approach_m": 30.0, "cone_deg": 30.0, "reach_k": 1.0, "junction_m": 10.0, "pair_m": 15.0,
    "reach_min_m": 20.0, "reach_max_m": 200.0, "pair_min_deg": 135.0,
}  # fmt: skip
IN = ROOT / "data/scratch/background_classify.gpkg"
OUT = ROOT / "data/scratch/background_connect.gpkg"
INSIDE_TOL = 0.5  # m: a connector may graze the polygon edge by this much


class Foreground:
    """Spatial-index lookups on the foreground lines, so no step needs their union."""

    def __init__(self, fg: gpd.GeoDataFrame):
        self.g = fg.geometry.values
        self.tree = shapely.STRtree(self.g)

    def first_hit(self, line: shapely.LineString, origin: np.ndarray):
        """Foreground point on `line` closest to `origin` (beyond 1 cm), or None."""
        idx = self.tree.query(line, predicate="intersects")
        if not len(idx):
            return None
        pts = shapely.get_parts(
            shapely.extract_unique_points(shapely.intersection(line, self.g[idx]))
        )
        if not len(pts):
            return None
        d = shapely.distance(pts, shapely.Point(origin))
        pts, d = pts[d > 0.01], d[d > 0.01]
        return pts[np.argmin(d)] if len(pts) else None

    def nearest(self, pt: shapely.Point) -> shapely.Point:
        i = self.tree.nearest(pt)
        return shapely.ops.nearest_points(pt, self.g[i])[1]

    def on(self, pt: shapely.Point, tol: float = 0.01) -> bool:
        return len(self.tree.query(pt, predicate="dwithin", distance=tol)) > 0


def entry(line: shapely.LineString, local_poly, at_end: bool):
    """Distance along `line` (start to end) where it last enters the polygon before reaching
    the inside end (`at_end` True: the end; False: the start). None if it never crosses."""
    xs = line.intersection(local_poly.boundary)
    if xs.is_empty:
        return None
    d = np.array([line.project(q) for q in shapely.get_parts(shapely.extract_unique_points(xs))])
    L = line.length
    if at_end:
        d = d[d < L - 0.01]
        return float(d.max()) if len(d) else None
    d = d[d > 0.01]
    return float(d.min()) if len(d) else None


def approach_dir(
    line: shapely.LineString, d_entry: float, at_end: bool, approach_m: float
) -> np.ndarray:
    """Unit vector of travel towards the inside end, over approach_m before the entry."""
    if at_end:
        a, b = max(d_entry - approach_m, 0.0), d_entry
    else:
        a, b = min(d_entry + approach_m, line.length), d_entry
    v = np.array(line.interpolate(b).coords[0]) - np.array(line.interpolate(a).coords[0])
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


def ray_hit(tip, v, fgx: Foreground, poly_ok, reach: float, cone_deg: float):
    """First foreground point along the smallest turn from `v` that reaches it within
    `reach` with the connector inside the polygon. Returns (point, turn_deg) or (None, None)."""
    base = np.arctan2(v[1], v[0])
    turns = [0.0] + [s * t for t in np.arange(5, cone_deg + 0.1, 5) for s in (1, -1)]
    for t in turns:
        a = base + np.radians(t)
        ray = shapely.LineString([tip, tip + reach * np.array([np.cos(a), np.sin(a)])])
        q = fgx.first_hit(ray, tip)
        if q is None:
            continue
        if poly_ok.covers(shapely.LineString([tip, q.coords[0]])):
            return np.array(q.coords[0]), t
    return None, None


def resolve_crossings(e: pd.DataFrame, fgx: Foreground, max_iter: int = 50):
    """Connectors that cross or touch each other before the foreground stop at the
    crossing, and the crossing moves to its nearest foreground point: both then run
    straight from their entry to that shared junction. Earliest crossings first (mutual
    first crossing along each connector), repeated until none is left.
    Returns (e with `crossing_id`, crossings layer rows)."""
    geoms = list(e["conn_final"])
    e["crossing_id"] = -1
    rows = []
    for _ in range(max_iter):
        idx = [k for k, g in enumerate(geoms) if g is not None and g.length > 0]
        arr = np.array([geoms[k] for k in idx], dtype=object)
        a, b = shapely.STRtree(arr).query(arr, predicate="intersects")
        keep = a < b
        first = {}  # connector -> (distance along it, other connector, crossing point)
        for i, j in zip(a[keep], b[keep]):
            gi, gj = arr[i], arr[j]
            for pt in shapely.get_parts(shapely.extract_unique_points(gi.intersection(gj))):
                if fgx.on(pt):  # meeting on the foreground is fine
                    continue
                di, dj = gi.project(pt), gj.project(pt)
                if di < 0.01 or dj < 0.01:  # shared edge point (same entry)
                    continue
                for x, d, y in ((idx[i], di, idx[j]), (idx[j], dj, idx[i])):
                    if x not in first or d < first[x][0]:
                        first[x] = (d, y, pt)
        pairs = [
            (x, y, pt) for x, (d, y, pt) in first.items() if x < y and first.get(y, (0, -1))[1] == x
        ]
        if not pairs:
            break
        for x, y, pt in pairs:
            j = fgx.nearest(pt)
            cid = len(rows)
            for k in (x, y):
                geoms[k] = shapely.LineString([e.at[k, "tip"], j.coords[0]])
                e.at[k, "target"] = np.array(j.coords[0])
                e.at[k, "crossing_id"] = cid
            rows.append(
                {
                    "crossing_id": cid,
                    "moved_m": round(pt.distance(j), 2),
                    "geometry": pt,
                    "junction": j,
                }
            )
    e["conn_final"] = geoms
    return e, rows


def connect(
    segs: gpd.GeoDataFrame, merged, wrapped: gpd.GeoDataFrame, fg: gpd.GeoDataFrame, p: dict
) -> dict:
    """Connection ends and connectors for every candidate segment (EPSG:9377)."""
    fgx = Foreground(fg)
    shapely.prepare(merged)
    poly_ok = merged.buffer(INSIDE_TOL)
    shapely.prepare(poly_ok)
    jpts, _ = junctions(fg)
    jtree = shapely.STRtree(jpts)
    wg = wrapped.geometry.values
    wtree = shapely.STRtree(wg)
    widths = wrapped["width_m"].values

    cand = segs[segs["cls"].isin(["one_end_inside", "both_ends_inside"])]
    ends, kept = [], []
    for i, row in cand.iterrows():
        line = row.geometry
        local = shapely.union_all(wg[wtree.query(line, predicate="intersects")])
        cuts = {}
        for at_end, q in (
            (False, shapely.Point(line.coords[0])),
            (True, shapely.Point(line.coords[-1])),
        ):
            if not merged.covers(q):
                continue
            d = entry(line, local, at_end)
            if d is None:
                continue
            cuts[at_end] = d
            tip = np.array(line.interpolate(d).coords[0])
            v = approach_dir(line, d, at_end, p["approach_m"])
            # The segment's own path from the entry to its inside end.
            own = (
                shapely.ops.substring(line, d, line.length)
                if at_end
                else shapely.ops.substring(line, d, 0)
            )
            touch = fgx.first_hit(own, tip)
            # Reach from the widest polygon holding the entry.
            w = widths[wtree.query(shapely.Point(tip), predicate="dwithin", distance=INSIDE_TOL)]
            width = float(w.max()) if len(w) else p["reach_min_m"]
            reach = float(np.clip(p["reach_k"] * width, p["reach_min_m"], p["reach_max_m"]))
            q_ray, turn = ray_hit(tip, v, fgx, poly_ok, reach, p["cone_deg"])
            long_ray = False
            if q_ray is None:  # safety net: try again at the maximum reach
                q_ray, turn = ray_hit(tip, v, fgx, poly_ok, p["reach_max_m"], p["cone_deg"])
                long_ray = q_ray is not None
            q_near = np.array(fgx.nearest(shapely.Point(tip)).coords[0])
            near_m = float(np.linalg.norm(q_near - tip))
            ends.append(
                {
                    "seg": i,
                    "cls_seg": row["cls"],
                    "MVITIPO": row.get("MVITIPO"),
                    "MVINOMBRE": row.get("MVINOMBRE"),
                    "tip": tip,
                    "v": v,
                    "own": own,
                    "touch": touch,
                    "q_ray": q_ray,
                    "turn_deg": turn,
                    "q_near": q_near if near_m <= p["reach_max_m"] else None,
                    "long_ray": long_ray,
                    "long_near": reach < near_m <= p["reach_max_m"],
                    "width_m": width,
                    "reach_m": round(reach, 1),
                    "near_m": round(near_m, 2),
                }  # fmt: skip
            )
        if cuts:
            a = cuts.get(False, 0.0)
            b = cuts.get(True, line.length)
            if b > a:
                k = row.copy()
                k["geometry"] = shapely.ops.substring(line, a, b)
                kept.append(k)

    e = pd.DataFrame(ends)
    n = len(e)
    e["cls"] = "none"
    e["target"] = None

    # touches: the segment's own path reaches the foreground.
    t = e["touch"].notna().values
    e.loc[t, "cls"] = "touches"

    # to_junction: ray hit near an existing foreground junction.
    hit = np.array([r if r is not None else np.full(2, np.nan) for r in e["q_ray"]])
    has_ray = ~np.isnan(hit[:, 0])
    for k in np.flatnonzero(has_ray & ~t):
        pt = shapely.Point(hit[k])
        idx = jtree.query(pt, predicate="dwithin", distance=p["junction_m"])
        if len(idx):
            j = idx[np.argmin(shapely.distance(jpts[idx], pt))]
            e.at[k, "cls"] = "to_junction"
            e.at[k, "target"] = np.array(jpts[j].coords[0])

    # paired: mutual-nearest ray hits within pair_m, opposite directions.
    free = np.flatnonzero(has_ray & (e["cls"].values == "none"))
    pair_id = np.full(n, -1)
    junc_new = []
    if len(free) > 1:
        hp = hit[free]
        V = np.stack(e["v"].values[free])
        hpts = shapely.points(hp)
        a, b = shapely.STRtree(hpts).query(hpts, predicate="dwithin", distance=p["pair_m"])
        ok = (a != b) & (np.einsum("ij,ij->i", V[a], V[b]) <= np.cos(np.radians(p["pair_min_deg"])))
        a, b = a[ok], b[ok]
        dist = np.linalg.norm(hp[a] - hp[b], axis=1)
        best = np.full(len(free), -1)
        bestd = np.full(len(free), np.inf)
        for x, y, d in zip(a, b, dist):
            if d < bestd[x]:
                best[x], bestd[x] = y, d
        for x in range(len(free)):
            y = best[x]
            if y < 0 or best[y] != x or x > y:
                continue
            jq = fgx.nearest(shapely.Point((hp[x] + hp[y]) / 2))
            for z in (free[x], free[y]):
                e.at[z, "cls"] = "paired"
                e.at[z, "target"] = np.array(jq.coords[0])
                pair_id[z] = len(junc_new)
            junc_new.append({"kind": "paired", "geometry": jq})
    e["pair_id"] = pair_id

    for k in range(n):
        c = e.at[k, "cls"]
        if c == "none" and has_ray[k]:
            e.at[k, "cls"] = "extend_long" if e.at[k, "long_ray"] else "extend"
            e.at[k, "target"] = hit[k]
        elif c == "none" and e.at[k, "q_near"] is not None:
            e.at[k, "cls"] = "fallback_long" if e.at[k, "long_near"] else "fallback"
            e.at[k, "target"] = e.at[k, "q_near"]

    def line_or_none(a, b):
        return None if b is None else shapely.LineString([a, b])

    final = []
    for _, r in e.iterrows():
        if r["cls"] == "touches":
            final.append(shapely.ops.substring(r["own"], 0, r["own"].project(r["touch"])))
        else:
            final.append(line_or_none(r["tip"], r["target"]))
    e["conn_final"] = final
    e, crossings = resolve_crossings(e, fgx)
    e["conn_ray"] = [line_or_none(a, b) for a, b in zip(e["tip"], e["q_ray"])]
    e["conn_nearest"] = [line_or_none(a, b) for a, b in zip(e["tip"], e["q_near"])]
    e["ray_m"] = [None if g is None else round(g.length, 2) for g in e["conn_ray"]]
    # How far sideways the nearest-point junction lands from the ray's.
    e["drift_m"] = [
        None if a is None or b is None else round(float(np.linalg.norm(a - b)), 2)
        for a, b in zip(e["q_ray"], e["q_near"])
    ]
    kept = gpd.GeoDataFrame(kept, geometry="geometry", crs=segs.crs) if kept else segs.iloc[:0]
    return {
        "e": e,
        "kept": kept,
        "crossings": crossings,
        "junc_new": junc_new,
        "jpts": jpts,
        "n_cand": len(cand),
    }


ATTRS = ["seg", "cls_seg", "cls", "pair_id", "crossing_id", "MVITIPO", "MVINOMBRE", "width_m", "reach_m",
         "turn_deg", "ray_m", "near_m", "drift_m"]  # fmt: skip


def final_connectors(e: pd.DataFrame, crs) -> gpd.GeoDataFrame:
    m = e["conn_final"].notna()
    return gpd.GeoDataFrame(e.loc[m, ATTRS], geometry=list(e.loc[m, "conn_final"]), crs=crs)


def main() -> None:
    p = dict(DEFAULTS)
    for k, v in zip(DEFAULTS, sys.argv[1:]):
        p[k] = float(v)
    segs = gpd.read_file(IN, layer="segments")
    merged = gpd.read_file(IN, layer="polygons_merged").geometry.iloc[0]
    wrapped = gpd.read_file(IN, layer="polygons_wrapped")
    fg = gpd.read_file(IN, layer="foreground")
    fg = fg[fg.geom_type == "LineString"].reset_index(drop=True)
    crs = segs.crs
    r = connect(segs, merged, wrapped, fg, p)
    e, crossings = r["e"], r["crossings"]

    OUT.unlink(missing_ok=True)
    gpd.GeoDataFrame(e[ATTRS], geometry=[shapely.Point(q) for q in e["tip"]], crs=crs).to_file(
        OUT, layer="ends"
    )
    for col in ("conn_ray", "conn_nearest", "conn_final"):
        m = e[col].notna()
        gpd.GeoDataFrame(e.loc[m, ATTRS], geometry=list(e.loc[m, col]), crs=crs).to_file(
            OUT, layer=col
        )
    r["kept"].to_file(OUT, layer="kept")
    if crossings:
        cx = gpd.GeoDataFrame(crossings, geometry="geometry", crs=crs)
        cx.drop(columns="junction").to_file(OUT, layer="crossings")
        gpd.GeoDataFrame(
            cx.drop(columns=["geometry", "junction"]), geometry=list(cx["junction"]), crs=crs
        ).to_file(OUT, layer="crossing_junctions")
    if r["junc_new"]:
        gpd.GeoDataFrame(r["junc_new"], geometry="geometry", crs=crs).to_file(
            OUT, layer="junctions_new"
        )
    gpd.GeoDataFrame(geometry=list(r["jpts"]), crs=crs).to_file(OUT, layer="junctions_fg")

    print(", ".join(f"{k} {v:g}" for k, v in p.items()))
    print(f"{r['n_cand']} candidate segments -> {len(e)} connection ends")
    print(e["cls"].value_counts().to_string())
    print(
        f"\ncrossing connectors resolved: {len(crossings)} crossings, {(e['crossing_id'] >= 0).sum()} connectors"
    )
    rr = e[e["conn_ray"].notna() & e["conn_nearest"].notna()]
    print(
        f"ray vs nearest, {len(rr)} ends with both: junction drift median {rr['drift_m'].median():.1f} m, "
        f"p90 {rr['drift_m'].quantile(0.9):.1f} m"
    )
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
