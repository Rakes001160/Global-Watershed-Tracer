# -*- coding: utf-8 -*-
"""Processing tool: design peak discharge for each catchment of a layer."""

import html
import math
import os

from qgis.core import (
    QgsDistanceArea,
    QgsFeature,
    QgsFields,
    QgsProcessing,
    QgsProcessingException,
    QgsProcessingOutputNumber,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterFileDestination,
    QgsProcessingParameterNumber,
    QgsProject,
    QgsWkbTypes,
)

from . import design_flood as df
from .compat import ADVANCED, FAST_INSERT, NUMBER_DOUBLE, make_field
from .delineation import _Base, code, help_html

METHODS = ["both", "rational", "scs"]
TC_SOURCES = ["kirpich", "bransby", "value"]
AREA_FIELDS = ("area_km2", "sub_area_km2", "area_calc")
TC_FIELDS = {"kirpich": "tc_kirpich_hr", "bransby": "tc_bransby_hr"}
ID_FIELDS = ("catchment_id", "name", "id")


def _num(value):
    """float, or None for empty / NULL / non-numeric values."""
    if value is None:
        return None
    is_null = getattr(value, "isNull", None)
    if callable(is_null) and is_null():
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


class DesignFloodAlgorithm(_Base):
    INPUT = "INPUT"
    AREA_KM2 = "AREA_KM2"
    TC_SOURCE = "TC_SOURCE"
    TC_HR = "TC_HR"
    METHOD = "METHOD"
    RUNOFF_C = "RUNOFF_C"
    INTENSITY = "INTENSITY"
    CN = "CN"
    RAIN_MM = "RAIN_MM"
    STORM_H = "STORM_H"
    IA_RATIO = "IA_RATIO"
    OUTPUT = "OUTPUT"
    HYDROGRAPH = "HYDROGRAPH"
    REPORT = "REPORT"

    def name(self):
        return "designflood"

    def displayName(self):
        return "Design Peak Discharge (Rational & SCS-CN)"

    def createInstance(self):
        return DesignFloodAlgorithm()

    def shortHelpString(self):
        return help_html(
            "Design Peak Discharge (Rational &amp; SCS-CN)",
            "Estimates the design peak discharge of every catchment in a "
            "layer made by this plugin, using its area and time of "
            "concentration (Tc). Use the Rational Method, the SCS Curve "
            "Number method with the SCS triangular unit hydrograph, or "
            "both, and get a table, the hydrograph ordinates and an HTML "
            "report.",
            [
                (
                    "Input:",
                    [
                        "<b>Catchment layer:</b> the <i>Catchment</i> or "
                        "<i>Longest flow path</i> output of the catchment "
                        "tool, or the output of <i>Calculate Flow Path "
                        "Slopes</i> (one row per sub-catchment).",
                        "Area is read from "
                        + code("area_km2")
                        + " or "
                        + code("sub_area_km2")
                        + "; otherwise measured from the polygon.",
                        "<b>No layer:</b> enter the area and Tc yourself.",
                    ],
                ),
                (
                    "Time of concentration:",
                    [
                        "Kirpich (" + code("tc_kirpich_hr") + "), "
                        "Bransby-Williams (" + code("tc_bransby_hr") + "), "
                        "or your own value in hours.",
                        "Tc fields exist when a DEM was used.",
                    ],
                ),
                (
                    "Rational Method:",
                    [
                        "Q = C i A / 3.6, with C the runoff coefficient, "
                        "i the rainfall intensity (mm/h) for a storm "
                        "lasting Tc, and A in km².",
                        "Meant for small catchments: check the size limit "
                        "in your design guideline.",
                    ],
                ),
                (
                    "SCS Curve Number:",
                    [
                        "S = 25400/CN − 254, Ia = λ S, "
                        "Q = (P − Ia)² / (P − Ia + S).",
                        "Triangular unit hydrograph: lag = 0.6 Tc, "
                        "Tp = D/2 + lag, qp = 0.208 A Q / Tp, "
                        "Tb = 2.67 Tp (USDA NRCS National Engineering "
                        "Handbook, Part 630).",
                        "The whole storm is one block of rain. For a full "
                        "design flood, split the storm into short blocks as "
                        "your guideline requires.",
                    ],
                ),
                (
                    "Your inputs:",
                    [
                        "C, intensity, CN, rainfall and duration have no "
                        "defaults on purpose: they depend on your site, "
                        "land use, soil and return period.",
                        "λ (Ia ratio) defaults to 0.2.",
                    ],
                ),
            ],
            "Results are estimates for checking and preliminary design. "
            "They do not replace the method prescribed by your design "
            "guideline.",
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT,
                "Catchment layer from this plugin",
                [QgsProcessing.SourceType.TypeVector],
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.AREA_KM2,
                "Catchment area (km²), overrides the layer",
                type=NUMBER_DOUBLE,
                minValue=0.0,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.TC_SOURCE,
                "Time of concentration",
                options=[
                    "Kirpich (from the layer)",
                    "Bransby-Williams (from the layer)",
                    "Use the value below",
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.TC_HR,
                "Time of concentration (hours)",
                type=NUMBER_DOUBLE,
                minValue=0.0,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.METHOD,
                "Method",
                options=[
                    "Both (Rational and SCS-CN)",
                    "Rational Method",
                    "SCS Curve Number",
                ],
                defaultValue=0,
            )
        )
        for key, label, lo, hi in (
            (self.RUNOFF_C, "Runoff coefficient C (0-1)", 0.0, 1.0),
            (self.INTENSITY, "Rainfall intensity for Tc (mm/h)", 0.0, None),
            (self.CN, "Curve Number CN (1-100)", 0.0, 100.0),
            (self.RAIN_MM, "Design storm rainfall depth P (mm)", 0.0, None),
            (self.STORM_H, "Storm duration D (hours)", 0.0, None),
        ):
            p = QgsProcessingParameterNumber(
                key,
                label,
                type=NUMBER_DOUBLE,
                minValue=lo,
                optional=True,
            )
            if hi is not None:
                p.setMaximum(hi)
            self.addParameter(p)
        ia = QgsProcessingParameterNumber(
            self.IA_RATIO,
            "Initial abstraction ratio λ (Ia = λ S)",
            type=NUMBER_DOUBLE,
            defaultValue=0.2,
            minValue=0.0,
            maxValue=0.99,
        )
        ia.setFlags(ia.flags() | ADVANCED)
        self.addParameter(ia)
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT,
                "Design peak discharge",
                QgsProcessing.SourceType.TypeVector,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.HYDROGRAPH,
                "SCS hydrograph ordinates",
                QgsProcessing.SourceType.TypeVector,
                optional=True,
                createByDefault=False,
            )
        )
        self.addParameter(
            QgsProcessingParameterFileDestination(
                self.REPORT,
                "Report",
                "HTML files (*.html)",
                optional=True,
                createByDefault=False,
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber("MAX_PEAK", "Largest peak (m3/s)")
        )

    # ------------------------------------------------------------ inputs

    def _opt(self, parameters, key, context):
        if parameters.get(key) in (None, ""):
            return None
        return self.parameterAsDouble(parameters, key, context)

    def checkParameterValues(self, parameters, context):
        method = METHODS[
            self.parameterAsEnum(parameters, self.METHOD, context)
        ]
        need = []
        if method in ("both", "rational"):
            need += [
                (self.RUNOFF_C, "runoff coefficient C"),
                (self.INTENSITY, "rainfall intensity"),
            ]
        if method in ("both", "scs"):
            need += [
                (self.CN, "Curve Number"),
                (self.RAIN_MM, "rainfall depth P"),
                (self.STORM_H, "storm duration D"),
            ]
        tc_src = self.parameterAsEnum(parameters, self.TC_SOURCE, context)
        if TC_SOURCES[tc_src] == "value":
            need.append((self.TC_HR, "time of concentration"))
        if parameters.get(self.INPUT) in (None, ""):
            need.append((self.AREA_KM2, "catchment area (no layer given)"))
            if TC_SOURCES[tc_src] != "value":
                return (
                    False,
                    "Without a catchment layer, choose 'Use the value below' "
                    "for the time of concentration and enter it.",
                )
        missing = [
            label
            for key, label in need
            if self._opt(parameters, key, context) in (None, 0.0)
        ]
        if missing:
            return False, "Please enter: %s." % ", ".join(missing)
        return super().checkParameterValues(parameters, context)

    # ------------------------------------------------------------ run

    def _rows(self, source, area_override, tc_src, tc_value, context, fb):
        """[(label, area_km2, tc_h, problem)] for every input row."""
        if source is None:
            return [("Catchment", area_override, tc_value, None)]
        names = [f.name() for f in source.fields()]
        lower = {n.lower(): n for n in names}
        area_fields = [lower[a] for a in AREA_FIELDS if a in lower]
        id_field = next((lower[a] for a in ID_FIELDS if a in lower), None)
        tc_field = None
        if TC_SOURCES[tc_src] != "value":
            tc_field = lower.get(TC_FIELDS[TC_SOURCES[tc_src]])
            if tc_field is None:
                raise QgsProcessingException(
                    "The layer has no %s field. Run the catchment or slope "
                    "tool with a DEM, or choose 'Use the value below'."
                    % TC_FIELDS[TC_SOURCES[tc_src]]
                )
        da = QgsDistanceArea()
        da.setSourceCrs(source.sourceCrs(), context.transformContext())
        # Always measure on an ellipsoid. A project ellipsoid of "NONE"
        # would measure in map units (square degrees for EPSG:4326).
        ell = QgsProject.instance().ellipsoid()
        da.setEllipsoid(ell if ell and ell.upper() != "NONE" else "WGS84")
        polygon = (
            QgsWkbTypes.geometryType(source.wkbType())
            == QgsWkbTypes.GeometryType.PolygonGeometry
        )
        out = []
        for n, feat in enumerate(source.getFeatures(), 1):
            if fb.isCanceled():
                break
            label = str(feat[id_field]) if id_field else "Feature %d" % n
            area = area_override
            for name in area_fields:  # first non-empty area field wins
                if area is not None:
                    break
                area = _num(feat[name])
            if area is None and polygon and feat.hasGeometry():
                area = da.measureArea(feat.geometry()) / 1e6
            tc = tc_value if tc_field is None else _num(feat[tc_field])
            problem = None
            if not area:
                problem = "no catchment area"
            elif not tc:
                problem = "no time of concentration"
            out.append((label, area, tc, problem))
        return out

    def processAlgorithm(self, parameters, context, feedback):
        source = self.parameterAsSource(parameters, self.INPUT, context)
        method = METHODS[
            self.parameterAsEnum(parameters, self.METHOD, context)
        ]
        tc_src = self.parameterAsEnum(parameters, self.TC_SOURCE, context)
        g = {
            k: self._opt(parameters, k, context)
            for k in (
                self.AREA_KM2,
                self.TC_HR,
                self.RUNOFF_C,
                self.INTENSITY,
                self.CN,
                self.RAIN_MM,
                self.STORM_H,
                self.IA_RATIO,
            )
        }
        lam = g[self.IA_RATIO] if g[self.IA_RATIO] is not None else 0.2
        rows = self._rows(
            source, g[self.AREA_KM2], tc_src, g[self.TC_HR], context, feedback
        )

        fields = QgsFields()
        for f in (
            make_field("catchment", "text", 80),
            make_field("area_km2", "double", 20, 3),
            make_field("tc_hr", "double", 20, 3),
            make_field("tc_method", "text", 20),
            make_field("q_rational", "double", 20, 3),
            make_field("runoff_mm", "double", 20, 2),
            make_field("lag_hr", "double", 20, 3),
            make_field("tp_hr", "double", 20, 3),
            make_field("tb_hr", "double", 20, 3),
            make_field("q_scs", "double", 20, 3),
            make_field("note", "text", 120),
        ):
            fields.append(f)
        sink, dest = self.parameterAsSink(
            parameters,
            self.OUTPUT,
            context,
            fields,
            QgsWkbTypes.Type.NoGeometry,
        )
        if sink is None:
            raise QgsProcessingException(
                self.invalidSinkError(parameters, self.OUTPUT)
            )
        hfields = QgsFields()
        for f in (
            make_field("catchment", "text", 80),
            make_field("t_hr", "double", 20, 4),
            make_field("q_m3s", "double", 20, 3),
        ):
            hfields.append(f)
        hsink, hdest = self.parameterAsSink(
            parameters,
            self.HYDROGRAPH,
            context,
            hfields,
            QgsWkbTypes.Type.NoGeometry,
        )

        tc_name = ["Kirpich", "Bransby-Williams", "user value"][tc_src]
        results, peak_max = [], None
        total = max(1, len(rows))
        for n, (label, area, tc, problem) in enumerate(rows):
            if feedback.isCanceled():
                break
            feedback.setProgress(int(100.0 * n / total))
            rec = {
                "label": label,
                "area": area,
                "tc": tc,
                "q_rat": None,
                "scs": None,
                "runoff": None,
                "ords": [],
                "note": problem or "",
            }
            if problem:
                feedback.reportError("%s: skipped, %s." % (label, problem))
            else:
                try:
                    if method in ("both", "rational"):
                        rec["q_rat"] = df.rational_peak(
                            g[self.RUNOFF_C], g[self.INTENSITY], area
                        )
                    if method in ("both", "scs"):
                        q, _s, _ia = df.scs_runoff_depth(
                            g[self.RAIN_MM], g[self.CN], lam
                        )
                        rec["runoff"] = q
                        rec["scs"] = df.scs_triangular(
                            area, q, tc, g[self.STORM_H]
                        )
                        rec["ords"] = df.triangle_ordinates(
                            rec["scs"]["qp"],
                            rec["scs"]["tp"],
                            rec["scs"]["tb"],
                        )
                except df.DesignFloodError as exc:
                    rec["note"] = str(exc)
                    feedback.reportError("%s: %s" % (label, exc))
            scs = rec["scs"] or {}
            for v in (rec["q_rat"], scs.get("qp")):
                if v is not None:
                    peak_max = v if peak_max is None else max(peak_max, v)
            feat = QgsFeature(fields)
            feat.setAttributes(
                [
                    label,
                    None if area is None else round(area, 3),
                    None if tc is None else round(tc, 3),
                    tc_name,
                    None if rec["q_rat"] is None else round(rec["q_rat"], 3),
                    None if rec["runoff"] is None else round(rec["runoff"], 2),
                    None if not scs else round(scs["tl"], 3),
                    None if not scs else round(scs["tp"], 3),
                    None if not scs else round(scs["tb"], 3),
                    None if not scs else round(scs["qp"], 3),
                    rec["note"][:120],
                ]
            )
            sink.addFeature(feat, FAST_INSERT)
            if hsink is not None:
                for t, q in rec["ords"]:
                    hf = QgsFeature(hfields)
                    hf.setAttributes([label, t, round(q, 3)])
                    hsink.addFeature(hf, FAST_INSERT)
            if not problem and not rec["note"]:
                feedback.pushInfo(
                    "%s: A = %.2f km², Tc = %.2f h%s%s"
                    % (
                        label,
                        area,
                        tc,
                        (
                            ", Rational Q = %.2f m³/s" % rec["q_rat"]
                            if rec["q_rat"] is not None
                            else ""
                        ),
                        (
                            ", SCS runoff %.1f mm, peak %.2f m³/s at "
                            "%.2f h" % (rec["runoff"], scs["qp"], scs["tp"])
                            if scs
                            else ""
                        ),
                    )
                )
            results.append(rec)
        for note in df.warnings_for(None, method):
            feedback.pushWarning(note)
        feedback.setProgress(100)

        out = {self.OUTPUT: dest, "MAX_PEAK": peak_max}
        if hsink is not None:
            out[self.HYDROGRAPH] = hdest
        report = self.parameterAsFileOutput(parameters, self.REPORT, context)
        if report:
            write_report(report, results, method, tc_name, g, lam)
            out[self.REPORT] = report
        return out


# ------------------------------------------------------------ report


def _svg_hydrograph(ords, width=520, height=200):
    if len(ords) < 2:
        return ""
    tmax = max(t for t, _ in ords) or 1.0
    qmax = max(q for _, q in ords) or 1.0
    left, bottom, top, right = 52, 30, 10, 12

    def px(t):
        return left + t / tmax * (width - left - right)

    def py(q):
        return height - bottom - q / qmax * (height - top - bottom)

    pts = " ".join("%.1f,%.1f" % (px(t), py(q)) for t, q in ords)
    return (
        "<svg xmlns='http://www.w3.org/2000/svg' width='%d' height='%d' "
        "font-family='Arial' font-size='11'>"
        "<line x1='%d' y1='%d' x2='%d' y2='%d' stroke='#888'/>"
        "<line x1='%d' y1='%d' x2='%d' y2='%d' stroke='#888'/>"
        "<polygon points='%.1f,%.1f %s' fill='#1565c0' opacity='0.15'/>"
        "<polyline points='%s' fill='none' stroke='#1565c0' "
        "stroke-width='2'/>"
        "<text x='%d' y='%d' text-anchor='middle'>Time (h), base %.2f h"
        "</text>"
        "<text x='%d' y='%d'>%.1f m³/s</text>"
        "</svg>"
        % (
            width,
            height,
            left,
            height - bottom,
            width - right,
            height - bottom,
            left,
            top,
            left,
            height - bottom,
            px(0),
            py(0),
            pts,
            pts,
            width // 2,
            height - 8,
            tmax,
            left + 4,
            top + 12,
            qmax,
        )
    )


def write_report(path, results, method, tc_name, g, lam):
    """Write a self-contained HTML report of the run."""

    def num(v, d=2):
        return "-" if v is None else "{:,.{d}f}".format(v, d=d)

    esc = html.escape
    head = [
        "<!DOCTYPE html><html><head><meta charset='utf-8'>",
        "<title>Design Peak Discharge</title><style>",
        "body{font-family:Segoe UI,Arial,sans-serif;max-width:900px;",
        "margin:24px auto;color:#222}h1{font-size:20px}",
        "h2{font-size:15px;margin-top:22px;border-bottom:2px solid #0fff00}",
        "table{border-collapse:collapse;width:100%}",
        "td,th{border-bottom:1px solid #ddd;padding:4px 6px;",
        "text-align:right}td:first-child,th:first-child{text-align:left}",
        ".note{color:#555;font-size:12px}</style></head><body>",
        "<h1>Design Peak Discharge</h1>",
        "<p class='note'>Global Watershed Tracer, developed by Rakesh "
        "Solanki. Time of concentration: %s.</p>" % esc(tc_name),
        "<h2>Inputs</h2><table>",
    ]
    inputs = []
    if method in ("both", "rational"):
        inputs += [
            ("Runoff coefficient C", num(g["RUNOFF_C"], 3)),
            ("Rainfall intensity i (mm/h)", num(g["INTENSITY"], 1)),
        ]
    if method in ("both", "scs"):
        inputs += [
            ("Curve Number CN", num(g["CN"], 1)),
            ("Rainfall depth P (mm)", num(g["RAIN_MM"], 1)),
            ("Storm duration D (h)", num(g["STORM_H"], 2)),
            ("Ia ratio λ", num(lam, 2)),
        ]
    body = ["<tr><td>%s</td><td>%s</td></tr>" % (a, b) for a, b in inputs]
    body.append("</table><h2>Results</h2><table><tr><th>Catchment</th>")
    body.append(
        "<th>Area (km²)</th><th>Tc (h)</th><th>Rational Q (m³/s)"
        "</th><th>SCS runoff (mm)</th><th>Tp (h)</th>"
        "<th>SCS peak (m³/s)</th></tr>"
    )
    for r in results:
        scs = r["scs"] or {}
        body.append(
            "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
            "<td>%s</td><td>%s</td></tr>"
            % (
                esc(r["label"]),
                num(r["area"], 2),
                num(r["tc"], 2),
                num(r["q_rat"], 2),
                num(r["runoff"], 1),
                num(scs.get("tp"), 2),
                num(scs.get("qp"), 2),
            )
        )
        if r["note"]:
            body.append(
                "<tr><td colspan='7' class='note'>%s</td></tr>"
                % esc(r["note"])
            )
    body.append("</table>")
    for r in results:
        if r["ords"]:
            body.append(
                "<h2>SCS hydrograph: %s</h2>%s"
                % (esc(r["label"]), _svg_hydrograph(r["ords"]))
            )
    body.append("<h2>Notes</h2>")
    for note in df.warnings_for(None, method):
        body.append("<p class='note'>%s</p>" % esc(note))
    body.append(
        "<p class='note'>Rational Method: Q = C i A / 3.6. SCS: S = 25400/CN"
        " - 254, Ia = λ S, Q = (P - Ia)² / (P - Ia + S); "
        "triangular unit hydrograph with lag 0.6 Tc, Tp = D/2 + lag, "
        "qp = 0.208 A Q / Tp, Tb = 2.67 Tp (USDA NRCS National "
        "Engineering Handbook, Part 630).</p></body></html>"
    )
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(head + body))
