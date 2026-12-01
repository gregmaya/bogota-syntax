"""Spike: join the cleaned OSM ring to network v2 by bending OSM, with no connector lines.

    uv run python scripts/network/osm_seam.py [ring_name]      # default ring-thin (scripts/network/osm_ring.py)

Agreed with Gregorio on 2026-12-01:
1. Each OSM loose end on the Bogotá boundary picks a v2 line end within snap_m whose line
   continues the OSM heading (turn <= max_turn_deg); lowest turn, then distance. If none,
   the nearest point on a v2 line within snap_m (a real T-junction). Trunk roads use
   snap_trunk_m, and every bend is at least bend_min_ratio x the shift long.
2. The OSM line's end moves onto the target and the shift fades out over L along the line
   (smoothstep weight: 1 at the end, 0 at L, never past the line's other end), so the bend is
   spread instead of a sharp connector. L = bend_main_m for trunk/primary/secondary (and
   their links), bend_minor_m otherwise. Two carriageways that pick the same end form a Y.
3. No connector lines, so no extra nodes: after noding, chains through points where exactly
   two line ends meet are merged over the whole network (network.merge_chains); a chain of
   OSM and v2 lines is tagged `mixed`. Checked: no degree-2 points left except on loops.
4. After the joins, pieces made only of OSM are dropped (no islands outside Bogotá);
   OSM joined to a v2 island stays with it, as v2 islands do (ADR-0009).

Writes data/scratch/osm_ring/<ring>_seam.parquet (network), _seam_joins.parquet (one row
per OSM end: target kind, distance, turn, bent_m, L), _seam.json and _seam_review.gpkg.
"""

import json
import re
import sys
import warnings
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
import shapely.ops

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from bogota_syntax.clean import label_pieces  # noqa: E402
from bogota_syntax.join import lines_only, loose_ends  # noqa: E402
from bogota_syntax.network import merge_chains  # noqa: E402

D = ROOT / "data/scratch/osm_ring"
P = {"snap_m": 40.0, "snap_trunk_m": 150.0, "bend_min_ratio": 3.0, "max_turn_deg": 30.0, "bend_main_m": 150.0, "bend_minor_m": 40.0,
     "heading_m": 20.0, "densify_m": 5.0, "on_line_m": 0.01, "touch_m": 0.05}  # fmt: skip
MAIN = re.compile(r"trunk|primary|secondary")


def heading(line: shapely.LineString, at_start: bool, dist: float) -> np.ndarray:
    """Unit vector pointing out of the line at one end (from `dist` m inside to the end)."""
    L = line.length
    end = line.interpolate(0 if at_start else L)
    inner = line.interpolate(min(dist, L) if at_start else max(L - dist, 0))
    v = np.array([end.x - inner.x, end.y - inner.y])
    return v / (np.linalg.norm(v) or 1)


def turn_deg(a: np.ndarray, b: np.ndarray) -> float:
    """Angle between two unit vectors, degrees (0 = straight on)."""
    return float(np.degrees(np.arccos(np.clip(a @ b, -1, 1))))


def bend(line: shapely.LineString, at_start: bool, target, L: float, step: float):
    """Move one end of `line` onto `target`, fading the shift out over `L` m (smoothstep)."""
    g = shapely.segmentize(line, step)
    xy = shapely.get_coordinates(g)
    if not at_start:
        xy = xy[::-1]
    s = np.concatenate([[0], np.cumsum(np.hypot(*np.diff(xy, axis=0).T))])
    L = min(L, s[-1])
    u = np.clip(1 - s / L, 0, 1)
    w = u * u * (3 - 2 * u)
    shift = np.array([target.x, target.y]) - xy[0]
    xy = xy + w[:, None] * shift
    if not at_start:
        xy = xy[::-1]
    return shapely.LineString(xy)


def weld_ends(lines: gpd.GeoDataFrame, precision_m: float = 0.01) -> gpd.GeoDataFrame:
    """Give line ends that match within `precision_m` exactly the same coordinate (their
    mean), so line_merge can join them. Only first and last vertices change."""
    g = lines.geometry.values
    n = len(g)
    xy = np.vstack([shapely.get_coordinates(shapely.get_point(g, 0)),
                    shapely.get_coordinates(shapely.get_point(g, -1))])  # fmt: skip
    keys = pd.Series([tuple(k) for k in np.round(xy / precision_m)])
    mean = pd.DataFrame(xy, columns=["x", "y"]).groupby(keys.values).transform("mean").to_numpy()
    out = []
    for i, line in enumerate(g):
        c = np.asarray(line.coords).copy()
        c[0], c[-1] = mean[i], mean[i + n]
        out.append(shapely.LineString(c))
    return lines.assign(geometry=out)


