"""Spike: step F of scripts/network/background_pipeline.md, city-wide. neatnet with private blocks
protected, then the original foreground restored with one drop and one snap.

    uv run python scripts/network/background_v2fg.py <version> <pre_name>
    uv run python scripts/network/background_v2fg.py bg-v4-city bg-v4-city

Inputs: data/scratch/networks/<pre_name>_pre.parquet (background_pre.py), the blocks
(data/scratch/blocks_lotdistrit0_2026-10.parquet), quadrants_2026-11-26.parquet.

F1  mark attachment nodes: background line ends within 5 cm of the foreground (source fg)
F2  neatnet: exclusion_mask = blocks, artifact_threshold 7.489, consolidation 10 m
F3  drop foreground stand-ins, any tag: lines tagged fg, and lines with >= 80% of their
    length within 12 m of the original foreground that run parallel to it (chord within
    30 degrees of the foreground at the nearest point to the line's midpoint)
F4  cut what is left where it overlaps the foreground: lines with more than 5 m within 2 m
    of it lose those parts; pieces under 5 m are dropped
F5  put the original foreground back
F6  one snap: every point where a line was lost (F3, F4) or a new end was cut (F4), and not
    on the foreground, moves with all its line ends: to the nearest marked node within 25 m,
    else the nearest foreground point within 25 m, else it stays and is flagged
F6b background lines that now cross the restored foreground where pre did not are split
    there; the overshoot pieces (both ends on the foreground, under 25 m) are dropped
F7  node; merge chains over the whole network (a chain joining foreground and background
    parts gets source "mixed"); collapse
    background lines under 1 m towards their foreground end; drop duplicates (same ends, Hausdorff <= 0.5 m)
F8  flags for review: ghosts (50-80% within 12 m, parallel), background crossing the
    foreground with no junction, failed snaps

Output, data/scratch/networks/: <version>.parquet (source, detail, _status, qid,
length_m), <version>_flags.parquet (kind, geometry), <version>_snaps.parquet,
<version>_quadrants.csv, <version>.json (timings, metrics before/after), a row in
versions_neat.csv.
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
import shapely.ops

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))
import background_assemble as asm  # noqa: E402
import background_neat as bn  # noqa: E402
import background_quadrant_neat as bqn  # noqa: E402

from bogota_syntax.network import merge_chains  # noqa: E402

D = ROOT / "data/scratch/networks"
P = {
    "artifact_threshold": 7.489, "consolidation_m": 10.0, "on_m": 0.05,
    "copy_m": 12.0, "copy_share": 0.8, "parallel_deg": 30.0,
    "overlap_m": 2.0, "overlap_min_m": 5.0, "piece_min_m": 5.0,
    "snap_m": 25.0, "sliver_m": 1.0, "ghost_share": 0.5,
}  # fmt: skip


def keys(g: np.ndarray) -> np.ndarray:
    xy = shapely.get_coordinates(
        np.concatenate([shapely.get_point(g, 0), shapely.get_point(g, -1)])
    )
    return np.round(xy, 2)


def degree(g: np.ndarray) -> dict:
    k, c = np.unique(keys(g), axis=0, return_counts=True)
    return {tuple(x): int(n) for x, n in zip(k, c, strict=True)}


def near_fg(pts: np.ndarray, fg_tree, dist: float) -> np.ndarray:
    hit = np.zeros(len(pts), bool)
    hit[np.unique(fg_tree.query(pts, predicate="dwithin", distance=dist)[0])] = True
    return hit


def marked_nodes(pre: gpd.GeoDataFrame, fg_tree) -> np.ndarray:
    bg = pre.geometry.values[(pre["source"] != "fg").values]
    pts = shapely.points(np.unique(keys(bg), axis=0))
    return pts[near_fg(pts, fg_tree, P["on_m"])]


def parallel(lines: np.ndarray, fg: np.ndarray, fg_tree) -> np.ndarray:
    """Chord of each line within parallel_deg of the nearest foreground line's local direction."""
    mid = shapely.line_interpolate_point(lines, 0.5, normalized=True)
    j = fg_tree.nearest(mid)
    f = fg[j]
    d = shapely.line_locate_point(f, mid)
    a = shapely.get_coordinates(shapely.line_interpolate_point(f, np.maximum(d - 2, 0)))
    b = shapely.get_coordinates(shapely.line_interpolate_point(f, d + 2))
    s, e = (
        shapely.get_coordinates(shapely.get_point(lines, 0)),
        shapely.get_coordinates(shapely.get_point(lines, -1)),
    )
    u, v = e - s, b - a
    cos = np.abs((u * v).sum(1)) / np.maximum(
        np.linalg.norm(u, axis=1) * np.linalg.norm(v, axis=1), 1e-9
    )
    return cos >= np.cos(np.radians(P["parallel_deg"]))


