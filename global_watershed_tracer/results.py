# -*- coding: utf-8 -*-
"""Turns API answers into styled, measured QGIS layers."""

import logging
import math
import os
import time

from qgis.core import (
    QgsCategorizedSymbolRenderer,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsFeature,
    QgsGeometry,
    QgsMarkerSymbol,
    QgsPointXY,
    QgsProject,
    QgsRendererCategory,
    QgsVectorFileWriter,
    QgsVectorLayer,
)

from . import api
from .compat import (
    MSG_WARNING,
    OVERWRITE_FILE,
    OVERWRITE_LAYER,
    WRITER_NO_ERROR,
    log,
    make_field,
)

_LOG = logging.getLogger(__name__)

WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")


def transform_in_place(geom, xform, what="feature"):
    """Reproject ``geom`` with ``xform``; True on success.

    On failure the geometry must NOT be used: it would still be in its
    source coordinates (e.g. UTM metres) while the caller treats it as
    latitude/longitude, which silently ruins every area and length.
    """
    from qgis.core import Qgis, QgsCsException

    try:
        result = geom.transform(xform)
    except QgsCsException as exc:
        log(
            "Skipped a %s that could not be reprojected: %s" % (what, exc),
            MSG_WARNING,
        )
        return False
    ok = getattr(getattr(Qgis, "GeometryOperationResult", None), "Success", 0)
    if result not in (0, ok):
        log(
            "Skipped a %s that could not be reprojected (code %s)."
            % (what, result),
            MSG_WARNING,
        )
        return False
    return True


GROUP_NAME = "Global Watersheds"
CREDIT = (
    "Global Watersheds API by Matthew Heberger (mghydro.com), based on "
    "MERIT-Hydro and MERIT-Basins. Cite: Heberger, Matthew. 2022. Global "
    "Watersheds (web application). https://mghydro.com/watersheds."
)


def distance_area():
    da = QgsDistanceArea()
    da.setSourceCrs(WGS84, QgsProject.instance().transformContext())
    da.setEllipsoid("WGS84")
    return da


def fmt_km(km):
    km = api.to_float(km)
    if km is None:
        return "-"
    if km >= 100:
        return "{:,.0f} km".format(km)
    if km >= 1:
        return "{:,.1f} km".format(km)
    return "{:,.0f} m".format(km * 1000.0)


def fmt_area(km2):
    km2 = api.to_float(km2)
    if km2 is None:
        return "-"
    if km2 >= 100:
        return "{:,.0f} km\u00b2".format(km2)
    return "{:,.2f} km\u00b2".format(km2)


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1)
        * math.cos(p2)
        * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


# ------------------------------------------------------------------ layers


def _memory_layer(geom_type, name, fields):
    layer = QgsVectorLayer("%s?crs=EPSG:4326" % geom_type, name, "memory")
    layer.dataProvider().addAttributes(fields)
    layer.updateFields()
    md = layer.metadata()
    md.setAbstract(CREDIT)
    md.setRights(
        [
            "Data: MERIT-Hydro / MERIT-Basins via the Global "
            "Watersheds API (mghydro.com). No guarantee of correctness;"
            " check the results before use."
        ]
    )
    layer.setMetadata(md)
    return layer


def _fill(layer, features):
    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


def slope_field_definitions():
    """Slope, elevation drop, and time of concentration fields (only created
    when
    DEM is used).
    """
    return [
        make_field("elev_head_m", "double", 20, 1),
        make_field("elev_out_m", "double", 20, 1),
        make_field("elev_drop_m", "double", 20, 1),
        make_field("nat_slp_mkm", "double", 20, 2),
        make_field("nat_slp_pct", "double", 20, 2),
        make_field("eq_slp_mkm", "double", 20, 2),
        make_field("eq_slp_pct", "double", 20, 2),
        make_field("cwc_slp_mkm", "double", 20, 3),
        make_field("cwc_slp_pct", "double", 20, 3),
        make_field("ts_slp_mkm", "double", 20, 2),
        make_field("tc_kirpich_hr", "double", 20, 2),
        make_field("tc_bransby_hr", "double", 20, 2),
        make_field("dem_used", "text", 60),
    ]


