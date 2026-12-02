# -*- coding: utf-8 -*-
"""Output symbology: green catchment with area label, cyan drainage lines,
blue longest flow path and a red outlet ring."""

import logging
from qgis.core import (
    Qgis,
    QgsFillSymbol,
    QgsLineSymbol,
    QgsPalLayerSettings,
    QgsSingleSymbolRenderer,
    QgsTextBackgroundSettings,
    QgsTextFormat,
    QgsVectorLayerSimpleLabeling,
)
from qgis.PyQt.QtCore import QSizeF
from qgis.PyQt.QtGui import QColor, QFont

_LOG = logging.getLogger(__name__)

DEFAULT = {
    "catchment_color": "#0fff00",
    "catchment_opacity": 18,
    "outline_color": "#ffffff",
    "outline_width": 0.8,
    "drainage_color": "#00dfff",
    "drainage_width": 0.8,
    "lfp_color": "#000df6",
    "lfp_width": 1.0,
    "flowpath_color": "#000df6",
    "flowpath_width": 1.0,
    "label_area": True,
}

AREA_LABEL = (
    "'Catchment Area : ' || "
    'to_string(round(coalesce("area_km2", "area_calc"))) || \' Km2\''
)


def _pick(owner, enum_name, member, fallback):
    scope = getattr(owner, enum_name, None)
    if scope is not None and hasattr(scope, member):
        return getattr(scope, member)
    return fallback


RECTANGLE = _pick(
    Qgis,
    "TextBackgroundShape",
    "Rectangle",
    QgsTextBackgroundSettings.ShapeType.ShapeRectangle,
)
SIZE_BUFFER = _pick(
    Qgis,
    "BackgroundSizeType",
    "Buffer",
    QgsTextBackgroundSettings.SizeType.SizeBuffer,
)
OVER_POINT = _pick(
    Qgis,
    "LabelPlacement",
    "OverPoint",
    QgsPalLayerSettings.Placement.OverPoint,
)


def _rgba(color, opacity=100):
    c = QColor(color)
    c.setAlpha(int(round(255 * max(0, min(100, opacity)) / 100.0)))
    return "%d,%d,%d,%d" % (c.red(), c.green(), c.blue(), c.alpha())


def merged(style=None):
    out = dict(DEFAULT)
    out.update({k: v for k, v in (style or {}).items() if v is not None})
    return out


def _refresh_layer(layer):
    """Tell the layer tree and the map canvas the symbology changed."""
    layer.emitStyleChanged()
    layer.triggerRepaint()
    try:
        from qgis.utils import iface

        if iface and iface.layerTreeView():
            iface.layerTreeView().refreshLayerSymbology(layer.id())
    except Exception:
        _LOG.debug("Ignored failure in: step", exc_info=True)


def style_catchment(layer, style=None):
    s = merged(style)
    symbol = QgsFillSymbol.createSimple(
        {
            "color": _rgba(s["catchment_color"], s["catchment_opacity"]),
            "outline_color": _rgba(s["outline_color"]),
            "outline_width": str(s["outline_width"]),
            "outline_style": "solid",
            "joinstyle": "round",
        }
    )
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    if s.get("label_area", True):
        label_area(layer)
    else:
        layer.setLabelsEnabled(False)
    _refresh_layer(layer)


def label_area(layer):
    """'Catchment Area : 3040 Km2' in bold black on a yellow highlight."""
    fmt = QgsTextFormat()
    font = QFont()
    font.setBold(True)
    fmt.setFont(font)
    fmt.setSize(10)
    fmt.setColor(QColor("#000000"))
    bg = QgsTextBackgroundSettings()
    bg.setEnabled(True)
    bg.setType(RECTANGLE)
    bg.setSizeType(SIZE_BUFFER)
    bg.setSize(QSizeF(0.6, 0.25))
    bg.setFillColor(QColor("#ffff00"))
    bg.setStrokeWidth(0)
    fmt.setBackground(bg)
    settings = QgsPalLayerSettings()
    settings.isExpression = True
    settings.fieldName = AREA_LABEL
    settings.placement = OVER_POINT
    settings.centroidInside = True
    settings.setFormat(fmt)
    layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(True)


def _line(color, width):
    return QgsLineSymbol.createSimple(
        {
            "color": _rgba(color),
            "width": str(width),
            "capstyle": "round",
            "joinstyle": "round",
        }
    )


def style_drainage(layer, style=None):
    s = merged(style)
    symbol = _line(s["drainage_color"], s["drainage_width"])
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    _refresh_layer(layer)


def style_lfp(layer, style=None):
    s = merged(style)
    symbol = _line(s["lfp_color"], s["lfp_width"])
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    _refresh_layer(layer)


def style_flowpath(layer, style=None):
    s = merged(style)
    symbol = _line(s["flowpath_color"], s["flowpath_width"])
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))
    _refresh_layer(layer)


def style_chainage_points(layer):
    from qgis.core import (
        QgsMarkerSymbol,
        QgsSimpleMarkerSymbolLayer,
        QgsSingleSymbolRenderer,
        QgsTextFormat,
        QgsTextBufferSettings,
        QgsPalLayerSettings,
        QgsVectorLayerSimpleLabeling,
    )

    sym = QgsMarkerSymbol()
    sym.deleteSymbolLayer(0)

    # Layer 0: outer orange circle (size 2.4 mm, black border 0.2 mm)
    l_outer = QgsSimpleMarkerSymbolLayer.create(
        {
            "name": "circle",
            "size": "2.4",
            "color": "255,179,0,255",
            "outline_color": "0,0,0,255",
            "outline_style": "solid",
            "outline_width": "0.2",
            "joinstyle": "bevel",
            "cap_style": "square",
        }
    )
    sym.appendSymbolLayer(l_outer)

    # Layer 1: inner center dot (size 0.7 mm, black)
    l_inner = QgsSimpleMarkerSymbolLayer.create(
        {
            "name": "circle",
            "size": "0.7",
            "color": "0,0,0,255",
            "outline_color": "0,0,0,255",
            "outline_style": "solid",
            "outline_width": "0.2",
        }
    )
    sym.appendSymbolLayer(l_inner)

    layer.setRenderer(QgsSingleSymbolRenderer(sym))

    fmt = QgsTextFormat()
    font = QFont("Segoe UI", 8)
    fmt.setFont(font)
    fmt.setSize(8)
    fmt.setColor(QColor("#202124"))

    buf = QgsTextBufferSettings()
    buf.setEnabled(True)
    buf.setSize(1.0)
    buf.setColor(QColor("#ffffff"))
    fmt.setBuffer(buf)

    settings = QgsPalLayerSettings()
    settings.isExpression = True
    settings.fieldName = "to_string(round(\"chainage_km\", 2)) || ' km'"
    settings.setFormat(fmt)
    settings.placement = OVER_POINT
    layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(False)
    _refresh_layer(layer)
