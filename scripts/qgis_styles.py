"""Tune the colour breaks of the published layers in QGIS, then bring them back.

    uv run python scripts/qgis_styles.py write   # -> data/processed/qgis/styling_<net>.gpkg
    uv run python scripts/qgis_styles.py read    # print the breaks saved in QGIS, as YAML

`write` puts one layer per layer in config/etapas.yaml (urbano segments only, segment_id and
the measure) plus `context` (the other segments, grey) into a GeoPackage, EPSG:9377. Each
measure layer gets a default style (QGIS layer_styles table): a graduated renderer with the
producer's breaks (its `classes` method, or `breaks:`) and the atlas ramp (bogota-atlas
src/etapas/ramps.ts). QGIS loads it when the layer is added. A second saved style holds the
other method (quantile or log), to compare via Style > Load Style > Database.

In QGIS, change the classes in Layer Styling, then Style > Save as Default > Datasource
Database. `read` takes the lower bound of each class from those saved styles and prints a
`breaks:` entry per layer, to paste into config/etapas.yaml; publish then uses them instead
of quantiles.
"""

import sqlite3
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import geopandas as gpd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from bogota_syntax.publish import class_breaks, load_etapas  # noqa: E402

# bogota-atlas src/etapas/ramps.ts, RED_VIAL_SPECTRAL (provisional there, 2026-11-26).
RAMP = ["#5e4fa2", "#4d71b2", "#3b93ba", "#58b4ad", "#71c07d", "#99bb18", "#bcad2f", "#e79900",
        "#f7814c", "#e4564b", "#c5304b", "#9e0142"]  # fmt: skip
GREY = "#d2d2d2"


def _rgb(h: str) -> str:
    return ",".join(str(int(h[i : i + 2], 16)) for i in (1, 3, 5)) + ",255"


def _symbol(name: str, colour: str, width: float) -> str:
    return (
        f'<symbol type="line" name="{name}" alpha="1" clip_to_extent="1" force_rhr="0">'
        '<layer class="SimpleLine" enabled="1" pass="0" locked="0"><Option type="Map">'
        f'<Option name="line_color" type="QString" value="{_rgb(colour)}"/>'
        f'<Option name="line_width" type="QString" value="{width}"/>'
        '<Option name="line_width_unit" type="QString" value="MM"/>'
        '<Option name="capstyle" type="QString" value="round"/>'
        "</Option></layer></symbol>"
    )


def graduated_qml(field: str, breaks: list[float], vmax: float) -> str:
    """QGIS style: graduated line colours, class k from breaks[k]; higher values on top."""
    n = len(breaks)
    colours = RAMP if n == len(RAMP) else [RAMP[round(i * 11 / max(n - 1, 1))] for i in range(n)]
    uppers = [*breaks[1:], vmax]
    ranges = "".join(
        f'<range lower="{lo}" upper="{hi}" label="{lo:g} - {hi:g}" symbol="{k}" render="true"/>'
        for k, (lo, hi) in enumerate(zip(breaks, uppers, strict=True))
    )
    symbols = "".join(_symbol(str(k), c, 0.4) for k, c in enumerate(colours))
    order = f'"{field}"'
    return (
        '<!DOCTYPE qgis><qgis version="3.34" styleCategories="Symbology">'
        f'<renderer-v2 type="graduatedSymbol" attr="{field}" graduatedMethod="GraduatedColor" '
        'symbollevels="0" forceraster="0" enableorderby="1">'
        f"<ranges>{ranges}</ranges><symbols>{symbols}</symbols>"
        f"<source-symbol>{_symbol('0', RAMP[0], 0.4)}</source-symbol>"
        '<classificationMethod id="Quantile"><parameters><Option/></parameters>'
        '<labelFormat format="%1 - %2" labelprecision="3" trimtrailingzeroes="1"/>'
        "</classificationMethod>"
        f'<orderby><orderByClause asc="1" nullsFirst="0">{order}</orderByClause></orderby>'
        "</renderer-v2></qgis>"
    )


