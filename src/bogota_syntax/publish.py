"""Publish layers for bogota-atlas: one PMTiles per layer plus etapas.json.

The layer list and its text live in config/etapas.yaml; colour breaks, bounds and field types
are computed here from the data. The contract is bogota-pop ADR-0013 (schema in
bogota-atlas/schema/etapas.schema.json).
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd
import yaml

KEEP = ["segment_id", "boundary_dist_m"]  # kept in every layer
MEASURE_METHOD = {
    "harmonic": {
        "es": "Ruta más simple (costo angular) en el grafo dual, sin dirección ni pesos.",
        "en": "Simplest route (angular cost) on the dual graph, undirected and unweighted.",
    },
    "betweenness": {
        "es": "Rutas más simples (costo angular) en el grafo dual, sin dirección ni pesos.",
        "en": "Simplest routes (angular cost) on the dual graph, undirected and unweighted.",
    },
}
EDGE = {
    "es": "La red se corta en el límite de Bogotá; boundary_dist_m da la distancia al borde (m).",
    "en": "The network stops at the Bogotá limit; boundary_dist_m gives the distance to it (m).",
}


def load_etapas(root: Path) -> dict[str, Any]:
    """Read config/etapas.yaml."""
    with (root / "config" / "etapas.yaml").open(encoding="utf-8") as f:
        return yaml.safe_load(f)


def quantile_breaks(values: pd.Series, classes: int) -> list[float]:
    """Ascending, distinct class starts at quantiles 0, 1/classes, ... (rounded to 3 dp)."""
    q = np.quantile(values.dropna().to_numpy(float), np.arange(classes) / classes)
    return sorted({round(float(v), 3) for v in q})


def log_breaks(
    values: pd.Series, classes: int, lo_q: float = 0.10, hi_q: float = 0.995
) -> list[float]:
    """Class starts for a skewed measure (betweenness): 0, then classes - 1 equal steps on
    log10(1 + x) between quantiles lo_q and hi_q of the positive values (rounded to 3 dp).
    The first class holds zeros and the low tail, the last the top (1 - hi_q) and above;
    clipping both tails spreads the bulk over more colours."""
    pos = values.dropna().to_numpy(float)
    pos = pos[pos > 0]
    lo, hi = np.log10(1 + np.quantile(pos, [lo_q, hi_q]))
    steps = 10 ** (lo + (hi - lo) * np.arange(classes - 1) / (classes - 1)) - 1
    return sorted({0.0, *(round(float(x), 3) for x in steps)})


def class_breaks(values: pd.Series, method: str, classes: int) -> list[float]:
    """Breaks by `method`: "quantile" (default) or "log"."""
    return {"quantile": quantile_breaks, "log": log_breaks}[method](values, classes)


def _field_type(s: pd.Series) -> str:
    if pd.api.types.is_bool_dtype(s):
        return "boolean"
    if pd.api.types.is_numeric_dtype(s):
        return "number"
    return "string"


def _commit(root: Path) -> str:
    out = subprocess.run(
        ["git", "rev-parse", "--short=7", "HEAD"], cwd=root, capture_output=True, text=True
    )
    return out.stdout.strip()


def _method(layer: dict, net: dict) -> dict[str, str]:
    field = layer["style_field"]
    kind = next((k for k in MEASURE_METHOD if k in field), None)
    parts = [MEASURE_METHOD[kind]] if kind else []
    parts += [net["network_method"], net.get("edge", EDGE)]
    return {lang: " ".join(p[lang].strip() for p in parts) for lang in ("es", "en")}


def write_pmtiles(
    gdf: gpd.GeoDataFrame, path: Path, layer: str, minzoom: int, maxzoom: int, max_bytes: int
):
    """Write `gdf` (any CRS) as a PMTiles vector file with one layer named `layer`.

    `max_bytes` is GDAL's MAX_SIZE: a tile over it is rewritten on a coarser grid.
    """
    import pyogrio

    path.unlink(missing_ok=True)
    pyogrio.write_dataframe(
        gdf.to_crs(3857),
        path,
        driver="PMTiles",
        layer=layer,
        dataset_options={"MINZOOM": minzoom, "MAXZOOM": maxzoom, "MAX_SIZE": max_bytes},
    )


def _context_layer(root: Path, ctx: dict, out: Path) -> dict[str, Any]:
    """An outline polygon layer (group context), e.g. the urban perimeter.

    Input: `ctx["input"]` (EPSG:9377 GeoParquet), dissolved by `ctx["field"]` into one
    feature per value. Output: <out>/<id>.pmtiles and the layer's etapas.json entry.
    """
    field = ctx["field"]
    gdf = gpd.read_parquet(root / ctx["input"])[[field, "geometry"]]
    gdf = gdf.dissolve(by=field, as_index=False)
    write_pmtiles(gdf, out / f"{ctx['id']}.pmtiles", ctx["id"], ctx["minzoom"], ctx["maxzoom"],
                  ctx.get("max_tile_bytes", 500000))  # fmt: skip
    w, s, e, n = gdf.to_crs(4326).total_bounds
    style: dict[str, Any] = {"field": field, "kind": "outline"}
    if ctx.get("dash"):
        style["dash"] = True
    return {
        "id": ctx["id"],
        "title": ctx["title"],
        "description": ctx["description"],
        "method": ctx["method"],
        "review": ctx["review"],
        "group": "context",
        "stage": "ingest",
        "sources": ctx["sources"],
        "input": ctx["input"],
        "level": "area",
        "public": True,
        "fields": [field],
        "style": style,
        "minzoom": ctx["minzoom"],
        "maxzoom": ctx["maxzoom"],
        "file": f"{ctx['id']}.pmtiles",
        "geometry": "polygon",
        "field_types": {field: _field_type(gdf[field])},
        "bounds": [round(float(v), 5) for v in (w, s, e, n)],
        "vigencia": {sid: None for sid in ctx["sources"]},
        "attribution": " ".join(ctx["attribution"].split()),
    }


def run(root: Path) -> dict[str, Any]:
    """Build every layer in config/etapas.yaml.

    Input: the centrality parquet of each network (EPSG:9377). Output: <out_dir>/<id>.pmtiles
    (EPSG:3857) and <out_dir>/etapas.json (bounds in EPSG:4326 degrees).
    """
    cfg = load_etapas(root)
    out = root / cfg["out_dir"]
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("*.pmtiles"):  # layers dropped from the config must not linger
        old.unlink()
    cache: dict[str, gpd.GeoDataFrame] = {}
    layers = []
    for layer in cfg["layers"]:
        net = cfg["networks"][layer["network"]]
        if layer["network"] not in cache:
            gdf = gpd.read_parquet(root / net["input"])
            if net.get("live_only"):
                gdf = gdf[gdf["live"]]
            cache[layer["network"]] = gdf.reset_index(drop=True)
        gdf = cache[layer["network"]]
        field = layer["style_field"]
        fields = [KEEP[0], field, *KEEP[1:]]
        if net.get("colour_field"):
            fields.append(net["colour_field"])
        sub = gdf[[*fields, "geometry"]]
        write_pmtiles(
            sub,
            out / f"{layer['id']}.pmtiles",
            layer["id"],
            net["minzoom"],
            net["maxzoom"],
            net["max_tile_bytes"],
        )
        style: dict[str, Any] = {"field": field, "kind": layer["kind"]}
        if layer["kind"] == "sequential":
            coloured = sub[sub[net["colour_field"]]] if net.get("colour_field") else sub
            # Breaks tuned in QGIS (scripts/qgis_styles.py) override the computed ones; the
            # method is then only stated if the layer says so.
            method = layer.get("classes", "quantile")
            if layer.get("breaks"):
                style["breaks"] = layer["breaks"]
                if layer.get("breaks_method"):
                    style["breaks_method"] = layer["breaks_method"]
            else:
                style["breaks"] = class_breaks(coloured[field], method, cfg["colour_classes"])
                style["breaks_method"] = method
        if net.get("colour_field"):
            # Contract item 7: segments outside the coloured set are grey context.
            style["muted"] = {
                "field": net["colour_field"],
                "value": False,
                "label": net["muted_label"],
            }
        w, s, e, n = sub.to_crs(4326).total_bounds
        layers.append(
            {
                "id": layer["id"],
                "title": layer["title"],
                "description": layer["description"],
                "method": _method(layer, net),
                "review": layer["review"],
                "group": "red_vial",
                "stage": "centrality",
                "sources": net["sources"],
                "input": net["input"],
                "level": "segmento",
                "public": True,
                "fields": fields,
                "style": style,
                "unit": layer["unit"],
                "minzoom": net["minzoom"],
                "maxzoom": net["maxzoom"],
                "file": f"{layer['id']}.pmtiles",
                "geometry": "line",
                "field_types": {f: _field_type(sub[f]) for f in fields},
                "bounds": [round(float(v), 5) for v in (w, s, e, n)],
                "vigencia": {sid: None for sid in net["sources"]},
                "attribution": " ".join(net["attribution"].split()),
            }
        )
        if "series" in layer:
            p = cfg["series_parameter"]
            layers[-1]["series"] = layer["series"]
            layers[-1]["parameter"] = {**p, "value": layer["radius_m"]}
        if "subtitle" in net:
            layers[-1]["subtitle"] = net["subtitle"]
    for ctx in cfg.get("context_layers", []):
        layers.append(_context_layer(root, ctx, out))
    doc = {
        "schema_version": cfg["schema_version"],
        "producer": cfg["producer"],
        "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "commit": _commit(root),
        "layers": layers,
    }
    (out / "etapas.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    sizes = {p.name: p.stat().st_size for p in sorted(out.glob("*.pmtiles"))}
    return {"out_dir": str(out), "layers": len(layers), "bytes": sizes}
