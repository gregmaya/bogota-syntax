"""Spike: the background pipeline up to, not including, neatnet; saved once for reuse.

classify -> connect -> prepare (node, merge, dedupe). Every neatnet experiment can then
start from these files instead of rebuilding them (~13 min for the city).

    uv run python scripts/network/background_pre.py <name> [area] [key=value ...]
    uv run python scripts/network/background_pre.py bg-v0-city city

Output (EPSG:9377), in data/scratch/networks/:
    <name>_pre.parquet      network before neatnet: source, detail, length_m
    <name>_merged.parquet   merged arterial polygons (filled, grown 1 m), one row
    <name>_pre.json         parameters, timings, dedupe counts
"""

import json
import sys
import time
from datetime import datetime
from pathlib import Path

import geopandas as gpd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import background_assemble as asm  # noqa: E402
import background_classify as cls  # noqa: E402
import background_connect as con  # noqa: E402

OUT_DIR = HERE.parents[1] / "data/scratch/networks"


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    name = sys.argv[1]
    p = {**cls.DEFAULTS, **con.DEFAULTS}
    rest = sys.argv[2:]
    if rest and "=" not in rest[0]:
        p["area"] = rest.pop(0)
    for kv in rest:
        k, v = kv.split("=", 1)
        if k not in p:
            sys.exit(f"unknown parameter {k}; known: {', '.join(p)}")
        p[k] = v if isinstance(p[k], str) else float(v)

    t, t0 = {}, time.time()
    r_cls = cls.build(p)
    t["classify_s"] = time.time() - t0
    t1 = time.time()
    r_con = con.connect(r_cls["segs"], r_cls["merged"], r_cls["wrapped"], r_cls["fg"], p)
    t["connect_s"] = time.time() - t1
    conn = con.final_connectors(r_con["e"], r_cls["segs"].crs)
    _, pre, dup, t["node_dedupe_s"] = asm.prepare(r_cls["segs"], r_cls["fg"], r_con["kept"], conn)
    t["total_s"] = time.time() - t0

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    pre[["source", "detail", "length_m", "geometry"]].to_parquet(OUT_DIR / f"{name}_pre.parquet")
    gpd.GeoDataFrame(geometry=[r_cls["merged"]], crs=pre.crs).to_parquet(
        OUT_DIR / f"{name}_merged.parquet"
    )
    record = {
        "name": name,
        "date": datetime.now().isoformat(timespec="seconds"),
        "params": p,
        "timing": {k: round(v, 1) for k, v in t.items()},
        "segments": len(pre),
        "km": round(float(pre.length.sum() / 1e3), 2),
        "dedupe": dup,
    }
    (OUT_DIR / f"{name}_pre.json").write_text(json.dumps(record, indent=2, default=str))
    print(json.dumps(record, indent=1, default=str))


if __name__ == "__main__":
    main()