def watershed_fields(has_slope=False):
    fields = [
        make_field("area_km2", "double", 20, 3),
        make_field("area_calc", "double", 20, 3),
        make_field("perim_km", "double", 20, 3),
        make_field("out_lat", "double", 20, 6),
        make_field("out_lon", "double", 20, 6),
        make_field("click_lat", "double", 20, 6),
        make_field("click_lon", "double", 20, 6),
        make_field("precision", "text", 10),
        make_field("created", "text", 25),
        make_field("compactness", "double", 20, 3),
        make_field("form_factor", "double", 20, 3),
        make_field("circ_ratio", "double", 20, 3),
        make_field("elong_ratio", "double", 20, 3),
        make_field("drain_density", "double", 20, 3),
        make_field("lfp_km", "double", 20, 3),
        make_field("flood_regime", "text", 40),
    ]
    if has_slope:
        fields.extend(slope_field_definitions())
    return fields


def reach_fields(with_distance=False):
    fields = [
        make_field("comid", "long"),
        make_field("sorder", "int"),
        make_field("length_km", "double", 20, 3),
    ]
    if with_distance:
        fields.append(make_field("dist_km", "double", 20, 3))
    return fields


def watershed_attributes(
    geom, props, click, precision, da, extra=None, has_slope=False
):
    area_calc = da.measureArea(geom) / 1e6
    perim = da.measurePerimeter(geom) / 1000.0
    extra = extra or {}
    attrs = [
        api.to_float(
            api.prop(
                props, "area_km2", "area", "areasqkm", "area_sqkm", "uparea"
            )
        ),
        round(area_calc, 3),
        round(perim, 3),
        api.to_float(api.prop(props, "outlet_lat", "outlet_latitude", "lat")),
        api.to_float(
            api.prop(
                props,
                "outlet_lng",
                "outlet_lon",
                "outlet_longitude",
                "lng",
                "lon",
            )
        ),
        click[0],
        click[1],
        precision,
        time.strftime("%Y-%m-%d %H:%M:%S"),
        extra.get("compactness"),
        extra.get("form_factor"),
        extra.get("circ_ratio"),
        extra.get("elong_ratio"),
        extra.get("drain_density"),
        extra.get("lfp_km"),
        extra.get("flood_regime"),
    ]
    if has_slope:
        attrs.extend(
            [
                extra.get("elev_head_m"),
                extra.get("elev_out_m"),
                extra.get("elev_drop_m"),
                extra.get("nat_slope_mkm"),
                extra.get("nat_slope_pct"),
                extra.get("eq_slope_mkm"),
                extra.get("eq_slope_pct"),
                extra.get("cwc_slope_mkm"),
                extra.get("cwc_slope_pct"),
                extra.get("ts_slope_mkm"),
                extra.get("tc_kirpich_hr"),
                extra.get("tc_bransby_hr"),
                extra.get("dem_used"),
            ]
        )
    return attrs


def chainage_fields():
    return [
        make_field("station", "int"),
        make_field("chainage_km", "double", 20, 3),
        make_field("chainage_m", "double", 20, 1),
        make_field("li_km", "double", 20, 3),
        make_field("elev_m", "double", 20, 2),
        make_field("elev_diff_m", "double", 20, 3),
        make_field("di_sum_m", "double", 20, 3),
        make_field("li_x_di", "double", 20, 3),
        make_field("role", "text", 40),
    ]


