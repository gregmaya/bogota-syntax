"""Spike: assemble foreground + corrected background for the test area, then neatnet.

Reads data/scratch/background_classify.gpkg and data/scratch/background_connect.gpkg
(run those two first). Run from QGIS with
    run("scripts/network/background_assemble.py")                             # polygons_but_circles, 10 m
    run("scripts/network/background_assemble.py", "polygons_but_circles", 5)   # mask, consolidation_m[, match_m]

exclusion_mask (neatnet leaves alone the areas enclosed by streets that touch the mask):
    none                  neatnet's default
    polygons              the merged arterial polygons: protects foreground and connectors
    polygons_but_circles  the same, minus roundabout-like areas inside the polygons (grown
                          1 m), so neatnet can still collapse the roundabouts left in the
                          foreground on purpose
consolidation_m is neatnet's consolidation_tolerance (default 10 m).
Each run writes its own layers, suffixed with <mask>_ct<consolidation_m>, so runs can be
compared side by side; network_pre, dead_ends_pre and circles are shared.

The network before neatnet (`source`):
    fg          cleaned foreground (data/processed/foreground.parquet, clipped to the area)
    mvi         raw MVI segments classed outside or through: untouched
    mvi_cut     connection candidates, cut where they enter the merged polygon
    connector   the final connectors (conn_final)
Removed: segments classed inside.
Everything is split where an end lands on a line and merged into intersection-to-
intersection segments. Duplicates go next: lines under 5 cm are collapsed into a point
(network.collapse_short), then lines with the same ends (5 cm) lying within 0.5 m of each
other (Hausdorff) are dropped. Then neatnet.neatify.

Output: data/scratch/background_assemble.gpkg (EPSG:9377), layers
    network_pre   assembled network, with kept_share (share of length within match_m of
                  the neatnet result, sampled every 2 m)
    circles       roundabout-like areas inside the polygons, with `collapsed_<tag>`
    mask_<tag>    the exclusion mask used
    network_neat  neatnet output (`_status` as neatnet writes it)
    pre_lost      parts of network_pre farther than match_m from any neatnet line
    neat_new      parts of the neatnet output farther than match_m from network_pre
    dead_ends_pre, dead_ends_neat
"""

import sys
import time
from pathlib import Path

import geopandas as gpd
import neatnet
import numpy as np
import pandas as pd
import shapely

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from bogota_syntax.foreground import components, dead_end_mask, end_points  # noqa: E402
from bogota_syntax.network import collapse_short, merge_chains  # noqa: E402

DEFAULTS = {"mask": "polygons_but_circles", "consolidation_m": 10.0, "match_m": 2.0}
# neatnet's own test for roundabouts (defaults of area_threshold_circles and
# isoareal_threshold_circles_enclosed): area below 50,000 m2, area / smallest enclosing
# circle at least 0.75.
CIRCLE_AREA_M2, CIRCLE_ISOAREAL = 50_000.0, 0.75
SHORT_M, DUP_END_M, DUP_HAUSDORFF_M = 0.05, 0.05, 0.5
CLS = ROOT / "data/scratch/background_classify.gpkg"
CON = ROOT / "data/scratch/background_connect.gpkg"
OUT = ROOT / "data/scratch/background_assemble.gpkg"
KEEP = ["source", "detail", "MVITIPO", "MVINOMBRE", "geometry"]


def part(gdf: gpd.GeoDataFrame, source: str, detail_col: str | None = None) -> gpd.GeoDataFrame:
    """Single LineStrings tagged with `source`; `detail` is the class column, if any."""
    gdf = gdf[gdf.geometry.notna() & (gdf.length > 0)].explode(ignore_index=True)
    gdf = gdf[gdf.geom_type == "LineString"].copy()
    gdf["source"] = source
    gdf["detail"] = gdf[detail_col].astype(str) if detail_col else source
    for c in KEEP:
        if c not in gdf:
            gdf[c] = None
    return gdf[KEEP]


def share_near(lines: np.ndarray, ref: np.ndarray, dist: float, step: float = 2.0) -> np.ndarray:
    """Share of each line's length within `dist` of any `ref` line, sampled every `step` m."""
    L = shapely.length(lines)
    n = np.maximum(np.ceil(L / step).astype(int), 1)
    owner = np.repeat(np.arange(len(lines)), n)
    frac = (np.concatenate([np.arange(k) for k in n]) + 0.5) / np.repeat(n, n)
    pts = shapely.line_interpolate_point(lines[owner], frac, normalized=True)
    hit = np.zeros(len(pts), bool)
    hit[np.unique(shapely.STRtree(ref).query(pts, predicate="dwithin", distance=dist)[0])] = True
    return np.bincount(owner, weights=hit, minlength=len(lines)) / n


