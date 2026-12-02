# -*- coding: utf-8 -*-
"""Helpers so one code base runs on QGIS 3.22+ (Qt5) and QGIS 4 (Qt6)."""

from qgis.core import (
    Qgis,
    QgsFeatureSink,
    QgsField,
    QgsMessageLog,
    QgsProcessing,
    QgsProcessingParameterDefinition,
    QgsProcessingParameterNumber,
    QgsTask,
    QgsVectorFileWriter,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QMetaType

try:
    from qgis.PyQt.QtWidgets import QAction  # noqa: F401
except ImportError:  # pragma: no cover - PyQt6 moved QAction to QtGui
    from qgis.PyQt.QtGui import QAction  # noqa: F401

LOG_TAG = "Global Watershed Tracer"


def _pick(new_owner, new_enum, member, old_value):
    scope = getattr(new_owner, new_enum, None)
    if scope is not None and hasattr(scope, member):
        return getattr(scope, member)
    return old_value


GEOM_POINT = _pick(
    Qgis, "GeometryType", "Point", QgsWkbTypes.GeometryType.PointGeometry
)
GEOM_LINE = _pick(
    Qgis, "GeometryType", "Line", QgsWkbTypes.GeometryType.LineGeometry
)
GEOM_POLYGON = _pick(
    Qgis, "GeometryType", "Polygon", QgsWkbTypes.GeometryType.PolygonGeometry
)

WKB_POINT = _pick(Qgis, "WkbType", "Point", QgsWkbTypes.Type.Point)
WKB_MULTILINE = _pick(
    Qgis, "WkbType", "MultiLineString", QgsWkbTypes.Type.MultiLineString
)
WKB_MULTIPOLYGON = _pick(
    Qgis, "WkbType", "MultiPolygon", QgsWkbTypes.Type.MultiPolygon
)

MSG_INFO = Qgis.MessageLevel.Info
MSG_WARNING = Qgis.MessageLevel.Warning
MSG_CRITICAL = Qgis.MessageLevel.Critical
MSG_SUCCESS = Qgis.MessageLevel.Success

ADVANCED = _pick(
    Qgis,
    "ProcessingParameterFlag",
    "Advanced",
    QgsProcessingParameterDefinition.Flag.FlagAdvanced,
)
SOURCE_POINT = _pick(
    Qgis,
    "ProcessingSourceType",
    "VectorPoint",
    QgsProcessing.SourceType.TypeVectorPoint,
)
SOURCE_POLYGON = _pick(
    Qgis,
    "ProcessingSourceType",
    "VectorPolygon",
    QgsProcessing.SourceType.TypeVectorPolygon,
)
SOURCE_LINE = _pick(
    Qgis,
    "ProcessingSourceType",
    "VectorLine",
    QgsProcessing.SourceType.TypeVectorLine,
)
NUMBER_INTEGER = _pick(
    Qgis,
    "ProcessingNumberParameterType",
    "Integer",
    QgsProcessingParameterNumber.Type.Integer,
)
NUMBER_DOUBLE = _pick(
    Qgis,
    "ProcessingNumberParameterType",
    "Double",
    QgsProcessingParameterNumber.Type.Double,
)
FAST_INSERT = QgsFeatureSink.Flag.FastInsert
TASK_CAN_CANCEL = QgsTask.Flag.CanCancel
OVERWRITE_LAYER = (
    QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
)
OVERWRITE_FILE = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteFile
WRITER_NO_ERROR = QgsVectorFileWriter.WriterError.NoError


def _raster_filter():
    layer_filter = getattr(Qgis, "LayerFilter", None)
    if layer_filter is not None and hasattr(layer_filter, "RasterLayer"):
        return layer_filter.RasterLayer
    from qgis.core import QgsMapLayerProxyModel

    return QgsMapLayerProxyModel.Filter.RasterLayer


RASTER_FILTER = _raster_filter()

_TYPES = {
    "double": ("Double", "Double", "double"),
    "int": ("Int", "Int", "integer"),
    "long": ("LongLong", "LongLong", "integer64"),
    "text": ("QString", "String", "text"),
}
_NEW_STYLE_FIELDS = [True]


def make_field(name, kind, length=0, precision=0):
    """QgsField on any supported QGIS version."""
    meta, old, type_name = _TYPES[kind]
    if _NEW_STYLE_FIELDS[0]:
        try:
            return QgsField(
                name,
                getattr(QMetaType.Type, meta),
                type_name,
                length,
                precision,
            )
        except (TypeError, AttributeError):
            _NEW_STYLE_FIELDS[0] = False
    from qgis.PyQt.QtCore import QVariant

    return QgsField(name, getattr(QVariant, old), type_name, length, precision)


def run_dialog(dialog, *args):
    """Modal exec on both Qt5 and Qt6."""
    return dialog.exec(*args)


def log(message, level=MSG_INFO):
    QgsMessageLog.logMessage(message, LOG_TAG, level)


def log_exception(where, exc):
    log("%s: %s" % (where, exc), MSG_WARNING)
