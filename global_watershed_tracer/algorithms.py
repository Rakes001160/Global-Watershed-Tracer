# -*- coding: utf-8 -*-
"""Batch algorithms: one watershed or flow path per input point."""

import os
import time

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsFields,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterNumber,
)
from qgis.PyQt.QtGui import QIcon

from . import api, results
from .compat import (
    ADVANCED,
    FAST_INSERT,
    NUMBER_DOUBLE,
    SOURCE_POINT,
    WKB_MULTILINE,
    WKB_MULTIPOLYGON,
    make_field,
)

WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")
RETRIES = 2


class _BatchBase(QgsProcessingAlgorithm):
    INPUT = "INPUT"
    ID_FIELD = "ID_FIELD"
    PRECISION = "PRECISION"
    SIMPLIFY = "SIMPLIFY"
    DELAY = "DELAY"
    OUTPUT = "OUTPUT"

    def group(self):
        return "Batch"

    def groupId(self):
        return "batch"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))

    def helpUrl(self):
        return "https://mghydro.com/watersheds/help.html"

    def _common_parameters(self):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT, "Outlet points", [SOURCE_POINT]
            )
        )
        self.addParameter(
            QgsProcessingParameterField(
                self.ID_FIELD,
                "ID field to copy to the results",
                parentLayerParameterName=self.INPUT,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.PRECISION,
                "Precision",
                options=["Higher", "Lower"],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.SIMPLIFY, "Simplify lines", defaultValue=True
            )
        )
        delay = QgsProcessingParameterNumber(
            self.DELAY,
            "Pause between requests (seconds)",
            type=NUMBER_DOUBLE,
            defaultValue=1.0,
            minValue=0.5,
            maxValue=60.0,
        )
        delay.setFlags(delay.flags() | ADVANCED)
        self.addParameter(delay)

    def _points(self, source, context):
        xform = QgsCoordinateTransform(
            source.sourceCrs(), WGS84, context.transformContext()
        )
        for feat in source.getFeatures():
            geom = feat.geometry()
            if geom is None or geom.isNull() or geom.isEmpty():
                yield feat, None
                continue
            pt = geom.centroid().asPoint()
            if source.sourceCrs() != WGS84:
                pt = xform.transform(pt)
            yield feat, (pt.y(), pt.x())

    @staticmethod
    def _sleep(seconds, feedback):
        end = time.time() + seconds
        while time.time() < end:
            if feedback.isCanceled():
                return
            time.sleep(0.1)

    def _fetch(self, kind, lat, lon, precision, simplify, feedback, delay):
        url = api.build_url(kind, lat, lon, precision, simplify, False)
        for attempt in range(RETRIES + 1):
            try:
                status, text = api.fetch_blocking(url, feedback)
            except api.ApiError as exc:
                status, text = None, str(exc)
            if status == 200:
                return api.parse_collection(text), None
            if status in (400, 404) or feedback.isCanceled():
                break
            if attempt < RETRIES:
                feedback.pushInfo(
                    "Retrying in %d s (%s)"
                    % (5 * (attempt + 1), status or text)
                )
                self._sleep(5 * (attempt + 1) + delay, feedback)
        message = (
            api.error_message(status, kind)
            if status
            else text or "Network error"
        )
        return None, message

    def _id_value(self, feat, id_field):
        if not id_field:
            return feat.id()
        return feat[id_field]

    def _id_field(self, source, id_field):
        if id_field:
            idx = source.fields().lookupField(id_field)
            return QgsFields(), source.fields().at(idx)
        return QgsFields(), make_field("point_id", "long")