def far_parts(a: gpd.GeoDataFrame, b: gpd.GeoDataFrame, dist: float) -> gpd.GeoDataFrame:
    """Parts of `a` lying farther than `dist` from every line of `b` (for review layers)."""
    tree = shapely.STRtree(b.geometry.values)
    ai, bi = tree.query(a.geometry.values, predicate="dwithin", distance=dist)
    bufs = shapely.buffer(b.geometry.values, dist, cap_style="flat")
    out = a.copy()
    geoms = list(out.geometry.values)
    for i, grp in pd.Series(bi).groupby(ai):
        geoms[i] = shapely.difference(geoms[i], shapely.union_all(bufs[grp.values]))
    out["geometry"] = geoms
    out = out[~out.geometry.is_empty].explode(ignore_index=True)
    out = out[out.length > 1.0]  # ignore slivers at buffer ends
    out["length_m"] = out.length.round(1)
    return out


def dead_ends(lines: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    pts, owner = end_points(lines)
    m = dead_end_mask(lines, 0.01)
    return gpd.GeoDataFrame({"line": owner[m]}, geometry=pts[m], crs=lines.crs)


def dedupe(lines: gpd.GeoDataFrame) -> tuple[gpd.GeoDataFrame, dict]:
    """Collapse lines under SHORT_M into a point, then drop lines that repeat another: same
    ends within DUP_END_M (either way round) and Hausdorff distance within DUP_HAUSDORFF_M."""
    n0 = len(lines)
    lines = collapse_short(lines, SHORT_M)
    n_short = n0 - len(lines)
    g = lines.geometry.values
    a, b = shapely.STRtree(g).query(g, predicate="dwithin", distance=DUP_HAUSDORFF_M)
    k = a < b
    a, b = a[k], b[k]
    s0, s1 = shapely.get_point(g, 0), shapely.get_point(g, -1)
    same = (
        (shapely.distance(s0[a], s0[b]) <= DUP_END_M)
        & (shapely.distance(s1[a], s1[b]) <= DUP_END_M)
    ) | (
        (shapely.distance(s0[a], s1[b]) <= DUP_END_M)
        & (shapely.distance(s1[a], s0[b]) <= DUP_END_M)
    )
    a, b = a[same], b[same]
    dup = b[shapely.hausdorff_distance(g[a], g[b]) <= DUP_HAUSDORFF_M]
    drop = np.unique(dup)
    out = lines.drop(index=lines.index[drop]).reset_index(drop=True)
    return out, {"short_collapsed": int(n_short), "duplicates_dropped": int(len(drop))}


def roundabouts(pre: gpd.GeoDataFrame, merged) -> gpd.GeoDataFrame:
    """Roundabout-like areas enclosed by the network, inside the polygons."""
    faces = shapely.get_parts(shapely.polygonize(pre.geometry.values))
    inside = shapely.covers(merged, shapely.point_on_surface(faces))
    area = shapely.area(faces)
    circ = shapely.area(shapely.minimum_bounding_circle(faces))
    is_c = inside & (area < CIRCLE_AREA_M2) & (area / circ >= CIRCLE_ISOAREAL)
    return gpd.GeoDataFrame(
        {"area_m2": area[is_c].round(0), "isoareal": (area / circ)[is_c].round(3)},
        geometry=faces[is_c],
        crs=pre.crs,
    )


def prepare(segs, fg, kept, conn) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame, dict, float]:
    """Foreground + corrected background, noded, merged and deduplicated (EPSG:9377).
    Returns (lines before noding, pre-neatnet network, dedupe counts, seconds)."""
    crs = segs.crs
    stay = segs["cls"].isin(["outside", "through"])
    parts = [
        part(fg, "fg"),
        part(segs[stay], "mvi", "cls"),
        part(kept, "mvi_cut", "cls"),
        part(conn, "connector", "cls"),
    ]
    lines = gpd.GeoDataFrame(pd.concat(parts, ignore_index=True), geometry="geometry", crs=crs)
    lines["geometry"] = shapely.force_2d(lines.geometry.values)

    t0 = time.time()
    noded = neatnet.induce_nodes(lines.reset_index(drop=True)).reset_index(drop=True)
    pre = merge_chains(noded).drop(columns=["n_parts"]).reset_index(drop=True)
    pre, dup = dedupe(pre)
    pre["length_m"] = pre.length.round(2)
    return lines, pre, dup, time.time() - t0