def overlaps(net: gpd.GeoDataFrame) -> dict:
    """Overlap counts against the foreground (as in the 8-quadrant check)."""
    n = net[net.geom_type == "LineString"].reset_index(drop=True)
    is_fg = (n["source"] == "fg").values
    fg, bg = n.geometry.values[is_fg], n.geometry.values[~is_fg]
    s2, s12 = asm.share_near(bg, fg, 2.0), asm.share_near(bg, fg, 12.0)
    on, part = s2 > 0.5, (s2 > 0.1) & (s2 <= 0.5)
    ghost = (s12 >= 0.5) & ~on & ~part
    _, dd = asm.dedupe(n[["geometry"]].copy())
    return {
        "bg_on_fg": int(on.sum()), "bg_on_fg_km": round(float(shapely.length(bg[on]).sum() / 1e3), 2),
        "partly_on": int(part.sum()), "ghost_12m": int(ghost.sum()),
        "ghost_km": round(float(shapely.length(bg[ghost]).sum() / 1e3), 2),
        "duplicates": dd["duplicates_dropped"], "under_1m": int((shapely.length(n.geometry.values) < 1).sum()),
    }  # fmt: skip


def crossings(net: gpd.GeoDataFrame) -> np.ndarray:
    """Points where a background line crosses a foreground line away from any line end."""
    is_fg = (net["source"] == "fg").values
    fg, bg = net.geometry.values[is_fg], net.geometry.values[~is_fg]
    a, b = shapely.STRtree(fg).query(bg, predicate="crosses")
    if not len(a):
        return np.array([], dtype=object)
    x = shapely.get_parts(shapely.intersection(bg[a], fg[b]))
    x = x[shapely.get_type_id(x) == 0]
    ends = shapely.points(np.unique(keys(net.geometry.values), axis=0))
    far = ~near_fg(x, shapely.STRtree(ends), 0.05)
    return x[far]


def collapse_slivers(bg: gpd.GeoDataFrame, fg_tree) -> gpd.GeoDataFrame:
    """Drop background lines under sliver_m; the line ends that met the sliver's other end
    move onto the end that touches the foreground (or its start if neither does), so no
    line is pulled off the foreground."""
    bg = bg.reset_index(drop=True)
    g = bg.geometry.values
    short = np.flatnonzero(shapely.length(g) < P["sliver_m"])
    move = {}
    for i in short:
        a, b = shapely.get_point(g[i], 0), shapely.get_point(g[i], -1)
        a_on = near_fg(np.array([a]), fg_tree, P["on_m"])[0]
        keep, go = (
            (b, a) if (not a_on and near_fg(np.array([b]), fg_tree, P["on_m"])[0]) else (a, b)
        )
        move[tuple(np.round(shapely.get_coordinates(go)[0], 2))] = shapely.get_coordinates(keep)[0]
    lines = []
    for line in g:
        c = shapely.get_coordinates(line)
        for end in (0, -1):
            k = tuple(np.round(c[end], 2))
            if k in move:
                c[end] = move[k]
        lines.append(shapely.linestrings(c))
    bg = bg.assign(geometry=lines).drop(index=short)
    return bg[shapely.length(bg.geometry.values) > 0].reset_index(drop=True)