class WatershedsAlgorithm(_BatchBase):
    RIVERS = "RIVERS"

    def name(self):
        return "batchwatersheds"

    def displayName(self):
        return "Delineate catchments for points (batch)"

    def createInstance(self):
        return WatershedsAlgorithm()

    def shortHelpString(self):
        return (
            "Delineates the upstream watershed of every point in a layer "
            "with the free Global Watersheds API (Matthew Heberger, "
            "mghydro.com; MERIT-Hydro and MERIT-Basins data, latitude "
            "60\u00b0S"
            " to 85\u00b0N). Optionally adds the upstream river reaches."
            "<br><br>Each point is one or two requests to a free service run"
            " by one person, so requests are made one at a time with a "
            "pause between them. For thousands of watersheds consider the "
            "open-source <i>delineator</i> Python package by the same "
            "author.<br><br>Points that fail (for example over the sea) are"
            " reported in the log and skipped."
        )

    def initAlgorithm(self, config=None):
        self._common_parameters()
        self.addParameter(
            QgsProcessingParameterFeatureSink(self.OUTPUT, "Catchments")
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.RIVERS,
                "Drainage lines",
                optional=True,
                createByDefault=False,
            )
        )

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, self.INPUT, context)
        if source is None:
            raise QgsProcessingException(
                self.invalidSourceError(parameters, self.INPUT)
            )
        id_field = self.parameterAsString(parameters, self.ID_FIELD, context)
        precision = (
            "high"
            if self.parameterAsEnum(parameters, self.PRECISION, context) == 0
            else "low"
        )
        simplify = self.parameterAsBoolean(parameters, self.SIMPLIFY, context)
        delay = self.parameterAsDouble(parameters, self.DELAY, context)
        _, idf = self._id_field(source, id_field)
        ws_fields = QgsFields()
        ws_fields.append(idf)
        for f in results.watershed_fields():
            ws_fields.append(f)
        ws_fields.append(make_field("status", "text", 120))
        sink, dest = self.parameterAsSink(
            parameters,
            self.OUTPUT,
            context,
            ws_fields,
            WKB_MULTIPOLYGON,
            WGS84,
        )
        if sink is None:
            raise QgsProcessingException(
                self.invalidSinkError(parameters, self.OUTPUT)
            )
        rv_fields = QgsFields()
        rv_fields.append(idf)
        for f in results.reach_fields():
            rv_fields.append(f)
        rv_sink, rv_dest = self.parameterAsSink(
            parameters, self.RIVERS, context, rv_fields, WKB_MULTILINE, WGS84
        )
        da = results.distance_area()
        total = max(1, source.featureCount())
        done = failed = 0
        for i, (feat, ll) in enumerate(self._points(source, context)):
            if feedback.isCanceled():
                break
            feedback.setProgress(100.0 * i / total)
            ident = self._id_value(feat, id_field)
            if ll is None:
                failed += 1
                continue
            problem = api.validate(*ll)
            if problem:
                feedback.reportError("Point %s: %s" % (ident, problem))
                failed += 1
                continue
            feedback.pushInfo("Point %s: %.5f, %.5f" % (ident, ll[0], ll[1]))
            items, error = self._fetch(
                "watershed", ll[0], ll[1], precision, simplify, feedback, delay
            )
            if error:
                feedback.reportError("Point %s: %s" % (ident, error))
                failed += 1
            else:
                for geom, props in items:
                    out = QgsFeature(ws_fields)
                    out.setGeometry(geom)
                    out.setAttributes(
                        [ident]
                        + results.watershed_attributes(
                            geom, props, ll, precision, da
                        )
                        + ["ok"]
                    )
                    sink.addFeature(out, FAST_INSERT)
                done += 1
                if rv_sink is not None:
                    self._sleep(delay, feedback)
                    rivers, error = self._fetch(
                        "rivers",
                        ll[0],
                        ll[1],
                        precision,
                        simplify,
                        feedback,
                        delay,
                    )
                    if error:
                        feedback.reportError(
                            "Point %s rivers: %s" % (ident, error)
                        )
                    for geom, props in rivers or []:
                        out = QgsFeature(rv_fields)
                        out.setGeometry(geom)
                        out.setAttributes(
                            [
                                ident,
                                api.to_int(
                                    api.prop(props, "comid", "hyriv_id", "id")
                                ),
                                api.to_int(
                                    api.prop(
                                        props, "sorder", "strahler", "order"
                                    )
                                ),
                                round(da.measureLength(geom) / 1000.0, 3),
                            ]
                        )
                        rv_sink.addFeature(out, FAST_INSERT)
            self._sleep(delay, feedback)
        feedback.pushInfo(
            "%d watershed(s) created, %d point(s) failed." % (done, failed)
        )
        from .delineation import _Styler

        _Styler.attach(context, dest, 1, "catchment", {}, zoom=True)
        out = {self.OUTPUT: dest}
        if rv_sink is not None:
            _Styler.attach(context, rv_dest, 2, "drainage", {})
            out[self.RIVERS] = rv_dest
        return out