def single_qml(colour: str, width: float) -> str:
    return (
        '<!DOCTYPE qgis><qgis version="3.34" styleCategories="Symbology">'
        '<renderer-v2 type="singleSymbol" symbollevels="0" forceraster="0">'
        f"<symbols>{_symbol('0', colour, width)}</symbols></renderer-v2></qgis>"
    )


def _set_style(gpkg: Path, layer: str, qml: str, name: str, default: bool) -> None:
    con = sqlite3.connect(gpkg)
    con.execute(
        "CREATE TABLE IF NOT EXISTS layer_styles (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "f_table_catalog TEXT, f_table_schema TEXT, f_table_name TEXT, f_geometry_column TEXT, "
        "styleName TEXT, styleQML TEXT, styleSLD TEXT, useAsDefault BOOLEAN, description TEXT, "
        "owner TEXT, ui TEXT, update_time DATETIME)"
    )
    con.execute("DELETE FROM layer_styles WHERE f_table_name = ? AND styleName = ?", (layer, name))
    con.execute(
        "INSERT INTO layer_styles (f_table_catalog, f_table_schema, f_table_name, "
        "f_geometry_column, styleName, styleQML, styleSLD, useAsDefault, description, owner, "
        "update_time) VALUES ('', '', ?, 'geom', ?, ?, '', ?, 'bogota-syntax', '', ?)",
        (layer, name, qml, int(default), datetime.now(UTC).isoformat(timespec="seconds")),
    )
    con.commit()
    con.close()


def write() -> Path:
    cfg = load_etapas(ROOT)
    nets = {lay["network"] for lay in cfg["layers"]}
    out = None
    for name in sorted(nets):
        net = cfg["networks"][name]
        gdf = gpd.read_parquet(ROOT / net["input"])
        colour = net.get("colour_field")
        urb = gdf[gdf[colour]] if colour else gdf
        out = ROOT / "data/processed/qgis" / f"styling_{name}.gpkg"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.unlink(missing_ok=True)
        if colour:
            gdf.loc[~gdf[colour], ["segment_id", "geometry"]].to_file(out, layer="context")
            _set_style(out, "context", single_qml(GREY, 0.25), "context", True)
        for lay in [x for x in cfg["layers"] if x["network"] == name]:
            field = lay["style_field"]
            urb[["segment_id", field, "geometry"]].to_file(out, layer=lay["id"])
            vmax = float(urb[field].max())
            method = lay.get("classes", "quantile")
            breaks = lay.get("breaks") or class_breaks(urb[field], method, cfg["colour_classes"])
            _set_style(out, lay["id"], graduated_qml(field, breaks, vmax), method, True)
            # The other method as a second saved style, to compare in QGIS (Style > Load Style).
            other = "quantile" if method == "log" else "log"
            alt = class_breaks(urb[field], other, cfg["colour_classes"])
            _set_style(out, lay["id"], graduated_qml(field, alt, vmax), other, False)
        print(f"{out}: context + {len([x for x in cfg['layers'] if x['network'] == name])} layers")
    return out


def read() -> None:
    cfg = load_etapas(ROOT)
    for name in sorted({lay["network"] for lay in cfg["layers"]}):
        gpkg = ROOT / "data/processed/qgis" / f"styling_{name}.gpkg"
        con = sqlite3.connect(gpkg)
        rows = con.execute(
            "SELECT f_table_name, styleQML, update_time FROM layer_styles "
            "WHERE useAsDefault ORDER BY update_time"
        ).fetchall()
        con.close()
        latest = {t: (q, u) for t, q, u in rows}  # last saved wins
        for layer, (qml, when) in latest.items():
            if layer == "context":
                continue
            ranges = ET.fromstring(qml.split("?>")[-1].replace("<!DOCTYPE qgis>", "")).iter("range")
            lows = sorted(float(r.get("lower")) for r in ranges)
            print(f"# {layer} (saved {when})\nbreaks: [{', '.join(f'{v:.10g}' for v in lows)}]")


if __name__ == "__main__":
    {"write": write, "read": read}[sys.argv[1] if len(sys.argv) > 1 else "write"]()
