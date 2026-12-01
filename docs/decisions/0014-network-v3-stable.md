# ADR-0014: Network v3: IDECA background on the SDP foreground, plus an OSM ring; first stable release

- **Status:** Accepted
- **Date:** 2026-12-01
- **Related:** ADR-0004 (extent), ADR-0007 (stitching, its extent reused), ADR-0009 and ADR-0011 (measures), ADR-0010 (v1, superseded for publishing), ADR-0012 (foreground)

## Context

v1 (ADR-0010) is the Malla Vial Integral (MVI) of the Infraestructura de Datos Espaciales para el Distrito Capital (IDECA), cleaned by neatnet and stopped at the Bogotá limit. Two things were wrong with it for publishing. Arterials came out as neatnet's guesses at dual carriageways and interchanges, not as the roads the city plans for. And every segment near the limit lost the streets beyond it, so its centrality was too low (edge effect).

ADR-0012 already gives a clean foreground of arterials: the Eje Vial of the Secretaría Distrital de Planeación (SDP), corrected with the arterial polygons of the Plan de Ordenamiento Territorial (POT). What was missing was a way to hang the local MVI streets on that foreground, and to give the outer segments something to route through. The aim for the ring was set on 2026-11-30: inner segments should get close-to-correct values. The ring does not have to be a good network in itself, but it must have no islands outside Bogotá and little neatnet distortion to justify.

Versions: a whole number is an automated run (v2, v3), a decimal a run with reviewed manual edits (v3.1). Each version writes `data/processed/network_vN.json` with its parameters, git commit and counts. The scripts are in `scripts/network/`; its README gives the run order.

## Decision

Network v3 is the published network and the basis of release v1.0.0. It is built in two stages.

**v2: background on the foreground (`scripts/network/background_*.py`, `stage_network_v2.py`).** Steps B to F are drawn in `scripts/network/background_pipeline.md`.

1. The foreground (ADR-0012) is kept as it is.
2. MVI segments inside the POT polygons are removed; those crossing a polygon edge are cut there and connected to the foreground by rule (touch, junction, pair, extend, fallback).
3. neatnet cleans the background with private blocks as its exclusion mask: lots of the Unidad Administrativa Especial de Catastro Distrital (UAECD) with `LOTDISTRIT = 0`, merged by `MANZCODIGO` and shrunk 1 m (source `uaecd_lote`, CC BY 4.0). Threshold 7.489 and consolidation 10 m, as v1.
4. The original foreground is put back over neatnet's output, and loose background ends are snapped onto it within 25 m.

**v3: OpenStreetMap (OSM) ring (`osm_ring.py`, `osm_seam.py`, `stage_network_v3.py`).**

1. OSM streets over the stitch extent of ADR-0007 (urban perimeter + 10 km) outside Bogotá, so routes up to the 10 km radius can leave the city.
2. neatnet over the ring with a "thin" mask: every street face at least 15 m wide (2 × area ÷ perimeter), shrunk 1 m. Only thin strips can collapse, such as the gap between two carriageways or a slip-road triangle. This moved 4% of the ring's length by more than 5 m (`ring_moved_share` in `ring-thin.json`).
3. Seam at the Bogotá limit. Each OSM end on the limit bends onto v2, never the other way.
   - Target: the v2 line end whose heading is within 30°, scored by turn and distance. Failing that, the nearest point on a v2 line (a T-junction).
   - Snap distance: 40 m, with 150 m as a fallback for trunk roads (Vía a Villavicencio).
   - The bend fades in over 150 m on trunk, primary and secondary roads and over 40 m on the rest, and over at least three times the shift.
   - Chains are then merged, so a junction exists only where three or more lines meet. A chain of OSM and v2 lines is tagged `mixed`.
4. Islands: only pieces made entirely of OSM lines are dropped, and only after the seam. A piece that touches v2 is kept, because joining can connect it.
5. `urbano`: a segment's midpoint lies in the SDP urban perimeter. This is exactly the live rule of `centrality --area city`. Every segment is published; urbano segments take the colour ramp and the rest are grey context (Sumapaz, the eastern hills, the ring).
6. `boundary_dist_m` in v3 is the distance to the edge of the network (stitch extent united with Bogotá), not to the Bogotá limit as in v1.

Result (`network_v3.json`): 126,917 segments and 10,832.59 km, of which 104,910 segments and 7,108.95 km are urbano. There are 143 pieces, and the main piece holds 98.03% of the length. Seam (`ring-thin_seam.json`): of 163 OSM ends on the limit, 113 joined a v2 line end, 36 the middle of a v2 line and 14 nothing. None of the 18 main-road ends was left unjoined. The median turn is 2.4° and the median bend 3.9 m.

**Centrality** is ADR-0009 and ADR-0011 on v3, with radii 400, 800, 1200, 1600, 2000, 5000 and 10000 m in one cityseer run. cityseer cuts each simplest-path search at the largest radius in the run. A street counts at the largest radius if any simplest route to it fits inside that radius. At a smaller radius it counts only if its overall simplest route fits, so smaller radii come out lower than a run of their own would give. This is accepted. Within 9 km of the centre, adding 5 km to a 2 km run gives the following (`scripts/network/radius_cutoff_check.py`):

| 2 km measure | rank correlation | live segments in the same colour class | off by two or more classes |
| --- | --- | --- | --- |
| harmonic | 0.990 | 67.7% | 1.8% |
| betweenness | 0.987 | 75.0% | 2.5% |

Values are therefore compared only between runs with the same radius list.

**Publishing** (`bogota-syntax publish`, `config/etapas.yaml`): harmonic closeness and betweenness at 800, 2000, 5000 and 10000 m, as PMTiles plus `etapas.json` for bogota-atlas. There are 12 colour classes. Harmonic uses quantiles. Betweenness uses log steps: zero, then equal steps on log10(1 + x) between the 10th and 99.5th percentiles of the positive values. Breaks tuned in QGIS (`scripts/qgis_styles.py`) override both.

## Alternatives considered

- **No ring (v2 as published).** It keeps the edge effect at the Bogotá limit.
- **A neatnet mask from OSM buildings** (faces holding a building). It moved much more of the ring than the thin mask, because rural faces have few mapped buildings.
- **Straight connectors from OSM ends to the nearest v2 point.** Main roads met v2 at sharp angles, and each connector added a node between intersections.
- **Dropping islands before the seam.** It lost pieces that the seam would have connected through v2.
- **One cityseer run per radius.** Every radius would use the same definition, but it costs one run per radius, and the check above shows the map barely changes.

## Consequences

- v1.0.0 publishes v3. v1 and v2 stay on disk for comparison. The `dev-*` pre-releases (v2 and an earlier v3 without 10 km) stay as they are.
- The ring changes little at small radii. Within 1 km of the limit, the median v3 ÷ v2 ratio is at most 1.004 up to 2 km (`scripts/network/compare_v2_v3.py`). Its effect is at 5 and 10 km. These runs cannot measure it there, because v2 ran up to 5 km and v3 up to 10 km.
- Some seam joins sit on short OSM stubs, where the bend cannot spread past the next junction. They are left for the v3.1 manual edits, together with the review layers in `data/scratch/osm_ring/ring-thin_seam_review.gpkg`.
- The v2 and v3 pipeline lives in `scripts/network/`, outside the CLI and without tests. Moving it into `src/` is future work. So is the known `join.candidates` bug in the shelved `src/bogota_syntax/join.py`.
- The `uaecd_lote` source is listed in `config/sources.yaml`, but v2 used bogota-pop's interim copy (vigencia 2026-10); `ingest uaecd_lote` has not been run here.