class FlowPathsAlgorithm(_BatchBase):

    def name(self):
        return "batchflowpaths"

    def displayName(self):
        return "Trace flow paths downstream for points (batch)"

    def createInstance(self):
        return FlowPathsAlgorithm()

    def shortHelpString(self):
        return (
            "Traces the downstream flow path (to the sea or an inland sink) "
            "from every point in a layer with the free Global Watersheds "
            "API (Matthew Heberger, mghydro.com; MERIT-Hydro data). One line"
            " per river reach, with the distance from the start point."
            "<br><br>Requests are made one at a time with a pause between "
            "them to respect the free service."
        )

    def initAlgorithm(self, config=None):
        self._common_parameters()
        self.addParameter(
            QgsProcessingParameterFeatureSink(self.OUTPUT, "Flow paths")
        )

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, self.INPUT, context)
        if source is None:
            raise QgsProcessingException(
                self.invalidSourceError(parameters, self.INPUT)
            )
        id_field = self.parameterAsString(parameters, self.ID_FIELD, context)
        precision = (
            "high"
            if self.parameterAsEnum(parameters, self.PRECISION, context) == 0
            else "low"
        )
        simplify = self.parameterAsBoolean(parameters, self.SIMPLIFY, context)
        delay = self.parameterAsDouble(parameters, self.DELAY, context)
        _, idf = self._id_field(source, id_field)
        fields = QgsFields()
        fields.append(idf)
        for f in results.reach_fields(True):
            fields.append(f)
        sink, dest = self.parameterAsSink(
            parameters, self.OUTPUT, context, fields, WKB_MULTILINE, WGS84
        )
        if sink is None:
            raise QgsProcessingException(
                self.invalidSinkError(parameters, self.OUTPUT)
            )
        da = results.distance_area()
        total = max(1, source.featureCount())
        done = failed = 0
        for i, (feat, ll) in enumerate(self._points(source, context)):
            if feedback.isCanceled():
                break
            feedback.setProgress(100.0 * i / total)
            ident = self._id_value(feat, id_field)
            problem = api.validate(*ll) if ll else "no geometry"
            if problem:
                feedback.reportError("Point %s: %s" % (ident, problem))
                failed += 1
                continue
            items, error = self._fetch(
                "flowpath", ll[0], ll[1], precision, simplify, feedback, delay
            )
            if error:
                feedback.reportError("Point %s: %s" % (ident, error))
                failed += 1
            else:
                ordered = results.order_flowpath(items, ll[0], ll[1])[1]
                dist = 0.0
                for geom, props in ordered:
                    length = da.measureLength(geom) / 1000.0
                    out = QgsFeature(fields)
                    out.setGeometry(geom)
                    out.setAttributes(
                        [
                            ident,
                            api.to_int(
                                api.prop(props, "comid", "hyriv_id", "id")
                            ),
                            api.to_int(
                                api.prop(props, "sorder", "strahler", "order")
                            ),
                            round(length, 3),
                            round(dist, 3),
                        ]
                    )
                    dist += length
                    sink.addFeature(out, FAST_INSERT)
                done += 1
            self._sleep(delay, feedback)
        feedback.pushInfo(
            "%d flow path(s) traced, %d point(s) failed." % (done, failed)
        )
        from .delineation import _Styler

        _Styler.attach(context, dest, 1, "flowpath", {}, zoom=True)
        return {self.OUTPUT: dest}