def split_at(lines: gpd.GeoDataFrame, pts: np.ndarray, dist: float) -> gpd.GeoDataFrame:
    """Split each line at the points of `pts` within `dist` of its interior (not its ends).
    The split vertex is the point itself, so the touching line end and the new node match."""
    g = lines.geometry.values
    pi, li = shapely.STRtree(g).query(pts, predicate="dwithin", distance=dist)
    ends = np.concatenate([shapely.get_point(g, 0), shapely.get_point(g, -1)])
    keep = shapely.distance(pts[pi], ends[li]) > dist
    keep &= shapely.distance(pts[pi], ends[li + len(g)]) > dist
    pi, li = pi[keep], li[keep]
    rows = []
    for i in np.unique(li):
        mp = shapely.multipoints(pts[pi[li == i]])
        parts = shapely.get_parts(shapely.ops.split(shapely.snap(g[i], mp, dist), mp).geoms)
        for part in parts[shapely.length(parts) > 0]:
            rows.append({**lines.iloc[i].drop("geometry").to_dict(), "geometry": part})
    new = gpd.GeoDataFrame(rows, geometry="geometry", crs=lines.crs)
    return pd.concat([lines.drop(index=lines.index[np.unique(li)]), new], ignore_index=True)


def v2_end_dirs(v2: gpd.GeoDataFrame, dist: float):
    """Every v2 line end, with the unit vector pointing *into* its line from that end."""
    g = v2.geometry.values
    rows = []
    for i, line in enumerate(g):
        for at_start in (True, False):
            p = line.interpolate(0 if at_start else line.length)
            rows.append((i, p, -heading(line, at_start, dist)))
    return rows


