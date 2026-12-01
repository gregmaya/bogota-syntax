"""Spike: classify raw MVI segments against the merged POT arterial polygons.

Nothing is removed or connected. Run from QGIS with
    run("scripts/network/background_classify.py")                              # ZIBO + 3 km
    run("scripts/network/background_classify.py", "Proyecto_de_RenoBo.127", 3000, 1, 10)
        # GmlID (or "city"), buffer_m, gap_m, min_fg_m

Polygons: interior rings filled, each grown by gap_m, merged. Only polygons holding at
least min_fg_m of foreground count, and interchanges ("Enlace") always do; the rest stay
background. `width_m` (ANCHO, else sqrt(area)) sets the connector reach.

Inputs (EPSG:9377): data/interim/ideca_malla_vial.parquet (raw MVI),
data/interim/sdp_red_infraestructura_vial.parquet, data/interim/renobo_proyectos.parquet,
data/interim/ideca_limite_bogota.parquet ("city"), data/processed/foreground.parquet.
Output: data/scratch/background_classify.gpkg, layers
    area, polygons (with fg_m, has_fg, width_m), polygons_wrapped (kept, filled, grown),
    polygons_merged_raw, polygons_merged, holes_filled, segments, ends_inside, foreground.

`poly_start` / `poly_end` list the raw polygons (`poly_id`) holding each end.

Classes (`cls`):
    inside           whole segment inside: removal candidate
    one_end_inside   one end inside, the other outside: connection candidate
    both_ends_inside both ends inside, part of it runs outside: connection candidate
                     (`same_polygon` is True when both ends are in the same raw polygon;
                     until 2026-11-26 those were a class of their own and removed)
    through          no end inside, but it crosses the polygon
    outside          does not enter the polygon
"""

import sys
from pathlib import Path

import geopandas as gpd
import neatnet
import numpy as np
import shapely

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from bogota_syntax.network import merge_chains  # noqa: E402

DEFAULTS = {"area": "Proyecto_de_RenoBo.127", "buffer_m": 3000.0, "gap_m": 1.0, "min_fg_m": 10.0}
OUT = ROOT / "data/scratch/background_classify.gpkg"


def study_area(name: str, buffer_m: float):
    """`city`: the Bogotá boundary. Otherwise a RENOBO GmlID, buffered by `buffer_m`."""
    if name == "city":
        return gpd.read_parquet(
            ROOT / "data/interim/ideca_limite_bogota.parquet"
        ).geometry.union_all()
    renobo = gpd.read_parquet(ROOT / "data/interim/renobo_proyectos.parquet")
    pilot = renobo[renobo["GmlID"] == name]
    if pilot.empty:
        sys.exit(f"no RENOBO polygon with GmlID {name}")
    return pilot.geometry.union_all().buffer(buffer_m)