def make_chainage_points_layer(samples, name="Chainage Stations", cat_id=None):
    """Builds a memory point layer with CWC Table A-1 station data."""
    if not samples:
        return None
    valid = [(d, z, lon, lat) for d, z, lon, lat in samples if z is not None]
    if len(valid) < 2:
        return None

    # Orient chainage starting from Bridge Site / Outlet (0.000 km) up to
    # Headwater
    # to match Indian CWC Table A-1 standard:
    if valid[0][1] > valid[-1][1]:
        total_d = samples[-1][0]
        samples = [
            (round(total_d - d, 5), z, lon, lat)
            for (d, z, lon, lat) in reversed(samples)
        ]
        valid = [
            (d, z, lon, lat) for (d, z, lon, lat) in samples if z is not None
        ]

    z_datum = valid[0][1]
    fields = chainage_fields()
    if cat_id is not None:
        fields = [make_field("catchment_id", "text", 50)] + fields
    layer = _memory_layer("Point", name, fields)

    features = []
    prev_d = None
    prev_di = None

    for idx, (d_km, z, lon, lat) in enumerate(samples):
        if z is None:
            continue
        d_m = d_km * 1000.0
        li_km = abs(d_km - prev_d) if prev_d is not None else 0.0
        di_m = round(z - z_datum, 3)
        di_sum_m = round(prev_di + di_m, 3) if prev_di is not None else 0.0
        li_x_di = round(li_km * di_sum_m, 4) if prev_di is not None else 0.0

        if idx == 0:
            role = "Outlet / Bridge Site"
        elif idx == len(samples) - 1:
            role = "Ridge / Headwater"
        else:
            role = "Station %d" % (idx + 1)

        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(lon, lat)))
        attrs = [
            idx + 1,
            round(d_km, 3),
            round(d_m, 1),
            round(li_km, 3),
            round(z, 2),
            di_m,
            di_sum_m,
            li_x_di,
            role,
        ]
        if cat_id is not None:
            attrs = [str(cat_id)] + attrs
        f.setAttributes(attrs)
        features.append(f)
        prev_d = d_km
        prev_di = di_m

    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    from . import styles

    styles.style_chainage_points(layer)
    return layer


def make_watershed_layer(items, click, precision, name, da, extra=None):
    extra = extra or {}
    has_slope = bool(
        extra.get("has_slope") or (extra.get("elev_head_m") is not None)
    )
    layer = _memory_layer(
        "MultiPolygon", name, watershed_fields(has_slope=has_slope)
    )
    feats = api.make_features(
        items,
        layer.fields(),
        lambda g, p: watershed_attributes(
            g, p, click, precision, da, extra, has_slope=has_slope
        ),
    )
    return _fill(layer, feats)


def orient_reach_downstream(
    geom, outlet_lat=None, outlet_lon=None, da=None, dem_layer=None
):
    """Orient line geometry so it flows from upstream to downstream.
    Delegates to intelligent stream orientation in hydro.py.
    """
    if not geom or geom.isEmpty():
        return geom
    from . import hydro

    outlet = (
        (outlet_lat, outlet_lon)
        if (outlet_lat is not None and outlet_lon is not None)
        else None
    )
    res = hydro.orient_streams_downstream(
        [(geom, {})], outlet=outlet, da=da, dem_layer=dem_layer
    )
    return res[0][0] if res else geom


def make_reach_layer(
    items, name, da, reverse_drainage=True, outlet=None, dem_layer=None
):
    from . import hydro

    if reverse_drainage and items:
        items = hydro.orient_streams_downstream(
            items, outlet=outlet, da=da, dem_layer=dem_layer
        )
    layer = _memory_layer("MultiLineString", name, reach_fields())
    feats = []
    for g, props in items:
        feat = QgsFeature(layer.fields())
        feat.setGeometry(g)
        feat.setAttributes(
            [
                api.to_int(api.prop(props, "comid", "hyriv_id", "id")),
                api.to_int(api.prop(props, "sorder", "strahler", "order")),
                round(da.measureLength(g) / 1000.0, 3),
            ]
        )
        feats.append(feat)
    return _fill(layer, feats)


