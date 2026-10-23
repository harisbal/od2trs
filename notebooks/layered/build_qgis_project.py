"""QGIS project and map images of the tours written by tours_to_qgis.py.

usage: QT_QPA_PLATFORM=offscreen /usr/bin/python3 build_qgis_project.py [RUN_DIR]

Writes RUN_DIR/qgis/tours.qgz (an OpenStreetMap layer, the zones, and the legs of the 4-leg and
5-leg tours coloured by leg number) and tours_4legs.png / tours_5legs.png. Needs PyQGIS, which
is outside the project's virtual environment.
"""

import sys
from pathlib import Path

from qgis.core import (
    QgsApplication,
    QgsCategorizedSymbolRenderer,
    QgsLineSymbol,
    QgsMapRendererParallelJob,
    QgsMapSettings,
    QgsProject,
    QgsRasterLayer,
    QgsRendererCategory,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QSize
from qgis.PyQt.QtGui import QColor

DEFAULT_RUN = (
    Path(__file__).parents[2] / "validation/matsim_berlin/runs/berlin-1pct-h3r7-veh-intra-l6"
)
LEG_COLOURS = ["#1b9e77", "#d95f02", "#7570b3", "#e7298a", "#e6ab02", "#666666"]
OSM = "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmax=19&zmin=0"


def legs_layer(gpkg: Path, n: int) -> QgsVectorLayer:
    layer = QgsVectorLayer(
        f"{gpkg}|layername=legs|subset=legs = {n}", f"{n}-leg tours: legs", "ogr"
    )
    categories = []
    for leg in range(1, n + 1):
        symbol = QgsLineSymbol.createSimple(
            {"line_color": LEG_COLOURS[leg - 1], "line_width": "0.35"}
        )
        symbol.setOpacity(0.45)
        categories.append(QgsRendererCategory(leg, symbol, f"leg {leg}"))
    layer.setRenderer(QgsCategorizedSymbolRenderer("leg", categories))
    return layer


def main(run: Path) -> None:
    app = QgsApplication([], False)
    app.initQgis()
    gpkg = run / "qgis/tours.gpkg"
    project = QgsProject.instance()
    project.setCrs(QgsVectorLayer(f"{gpkg}|layername=zones", "z", "ogr").crs())

    zones = QgsVectorLayer(f"{gpkg}|layername=zones", "zones", "ogr")
    zones.renderer().symbol().setColor(QColor(0, 0, 0, 0))
    zones.renderer().symbol().symbolLayer(0).setStrokeColor(QColor("#bbbbbb"))
    zones.renderer().symbol().symbolLayer(0).setStrokeWidth(0.1)
    legs = {n: legs_layer(gpkg, n) for n in (4, 5)}
    osm = QgsRasterLayer(OSM, "OpenStreetMap", "wms")

    layers = [legs[5], legs[4], zones, osm]  # top first
    for layer in layers:
        project.addMapLayer(layer)
    legs[4].setCustomProperty("skipMe", True)
    root = project.layerTreeRoot()
    root.findLayer(legs[4].id()).setItemVisibilityChecked(False)
    project.write(str(run / "qgis/tours.qgz"))

    background = QColor("#ffffff")
    for n in (4, 5):
        settings = QgsMapSettings()
        settings.setLayers([legs[n], zones])
        settings.setDestinationCrs(project.crs())
        settings.setExtent(zones.extent().scaled(1.03))
        settings.setOutputSize(QSize(1800, 1800))
        settings.setBackgroundColor(background)
        job = QgsMapRendererParallelJob(settings)
        job.start()
        job.waitForFinished()
        job.renderedImage().save(str(run / f"qgis/tours_{n}legs.png"))
        print(run / f"qgis/tours_{n}legs.png")
    app.exitQgis()


if __name__ == "__main__":
    main(Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_RUN)