def trim_overshoots(bg, fg_pre, pre_cross, fg_tree, crs):
    """Background lines that now cross the restored foreground (where the pre-neatnet network
    did not, within 1 m) are split at the crossing; pieces with both ends on the foreground
    and shorter than snap_m (the overshoot to the snapped node) are dropped."""
    net = pd.concat([fg_pre[["source", "geometry"]], bg[["source", "geometry"]]], ignore_index=True)
    x = crossings(gpd.GeoDataFrame(net, geometry="geometry", crs=crs))
    if len(pre_cross):
        x = x[~near_fg(x, shapely.STRtree(pre_cross), 1.0)]
    if not len(x):
        return bg, 0
    g = bg.geometry.values
    li, xi = shapely.STRtree(x).query(g, predicate="dwithin", distance=0.01)
    rows, drop, n_over = [], set(), 0
    for i in np.unique(li):
        mp = shapely.multipoints(x[xi[li == i]])
        parts = shapely.get_parts(shapely.ops.split(shapely.snap(g[i], mp, 0.01), mp).geoms)
        drop.add(i)
        for part in parts:
            ends = np.array([shapely.get_point(part, 0), shapely.get_point(part, -1)])
            if near_fg(ends, fg_tree, P["on_m"]).all() and shapely.length(part) < P["snap_m"]:
                n_over += 1
                continue
            rows.append({**bg.iloc[i].drop("geometry").to_dict(), "geometry": part})
    out = pd.concat(
        [bg.drop(index=list(drop)), gpd.GeoDataFrame(rows, geometry="geometry", crs=crs)],
        ignore_index=True,
    )
    return gpd.GeoDataFrame(out, geometry="geometry", crs=crs), n_over


def flag(kind: str, geoms, crs) -> gpd.GeoDataFrame:
    geoms = np.asarray(geoms, dtype=object)
    return gpd.GeoDataFrame({"kind": [kind] * len(geoms)}, geometry=geoms, crs=crs)