def main() -> None:
    import neatnet

    ring = sys.argv[1] if len(sys.argv) > 1 else "ring-thin"
    ext = ROOT / "data/interim/extent"
    stitch_ext = gpd.read_parquet(ext / "stitch_extent.parquet").geometry.union_all()
    bogota = gpd.read_parquet(
        ROOT / "data/interim/ideca_limite_bogota.parquet"
    ).geometry.union_all()
    seam = bogota.boundary

    v2 = gpd.read_parquet(ROOT / "data/processed/network_v2.parquet")
    v2 = v2[["segment_id", "source", "detail", "geometry"]].reset_index(drop=True)
    neat = gpd.read_parquet(D / f"{ring}_cleaned.parquet")
    osm = lines_only(neat.clip(stitch_ext.difference(bogota)))
    osm = merge_chains(osm.assign(source="osm")).reset_index(drop=True)  # clip leaves 2-way nodes
    osm = lines_only(osm)
    osm["highway"] = osm["highway"].astype(str)

    ends = loose_ends(osm)
    ends = ends[ends.distance(seam) < P["on_line_m"]].reset_index(drop=True)
    v2_ends = v2_end_dirs(v2, P["heading_m"])
    end_pts = np.array([r[1] for r in v2_ends])
    end_tree = shapely.STRtree(end_pts)
    line_tree = shapely.STRtree(v2.geometry.values)

    geoms = osm.geometry.values.copy()
    joins = []
    for k, row in ends.iterrows():
        i, p = int(row["line"]), row.geometry
        line = geoms[i]
        at_start = shapely.Point(line.coords[0]).distance(p) < P["on_line_m"]
        h = heading(line, at_start, P["heading_m"])
        trunk = str(osm.at[i, "highway"]).startswith("trunk")
        # Trunk roads may reach snap_trunk_m, but only when nothing lies within snap_m
        # (Vía Villavicencio, 2026-12-01).
        best = None
        for snap in [P["snap_m"], P["snap_trunk_m"]] if trunk else [P["snap_m"]]:
            for j in end_tree.query(p, predicate="dwithin", distance=snap):
                _, q, into = v2_ends[j]
                t = turn_deg(h, into)
                if t <= P["max_turn_deg"]:
                    score = t / P["max_turn_deg"] + p.distance(q) / snap
                    if best is None or score < best[0]:
                        best = (score, q, "v2_end", t)
            if best is None:
                j, d = line_tree.query_nearest(p, max_distance=snap, return_distance=True)
                if len(j):
                    q = shapely.ops.nearest_points(p, v2.geometry.values[j[0]])[1]
                    best = (None, q, "v2_line", np.nan)
            if best is not None:
                break
        main_road = bool(MAIN.search(str(osm.at[i, "highway"])))
        rec = {"end": k, "line": i, "highway": osm.at[i, "highway"], "main": main_road,
               "target": None, "dist_m": np.nan, "turn_deg": np.nan, "L_m": np.nan}  # fmt: skip
        if best is not None:
            _, q, kind, t = best
            L = P["bend_main_m"] if main_road else P["bend_minor_m"]
            L = max(L, P["bend_min_ratio"] * p.distance(q))  # a long shift needs a long bend
            geoms[i] = bend(geoms[i], at_start, q, L, P["densify_m"])
            rec |= {"target": kind, "dist_m": p.distance(q), "turn_deg": t,
                    "L_m": min(L, line.length), "target_pt": q}  # fmt: skip
        joins.append(rec | {"geometry": p})
    joins = gpd.GeoDataFrame(joins, geometry="geometry", crs=osm.crs)
    osm["geometry"] = geoms
    osm["bent_m"] = joins.groupby("line")["dist_m"].max().reindex(osm.index).round(2)

    # T-junctions: induce_nodes misses OSM ends that sit a few mm off a v2 line, so split
    # v2 explicitly at every OSM end within touch_m of a v2 line's interior (2026-12-01:
    # 3 OSM pieces, 9.6 km, were dropped as islands for this reason).
    osm_ends = np.concatenate([shapely.get_point(geoms, 0), shapely.get_point(geoms, -1)])
    v2 = split_at(v2, osm_ends, P["touch_m"])
    gv = v2.geometry.values
    v2_ends = np.concatenate([shapely.get_point(gv, 0), shapely.get_point(gv, -1)])
    osm = split_at(osm, v2_ends, P["touch_m"])  # and v2 ends on the middle of OSM lines
    net = pd.concat([v2.assign(highway=None), osm], ignore_index=True)
    net = gpd.GeoDataFrame(net, geometry="geometry", crs=v2.crs)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        net = lines_only(neatnet.induce_nodes(net))  # OSM-on-OSM T-junctions
    net["piece"] = label_pieces(net)
    # Drop only pieces made of OSM alone. An OSM piece joined to a v2 island is kept with
    # it: v2 islands stay and are flagged (ADR-0009). Pieces are labelled after the joins.
    has_v2 = net.groupby("piece")["source"].agg(lambda s: bool((s != "osm").any()))
    island = net["piece"].ne(0) & ~net["piece"].map(has_v2)
    dropped = net[island]
    net = net[~island].drop(columns="piece").reset_index(drop=True)
    net = lines_only(merge_chains(weld_ends(net)))
    srcs = net["sources"].astype(str).str.split(",")
    net.loc[srcs.map(lambda s: len(s) > 1 and "osm" in s), "source"] = "mixed"
    net["piece"] = label_pieces(net)

    # Degree-2 points left (should be none outside rings).
    g = net.geometry.values
    pts = np.concatenate([shapely.get_point(g, 0), shapely.get_point(g, -1)])
    keys = pd.Series([tuple(c) for c in np.round(shapely.get_coordinates(pts) / 0.01)])
    deg = keys.map(keys.value_counts())
    owner = np.concatenate([np.arange(len(g)), np.arange(len(g))])
    loop = shapely.is_closed(g)[owner]
    deg2 = int(((deg.values == 2) & ~loop).sum() // 2)

    out = D / f"{ring}_seam.parquet"
    net.drop(columns=["sources"], errors="ignore").to_parquet(out)
    joins.drop(columns="target_pt").to_parquet(D / f"{ring}_seam_joins.parquet")
    rec = {
        "params": P,
        "osm_boundary_ends": len(joins),
        "joined_v2_end": int(joins["target"].eq("v2_end").sum()),
        "joined_v2_line": int(joins["target"].eq("v2_line").sum()),
        "not_joined": int(joins["target"].isna().sum()),
        "main_ends": int(joins["main"].sum()),
        "main_not_joined": int((joins["main"] & joins["target"].isna()).sum()),
        "turn_deg_median": round(float(joins["turn_deg"].median()), 1),
        "bent_m_median": round(float(joins["dist_m"].median()), 1),
        "islands_dropped_km": round(dropped.length.sum() / 1e3, 1),
        "segments": len(net),
        "pieces": int(net["piece"].nunique()),
        "osm_pieces": int(net.loc[net["source"].isin(["osm", "mixed"]), "piece"].nunique()),
        "degree2_points_left": deg2,
        "km_by_source": (net.length.groupby(net["source"]).sum() / 1e3).round(1).to_dict(),
    }
    (D / f"{ring}_seam.json").write_text(json.dumps(rec, indent=2, default=str))
    print(json.dumps({k: v for k, v in rec.items() if k != "params"}, indent=1, default=str))

    gpkg = D / f"{ring}_seam_review.gpkg"
    gpkg.unlink(missing_ok=True)
    net[net["source"].isin(["osm", "mixed"])].drop(columns=["sources"], errors="ignore").to_file(
        gpkg, layer="ring_osm_bent"
    )
    joins.drop(columns="target_pt").to_file(gpkg, layer="seam_joins")
    dropped.to_file(gpkg, layer="islands_dropped")
    gpd.GeoDataFrame(geometry=[seam], crs=v2.crs).to_file(gpkg, layer="bogota_boundary_seam")


if __name__ == "__main__":
    main()
