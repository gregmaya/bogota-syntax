"""Does adding a larger radius to a cityseer run change the smaller radii? (ADR-0014)

    uv run python scripts/network/radius_cutoff_check.py      # from the repository root, ~5 min

cityseer runs one simplest-path search per segment, cut off at the largest radius in the run.
This runs network v3 within 9 km of the city centre (live: 2 km disk) twice, with [2000] and
with [2000, 5000], and compares the 2 km values: rank correlation and how many live segments
change colour class (12 classes, publish's methods).
"""

import logging

import geopandas as gpd
import numpy as np
import shapely

from bogota_syntax.centrality import run_centrality
from bogota_syntax.publish import class_breaks


def main() -> None:
    logging.disable(logging.INFO)
    net = gpd.read_parquet("data/processed/network_v3.parquet")
    c = shapely.Point(net.total_bounds[[0, 2]].mean(), np.median(net.geometry.centroid.y))
    sub = net[net.geometry.intersects(c.buffer(9000))].reset_index(drop=True)
    live = c.buffer(2000)
    a = run_centrality(sub, live, [2000])
    b = run_centrality(sub, live, [2000, 5000])
    a, b = a[a.live], b[b.live]
    for m, meth in (("harmonic", "quantile"), ("betweenness", "log")):
        x, y = a[f"cc_{m}_2000_ang"], b[f"cc_{m}_2000_ang"]
        rho = x.rank().corr(y.rank())
        kx = np.searchsorted(class_breaks(x, meth, 12), x, side="right")
        ky = np.searchsorted(class_breaks(y, meth, 12), y, side="right")
        d = np.abs(kx - ky)
        print(
            f"{m}: n={len(x)}, rank correlation {rho:.3f}, same colour {np.mean(d == 0):.1%}, "
            f"off by 1 {np.mean(d == 1):.1%}, off by 2+ {np.mean(d >= 2):.1%}"
        )


if __name__ == "__main__":
    main()