def classify(segs: gpd.GeoDataFrame, poly) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Class per segment, share of length inside `poly`, and whether start / end are inside."""
    g = segs.geometry.values
    shapely.prepare(poly)
    a_in = shapely.covers(poly, shapely.get_point(g, 0))
    b_in = shapely.covers(poly, shapely.get_point(g, -1))
    within = shapely.covers(poly, g)
    hits = shapely.intersects(poly, g)
    frac = np.zeros(len(g))
    frac[hits] = shapely.length(shapely.intersection(g[hits], poly)) / shapely.length(g[hits])
    n_in = a_in.astype(int) + b_in.astype(int)
    cls = np.select(
        [within, n_in == 2, n_in == 1, frac > 0],
        ["inside", "both_ends_inside", "one_end_inside", "through"],
        "outside",
    )
    return cls, frac.round(3), a_in, b_in


def build(p: dict) -> dict:
    """Everything the later steps need, in memory (EPSG:9377)."""
    area = study_area(p["area"], p["buffer_m"])
    polys = gpd.read_parquet(ROOT / "data/interim/sdp_red_infraestructura_vial.parquet")
    polys = polys[polys.intersects(area)].reset_index(drop=True)
    fg = gpd.read_parquet(ROOT / "data/processed/foreground.parquet")
    fg = fg[fg.intersects(area.buffer(2000))]
    fg_tree = shapely.STRtree(fg.geometry.values)  # unclipped: polygons on the area edge
    fg_clip = fg[fg.intersects(area)].clip(area)
    fg_clip = fg_clip[fg_clip.geom_type == "LineString"].reset_index(drop=True)

    # Wrap the raw polygons: drop interior rings, grow by gap_m so neighbours touch, merge.
    raw_merged = shapely.make_valid(polys.geometry.union_all())
    parts, owner = shapely.get_parts(shapely.make_valid(polys.geometry.values), return_index=True)
    keep = shapely.get_type_id(parts) == 3  # polygons only
    parts, owner = parts[keep], owner[keep]

    # Only polygons that hold foreground count. The others (avenues Eje Vial doesn't draw,
    # or not built) stay background: their MVI streets are the only ones there.
    grown = shapely.buffer(shapely.polygons(shapely.get_exterior_ring(parts)), p["gap_m"])
    gi, fi = fg_tree.query(grown, predicate="intersects")
    fgv = fg.geometry.values
    fg_part = np.bincount(
        gi, weights=shapely.length(shapely.intersection(grown[gi], fgv[fi])), minlength=len(grown)
    )
    polys["fg_m"] = np.bincount(owner, weights=fg_part, minlength=len(polys)).round(1)
    polys["is_enlace"] = polys["NOMBRE"].str.contains("Enlace", case=False, na=False)
    polys["has_fg"] = (polys["fg_m"] >= p["min_fg_m"]) | polys[
        "is_enlace"
    ]  # interchanges always count
    # Reach for connectors: ANCHO, else sqrt(area) (interchanges mostly have no ANCHO).
    sqrt_area = np.sqrt(np.bincount(owner, weights=shapely.area(parts), minlength=len(polys)))
    polys["width_src"] = np.where(
        polys["ANCHO"].notna() & (polys["ANCHO"] > 0), "ANCHO", "sqrt_area"
    )
    polys["width_m"] = np.where(polys["width_src"] == "ANCHO", polys["ANCHO"], sqrt_area).round(1)
    sel = polys["has_fg"].values[owner]
    parts, owner = parts[sel], owner[sel]
    holes = [
        {
            "CODIGO_ID": polys["CODIGO_ID"].iloc[o],
            "NOMBRE": polys["NOMBRE"].iloc[o],
            "geometry": shapely.Polygon(r),
        }
        for pp, o in zip(parts, owner)
        for r in pp.interiors
    ]
    holes = gpd.GeoDataFrame(holes, geometry="geometry", crs=polys.crs)
    holes["area_m2"] = holes.area.round(1) if len(holes) else []
    filled = shapely.polygons(shapely.get_exterior_ring(parts))
    wrapped = shapely.buffer(filled, p["gap_m"])
    merged = shapely.make_valid(shapely.union_all(wrapped))

    mvi = gpd.read_parquet(ROOT / "data/interim/ideca_malla_vial.parquet")
    mvi = mvi[mvi.intersects(area)].clip(area).explode(ignore_index=True)
    mvi = mvi[(mvi.geom_type == "LineString") & (mvi.length > 0)].copy()
    mvi["geometry"] = shapely.force_2d(mvi.geometry.values)
    mvi["source"] = "mvi_raw"

    # Intersection to intersection: split where a line end lands on another line (not at
    # bare crossings, which may be flyovers), then merge chains through 2-line points.
    noded = neatnet.induce_nodes(mvi.reset_index(drop=True)).reset_index(drop=True)
    segs = merge_chains(noded).drop(columns=["sources"]).reset_index(drop=True)
    segs["length_m"] = segs.length.round(2)
    segs["cls"], segs["frac_inside"], a_in, b_in = classify(segs, merged)

    # Which raw polygons hold each end. Both ends in the same one: a removal candidate.
    tree = shapely.STRtree(wrapped)
    g = segs.geometry.values
    holders = []
    for pt in (shapely.get_point(g, 0), shapely.get_point(g, -1)):
        pi, wi = tree.query(pt, predicate="covered_by")
        sets = [set() for _ in range(len(g))]
        for a, w in zip(pi, wi):
            sets[a].add(int(owner[w]))
        holders.append(sets)
    same = np.array([bool(a & b) for a, b in zip(*holders)])
    segs["poly_start"] = [",".join(map(str, sorted(s))) for s in holders[0]]
    segs["poly_end"] = [",".join(map(str, sorted(s))) for s in holders[1]]
    segs["same_polygon"] = (segs["cls"].values == "both_ends_inside") & same

    sel = np.flatnonzero(segs["cls"].values == "one_end_inside")
    ends = gpd.GeoDataFrame(
        {"seg": sel},
        geometry=[shapely.get_point(g[i], 0 if a_in[i] else -1) for i in sel],
        crs=segs.crs,
    )
    wrapped_gdf = gpd.GeoDataFrame(
        {
            "poly_id": owner,
            "width_m": polys["width_m"].values[owner],
            "NOMBRE": polys["NOMBRE"].values[owner],
        },
        geometry=wrapped,
        crs=segs.crs,
    )
    return {
        "area": area, "polys": polys, "wrapped": wrapped_gdf, "raw_merged": raw_merged, "merged": merged,
        "holes": holes, "segs": segs, "ends": ends, "fg": fg_clip, "n_raw": len(mvi),
    }  # fmt: skip


def main() -> None:
    p = dict(DEFAULTS)
    for k, v in zip(DEFAULTS, sys.argv[1:]):
        p[k] = v if k == "area" else float(v)
    r = build(p)
    crs = r["segs"].crs
    polys, segs = r["polys"], r["segs"]

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.unlink(missing_ok=True)
    gpd.GeoDataFrame(
        {"area": [p["area"]], "buffer_m": [p["buffer_m"]]}, geometry=[r["area"]], crs=crs
    ).to_file(OUT, layer="area")
    cols = [
        "poly_id",
        "CODIGO_ID",
        "NOMBRE",
        "ESTADO",
        "ANCHO",
        "fg_m",
        "is_enlace",
        "has_fg",
        "width_src",
        "width_m",
        "geometry",
    ]
    polys.assign(poly_id=polys.index)[cols].to_file(OUT, layer="polygons")
    r["wrapped"].to_file(OUT, layer="polygons_wrapped")
    gpd.GeoDataFrame(geometry=[r["raw_merged"]], crs=crs).to_file(OUT, layer="polygons_merged_raw")
    gpd.GeoDataFrame({"gap_m": [p["gap_m"]]}, geometry=[r["merged"]], crs=crs).to_file(
        OUT, layer="polygons_merged"
    )
    if len(r["holes"]):
        r["holes"].to_file(OUT, layer="holes_filled")
    segs.to_file(OUT, layer="segments")
    r["ends"].to_file(OUT, layer="ends_inside")
    r["fg"].to_file(OUT, layer="foreground")

    print(
        f"area {r['area'].area / 1e6:.1f} km2; {len(polys)} polygons; raw MVI {r['n_raw']} lines -> {len(segs)} segments"
    )
    drop = polys[~polys["has_fg"]]
    print(f"polygons without foreground (< {p['min_fg_m']} m), left as background: {len(drop)}")
    print("  " + drop["NOMBRE"].value_counts().head(10).to_string().replace("\n", "\n  "))
    print(
        f"polygons: {len(r['holes'])} interior rings filled; merged pieces "
        f"{len(shapely.get_parts(r['raw_merged']))} raw -> {len(shapely.get_parts(r['merged']))} with gap {p['gap_m']} m"
    )
    t = segs.groupby("cls")["length_m"].agg(["size", "sum"])
    t["sum"] = (t["sum"] / 1e3).round(1)
    print(t.rename(columns={"size": "segments", "sum": "km"}).to_string())
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