def dead_ends(net: gpd.GeoDataFrame) -> int:
    return sum(1 for n in degree(net.geometry.values).values() if n == 1)


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    version, pre_name = sys.argv[1], sys.argv[2]
    t, t0 = {}, time.time()
    pre = gpd.read_parquet(D / f"{pre_name}_pre.parquet").reset_index(drop=True)
    crs = pre.crs
    fg_pre = pre[pre["source"] == "fg"].reset_index(drop=True)
    fgv = fg_pre.geometry.values
    fg_tree = shapely.STRtree(fgv)
    blocks = gpd.read_parquet(ROOT / "data/scratch/blocks_lotdistrit0_2026-10.parquet").geometry

    # F1, F2
    nodes = marked_nodes(pre, fg_tree)
    t1 = time.time()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        v2 = neatnet.neatify(pre, exclusion_mask=blocks, artifact_threshold=P["artifact_threshold"],
                             consolidation_tolerance=P["consolidation_m"])  # fmt: skip
    t["neatnet_s"] = time.time() - t1
    t1 = time.time()
    out = gpd.GeoDataFrame(v2, geometry="geometry", crs=crs).explode(ignore_index=True)
    out = out[out.geom_type == "LineString"].reset_index(drop=True)
    g = out.geometry.values
    old = degree(g)

    # F3: foreground stand-ins, any tag.
    tagged = (out["source"] == "fg").values
    s12 = asm.share_near(g, fgv, P["copy_m"])
    par = parallel(g, fgv, fg_tree)
    copy = tagged | ((s12 >= P["copy_share"]) & par)
    ghost_mask = ~copy & (s12 >= P["ghost_share"]) & par
    bg = out[~copy].reset_index(drop=True)

    # F4: cut overlaps with the foreground.
    bgg = bg.geometry.values
    s2 = asm.share_near(bgg, fgv, P["overlap_m"])
    cut = np.flatnonzero(s2 * shapely.length(bgg) > P["overlap_min_m"])
    pieces, n_cut_drop = [], 0
    for i in cut:
        near = fgv[fg_tree.query(bgg[i], predicate="dwithin", distance=P["overlap_m"])]
        rest = shapely.get_parts(
            shapely.line_merge(
                shapely.difference(bgg[i], shapely.buffer(shapely.union_all(near), P["overlap_m"]))
            )
        )
        rest = rest[shapely.get_type_id(rest) == 1]
        keep = rest[shapely.length(rest) >= P["piece_min_m"]]
        n_cut_drop += len(rest) - len(keep)
        for r in keep:
            pieces.append({**bg.iloc[i].drop("geometry").to_dict(), "geometry": r})
    bg = pd.concat(
        [bg.drop(index=cut), gpd.GeoDataFrame(pieces, geometry="geometry", crs=crs)],
        ignore_index=True,
    )
    bg = gpd.GeoDataFrame(bg, geometry="geometry", crs=crs)

    # F5, F6: restore the foreground; one snap.
    new = degree(bg.geometry.values)
    ntree = shapely.STRtree(nodes)
    target, snaps = {}, []
    cand = [k for k, n in new.items() if old.get(k, 0) > n or k not in old]
    cpts = shapely.points(cand) if cand else np.array([], dtype=object)
    on = near_fg(cpts, fg_tree, P["on_m"]) if len(cand) else np.array([], bool)
    for k, p, is_on in zip(cand, cpts, on, strict=True):
        if is_on:
            continue
        j = ntree.query_nearest(p, max_distance=P["snap_m"])
        if len(j):
            tgt, how = nodes[j[0]], "node"
        else:
            f = fg_tree.query_nearest(p, max_distance=P["snap_m"])
            if len(f):
                tgt, how = shapely.ops.nearest_points(fgv[f[0]], p)[0], "line"
            else:
                tgt, how = p, "failed"
        target[k] = shapely.get_coordinates(tgt)[0]
        snaps.append(
            {"how": how, "dist_m": round(float(shapely.distance(p, tgt)), 2), "geometry": p}
        )
    lines = []
    for line in bg.geometry.values:
        c = shapely.get_coordinates(line)
        for end in (0, -1):
            k = tuple(np.round(c[end], 2))
            if k in target:
                c[end] = target[k]
        lines.append(shapely.linestrings(c))
    bg = bg.assign(geometry=lines)
    bg = bg[shapely.length(bg.geometry.values) > 0].reset_index(drop=True)
    snaps = gpd.GeoDataFrame(snaps, geometry="geometry", crs=crs)
    bg, n_over = trim_overshoots(bg, fg_pre, crossings(pre), fg_tree, crs)
    t["restore_snap_s"] = time.time() - t1

    # F7: node, merge chains per side, slivers, duplicates.
    t1 = time.time()
    cols = ["source", "detail", "_status", "geometry"]
    both = pd.concat([fg_pre.assign(_status="original")[cols], bg[cols]], ignore_index=True)
    both = neatnet.induce_nodes(gpd.GeoDataFrame(both, geometry="geometry", crs=crs)).reset_index(
        drop=True
    )
    both["source"] = (
        both["source"].astype(object).where(both["source"].notna(), "neatnet_new").astype(str)
    )
    both["detail"] = both["detail"].astype(object).where(both["detail"].notna(), "").astype(str)
    # Merge chains over the whole network (true degrees); a chain joining foreground and
    # background parts is tagged "mixed". Then slivers, towards the foreground end.
    m = merge_chains(both)
    mixed = m["sources"].str.contains("fg") & (m["sources"] != "fg")
    m.loc[mixed, "source"] = "mixed"
    m = m.drop(columns=["n_parts", "sources"])
    is_fg = (m["source"] == "fg").values
    net = gpd.GeoDataFrame(
        pd.concat([m[is_fg], collapse_slivers(m[~is_fg], fg_tree)], ignore_index=True),
        geometry="geometry",
        crs=crs,
    )
    net, dd = asm.dedupe(net)
    t["finish_s"] = time.time() - t1

    # F8: flags.
    cross = crossings(net)
    flags = pd.concat([
        flag("ghost", out.geometry.values[ghost_mask], crs),
        flag("crossing_no_junction", cross, crs),
        flag("snap_failed", snaps.geometry.values[(snaps["how"] == "failed").values], crs),
    ], ignore_index=True)  # fmt: skip

    q = gpd.read_parquet(bqn.QUAD).set_index("qid", drop=False)
    mid = shapely.line_interpolate_point(net.geometry.values, 0.5, normalized=True)
    si, qj = shapely.STRtree(q.geometry.values).query(mid, predicate="within")
    net["qid"] = pd.array([pd.NA] * len(net), dtype="Int64")
    net.loc[net.index[si], "qid"] = q["qid"].values[qj]
    net["length_m"] = net.length.round(2)
    net = net[["source", "detail", "_status", "qid", "length_m", "geometry"]]
    net.to_parquet(D / f"{version}.parquet")
    flags.to_parquet(D / f"{version}_flags.parquet")
    snaps.to_parquet(D / f"{version}_snaps.parquet")

    # Metrics.
    t1 = time.time()
    pts, w, qi = bqn.mvi_samples(q.geometry.values)
    shares = {"pre": bqn.changed_share(pre.geometry.values, pts, w, qi, len(q)),
              "bg_v0": bqn.changed_share(gpd.read_parquet(bqn.REF).geometry.values, pts, w, qi, len(q)),
              "v2": bqn.changed_share(out.geometry.values, pts, w, qi, len(q)),
              "new": bqn.changed_share(net.geometry.values, pts, w, qi, len(q))}  # fmt: skip
    tot = np.bincount(qi, weights=w, minlength=len(q))
    city = {k: round(float(np.nansum(v * tot) / tot.sum()), 4) for k, v in shares.items()}
    rep = q[["qid", "mvi_km", "block_m2_p50", "review"]].copy()
    for k, v in shares.items():
        rep[f"share_{k}"] = v.round(3)
    rep[rep["review"] != "todo"].to_csv(D / f"{version}_quadrants.csv", index=False)
    record = {
        "version": version, "date": datetime.now().isoformat(timespec="seconds"), "pre": pre_name,
        "pipeline": "F (scripts/network/background_pipeline.md)", "params": P,
        "segments": len(net), "km": round(float(net.length.sum() / 1e3), 2),
        "marked_nodes": len(nodes),
        "mixed_chains": int(mixed.sum()),
        "dropped": {"fg_tagged": int(tagged.sum()), "copies_untagged_or_bg": int((copy & ~tagged).sum()),
                    "lines_cut": len(cut), "cut_pieces_dropped": n_cut_drop, "overshoots_dropped": n_over, "dedupe": dd},
        "snaps": snaps["how"].value_counts().to_dict(),
        "snap_dist_p90_m": round(float(snaps["dist_m"].quantile(0.9)), 1) if len(snaps) else None,
        "flags": flags["kind"].value_counts().to_dict(),
        "city_mvi_changed_share": city,
        "fg_moved_km": {"v2": bn.fg_moved_km(pre, out), "new": bn.fg_moved_km(pre, net)},
        "empty_faces": {"pre": bn.empty_faces(pre), "v2": bn.empty_faces(out), "new": bn.empty_faces(net)},
        "overlaps": {"pre": overlaps(pre), "new": overlaps(net)},
        "dead_ends": {"pre": dead_ends(pre), "v2": dead_ends(out), "new": dead_ends(net)},
    }  # fmt: skip
    t["metrics_s"] = time.time() - t1
    t["total_s"] = time.time() - t0
    record["timing"] = {k: round(v, 1) for k, v in t.items()}
    (D / f"{version}.json").write_text(json.dumps(record, indent=2, default=str))
    csv = D / "versions_neat.csv"
    row = pd.json_normalize(record)
    if csv.exists():
        row = pd.concat([pd.read_csv(csv), row], ignore_index=True)
    row.to_csv(csv, index=False)
    print(json.dumps(record, indent=1, default=str))
    print(rep[rep["review"] != "todo"].to_string(index=False))


if __name__ == "__main__":
    main()
