"""Do dead (non-live) segments count for live ones in cityseer? (v1.1.0, 2026-12-01)

    uv run python scripts/live_semantics_check.py      # from the repository root, ~3 min

Network v3 within 6 km of the city centre, run twice at 800 and 2000 m: (A) every segment live,
(B) only a 2 km disk live. For segments live in B, compare B with A. Equal closeness means dead
segments still count as destinations; lower betweenness in B means routes that start or end on
dead segments are not counted.
"""

import logging

import geopandas as gpd
import numpy as np
import shapely

from bogota_syntax.centrality import run_centrality


def main() -> None:
    logging.disable(logging.INFO)
    net = gpd.read_parquet("data/processed/network_v3.parquet")
    c = shapely.Point(net.total_bounds[[0, 2]].mean(), np.median(net.geometry.centroid.y))
    sub = net[net.geometry.intersects(c.buffer(6000))].reset_index(drop=True)
    disk = c.buffer(2000)
    a = run_centrality(sub, c.buffer(50000), [800, 2000])
    b = run_centrality(sub, disk, [800, 2000])
    live = b["live"].to_numpy()
    edge = live & (shapely.distance(sub.geometry.values, disk.boundary) < 800)
    print(
        f"segments {len(sub):,}, live in B {live.sum():,}, "
        f"of which within 800 m of the disk edge {edge.sum():,}"
    )
    for m in ("harmonic", "density", "betweenness"):
        for d in (800, 2000):
            col = f"cc_{m}_{d}_ang"
            if col not in a:
                continue
            x, y = a.loc[live, col].to_numpy(), b.loc[live, col].to_numpy()
            xe, ye = a.loc[edge, col].to_numpy(), b.loc[edge, col].to_numpy()
            ok, oke = x > 0, xe > 0
            print(
                f"{col:24s} live: identical {np.allclose(x, y)}, "
                f"median B/A {np.median(y[ok] / x[ok]):.3f} | "
                f"near edge: median B/A {np.median(ye[oke] / xe[oke]):.3f}"
            )
    dead = ~live
    xb = b.loc[dead, "cc_harmonic_800_ang"]
    print(f"dead in B, cc_harmonic_800_ang: empty (NaN) for {xb.isna().mean():.1%}")
    for col in ("cc_betweenness_800_ang", "cc_betweenness_2000_ang"):
        xa, xb = a.loc[dead, col].to_numpy(), b.loc[dead, col].to_numpy()
        ok = xa > 0
        print(f"dead in B, {col}: median B/A where A > 0 {np.median(xb[ok] / xa[ok]):.3f}")


if __name__ == "__main__":
    main()