def assemble(segs, fg, kept, conn, merged, p: dict) -> dict:
    """Foreground + corrected background, deduplicated, then neatnet (EPSG:9377)."""
    crs = segs.crs
    removed = segs["cls"].isin(["inside"])
    lines, pre, dup, t_node = prepare(segs, fg, kept, conn)

    circles = roundabouts(pre, merged)
    if p["mask"] == "none":
        mask = None
    elif p["mask"] == "polygons":
        mask = gpd.GeoSeries([merged], crs=crs)
    elif p["mask"] == "polygons_but_circles":
        mask = gpd.GeoSeries(
            [merged.difference(shapely.union_all(circles.buffer(1.0).values))], crs=crs
        )
    else:
        sys.exit(f"unknown mask {p['mask']}")

    t0 = time.time()
    neat = neatnet.neatify(
        pre.drop(columns=["sources"]),
        exclusion_mask=mask,
        consolidation_tolerance=p["consolidation_m"],
    )
    t_neat = time.time() - t0
    neat = neat.reset_index(drop=True)
    neat["length_m"] = neat.length.round(2)

    ng = neat.geometry.values
    pre["kept_share"] = share_near(pre.geometry.values, ng, p["match_m"]).round(3)
    lines["kept_share"] = share_near(lines.geometry.values, ng, p["match_m"])
    rings = circles.boundary.values
    circles["collapsed"] = (share_near(rings, ng, p["match_m"]) < 0.5) if len(circles) else []
    return {
        "lines": lines, "pre": pre, "neat": neat, "circles": circles, "mask": mask, "dedupe": dup,
        "removed_n": int(removed.sum()), "removed_km": float(segs.loc[removed, "length_m"].sum() / 1e3),
        "t_node_s": t_node, "t_neat_s": t_neat,
    }  # fmt: skip


def main() -> None:
    p = dict(DEFAULTS)
    for k, v in zip(DEFAULTS, sys.argv[1:]):
        p[k] = v if k == "mask" else float(v)
    tag = f"{p['mask']}_ct{p['consolidation_m']:g}"
    segs = gpd.read_file(CLS, layer="segments")
    fg = gpd.read_file(CLS, layer="foreground")
    merged = gpd.read_file(CLS, layer="polygons_merged").geometry.iloc[0]
    kept = gpd.read_file(CON, layer="kept")
    conn = gpd.read_file(CON, layer="conn_final")
    crs = segs.crs
    r = assemble(segs, fg, kept, conn, merged, p)
    pre, neat, circles, lines = r["pre"], r["neat"], r["circles"], r["lines"]
    de_pre, de_neat = dead_ends(pre), dead_ends(neat)

    circles = circles.rename(columns={"collapsed": f"collapsed_{tag}"})
    if OUT.exists():  # keep other runs' layers, but carry their collapsed_ flags over
        import pyogrio

        if "circles" in pyogrio.list_layers(OUT)[:, 0]:
            old = gpd.read_file(OUT, layer="circles")
            if len(old) == len(circles):
                for c in old.columns:
                    if c.startswith("collapsed_") and c != f"collapsed_{tag}":
                        circles[c] = old[c].values
    pre.to_file(OUT, layer="network_pre")
    de_pre.to_file(OUT, layer="dead_ends_pre")
    circles.to_file(OUT, layer="circles")
    if r["mask"] is not None:
        gpd.GeoDataFrame(geometry=list(r["mask"]), crs=crs).to_file(OUT, layer=f"mask_{tag}")
    neat.to_file(OUT, layer=f"network_neat_{tag}")
    far_parts(pre, neat, p["match_m"]).to_file(OUT, layer=f"pre_lost_{tag}")
    far_parts(neat, pre, p["match_m"]).to_file(OUT, layer=f"neat_new_{tag}")
    de_neat.to_file(OUT, layer=f"dead_ends_neat_{tag}")

    print(
        f"run {tag}: exclusion_mask {p['mask']}, consolidation_tolerance {p['consolidation_m']} m"
    )
    print(
        f"removed from MVI: {r['removed_n']} segments, {r['removed_km']:.1f} km; dedupe {r['dedupe']}"
    )
    print(
        f"network_pre: {len(pre)} segments, {pre.length.sum() / 1e3:.1f} km, "
        f"{len(de_pre)} dead ends, {components(pre)} connected pieces"
    )
    print(
        f"neatnet ({r['t_neat_s']:.0f} s): {len(neat)} segments, {neat.length.sum() / 1e3:.1f} km, "
        f"{len(de_neat)} dead ends, {components(neat)} connected pieces"
    )
    print(f"  _status: {neat['_status'].value_counts().to_dict()}")
    lost = lines.assign(total=lines.length, lost=lines.length * (1 - lines["kept_share"]))
    by = lost.groupby("source").agg(total_km=("total", "sum"), lost_km=("lost", "sum")) / 1e3
    print(f"not within {p['match_m']} m of the neatnet result (km):")
    print("  " + by.round(2).to_string().replace("\n", "\n  "))
    print(
        f"roundabout-like areas: {len(circles)}, collapsed: {int(circles[f'collapsed_{tag}'].sum())}"
    )
    print(f"wrote {OUT} (layers *_{tag})")


if __name__ == "__main__":
    main()
