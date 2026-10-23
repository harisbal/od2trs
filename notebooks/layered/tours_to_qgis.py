"""Truth tours of a validation run as a GeoPackage for QGIS.

usage: python tours_to_qgis.py [RUN_DIR] [LEGS ...]

Writes RUN_DIR/qgis/tours.gpkg with the layers
    zones   the zone polygons (H3 cells, or points if the zone is not an H3 index)
    tours   one polyline per tour through the zone centroids, home -> ... -> home
    legs    one straight line per leg (intrazonal legs have none), with its index, purpose,
            direction and time period
for the tours with the given number of legs (default 4 5). Coordinates are in the CRS of
`zones_info.csv` (EPSG:25832). Build the QGIS project with `build_qgis_project.py`.
"""

import sys
from pathlib import Path

import geopandas as gpd
import h3
import pandas as pd
from shapely.geometry import LineString, Point, Polygon

CRS = "EPSG:25832"
DEFAULT_RUN = (
    Path(__file__).parents[2] / "validation/matsim_berlin/runs/berlin-1pct-h3r7-veh-intra-l6"
)


def zone_geometry(zones: pd.DataFrame):
    """H3 cell polygons projected to CRS; the centroid point for any other zone name."""
    try:
        cells = [
            Polygon([(lng, lat) for lat, lng in h3.cell_to_boundary(z)]) for z in zones["Zone"]
        ]
        return gpd.GeoSeries(cells, crs="EPSG:4326").to_crs(CRS)
    except ValueError:
        return gpd.GeoSeries(
            [Point(x, y) for x, y in zip(zones["X"], zones["Y"], strict=True)], crs=CRS
        )


def main(run: Path, legs: list[int]) -> None:
    zones = pd.read_csv(run / "inputs/zones_info.csv")
    xy = {z: (x, y) for z, x, y in zip(zones["Zone"], zones["X"], zones["Y"], strict=True)}
    truth = pd.read_parquet(run / "truth_tours.parquet")
    truth = truth[truth["Nolegs"].isin(legs)].reset_index()
    id_col = truth.columns[0]

    tours, leg_rows, intrazonal = [], [], 0
    for t in truth.itertuples(index=False):
        d = t._asdict()
        nodes = [*d["Origs"], d["Origs"][0]]
        tours.append(
            {
                "tour": d[id_col],
                "person": d["Person"],
                "legs": d["Nolegs"],
                "chain": ">".join(a[0] for a in d["Acts"]),
                "periods": ">".join(d["Timeperiods"]),
                "distance_m": d["Distance"],
                "geometry": LineString([xy[z] for z in nodes]) if len(set(nodes)) > 1 else None,
            }
        )
        for i in range(d["Nolegs"]):
            a, b = nodes[i], nodes[i + 1]
            if a == b:  # intrazonal: no line to draw
                intrazonal += 1
                continue
            leg_rows.append(
                {
                    "tour": d[id_col],
                    "legs": d["Nolegs"],
                    "leg": i + 1,
                    "purpose": d["Purposes"][i],
                    "direction": d["Directions"][i],
                    "period": d["Timeperiods"][i],
                    "geometry": LineString([xy[a], xy[b]]),
                }
            )

    out = run / "qgis"
    out.mkdir(exist_ok=True)
    gpkg = out / "tours.gpkg"
    gpkg.unlink(missing_ok=True)
    gpd.GeoDataFrame(zones[["Zone"]], geometry=zone_geometry(zones), crs=CRS).to_file(
        gpkg, layer="zones", driver="GPKG"
    )
    tour_layer = gpd.GeoDataFrame(tours, crs=CRS)
    tour_layer[tour_layer.geometry.notna()].to_file(gpkg, layer="tours", driver="GPKG")
    leg_layer = gpd.GeoDataFrame(leg_rows, crs=CRS)
    leg_layer.to_file(gpkg, layer="legs", driver="GPKG")
    print(gpkg)
    print(
        truth["Nolegs"].value_counts().sort_index().to_dict(),
        "tours;",
        intrazonal,
        "intrazonal legs not drawn",
    )


if __name__ == "__main__":
    args = sys.argv[1:]
    run = Path(args[0]) if args else DEFAULT_RUN
    main(run, [int(a) for a in args[1:]] or [4, 5])