def order_flowpath(items, click_lat, click_lon):
    """Merge the reaches and orient the path from the click downstream.

    Returns (merged QgsGeometry, items sorted from the click downstream).
    """
    if not items:
        return QgsGeometry(), []
    merged = QgsGeometry.collectGeometry([g for g, _ in items]).mergeLines()
    if merged.isMultipart():
        parts = merged.asMultiPolyline()
        longest = max(parts, key=len)
        merged = QgsGeometry.fromPolylineXY(longest)
    line = merged.asPolyline()
    if len(line) >= 2:
        d_start = haversine_m(click_lat, click_lon, line[0].y(), line[0].x())
        d_end = haversine_m(click_lat, click_lon, line[-1].y(), line[-1].x())
        if d_end < d_start:
            merged = QgsGeometry.fromPolylineXY(list(reversed(line)))

    def position(item):
        geom = item[0]
        pts = (
            geom.asMultiPolyline()
            if geom.isMultipart()
            else [geom.asPolyline()]
        )
        firsts = [
            merged.lineLocatePoint(QgsGeometry.fromPointXY(p[0]))
            for p in pts
            if p
        ]
        lasts = [
            merged.lineLocatePoint(QgsGeometry.fromPointXY(p[-1]))
            for p in pts
            if p
        ]
        values = [v for v in firsts + lasts if v >= 0]
        return min(values) if values else float("inf")

    return merged, sorted(items, key=position)


def make_flowpath_layer(items, name, da, click):
    ordered = order_flowpath(items, click[0], click[1])[1]
    layer = _memory_layer("MultiLineString", name, reach_fields(True))
    fields = layer.fields()
    feats, total = [], 0.0
    for geom, props in ordered:
        length = da.measureLength(geom) / 1000.0
        feat = QgsFeature(fields)
        feat.setGeometry(geom)
        feat.setAttributes(
            [
                api.to_int(api.prop(props, "comid", "hyriv_id", "id")),
                api.to_int(api.prop(props, "sorder", "strahler", "order")),
                round(length, 3),
                round(total, 3),
            ]
        )
        total += length
        feats.append(feat)
    return _fill(layer, feats)


def make_points_layer(click, snapped, name):
    layer = _memory_layer(
        "Point",
        name,
        [
            make_field("role", "text", 20),
            make_field("lat", "double", 20, 6),
            make_field("lon", "double", 20, 6),
        ],
    )
    feats = []
    for role, pt in (("Clicked point", click), ("Snapped outlet", snapped)):
        if pt is None or pt[0] is None or pt[1] is None:
            continue
        f = QgsFeature(layer.fields())
        f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(pt[1], pt[0])))
        f.setAttributes([role, pt[0], pt[1]])
        feats.append(f)
    return _fill(layer, feats)


# ------------------------------------------------------------------ styles


def style_points(layer):
    clicked = QgsMarkerSymbol.createSimple(
        {
            "name": "circle",
            "color": "255,255,255,230",
            "outline_color": "#d7191c",
            "outline_width": "0.8",
            "size": "3.6",
        }
    )
    snapped = QgsMarkerSymbol.createSimple(
        {
            "name": "circle",
            "color": "#d7191c",
            "outline_color": "white",
            "outline_width": "0.5",
            "size": "3.0",
        }
    )
    layer.setRenderer(
        QgsCategorizedSymbolRenderer(
            "role",
            [
                QgsRendererCategory("Clicked point", clicked, "Clicked point"),
                QgsRendererCategory(
                    "Snapped outlet", snapped, "Snapped outlet"
                ),
            ],
        )
    )

    try:
        from qgis.core import (
            QgsPalLayerSettings,
            QgsTextBufferSettings,
            QgsTextFormat,
            QgsVectorLayerSimpleLabeling,
        )
        from qgis.PyQt.QtGui import QColor, QFont

        fmt = QgsTextFormat()
        font = QFont("Segoe UI", 8)
        font.setBold(True)
        fmt.setFont(font)
        fmt.setSize(8)
        fmt.setColor(QColor("#b71c1c"))

        buf = QgsTextBufferSettings()
        buf.setEnabled(True)
        buf.setSize(1.0)
        buf.setColor(QColor("#ffffff"))
        fmt.setBuffer(buf)

        settings = QgsPalLayerSettings()
        settings.fieldName = "role"
        settings.setFormat(fmt)
        settings.placement = QgsPalLayerSettings.Placement.OverPoint
        layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
        layer.setLabelsEnabled(True)
    except Exception:
        _LOG.debug("Ignored failure in: step", exc_info=True)

    layer.emitStyleChanged()
    layer.triggerRepaint()
    try:
        from qgis.utils import iface

        if iface and iface.layerTreeView():
            iface.layerTreeView().refreshLayerSymbology(layer.id())
    except Exception:
        _LOG.debug("Ignored failure in: step", exc_info=True)


