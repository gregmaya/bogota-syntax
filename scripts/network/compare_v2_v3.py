"""How much the OSM ring changes centrality inside Bogotá (ADR-0014).

    uv run python scripts/network/compare_v2_v3.py

Joins centrality_city_v2 and centrality_city_v3 on segment_id (live segments in both) and
prints the median v3 / v2 ratio of each measure, by distance to the Bogotá limit
(v2's boundary_dist_m). The ring should raise values near the limit and leave the centre alone.

Only radii below 5 km are compared. Values at a radius depend on the largest radius in the run
(ADR-0014): v2 ran up to 5 km and v3 up to 10 km, so their 5 km values are not comparable.
"""

from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
BINS = [0, 1000, 3000, 1e9]
LABELS = ["< 1 km", "1-3 km", "> 3 km"]
MAX_M = 5000  # v2's largest radius


def main() -> None:
    p = ROOT / "data/processed"
    v2 = pd.read_parquet(p / "centrality_city_v2.parquet")
    v3 = pd.read_parquet(p / "centrality_city_v3.parquet")
    cols = [c for c in v2.columns if c.startswith("cc_") and c in v3.columns
            and ("harmonic" in c or "betweenness" in c) and int(c.split("_")[2]) < MAX_M]  # fmt: skip
    m = v2.loc[v2["live"], ["segment_id", "boundary_dist_m", *cols]].merge(
        v3.loc[v3["live"], ["segment_id", *cols]], on="segment_id", suffixes=("_v2", "_v3")
    )
    m["band"] = pd.cut(m["boundary_dist_m"], BINS, labels=LABELS, right=False)
    rows = {}
    for c in cols:
        ok = m[f"{c}_v2"] > 0
        ratio = m.loc[ok, f"{c}_v3"] / m.loc[ok, f"{c}_v2"]
        rows[c] = ratio.groupby(m.loc[ok, "band"], observed=True).median().round(3)
    print(f"{len(m):,} live segments in both; segments per band:")
    print(m["band"].value_counts().reindex(LABELS).to_string())
    print("\nmedian v3 / v2, by distance to the Bogotá limit:")
    print(pd.DataFrame(rows).T.to_string())


if __name__ == "__main__":
    main()