def main_rivers_filter(layer, orders=4):
    """Show only the largest stream orders, like the web app does."""
    values = [
        v
        for v in (api.to_float(f["sorder"]) for f in layer.getFeatures())
        if v is not None
    ]
    if values:
        lowest = max(1, int(max(values)) - (orders - 1))
        layer.setSubsetString('"sorder" >= %d' % lowest)


# ------------------------------------------------------------------ project


def add_to_project(title, layers):
    """Add layers (top to bottom) to a sub-group of 'Global Watersheds'."""
    project = QgsProject.instance()
    root = project.layerTreeRoot()
    group = root.findGroup(GROUP_NAME) or root.insertGroup(0, GROUP_NAME)
    sub = group.insertGroup(0, title)
    for layer in layers:
        project.addMapLayer(layer, False)
        sub.addLayer(layer)
    return sub


def remove_group(group):
    if group is None:
        return
    project = QgsProject.instance()
    ids = [n.layerId() for n in group.findLayers()]
    parent = group.parent()
    if parent is not None:
        parent.removeChildNode(group)
    project.removeMapLayers(ids)
    root_group = project.layerTreeRoot().findGroup(GROUP_NAME)
    if root_group is not None and not root_group.children():
        project.layerTreeRoot().removeChildNode(root_group)


def extent_in_canvas(layers, canvas):
    rect = None
    for layer in layers:
        if layer is None or layer.featureCount() == 0:
            continue
        ext = layer.extent()
        if rect is None:
            rect = ext
        else:
            rect.combineExtentWith(ext)
    if rect is None:
        return None
    dst = canvas.mapSettings().destinationCrs()
    if dst != WGS84:
        rect = QgsCoordinateTransform(
            WGS84, dst, QgsProject.instance()
        ).transformBoundingBox(rect)
    rect.scale(1.15)
    return rect


# ------------------------------------------------------------------ export

FORMATS = {
    "GeoPackage": ("GPKG", ".gpkg"),
    "Shapefile": ("ESRI Shapefile", ".shp"),
    "KML": ("KML", ".kml"),
    "GeoJSON": ("GeoJSON", ".geojson"),
}


def export_layers(named_layers, path, fmt):
    """Write layers ({suffix: layer}). Returns list of written paths."""
    driver, ext = FORMATS[fmt]
    base, _ = os.path.splitext(path)
    written = []
    first = True
    for suffix, layer in named_layers.items():
        if layer is None:
            continue
        subset = layer.subsetString()
        if subset:
            layer.setSubsetString("")  # downloads hold every reach
        try:
            opts = QgsVectorFileWriter.SaveVectorOptions()
            opts.driverName = driver
            opts.fileEncoding = "UTF-8"
            if fmt == "GeoPackage":
                target = base + ext
                opts.layerName = suffix
                opts.actionOnExistingFile = (
                    OVERWRITE_FILE if first else OVERWRITE_LAYER
                )
            else:
                target = "%s_%s%s" % (base, suffix, ext)
            result = QgsVectorFileWriter.writeAsVectorFormatV3(
                layer, target, QgsProject.instance().transformContext(), opts
            )
            if result[0] != WRITER_NO_ERROR:
                raise IOError(result[1] or "could not write %s" % target)
            if target not in written:
                written.append(target)
            first = False
        finally:
            if subset:
                layer.setSubsetString(subset)
    return written
