# -*- coding: utf-8 -*-
"""Main Processing tools: catchment + longest flow path, downstream path.

The dialogs follow the standard QGIS layout: parameters on the left,
a structured help panel on the right, Log tab, Run and Close.
"""

import logging
import math
import os

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingLayerPostProcessorInterface,
    QgsProcessingOutputNumber,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterNumber,
    QgsProcessingParameterPoint,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterString,
    QgsProject,
    QgsVectorLayer,
)
from qgis.PyQt.QtCore import QVariant
from qgis.PyQt.QtGui import QIcon

from . import api, hydro, profile, results, styles
from .compat import (
    ADVANCED,
    FAST_INSERT,
    NUMBER_INTEGER,
    SOURCE_LINE,
    SOURCE_POINT,
    SOURCE_POLYGON,
    WKB_MULTILINE,
    WKB_MULTIPOLYGON,
    WKB_POINT,
    log_exception,
    make_field,
)

_LOG = logging.getLogger(__name__)

WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")
GROUP = "Global Watershed Tracer"


# ------------------------------------------------------------------ help


def help_html(title, what, sections, notes=None):
    """Help panel text in the layout of the Esri Land Cover tool."""
    parts = [
        "<h3 style='color:#5f6b7a'>%s</h3>" % title,
        "<p><b style='color:#1565c0'>Developed by Rakesh Solanki</b></p>",
        "<p><b>What it does:</b><br>%s</p>" % what,
    ]
    for i, (heading, lines) in enumerate(sections, 1):
        body = "".join("<br>\u2022 %s" % line for line in lines)
        parts.append("<p><b>%d. %s</b>%s</p>" % (i, heading, body))
    if notes:
        parts.append("<p><b>Data and credit:</b><br>%s</p>" % notes)
    return "".join(parts)


CREDIT_NOTE = (
    "Global Watersheds API by Matthew Heberger "
    "(<a href='https://mghydro.com/watersheds/'>mghydro.com</a>), "
    "MERIT-Hydro and MERIT-Basins, latitude 60\u00b0S to 85\u00b0N. Free "
    "service, internet needed. Cite: Heberger, Matthew. 2022. Global "
    "Watersheds (web application). Results are not guaranteed; check them "
    "before use. Not affiliated with mghydro.com."
)


def code(text):
    return "<code>%s</code>" % text


# ------------------------------------------------------------------ styling


class _Styler(QgsProcessingLayerPostProcessorInterface):
    """Styles an output layer when Processing loads it into the project."""

    keep = []

    def __init__(self, kind, style, main_only=False, zoom=False):
        super(_Styler, self).__init__()
        self.kind = kind
        self.style = style
        self.main_only = main_only
        self.zoom = zoom

    def postProcessLayer(self, layer, context, feedback):
        if not isinstance(layer, QgsVectorLayer):
            return
        try:
            styler = {
                "catchment": styles.style_catchment,
                "drainage": styles.style_drainage,
                "lfp": styles.style_lfp,
                "flowpath": styles.style_flowpath,
                "outlet": lambda lyr, s: results.style_points(lyr),
                "chainage": lambda lyr, s: styles.style_chainage_points(lyr),
            }.get(self.kind)
            if styler:
                styler(layer, self.style)
            if self.main_only:
                results.main_rivers_filter(layer)
            if self.zoom:
                _zoom_to(layer)

            # Ensure the TOC symbology swatch in the QGIS Layer Panel refreshes
            def _refresh():
                try:
                    from qgis.utils import iface

                    if iface and iface.layerTreeView():
                        iface.layerTreeView().refreshLayerSymbology(layer.id())
                except Exception:
                    _LOG.debug("Ignored failure in: step", exc_info=True)

            from qgis.PyQt.QtCore import QTimer

            QTimer.singleShot(150, _refresh)
        except Exception as exc:  # styling must never fail a run
            log_exception("styling %s" % self.kind, exc)

    @classmethod
    def attach(cls, context, dest_id, sort_key, *args, **kwargs):
        if not dest_id or not context.willLoadLayerOnCompletion(dest_id):
            return
        styler = cls(*args, **kwargs)
        cls.keep.append(styler)
        del cls.keep[:-40]
        details = context.layerToLoadOnCompletionDetails(dest_id)
        details.setPostProcessor(styler)
        if hasattr(details, "layerSortKey"):
            details.layerSortKey = sort_key


def _zoom_to(layer):
    try:
        from qgis.utils import iface
    except ImportError:
        return
    if iface is None or layer.featureCount() == 0:
        return
    canvas = iface.mapCanvas()
    rect = layer.extent()
    dst = canvas.mapSettings().destinationCrs()
    if layer.crs() != dst:
        rect = QgsCoordinateTransform(
            layer.crs(), dst, QgsProject.instance()
        ).transformBoundingBox(rect)
    rect.scale(1.12)
    canvas.setExtent(rect)
    canvas.refresh()


# ------------------------------------------------------------------ shared


def fetch_items(
    kind, lat, lon, precision, simplify, beautify, feedback, retries=1
):
    """(items, error) with a retry for server errors and timeouts."""
    url = api.build_url(kind, lat, lon, precision, simplify, beautify)
    status, text = None, ""
    for attempt in range(retries + 1):
        if feedback.isCanceled():
            return None, "Cancelled"
        try:
            status, text = api.fetch_blocking(url, feedback)
        except api.ApiError as exc:
            status, text = None, str(exc)
        if status == 200:
            try:
                return api.parse_collection(text), None
            except api.ApiError as exc:
                return None, str(exc)
        if status in (400, 404):
            break
        if attempt < retries:
            feedback.pushInfo(
                "No answer yet (%s); trying again." % (status or text)
            )
    if status:
        return None, api.error_message(status, kind)
    return None, text or "Network error"


def lfp_fields(has_slope=False):
    fields = [
        make_field("length_km", "double", 20, 3),
        make_field("river_km", "double", 20, 3),
        make_field("ext_km", "double", 20, 3),
        make_field("lc_km", "double", 20, 3),
        make_field("reaches", "int"),
        make_field("head_lat", "double", 20, 6),
        make_field("head_lon", "double", 20, 6),
        make_field("out_lat", "double", 20, 6),
        make_field("out_lon", "double", 20, 6),
    ]
    if has_slope:
        fields.extend(
            [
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
        )
    return fields


def point_fields():
    return [
        make_field("role", "text", 20),
        make_field("lat", "double", 20, 6),
        make_field("lon", "double", 20, 6),
    ]


def _fields(field_list):
    fields = QgsFields()
    for f in field_list:
        fields.append(f)
    return fields


class _Base(QgsProcessingAlgorithm):
    OUTLET = "OUTLET"
    PRECISION = "PRECISION"
    SIMPLIFY = "SIMPLIFY"
    BEAUTIFY = "BEAUTIFY"
    SYMBOLOGY = "SYMBOLOGY"

    def group(self):
        return GROUP

    def groupId(self):
        return "globalwatershedtracer"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))

    def helpUrl(self):
        return "https://mghydro.com/watersheds/help.html"

    def _outlet_parameters(self):
        self.addParameter(
            QgsProcessingParameterPoint(
                self.OUTLET,
                "Outlet point (pour point) \u2013 pick on the map canvas",
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.PRECISION,
                "Precision",
                options=[
                    "Higher (boundary passes through the outlet)",
                    "Lower (faster, built from unit catchments)",
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.SIMPLIFY,
                "Simplify lines (smaller, faster)",
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.BEAUTIFY,
                "Beautify (smooth curves, appearance only)",
                defaultValue=False,
            )
        )

    def _advanced(self, param):
        param.setFlags(param.flags() | ADVANCED)
        self.addParameter(param)

    def _outlet(self, parameters, context):
        pt = self.parameterAsPoint(parameters, self.OUTLET, context, WGS84)
        if pt is None or (hasattr(pt, "isEmpty") and pt.isEmpty()):
            raise QgsProcessingException(
                "Please pick an Outlet point on the map canvas, OR provide "
                "both existing Catchment and Drainage lines layers."
            )
        lat, lon = pt.y(), pt.x()
        problem = api.validate(lat, lon)
        if problem:
            raise QgsProcessingException(problem)
        precision = (
            "high"
            if self.parameterAsEnum(parameters, self.PRECISION, context) == 0
            else "low"
        )
        return (
            lat,
            lon,
            precision,
            self.parameterAsBoolean(parameters, self.SIMPLIFY, context),
            self.parameterAsBoolean(parameters, self.BEAUTIFY, context),
        )

    @staticmethod
    def _point_features(sink, fields, click, snapped, start_role):
        for role, pt in ((start_role, click), ("Snapped outlet", snapped)):
            if pt is None:
                continue
            f = QgsFeature(fields)
            f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(pt[1], pt[0])))
            f.setAttributes([role, pt[0], pt[1]])
            sink.addFeature(f, FAST_INSERT)


# ------------------------------------------------------------------ catchment


class CatchmentAlgorithm(_Base):
    MAIN_ONLY = "MAIN_ONLY"
    REVERSE_DRAINAGE = "REVERSE_DRAINAGE"
    EXTEND = "EXTEND"
    DEM_SOURCE = "DEM_SOURCE"
    DEM = "DEM"
    LABEL = "LABEL"
    OPACITY = "OPACITY"
    OUT_CATCHMENT = "CATCHMENT"
    OUT_DRAINAGE = "DRAINAGE"
    OUT_LFP = "LONGEST_FLOW_PATH"
    OUT_OUTLET = "OUTLET_POINT"
    CHAINAGE_INTERVAL = "CHAINAGE_INTERVAL"
    OUT_CHAINAGE = "OUT_CHAINAGE"
    INPUT_CATCHMENT = "INPUT_CATCHMENT"
    INPUT_DRAINAGE = "INPUT_DRAINAGE"

    CLOUD_DEM_MAP = [
        ("copernicus_90m", "Copernicus Global DSM 90m (Cloud)"),
        ("copernicus_30m", "Copernicus Global DSM 30m (Cloud)"),
        ("srtm_30m", "SRTM 30m (Cloud)"),
        ("srtm_90m", "SRTM 90m (Cloud)"),
        ("alos_30m", "ALOS World 3D 30m (Cloud)"),
        ("nasadem_30m", "NASADEM Global 30m (Cloud)"),
    ]

    def name(self):
        return "catchment"

    def displayName(self):
        return "Catchment Delineation & Longest Flow Path"

    def createInstance(self):
        return CatchmentAlgorithm()

    def shortHelpString(self):
        return help_html(
            "Catchment Delineation &amp; Longest Flow Path",
            "Delineates the catchment (watershed) upstream of any point on "
            "Earth, adds its drainage lines and calculates the longest flow "
            "path, using the free Global Watersheds API (MERIT-Hydro). The "
            "catchment is labelled with its area.",
            [
                (
                    "Outlet Point (Pour Point):",
                    [
                        "<b>Pick on Map Canvas:</b> click the button "
                        "next to the "
                        "box, then click on or close to a river.",
                        "<b>Type coordinates:</b> "
                        + code("72.5714,23.0225 " "[EPSG:4326]")
                        + " (x = longitude, y = latitude).",
                        "Works between 60\u00b0S and 85\u00b0N.",
                    ],
                ),
                (
                    "Precision and Line Options:",
                    [
                        "<b>Higher:</b> the boundary passes through your "
                        "outlet. Used up to 50,000 km\u00b2; larger "
                        "catchments "
                        "use lower precision automatically.",
                        "<b>Lower:</b> faster; built from unit catchments of "
                        "about 40 km\u00b2, so the outlet moves downstream.",
                        "<b>Simplify / Beautify:</b> fewer vertices / smooth "
                        "curves (appearance only).",
                    ],
                ),
                (
                    "Drainage Lines:",
                    [
                        "All river reaches upstream of the outlet with their "
                        "Strahler order (" + code("sorder") + ").",
                        "<b>Show only main drainage:</b> filters the map to "
                        "the 4 largest stream orders; all reaches stay in the "
                        "layer.",
                    ],
                ),
                (
                    "Longest Flow Path, Slopes & Formulas:",
                    [
                        "Follows the drainage network from the outlet to the "
                        "most distant headwater, measured on the WGS 84 "
                        "ellipsoid.",
                        "<b>1. Natural Slope:</b> "
                        + code("S_nat = (Z_head - Z_outlet) / L")
                        + " in m/km and %.",
                        "<b>2. 10-85% Equivalent Slope (USGS / TR-55):</b> "
                        + code("S_eq = (Z_85% - Z_10%) / (0.75 * L)")
                        + ". Filters divide cliff spikes and outlet flats for "
                        "accurate hydrograph routing.",
                        "<b>3. CWC Equivalent Slope (Table A-1, Central Water "
                        "Commission):</b> "
                        + code("S_cwc = sum(L_i * (D_{i-1} + D_i)) / L^2")
                        + " in m/km and %, where D_i = height above outlet "
                        "bed level.",
                        "<b>4. Taylor-Schwarz Slope:</b> "
                        + code("S_ts = [ L / sum(l_i / sqrt(s_i)) ]^2")
                        + ".",
                        "<b>5. Kirpich Tc (1940):</b> "
                        + code("Tc = 0.0078 * (L^0.77 / S^0.385)")
                        + " (hr).",
                        "<b>6. Bransby-Williams Tc (1922):</b> "
                        + code("Tc = (58.5 * L) / (A^0.1 * S^0.2)")
                        + " (hr).",
                        "<b>7. AI Flash Flood Regimes:</b> FLASHY (compact "
                        "K_c &lt; 1.25, high peak risk), MODERATE, or "
                        "ELONGATED (attenuated peak).",
                        "Fields created when DEM used: "
                        + code("length_km")
                        + ", "
                        + code("elev_head_m")
                        + ", "
                        + code("elev_out_m")
                        + ", "
                        + code("elev_drop_m")
                        + ", "
                        + code("nat_slp_mkm")
                        + ", "
                        + code("nat_slp_pct")
                        + ", "
                        + code("eq_slp_mkm")
                        + ", "
                        + code("eq_slp_pct")
                        + ", "
                        + code("cwc_slp_mkm")
                        + ", "
                        + code("cwc_slp_pct")
                        + ", "
                        + code("ts_slp_mkm")
                        + ", "
                        + code("tc_kirpich_hr")
                        + ", "
                        + code("dem_used")
                        + ".",
                        "<b>Note:</b> When DEM is set to None, slope fields "
                        "are omitted cleanly.",
                    ],
                ),
                (
                    "Elevation DEM Options:",
                    [
                        "<b>Multi-Cloud DEMs:</b> instant zero-download "
                        "elevation streaming (Copernicus 90m/30m, SRTM "
                        "30m/90m, ALOS 30m, NASADEM).",
                        "<b>Local Custom DEM:</b> choose any raster loaded in "
                        "QGIS (e.g. local LiDAR or DTM).",
                        "<b>None:</b> skips slope calculations without "
                        "creating empty slope columns.",
                    ],
                ),
                (
                    "Plugin Interfaces (Dock Panel & Processing):",
                    [
                        "<b>Processing Toolbox (this dialog):</b> for batch "
                        "processing and automated model builder pipelines.",
                        "<b>Main Plugin Dock Panel:</b> interactive omnibox "
                        "location search, click-on-map catchment tracing, and "
                        "bed profile plotting. Open via Plugins menu.",
                    ],
                ),
                (
                    "Output Symbology:",
                    [
                        "<b>Smart Theme Dropdown:</b> choose cohesive "
                        "palettes "
                        "in one compact dropdown without clutter.",
                        "<b>Catchment:</b> fill with 18% opacity, white "
                        "outline, "
                        "bold area label.",
                        "<b>Drainage lines:</b> cyan line, width 0.8 mm.",
                        "<b>Longest flow path:</b> deep blue line, width 1.0 "
                        "mm.",
                    ],
                ),
                (
                    "Outputs:",
                    [
                        "Catchment, Drainage lines, Longest flow path and "
                        "Outlet point layers (temporary or saved to file).",
                        "The area and lengths are also shown in the Log.",
                    ],
                ),
            ],
            CREDIT_NOTE,
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterPoint(
                self.OUTLET,
                "Outlet point (pour point) \u2013 pick on map canvas "
                "[optional if existing catchment/drainage provided]",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT_CATCHMENT,
                "Existing Catchment Polygon layer [optional: leave empty to "
                "delineate via Global Tracer API]",
                [QgsProcessing.SourceType.TypeVectorPolygon],
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT_DRAINAGE,
                "Existing Drainage Lines layer [optional: leave empty to "
                "delineate via Global Tracer API]",
                [QgsProcessing.SourceType.TypeVectorLine],
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.PRECISION,
                "Precision",
                options=[
                    "Higher (boundary passes through the outlet)",
                    "Lower (faster, built from unit catchments)",
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.SIMPLIFY,
                "Simplify lines (smaller, faster)",
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.BEAUTIFY,
                "Beautify (smooth curves, appearance only)",
                defaultValue=False,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.MAIN_ONLY,
                "Show only main drainage (4 largest stream " "orders)",
                defaultValue=False,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.REVERSE_DRAINAGE,
                "Reverse drainage line direction (upstream to downstream)",
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.EXTEND,
                "Extend longest flow path to the catchment " "boundary",
                defaultValue=True,
            )
        )
        CLOUD_DEM_OPTIONS = [
            "Copernicus Global DSM 90m (Cloud - Default, Matches MERIT scale)",
            "Copernicus Global DSM 30m (Cloud - High-Res 30m)",
            "SRTM 30m (Cloud - NASA 1 arc-second)",
            "SRTM 90m (Cloud - NASA 3 arc-second)",
            "ALOS World 3D 30m (Cloud - JAXA)",
            "NASADEM Global 30m (Cloud)",
            "Use Local Custom DEM Layer below",
            "None (Skip slope & do not create slope fields)",
        ]
        self.addParameter(
            QgsProcessingParameterEnum(
                self.DEM_SOURCE,
                "Elevation DEM source (Multi-Cloud DEM or Local)",
                options=CLOUD_DEM_OPTIONS,
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.DEM,
                "Local Custom DEM raster (only used if 'Use Local Custom DEM "
                "Layer' chosen above)",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.SYMBOLOGY,
                "Symbology color theme",
                options=[
                    "Classic Hydrology (Green 18% fill, Cyan 0.8mm drainage, "
                    "Blue 1.0mm flow path)",
                    "Hydro Blue (Soft Blue 18% fill, Cyan 0.8mm drainage, "
                    "Navy 1.0mm flow path)",
                    "Emerald & Turquoise (Emerald 18% fill, Mint drainage, "
                    "Royal Blue flow path)",
                    "High-Contrast Satellite (Vibrant Green 18% fill, Bright "
                    "Cyan, Deep Blue)",
                    "Keep QGIS default symbology",
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.LABEL,
                "Label catchment area (Catchment Area : ... Km2)",
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.OPACITY,
                "Catchment fill opacity (%) [0-100]",
                type=NUMBER_INTEGER,
                defaultValue=18,
                minValue=0,
                maxValue=100,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_CATCHMENT, "Catchment", type=SOURCE_POLYGON
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_DRAINAGE,
                "Drainage lines",
                type=SOURCE_LINE,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_LFP,
                "Longest flow path",
                type=SOURCE_LINE,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_OUTLET,
                "Outlet point",
                type=SOURCE_POINT,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.CHAINAGE_INTERVAL,
                "Chainage sampling interval (meters)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=500.0,
                minValue=10.0,
                maxValue=100000.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_CHAINAGE,
                "Chainage station points (CWC Table A-1)",
                type=SOURCE_POINT,
                optional=True,
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber("AREA_KM2", "Catchment area (km\u00b2)")
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "LFP_KM", "Longest flow path length (km)"
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "DRAINAGE_KM", "Total drainage length (km)"
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "DRAINAGE_DENSITY", "Drainage density (km/km\u00b2)"
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "COMPACTNESS", "Gravelius compactness ratio (Kc)"
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber("FORM_FACTOR", "Horton form factor (Rf)")
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "ELONGATION_RATIO", "Schumm elongation ratio (Re)"
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "NAT_SLOPE_MKM", "Natural slope of longest flow path (m/km)"
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "EQ_SLOPE_MKM", "10-85% Equivalent slope (m/km)"
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "TC_KIRPICH_HR", "Kirpich Time of Concentration (hr)"
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber(
                "ELEV_DROP_M", "Longest flow path elevation drop (m)"
            )
        )

    def _style(self, parameters, context):
        symb_idx = self.parameterAsEnum(parameters, self.SYMBOLOGY, context)
        if symb_idx == 4:
            return None

        themes = [
            # 0: Classic Hydrology
            {
                "catchment_color": "#0fff00",
                "outline_color": "#ffffff",
                "outline_width": 0.8,
                "drainage_color": "#00dfff",
                "drainage_width": 0.8,
                "lfp_color": "#000df6",
                "lfp_width": 1.0,
            },
            # 1: Hydro Blue
            {
                "catchment_color": "#42a5f5",
                "outline_color": "#ffffff",
                "outline_width": 0.8,
                "drainage_color": "#00e5ff",
                "drainage_width": 0.8,
                "lfp_color": "#0d47a1",
                "lfp_width": 1.0,
            },
            # 2: Emerald & Turquoise
            {
                "catchment_color": "#2ecc71",
                "outline_color": "#ffffff",
                "outline_width": 0.8,
                "drainage_color": "#1abc9c",
                "drainage_width": 0.8,
                "lfp_color": "#2980b9",
                "lfp_width": 1.0,
            },
            # 3: High-Contrast Satellite
            {
                "catchment_color": "#00ff66",
                "outline_color": "#ffffff",
                "outline_width": 1.0,
                "drainage_color": "#00ffff",
                "drainage_width": 0.8,
                "lfp_color": "#0022ff",
                "lfp_width": 1.2,
            },
        ]
        preset = themes[symb_idx] if symb_idx < len(themes) else themes[0]
        style = dict(preset)
        style["catchment_opacity"] = self.parameterAsDouble(
            parameters, self.OPACITY, context
        )
        style["label_area"] = self.parameterAsBoolean(
            parameters, self.LABEL, context
        )
        return style

    def processAlgorithm(self, parameters, context, feedback):
        # Properties returned by the online service. With your own
        # catchment and drainage layers there is no service answer, so this
        # stays empty (it used to be undefined there and the tool crashed).
        props = {}
        input_catchment = self.parameterAsSource(
            parameters, self.INPUT_CATCHMENT, context
        )
        input_drainage = self.parameterAsSource(
            parameters, self.INPUT_DRAINAGE, context
        )
        has_existing = (
            input_catchment is not None and input_drainage is not None
        )

        if (input_catchment is not None) != (input_drainage is not None):
            raise QgsProcessingException(
                "To use existing layers, please provide BOTH an existing "
                "Catchment Polygon layer and a Drainage Lines layer, or leave "
                "both empty to delineate via Global Tracer API."
            )

        dem_source_idx = self.parameterAsEnum(
            parameters, self.DEM_SOURCE, context
        )
        dem_layer = self.parameterAsRasterLayer(parameters, self.DEM, context)
        num_cloud = len(self.CLOUD_DEM_MAP)
        use_cloud = dem_source_idx < num_cloud
        use_local = dem_source_idx == num_cloud
        use_none = dem_source_idx > num_cloud
        has_slope_requested = not use_none and (
            use_cloud or (use_local and dem_layer is not None)
        )

        style = self._style(parameters, context)
        extend = self.parameterAsBoolean(parameters, self.EXTEND, context)
        main_only = self.parameterAsBoolean(
            parameters, self.MAIN_ONLY, context
        )
        reverse_drainage = self.parameterAsBoolean(
            parameters, self.REVERSE_DRAINAGE, context
        )
        ws_fields = _fields(
            results.watershed_fields(has_slope=has_slope_requested)
        )
        ws_sink, ws_id = self.parameterAsSink(
            parameters,
            self.OUT_CATCHMENT,
            context,
            ws_fields,
            WKB_MULTIPOLYGON,
            WGS84,
        )
        if ws_sink is None:
            raise QgsProcessingException(
                self.invalidSinkError(parameters, self.OUT_CATCHMENT)
            )
        dr_fields = _fields(results.reach_fields())
        dr_sink, dr_id = self.parameterAsSink(
            parameters,
            self.OUT_DRAINAGE,
            context,
            dr_fields,
            WKB_MULTILINE,
            WGS84,
        )
        lfp_f = _fields(lfp_fields(has_slope=has_slope_requested))
        lfp_sink, lfp_id = self.parameterAsSink(
            parameters, self.OUT_LFP, context, lfp_f, WKB_MULTILINE, WGS84
        )
        pt_fields = _fields(point_fields())
        pt_sink, pt_id = self.parameterAsSink(
            parameters, self.OUT_OUTLET, context, pt_fields, WKB_POINT, WGS84
        )
        interval_m = self.parameterAsDouble(
            parameters, self.CHAINAGE_INTERVAL, context
        )
        if interval_m <= 0:
            interval_m = 500.0
        ch_fields = _fields(results.chainage_fields())
        ch_sink, ch_id = self.parameterAsSink(
            parameters, self.OUT_CHAINAGE, context, ch_fields, WKB_POINT, WGS84
        )

        da = results.distance_area()
        lfp_km = drainage_km = None
        slopes = None
        rivers = []

        if has_existing:
            feedback.pushInfo(
                "Processing using provided Catchment and Drainage Line layers "
                "(offline mode)..."
            )
            ws_crs = input_catchment.sourceCrs()
            ws_xform = (
                QgsCoordinateTransform(
                    ws_crs, WGS84, context.transformContext()
                )
                if ws_crs != WGS84
                else None
            )
            catchment_parts = []
            for feat in input_catchment.getFeatures():
                g = feat.geometry()
                if g and not g.isEmpty():
                    gw = QgsGeometry(g)
                    if ws_xform:
                        if not results.transform_in_place(
                            gw, ws_xform, "feature"
                        ):
                            continue
                    catchment_parts.append(gw)
            if not catchment_parts:
                raise QgsProcessingException(
                    "The provided Catchment Polygon layer contains no valid "
                    "features."
                )
            catchment = QgsGeometry.unaryUnion(catchment_parts)

            dr_crs = input_drainage.sourceCrs()
            dr_xform = (
                QgsCoordinateTransform(
                    dr_crs, WGS84, context.transformContext()
                )
                if dr_crs != WGS84
                else None
            )
            for feat in input_drainage.getFeatures():
                g = feat.geometry()
                if g and not g.isEmpty():
                    gw = QgsGeometry(g)
                    if dr_xform:
                        if not results.transform_in_place(
                            gw, dr_xform, "feature"
                        ):
                            continue
                    rivers.append(
                        (
                            gw,
                            (
                                {
                                    fld.name(): feat[fld.name()]
                                    for fld in feat.fields()
                                }
                                if hasattr(feat, "fields")
                                else {}
                            ),
                        )
                    )
            if not rivers:
                raise QgsProcessingException(
                    "The provided Drainage Lines layer contains no valid "
                    "features."
                )

            original_click = None
            try:
                opt_raw = self.parameterAsPoint(
                    parameters, self.OUTLET, context, WGS84
                )
                if opt_raw is not None and not (
                    hasattr(opt_raw, "isEmpty") and opt_raw.isEmpty()
                ):
                    original_click = (opt_raw.y(), opt_raw.x())
            except Exception:
                _LOG.debug("Ignored failure in: step", exc_info=True)

            snapped = hydro.find_drainage_outlet(
                rivers, catchment, da, outlet_hint=original_click
            )
            if not snapped:
                snapped = original_click or (0.0, 0.0)
            lat, lon = snapped
            area = round(da.measureArea(catchment) / 1000000.0, 3)
            perim = round(da.measurePerimeter(catchment) / 1000.0, 3)
            raw_attrs = [area, perim, perim, lat, lon]
            precision = "high"

            feedback.pushInfo(
                "Catchment area: %s, perimeter: %s. Outlet located at: %.5f, "
                "%.5f."
                % (results.fmt_area(area), results.fmt_km(perim), lat, lon)
            )
            feedback.setProgress(45)

            if reverse_drainage and rivers:
                rivers = hydro.orient_streams_downstream(
                    rivers, (lat, lon), da, dem_layer
                )
            drainage_km = sum(
                da.measureLine(p) / 1000.0
                for geom, _ in rivers
                for p in hydro._parts(geom)
            )
            if dr_sink is not None:
                for idx, (geom, p) in enumerate(rivers):
                    rf = QgsFeature(dr_fields)
                    rf.setGeometry(geom)
                    rf.setAttributes(
                        [
                            idx + 1,
                            p.get("sorder", 1),
                            round(da.measureLength(geom) / 1000.0, 3),
                        ]
                    )
                    dr_sink.addFeature(rf, FAST_INSERT)
            feedback.pushInfo(
                "%d drainage reach(es), %s in total."
                % (len(rivers), results.fmt_km(drainage_km))
            )
            feedback.setProgress(80)
        else:
            lat, lon, precision, simplify, beautify = self._outlet(
                parameters, context
            )
            original_click = (lat, lon)
            feedback.pushInfo(
                "Outlet: %.6f, %.6f (latitude, longitude), %s precision"
                % (lat, lon, precision)
            )
            feedback.pushInfo(
                "Delineating the catchment\u2026 large catchments can take a "
                "few minutes the first time."
            )
            feedback.setProgress(5)
            items, error = fetch_items(
                "watershed", lat, lon, precision, simplify, beautify, feedback
            )
            if error:
                raise QgsProcessingException(error)
            if not items:
                raise QgsProcessingException(
                    api.error_message(404, "watershed")
                )
            catchment = QgsGeometry.unaryUnion([g for g, _ in items])
            props = items[0][1]
            raw_attrs = results.watershed_attributes(
                catchment, props, (lat, lon), precision, da
            )
            area = raw_attrs[0] if raw_attrs[0] is not None else raw_attrs[1]
            snapped = None
            if raw_attrs[3] is not None and raw_attrs[4] is not None:
                snapped = (raw_attrs[3], raw_attrs[4])
            feedback.pushInfo(
                "Catchment area: %s (measured %s), perimeter %s."
                % (
                    results.fmt_area(raw_attrs[0]),
                    results.fmt_area(raw_attrs[1]),
                    results.fmt_km(raw_attrs[2]),
                )
            )
            feedback.setProgress(45)

            if dr_sink is not None or lfp_sink is not None:
                if feedback.isCanceled():
                    return {}
                feedback.pushInfo("Getting the drainage lines\u2026")
                rivers, error = fetch_items(
                    "rivers", lat, lon, precision, simplify, beautify, feedback
                )
                if error:
                    feedback.reportError(
                        "Drainage lines not available: %s" % error
                    )
                    rivers = []
                if reverse_drainage and rivers:
                    rivers = hydro.orient_streams_downstream(
                        rivers, (lat, lon), da, dem_layer
                    )
                drainage_km = 0.0
                for geom, p in rivers:
                    length = da.measureLength(geom) / 1000.0
                    drainage_km += length
                    if dr_sink is not None:
                        rf = QgsFeature(dr_fields)
                        rf.setGeometry(geom)
                        rf.setAttributes(
                            [
                                api.to_int(
                                    api.prop(p, "comid", "hyriv_id", "id")
                                ),
                                api.to_int(
                                    api.prop(p, "sorder", "strahler", "order")
                                ),
                                round(length, 3),
                            ]
                        )
                        dr_sink.addFeature(rf, FAST_INSERT)
                feedback.pushInfo(
                    "%d drainage reach(es), %s in total."
                    % (len(rivers), results.fmt_km(drainage_km))
                )
                feedback.setProgress(80)
        # Longest flow path, slopes and Tc: run for BOTH modes. This block
        # used to sit inside the online branch, so with your own catchment
        # and drainage layers it was silently skipped.
        if lfp_sink is not None and rivers:
            res = hydro.longest_flow_path(
                rivers, snapped or (lat, lon), da, catchment, extend
            )
            if res is None:
                feedback.reportError(
                    "Could not trace the longest flow "
                    "path through the drainage lines."
                )
            else:
                lfp_km = round(res["length_km"], 3)
                dem_name = None
                samples = None
                if use_cloud:
                    model_key, dem_name = self.CLOUD_DEM_MAP[
                        dem_source_idx
                    ]
                    feedback.pushInfo(
                        "Fetching cloud elevation profile via %s "
                        "(interval %.0f m)..." % (dem_name, interval_m)
                    )
                    samples = profile.fetch_cloud_profile(
                        res["geometry"], model_key, interval_m=interval_m
                    )
                elif use_local and dem_layer is not None:
                    dem_name = dem_layer.name()
                    samples = profile.sample_profile(
                        res["geometry"], dem_layer, interval_m=interval_m
                    )

                if samples:
                    slopes = hydro.compute_slopes_and_tc(samples, area)

                lf = QgsFeature(lfp_f)
                lf.setGeometry(res["geometry"])
                attrs = [
                    round(res["length_km"], 3),
                    round(res["river_km"], 3),
                    round(res["ext_km"], 3),
                    (
                        None
                        if res["lc_km"] is None
                        else round(res["lc_km"], 3)
                    ),
                    res["reaches"],
                    res["head"].y(),
                    res["head"].x(),
                    res["outlet"].y(),
                    res["outlet"].x(),
                ]
                if has_slope_requested and slopes:
                    attrs.extend(
                        [
                            slopes["elev_head_m"],
                            slopes["elev_out_m"],
                            slopes["elev_drop_m"],
                            slopes["nat_slope_mkm"],
                            slopes["nat_slope_pct"],
                            slopes["eq_slope_mkm"],
                            slopes["eq_slope_pct"],
                            slopes["cwc_slope_mkm"],
                            slopes["cwc_slope_pct"],
                            slopes["ts_slope_mkm"],
                            slopes["tc_kirpich_hr"],
                            slopes["tc_bransby_hr"],
                            dem_name or "Cloud Global DEM",
                        ]
                    )
                lf.setAttributes(attrs)
                lfp_sink.addFeature(lf, FAST_INSERT)
                feedback.pushInfo(
                    "Longest flow path: %s (%s along %d reach(es) + %s "
                    "to the catchment boundary). Lc: %s."
                    % (
                        results.fmt_km(res["length_km"]),
                        results.fmt_km(res["river_km"]),
                        res["reaches"],
                        results.fmt_km(res["ext_km"]),
                        results.fmt_km(res["lc_km"]),
                    )
                )
                if slopes:
                    feedback.pushInfo(
                        "DEM Elevation Profile (%s): Head %.0f m \u2192 "
                        "Outlet %.0f m (Drop: %.0f m)."
                        % (
                            dem_name,
                            slopes["elev_head_m"],
                            slopes["elev_out_m"],
                            slopes["elev_drop_m"],
                        )
                    )
                    feedback.pushInfo(
                        "Natural slope: %.2f m/km (%.2f%%) | 10-85%% "
                        "equivalent slope: %.2f m/km (%.2f%%)."
                        % (
                            slopes["nat_slope_mkm"],
                            slopes["nat_slope_pct"],
                            slopes["eq_slope_mkm"],
                            slopes["eq_slope_pct"],
                        )
                    )
                    feedback.pushInfo(
                        "Kirpich Time of Concentration (Tc): %.2f hr "
                        "(%.0f min)."
                        % (
                            slopes["tc_kirpich_hr"],
                            slopes["tc_kirpich_min"],
                        )
                    )

                if ch_sink is not None and samples:
                    valid_samp = [
                        (d, z, lon, lat)
                        for d, z, lon, lat in samples
                        if z is not None
                    ]
                    if len(valid_samp) >= 2:
                        if valid_samp[0][1] > valid_samp[-1][1]:
                            tot = samples[-1][0]
                            samples_ordered = [
                                (round(tot - d, 5), z, lon, lat)
                                for (d, z, lon, lat) in reversed(samples)
                            ]
                            valid_samp = [
                                (d, z, lon, lat)
                                for (d, z, lon, lat) in samples_ordered
                                if z is not None
                            ]
                        else:
                            samples_ordered = samples
                        z_dat = valid_samp[0][1]
                        prev_d_val = None
                        prev_di_val = None
                        for pt_idx, (d_km, z, lon, lat) in enumerate(
                            samples_ordered
                        ):
                            if z is None:
                                continue
                            d_m = d_km * 1000.0
                            li_km = (
                                abs(d_km - prev_d_val)
                                if prev_d_val is not None
                                else 0.0
                            )
                            di_m = round(z - z_dat, 3)
                            di_sum_m = (
                                round(prev_di_val + di_m, 3)
                                if prev_di_val is not None
                                else 0.0
                            )
                            li_x_di = (
                                round(li_km * di_sum_m, 4)
                                if prev_di_val is not None
                                else 0.0
                            )
                            role = (
                                "Outlet / Bridge Site"
                                if pt_idx == 0
                                else (
                                    "Ridge / Headwater"
                                    if pt_idx == len(samples_ordered) - 1
                                    else "Station %d" % (pt_idx + 1)
                                )
                            )
                            cpf = QgsFeature(ch_fields)
                            cpf.setGeometry(
                                QgsGeometry.fromPointXY(
                                    QgsPointXY(lon, lat)
                                )
                            )
                            cpf.setAttributes(
                                [
                                    pt_idx + 1,
                                    round(d_km, 3),
                                    round(d_m, 1),
                                    round(li_km, 3),
                                    round(z, 2),
                                    di_m,
                                    di_sum_m,
                                    li_x_di,
                                    role,
                                ]
                            )
                            ch_sink.addFeature(cpf, FAST_INSERT)
                            prev_d_val = d_km
                            prev_di_val = di_m

        # Catchment Morphometrics & Slopes in Polygon Layer
        if drainage_km is not None:
            drainage_km = round(drainage_km, 3)
        compactness = None
        if area and area > 0 and raw_attrs[2] and raw_attrs[2] > 0:
            compactness = round(0.282 * (raw_attrs[2] / math.sqrt(area)), 3)
        drainage_density = None
        if drainage_km is not None and area and area > 0:
            drainage_density = round(drainage_km / area, 3)

        morph = hydro.compute_ai_morphometrics(
            area,
            raw_attrs[2],
            lfp_km,
            slopes["eq_slope_mkm"] if slopes else None,
            drainage_km,
            len(rivers),
        )
        dem_title = dem_name if (has_slope_requested and slopes) else None
        extra = {
            "compactness": compactness,
            "form_factor": morph.get("form_factor"),
            "circ_ratio": morph.get("circ_ratio"),
            "elong_ratio": morph.get("elong_ratio"),
            "drain_density": drainage_density,
            "lfp_km": lfp_km,
            "elev_head_m": slopes["elev_head_m"] if slopes else None,
            "elev_out_m": slopes["elev_out_m"] if slopes else None,
            "elev_drop_m": slopes["elev_drop_m"] if slopes else None,
            "nat_slope_mkm": slopes["nat_slope_mkm"] if slopes else None,
            "nat_slope_pct": slopes["nat_slope_pct"] if slopes else None,
            "eq_slope_mkm": slopes["eq_slope_mkm"] if slopes else None,
            "eq_slope_pct": slopes["eq_slope_pct"] if slopes else None,
            "cwc_slope_mkm": slopes["cwc_slope_mkm"] if slopes else None,
            "cwc_slope_pct": slopes["cwc_slope_pct"] if slopes else None,
            "ts_slope_mkm": slopes["ts_slope_mkm"] if slopes else None,
            "tc_kirpich_hr": slopes["tc_kirpich_hr"] if slopes else None,
            "tc_bransby_hr": slopes["tc_bransby_hr"] if slopes else None,
            "flood_regime": morph.get("flood_regime"),
            "dem_used": dem_title or "None",
        }
        ws_attrs = results.watershed_attributes(
            catchment,
            props,
            (lat, lon),
            precision,
            da,
            extra,
            has_slope=bool(has_slope_requested and slopes),
        )
        wf = QgsFeature(ws_fields)
        wf.setGeometry(catchment)
        wf.setAttributes(ws_attrs)
        ws_sink.addFeature(wf, FAST_INSERT)

        if pt_sink is not None:
            self._point_features(
                pt_sink, pt_fields, original_click, snapped, "Clicked point"
            )
        feedback.setProgress(100)
        _Styler.attach(context, ws_id, 1, "catchment", style, zoom=True)
        _Styler.attach(
            context, dr_id, 2, "drainage", style, main_only=main_only
        )
        _Styler.attach(context, lfp_id, 3, "lfp", style)
        _Styler.attach(context, pt_id, 4, "outlet", style)
        if ch_id:
            _Styler.attach(context, ch_id, 5, "chainage", style)

        out = {
            self.OUT_CATCHMENT: ws_id,
            "AREA_KM2": area,
            "LFP_KM": lfp_km,
            "DRAINAGE_KM": drainage_km,
            "DRAINAGE_DENSITY": drainage_density,
            "COMPACTNESS": compactness,
            "FORM_FACTOR": extra.get("form_factor"),
            "ELONGATION_RATIO": extra.get("elong_ratio"),
            "NAT_SLOPE_MKM": slopes["nat_slope_mkm"] if slopes else None,
            "EQ_SLOPE_MKM": slopes["eq_slope_mkm"] if slopes else None,
            "TC_KIRPICH_HR": slopes["tc_kirpich_hr"] if slopes else None,
            "ELEV_DROP_M": slopes["elev_drop_m"] if slopes else None,
        }
        for key, value in (
            (self.OUT_DRAINAGE, dr_id),
            (self.OUT_LFP, lfp_id),
            (self.OUT_OUTLET, pt_id),
            (self.OUT_CHAINAGE, ch_id),
        ):
            if value:
                out[key] = value
        return out


# ------------------------------------------------------------------ downstream


class DownstreamAlgorithm(_Base):
    OUT_PATH = "FLOW_PATH"
    OUT_START = "START_POINT"

    def name(self):
        return "downstream"

    def displayName(self):
        return "Downstream Flow Path Tracer"

    def createInstance(self):
        return DownstreamAlgorithm()

    def shortHelpString(self):
        return help_html(
            "Downstream Flow Path Tracer",
            "Traces the path water takes from any point on Earth down to "
            "the sea or an inland sink, reach by reach, using the free "
            "Global Watersheds API (MERIT-Hydro).",
            [
                (
                    "Start Point:",
                    [
                        "<b>Pick on Map Canvas:</b> click the button next to "
                        "the box, then click on the map.",
                        "Works between 60\u00b0S and 85\u00b0N.",
                    ],
                ),
                (
                    "Precision and Line Options:",
                    [
                        "Higher or lower precision, simplify or beautify, as "
                        "for the catchment tool."
                    ],
                ),
                (
                    "Output:",
                    [
                        "One line per river reach with "
                        + code("comid")
                        + ", "
                        + code("sorder")
                        + ", "
                        + code("length_km")
                        + " and "
                        + code("dist_km")
                        + " (distance from the start).",
                        "The total length and number of reaches are in the "
                        "Log, like the web app: <i>Found 152 river reach(es) "
                        "downstream \u2026 Total length 1,700 km</i>.",
                    ],
                ),
                (
                    "Symbology:",
                    ["Choose line color theme from the compact dropdown."],
                ),
            ],
            CREDIT_NOTE,
        )

    def initAlgorithm(self, config=None):
        self._outlet_parameters()
        self.addParameter(
            QgsProcessingParameterEnum(
                self.SYMBOLOGY,
                "Symbology color theme",
                options=[
                    "Classic Blue (width 1.0 mm)",
                    "Cyan Highlight (width 1.0 mm)",
                    "Navy Blue (width 1.2 mm)",
                    "Keep QGIS default symbology",
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_PATH, "Downstream flow path", type=SOURCE_LINE
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_START, "Start point", type=SOURCE_POINT, optional=True
            )
        )
        self.addOutput(
            QgsProcessingOutputNumber("LENGTH_KM", "Flow path length (km)")
        )
        self.addOutput(
            QgsProcessingOutputNumber("REACHES", "Number of river reaches")
        )

    def processAlgorithm(self, parameters, context, feedback):
        lat, lon, precision, simplify, beautify = self._outlet(
            parameters, context
        )
        symb_idx = self.parameterAsEnum(parameters, self.SYMBOLOGY, context)
        style = None
        if symb_idx == 0:
            style = {"flowpath_color": "#000df6", "flowpath_width": 1.0}
        elif symb_idx == 1:
            style = {"flowpath_color": "#00e5ff", "flowpath_width": 1.0}
        elif symb_idx == 2:
            style = {"flowpath_color": "#0d47a1", "flowpath_width": 1.2}
        fields = _fields(results.reach_fields(True))
        sink, dest = self.parameterAsSink(
            parameters, self.OUT_PATH, context, fields, WKB_MULTILINE, WGS84
        )
        if sink is None:
            raise QgsProcessingException(
                self.invalidSinkError(parameters, self.OUT_PATH)
            )
        pt_fields = _fields(point_fields())
        pt_sink, pt_id = self.parameterAsSink(
            parameters, self.OUT_START, context, pt_fields, WKB_POINT, WGS84
        )
        feedback.pushInfo(
            "Start: %.6f, %.6f (latitude, longitude)" % (lat, lon)
        )
        items, error = fetch_items(
            "flowpath", lat, lon, precision, simplify, beautify, feedback
        )
        if error:
            raise QgsProcessingException(error)
        if not items:
            raise QgsProcessingException(api.error_message(404, "flowpath"))
        da = results.distance_area()
        ordered = results.order_flowpath(items, lat, lon)[1]
        total = 0.0
        for geom, p in ordered:
            length = da.measureLength(geom) / 1000.0
            f = QgsFeature(fields)
            f.setGeometry(geom)
            f.setAttributes(
                [
                    api.to_int(api.prop(p, "comid", "hyriv_id", "id")),
                    api.to_int(api.prop(p, "sorder", "strahler", "order")),
                    round(length, 3),
                    round(total, 3),
                ]
            )
            total += length
            sink.addFeature(f, FAST_INSERT)
        if pt_sink is not None:
            self._point_features(
                pt_sink, pt_fields, (lat, lon), None, "Clicked point"
            )
        feedback.pushInfo(
            "Found %d river reach(es) downstream of coordinates: %.3f, %.3f."
            " Total length: %s (%s miles)."
            % (
                len(ordered),
                lat,
                lon,
                results.fmt_km(total),
                "{:,.0f}".format(total * 0.621371),
            )
        )
        _Styler.attach(context, dest, 1, "flowpath", style, zoom=True)
        _Styler.attach(context, pt_id, 2, "outlet", style)
        out = {
            self.OUT_PATH: dest,
            "LENGTH_KM": total,
            "REACHES": len(ordered),
        }
        if pt_id:
            out[self.OUT_START] = pt_id
        return out


# ------------------------------------------------------------------ flow path
# slopes


class FlowPathSlopeAlgorithm(QgsProcessingAlgorithm):
    INPUT = "INPUT"
    INPUT_SUBCATCHMENT = "INPUT_SUBCATCHMENT"
    CATCHMENT_ID_FIELD = "CATCHMENT_ID_FIELD"
    INPUT_DRAINAGE = "INPUT_DRAINAGE"
    DRAINAGE_ID_FIELD = "DRAINAGE_ID_FIELD"
    CATCHMENT_ID = "CATCHMENT_ID"
    EXTEND_TO_DIVIDE = "EXTEND_TO_DIVIDE"
    DEM_SOURCE = "DEM_SOURCE"
    DEM = "DEM"
    AREA = "AREA"
    CHAINAGE_INTERVAL = "CHAINAGE_INTERVAL"
    OUTPUT = "OUTPUT"
    OUT_CHAINAGE = "OUT_CHAINAGE"
    OUT_SUBCATCHMENT = "OUT_SUBCATCHMENT"
    OUT_LFP = "OUT_LFP"

    CLOUD_DEM_MAP = [
        ("copernicus_90m", "Copernicus Global DSM 90m (Cloud)"),
        ("copernicus_30m", "Copernicus Global DSM 30m (Cloud)"),
        ("srtm_30m", "SRTM 30m (Cloud)"),
        ("srtm_90m", "SRTM 90m (Cloud)"),
        ("alos_30m", "ALOS World 3D 30m (Cloud)"),
        ("nasadem_30m", "NASADEM Global 30m (Cloud)"),
    ]

    def name(self):
        return "flowpathslope"

    def displayName(self):
        return "Calculate Flow Path Slopes (CWC & USGS Method)"

    def group(self):
        return GROUP

    def groupId(self):
        return "globalwatershedtracer"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))

    def createInstance(self):
        return FlowPathSlopeAlgorithm()

    def shortHelpString(self):
        return help_html(
            "Calculate Flow Path Slopes (CWC &amp; USGS Method)",
            "Computes comprehensive hydrological slope metrics using "
            "elevation data from Instant Cloud "
            "Global DEMs or a local raster layer.<br><br>"
            "<b>Two Operating Modes:</b><br>"
            "• <b>Mode 1 (Direct Flow Path Line):</b> Select an existing flow "
            "path or river center line layer.<br>"
            "• <b>Mode 2 (Subcatchment &amp; Drainage Network):</b> Select a "
            "Subcatchment polygon layer and Drainage "
            "line layer with Catchment ID fields. The tool automatically "
            "extracts the continuous longest flow path "
            "for the selected Catchment ID and calculates its slopes.",
            [
                (
                    "Mode 1 - Direct Line Input:",
                    [
                        "Any line or multi-line vector layer in QGIS "
                        "(surveyed reach, river center line, or longest flow "
                        "path).",
                    ],
                ),
                (
                    "Mode 2 - Subcatchment &amp; Drainage Network:",
                    [
                        "<b>Subcatchment Polygon layer:</b> Polygon layer "
                        "with subcatchment boundaries.",
                        "<b>Catchment ID field:</b> Field identifying each "
                        "individual subcatchment.",
                        "<b>Drainage Line layer:</b> Line layer containing "
                        "river/stream channels.",
                        "<b>Drainage Catchment ID field:</b> Field matching "
                        "the subcatchment ID.",
                        "<b>Catchment ID to process:</b> Enter or pick "
                        "specific Catchment ID (leave empty to process "
                        "selected or all).",
                    ],
                ),
                (
                    "Slope &amp; Hydrological Metrics:",
                    [
                        "<b>1. CWC Equivalent Slope (Central Water "
                        "Commission, Table A-1):</b> "
                        + code("S_cwc = sum(L_i * (D_{i-1} + D_i)) / L^2")
                        + " in m/km and %, where D_i is height above "
                        "downstream outlet bed level datum.",
                        "<b>2. 10-85% Equivalent Slope (USGS / TR-55):</b> "
                        + code("S_eq = (Z_85% - Z_10%) / (0.75 * L)")
                        + " in m/km and %.",
                        "<b>3. Natural Slope:</b> "
                        + code("S_nat = (Z_head - Z_outlet) / L")
                        + " in m/km and %.",
                        "<b>4. Taylor-Schwarz Slope:</b> "
                        + code("S_ts = [ L / sum(l_i / sqrt(s_i)) ]^2")
                        + " in m/km.",
                        "<b>5. Time of Concentration (Tc):</b> Kirpich (1940) "
                        "and Bransby-Williams (using subcatchment area).",
                        "<b>6. Bed Elevations:</b> Headwater elevation, "
                        "outlet elevation, and total drop (m).",
                    ],
                ),
                (
                    "Elevation DEM Options:",
                    [
                        "<b>Multi-Cloud DEMs:</b> Instant zero-download "
                        "elevation streaming (Copernicus 90m/30m, SRTM "
                        "30m/90m, ALOS 30m, NASADEM).",
                        "<b>Local Custom DEM:</b> Choose any raster layer "
                        "loaded in your QGIS project.",
                    ],
                ),
            ],
            notes=[
                "Automatically detects flow path orientation (upstream to "
                "downstream) so slope values are always positive and "
                "consistent.",
                "Appends slope attribute fields directly to every feature in "
                "the output layer.",
            ],
        )

    def initAlgorithm(self, config=None):
        # Mode 1 Parameter
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT,
                "Input Flow Path line layer [Mode 1: Direct Line Layer]",
                [QgsProcessing.SourceType.TypeVectorLine],
                optional=True,
            )
        )

        # Mode 2 Parameters
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT_SUBCATCHMENT,
                "Subcatchment Polygon layer [Mode 2: By Catchment ID]",
                [QgsProcessing.SourceType.TypeVectorPolygon],
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterField(
                self.CATCHMENT_ID_FIELD,
                "Subcatchment ID field (Polygon Layer) [Mode 2]",
                parentLayerParameterName=self.INPUT_SUBCATCHMENT,
                type=QgsProcessingParameterField.DataType.Any,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.INPUT_DRAINAGE,
                "Drainage Line layer [Mode 2: By Catchment ID]",
                [QgsProcessing.SourceType.TypeVectorLine],
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterField(
                self.DRAINAGE_ID_FIELD,
                "Catchment ID field (Drainage Line Layer) [Mode 2]",
                parentLayerParameterName=self.INPUT_DRAINAGE,
                type=QgsProcessingParameterField.DataType.Any,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.CATCHMENT_ID,
                "Catchment ID to process [Mode 2] (leave empty to process "
                "selected feature or all)",
                optional=True,
                defaultValue="",
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.EXTEND_TO_DIVIDE,
                "Extend longest flow path to subcatchment boundary divide "
                "[Mode 2]",
                defaultValue=True,
                optional=True,
            )
        )

        CLOUD_DEM_OPTIONS = [
            "Copernicus Global DSM 90m (Cloud - Default, Matches MERIT scale)",
            "Copernicus Global DSM 30m (Cloud - High-Res 30m)",
            "SRTM 30m (Cloud - NASA 1 arc-second)",
            "SRTM 90m (Cloud - NASA 3 arc-second)",
            "ALOS World 3D 30m (Cloud - JAXA)",
            "NASADEM Global 30m (Cloud)",
            "Use Local Custom DEM Layer below",
        ]
        self.addParameter(
            QgsProcessingParameterEnum(
                self.DEM_SOURCE,
                "Elevation DEM source (Multi-Cloud DEM or Local)",
                options=CLOUD_DEM_OPTIONS,
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.DEM,
                "Local Custom DEM raster (only used if 'Use Local Custom DEM "
                "Layer' chosen above)",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.AREA,
                "Catchment Area in km² (optional, used for Bransby-Williams "
                "Tc; auto-calculated in Mode 2)",
                type=QgsProcessingParameterNumber.Type.Double,
                optional=True,
                defaultValue=None,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.CHAINAGE_INTERVAL,
                "Chainage sampling interval (meters)",
                type=QgsProcessingParameterNumber.Type.Double,
                defaultValue=500.0,
                minValue=10.0,
                maxValue=100000.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT,
                "Flow Path with Slopes & CWC Attributes",
                type=SOURCE_LINE,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_CHAINAGE,
                "Chainage Station Points (CWC Table A-1)",
                type=SOURCE_POINT,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_SUBCATCHMENT,
                "Selected Subcatchment Polygon [Mode 2]",
                type=SOURCE_POLYGON,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUT_LFP,
                "Longest Flow Path (raw line) [Mode 2]",
                type=SOURCE_LINE,
                optional=True,
            )
        )

    def processAlgorithm(self, parameters, context, feedback):
        sub_source = self.parameterAsSource(
            parameters, self.INPUT_SUBCATCHMENT, context
        )
        dr_source = self.parameterAsSource(
            parameters, self.INPUT_DRAINAGE, context
        )
        line_source = self.parameterAsSource(parameters, self.INPUT, context)

        if sub_source is not None and dr_source is not None:
            return self._process_subcatchment_mode(
                parameters, context, feedback, sub_source, dr_source
            )
        elif line_source is not None:
            return self._process_manual_line_mode(
                parameters, context, feedback, line_source
            )
        else:
            raise QgsProcessingException(
                "Please provide either an 'Input Flow Path line layer' (Mode "
                "1) "
                "OR both 'Subcatchment Polygon layer' and 'Drainage Line "
                "layer' (Mode 2)."
            )

    def _process_manual_line_mode(self, parameters, context, feedback, source):
        dem_source_idx = self.parameterAsEnum(
            parameters, self.DEM_SOURCE, context
        )
        local_dem = self.parameterAsRasterLayer(parameters, self.DEM, context)
        area_val = self.parameterAsDouble(parameters, self.AREA, context)
        if area_val <= 0:
            area_val = None

        interval_m = self.parameterAsDouble(
            parameters, self.CHAINAGE_INTERVAL, context
        )
        if interval_m <= 0:
            interval_m = 500.0

        is_cloud = dem_source_idx < len(self.CLOUD_DEM_MAP)
        cloud_model = (
            self.CLOUD_DEM_MAP[dem_source_idx][0] if is_cloud else None
        )
        dem_title = (
            self.CLOUD_DEM_MAP[dem_source_idx][1]
            if is_cloud
            else (local_dem.name() if local_dem else "Unknown DEM")
        )

        if not is_cloud and local_dem is None:
            raise QgsProcessingException(
                "Please select a Local Custom DEM raster layer or choose a "
                "Cloud DEM source."
            )

        out_fields = QgsFields(source.fields())
        existing_names = set(source.fields().names())
        slope_defs = results.slope_field_definitions()
        if "length_km" not in existing_names:
            slope_defs = [
                results.make_field("length_km", "double", 20, 3)
            ] + slope_defs

        for f in slope_defs:
            if f.name() not in existing_names:
                out_fields.append(f)

        sink, dest = self.parameterAsSink(
            parameters,
            self.OUTPUT,
            context,
            out_fields,
            source.wkbType(),
            source.sourceCrs(),
        )
        if sink is None:
            raise QgsProcessingException(
                self.invalidSinkError(parameters, self.OUTPUT)
            )

        chain_fields = _fields(results.chainage_fields())
        chain_sink, chain_dest = self.parameterAsSink(
            parameters,
            self.OUT_CHAINAGE,
            context,
            chain_fields,
            WKB_POINT,
            WGS84,
        )

        source_crs = source.sourceCrs()
        xform = (
            QgsCoordinateTransform(
                source_crs, WGS84, context.transformContext()
            )
            if source_crs != WGS84
            else None
        )

        features = source.getFeatures()
        total_feats = source.featureCount()
        processed = 0

        for i, feat in enumerate(features):
            if feedback.isCanceled():
                break
            geom = feat.geometry()
            if geom is None or geom.isEmpty():
                continue

            geom_wgs = QgsGeometry(geom)
            if xform is not None:
                if not results.transform_in_place(geom_wgs, xform, "feature"):
                    continue

            if is_cloud:
                samples = profile.fetch_cloud_profile(
                    geom_wgs, cloud_model, interval_m=interval_m
                )
            else:
                samples = profile.sample_profile(
                    geom_wgs, local_dem, interval_m=interval_m
                )

            slopes = (
                hydro.compute_slopes_and_tc(samples, area_val)
                if samples
                else None
            )

            out_feat = QgsFeature(out_fields)
            out_feat.setGeometry(geom)

            attrs = list(feat.attributes())
            length_km = round(samples[-1][0], 3) if samples else None
            slope_vals = {
                "length_km": length_km,
                "elev_head_m": slopes["elev_head_m"] if slopes else None,
                "elev_out_m": slopes["elev_out_m"] if slopes else None,
                "elev_drop_m": slopes["elev_drop_m"] if slopes else None,
                "nat_slp_mkm": slopes["nat_slope_mkm"] if slopes else None,
                "nat_slp_pct": slopes["nat_slope_pct"] if slopes else None,
                "eq_slp_mkm": slopes["eq_slope_mkm"] if slopes else None,
                "eq_slp_pct": slopes["eq_slope_pct"] if slopes else None,
                "cwc_slp_mkm": slopes["cwc_slope_mkm"] if slopes else None,
                "cwc_slp_pct": slopes["cwc_slope_pct"] if slopes else None,
                "ts_slp_mkm": slopes["ts_slope_mkm"] if slopes else None,
                "tc_kirpich_hr": slopes["tc_kirpich_hr"] if slopes else None,
                "tc_bransby_hr": (
                    slopes.get("tc_bransby_hr") if slopes else None
                ),
                "dem_used": dem_title,
            }

            for f in slope_defs:
                if f.name() not in existing_names:
                    attrs.append(slope_vals.get(f.name()))

            out_feat.setAttributes(attrs)
            sink.addFeature(out_feat, FAST_INSERT)
            processed += 1

            if chain_sink is not None and samples:
                valid_samp = [
                    (d, z, lon, lat)
                    for d, z, lon, lat in samples
                    if z is not None
                ]
                if len(valid_samp) >= 2:
                    if valid_samp[0][1] > valid_samp[-1][1]:
                        tot = samples[-1][0]
                        samples_ordered = [
                            (round(tot - d, 5), z, lon, lat)
                            for (d, z, lon, lat) in reversed(samples)
                        ]
                        valid_samp = [
                            (d, z, lon, lat)
                            for (d, z, lon, lat) in samples_ordered
                            if z is not None
                        ]
                    else:
                        samples_ordered = samples
                    z_dat = valid_samp[0][1]
                    prev_d_val = None
                    prev_di_val = None
                    for pt_idx, (d_km, z, lon, lat) in enumerate(
                        samples_ordered
                    ):
                        if z is None:
                            continue
                        d_m = d_km * 1000.0
                        li_km = (
                            abs(d_km - prev_d_val)
                            if prev_d_val is not None
                            else 0.0
                        )
                        di_m = round(z - z_dat, 3)
                        di_sum_m = (
                            round(prev_di_val + di_m, 3)
                            if prev_di_val is not None
                            else 0.0
                        )
                        li_x_di = (
                            round(li_km * di_sum_m, 4)
                            if prev_di_val is not None
                            else 0.0
                        )
                        role = (
                            "Outlet / Bridge Site"
                            if pt_idx == 0
                            else (
                                "Ridge / Headwater"
                                if pt_idx == len(samples_ordered) - 1
                                else "Station %d" % (pt_idx + 1)
                            )
                        )
                        cpf = QgsFeature(chain_fields)
                        cpf.setGeometry(
                            QgsGeometry.fromPointXY(QgsPointXY(lon, lat))
                        )
                        cpf.setAttributes(
                            [
                                pt_idx + 1,
                                round(d_km, 3),
                                round(d_m, 1),
                                round(li_km, 3),
                                round(z, 2),
                                di_m,
                                di_sum_m,
                                li_x_di,
                                role,
                            ]
                        )
                        chain_sink.addFeature(cpf, FAST_INSERT)
                        prev_d_val = d_km
                        prev_di_val = di_m

            if total_feats > 0:
                feedback.setProgress(int((i + 1) / total_feats * 100))

        feedback.pushInfo(
            "Computed slopes for %d feature(s). Output layer saved with CWC "
            "equivalent slope attributes." % processed
        )
        _Styler.attach(context, dest, 1, "lfp", None)
        if chain_dest:
            _Styler.attach(context, chain_dest, 2, "chainage", None)
        res_dict = {self.OUTPUT: dest}
        if chain_dest:
            res_dict[self.OUT_CHAINAGE] = chain_dest
        return res_dict

    def _process_subcatchment_mode(
        self, parameters, context, feedback, sub_source, dr_source
    ):
        cat_id_field = self.parameterAsString(
            parameters, self.CATCHMENT_ID_FIELD, context
        )
        dr_id_field = self.parameterAsString(
            parameters, self.DRAINAGE_ID_FIELD, context
        )
        target_cid = self.parameterAsString(
            parameters, self.CATCHMENT_ID, context
        )
        extend_to_divide = self.parameterAsBoolean(
            parameters, self.EXTEND_TO_DIVIDE, context
        )
        dem_source_idx = self.parameterAsEnum(
            parameters, self.DEM_SOURCE, context
        )
        local_dem = self.parameterAsRasterLayer(parameters, self.DEM, context)
        user_area = self.parameterAsDouble(parameters, self.AREA, context)
        interval_m = self.parameterAsDouble(
            parameters, self.CHAINAGE_INTERVAL, context
        )
        if interval_m <= 0:
            interval_m = 500.0

        is_cloud = dem_source_idx < len(self.CLOUD_DEM_MAP)
        cloud_model = (
            self.CLOUD_DEM_MAP[dem_source_idx][0] if is_cloud else None
        )
        dem_title = (
            self.CLOUD_DEM_MAP[dem_source_idx][1]
            if is_cloud
            else (local_dem.name() if local_dem else "Unknown DEM")
        )

        if not is_cloud and local_dem is None:
            raise QgsProcessingException(
                "Please select a Local Custom DEM raster layer or choose a "
                "Cloud DEM source."
            )

        # Resolve field names if not provided
        sub_fields = sub_source.fields()
        dr_fields = dr_source.fields()
        sub_field_names = [f.name() for f in sub_fields]
        dr_field_names = [f.name() for f in dr_fields]

        if not cat_id_field:
            for cand in (
                "cat_id",
                "catchment_id",
                "subcat_id",
                "id",
                "sub_id",
                "basin_id",
                "fid",
                "GRIDCODE",
            ):
                if cand.lower() in [f.lower() for f in sub_field_names]:
                    cat_id_field = cand
                    break
            if not cat_id_field and sub_field_names:
                cat_id_field = sub_field_names[0]

        if not dr_id_field:
            for cand in ([cat_id_field] if cat_id_field else []) + [
                "cat_id",
                "catchment_id",
                "subcat_id",
                "id",
                "sub_id",
                "basin_id",
                "fid",
                "GRIDCODE",
            ]:
                if cand and cand.lower() in [
                    f.lower() for f in dr_field_names
                ]:
                    dr_id_field = cand
                    break
            if not dr_id_field and dr_field_names:
                dr_id_field = dr_field_names[0]

        if not cat_id_field or cat_id_field not in sub_field_names:
            raise QgsProcessingException(
                "Could not find a valid Catchment ID field in Subcatchment "
                "Polygon layer."
            )
        if not dr_id_field or dr_id_field not in dr_field_names:
            raise QgsProcessingException(
                "Could not find a valid Catchment ID field in Drainage Line "
                "layer."
            )

        # Determine target IDs to process
        target_ids = []
        if target_cid and target_cid.strip():
            target_ids = [target_cid.strip()]
        else:
            # Check if subcatchment features are selected
            sub_feats_all = list(sub_source.getFeatures())
            sel_feats = (
                [
                    f
                    for f in sub_feats_all
                    if f.id() in sub_source.selectedFeatureIds()
                ]
                if hasattr(sub_source, "selectedFeatureIds")
                else []
            )
            use_feats = sel_feats if sel_feats else sub_feats_all
            seen = set()
            for f in use_feats:
                val = f[cat_id_field]
                if val is not None:
                    s_val = str(val).strip()
                    if s_val and s_val not in seen:
                        seen.add(s_val)
                        target_ids.append(s_val)

        if not target_ids:
            raise QgsProcessingException(
                "No valid Catchment IDs found to process in Subcatchment "
                "layer."
            )

        feedback.pushInfo(
            "Processing %d subcatchment(s): %s"
            % (
                len(target_ids),
                ", ".join(target_ids[:10])
                + ("..." if len(target_ids) > 10 else ""),
            )
        )

        # Setup Coordinate Transforms
        sub_crs = sub_source.sourceCrs()
        dr_crs = dr_source.sourceCrs()
        sub_xform = (
            QgsCoordinateTransform(sub_crs, WGS84, context.transformContext())
            if sub_crs != WGS84
            else None
        )
        dr_xform = (
            QgsCoordinateTransform(dr_crs, WGS84, context.transformContext())
            if dr_crs != WGS84
            else None
        )
        to_sub_crs = (
            QgsCoordinateTransform(WGS84, sub_crs, context.transformContext())
            if sub_crs != WGS84
            else None
        )

        da = results.distance_area()

        # Build Output Fields for OUTPUT (Flow Path with Slopes)
        out_fields = QgsFields()
        out_fields.append(QgsField("catchment_id", QVariant.String, len=50))
        out_fields.append(
            QgsField("sub_area_km2", QVariant.Double, "double", 20, 3)
        )
        out_fields.append(
            QgsField("length_km", QVariant.Double, "double", 20, 3)
        )
        out_fields.append(
            QgsField("river_km", QVariant.Double, "double", 20, 3)
        )
        out_fields.append(QgsField("ext_km", QVariant.Double, "double", 20, 3))
        out_fields.append(QgsField("lc_km", QVariant.Double, "double", 20, 3))
        out_fields.append(QgsField("reaches", QVariant.Int))
        for f in results.slope_field_definitions():
            if f.name() not in [fld.name() for fld in out_fields]:
                out_fields.append(f)

        sink, dest = self.parameterAsSink(
            parameters,
            self.OUTPUT,
            context,
            out_fields,
            WKB_MULTILINE,
            sub_crs,
        )
        if sink is None:
            raise QgsProcessingException(
                self.invalidSinkError(parameters, self.OUTPUT)
            )

        chain_fields = QgsFields()
        chain_fields.append(QgsField("catchment_id", QVariant.String, len=50))
        for f in results.chainage_fields():
            chain_fields.append(f)
        chain_sink, chain_dest = self.parameterAsSink(
            parameters,
            self.OUT_CHAINAGE,
            context,
            chain_fields,
            WKB_POINT,
            WGS84,
        )

        sub_sink, sub_dest = self.parameterAsSink(
            parameters,
            self.OUT_SUBCATCHMENT,
            context,
            sub_fields,
            WKB_MULTIPOLYGON,
            sub_crs,
        )

        lfp_sink, lfp_dest = self.parameterAsSink(
            parameters,
            self.OUT_LFP,
            context,
            out_fields,
            WKB_MULTILINE,
            sub_crs,
        )

        all_sub_features = list(sub_source.getFeatures())
        all_dr_features = list(dr_source.getFeatures())

        processed_count = 0
        total_targets = len(target_ids)

        for i, cid in enumerate(target_ids):
            if feedback.isCanceled():
                break

            feedback.pushInfo(
                f"[{i + 1}/{total_targets}] Extracting longest flow path for "
                f"Catchment ID: {cid}"
            )

            # 1. Filter Subcatchment Polygon(s)
            matching_subs = [
                f
                for f in all_sub_features
                if str(f[cat_id_field]).strip() == cid
            ]
            if not matching_subs:
                feedback.reportError(
                    f"No subcatchment polygon found with ID '{cid}'. Skipping."
                )
                continue

            sub_geoms = [
                f.geometry()
                for f in matching_subs
                if f.geometry() and not f.geometry().isEmpty()
            ]
            if not sub_geoms:
                continue
            cat_poly = (
                QgsGeometry.unaryUnion(sub_geoms)
                if len(sub_geoms) > 1
                else sub_geoms[0]
            )

            if sub_sink is not None:
                sf = QgsFeature(sub_fields)
                sf.setGeometry(cat_poly)
                sf.setAttributes(matching_subs[0].attributes())
                sub_sink.addFeature(sf, FAST_INSERT)

            cat_poly_wgs = QgsGeometry(cat_poly)
            if sub_xform is not None:
                if not results.transform_in_place(
                    cat_poly_wgs, sub_xform, "catchment"
                ):
                    feedback.reportError(
                        f"The catchment for Catchment ID '{cid}' could not be "
                        "reprojected. Skipping."
                    )
                    continue

            sub_area_km2 = round(da.measureArea(cat_poly_wgs) / 1000000.0, 3)
            area_for_tc = (
                user_area if (user_area and user_area > 0) else sub_area_km2
            )

            # 2. Filter Drainage Lines
            matching_drs = [
                f
                for f in all_dr_features
                if str(f[dr_id_field]).strip() == cid
            ]
            if not matching_drs:
                feedback.reportError(
                    f"No drainage lines found with Catchment ID '{cid}'. "
                    f"Skipping."
                )
                continue

            rivers = []
            for f in matching_drs:
                g = f.geometry()
                if g and not g.isEmpty():
                    gw = QgsGeometry(g)
                    if dr_xform is not None:
                        if not results.transform_in_place(
                            gw, dr_xform, "feature"
                        ):
                            continue
                    rivers.append(
                        (
                            gw,
                            (
                                {
                                    fld.name(): f[fld.name()]
                                    for fld in f.fields()
                                }
                                if hasattr(f, "fields")
                                else {}
                            ),
                        )
                    )

            if not rivers:
                feedback.reportError(
                    f"Valid drainage geometries not found for Catchment ID "
                    f"'{cid}'. Skipping."
                )
                continue

            # 3. Orient streams downstream
            rivers = hydro.orient_streams_downstream(
                rivers, outlet=None, da=da, dem_layer=local_dem
            )

            # 4. Find Subcatchment Drainage Outlet
            outlet = hydro.find_drainage_outlet(rivers, cat_poly_wgs, da)
            if not outlet:
                feedback.reportError(
                    f"Could not determine drainage outlet for Catchment ID "
                    f"'{cid}'. Skipping."
                )
                continue

            # 5. Extract Longest Flow Path
            res = hydro.longest_flow_path(
                rivers, outlet, da, cat_poly_wgs, extend=extend_to_divide
            )
            if not res or not res.get("geometry"):
                feedback.reportError(
                    f"Could not trace longest flow path through drainage "
                    f"lines for Catchment ID '{cid}'. Skipping."
                )
                continue

            lfp_wgs = res["geometry"]
            lfp_out = QgsGeometry(lfp_wgs)
            if to_sub_crs is not None:
                if not results.transform_in_place(
                    lfp_out, to_sub_crs, "longest flow path"
                ):
                    feedback.reportError(
                        f"The longest flow path for Catchment ID '{cid}' "
                        f"could not be "
                        "reprojected. Skipping."
                    )
                    continue

            # 6. Sample DEM Elevations and Compute Slopes
            if is_cloud:
                samples = profile.fetch_cloud_profile(
                    lfp_wgs, cloud_model, interval_m=interval_m
                )
            else:
                samples = profile.sample_profile(
                    lfp_wgs, local_dem, interval_m=interval_m
                )

            slopes = (
                hydro.compute_slopes_and_tc(samples, area_for_tc)
                if samples
                else None
            )

            # 7. Write to OUTPUT Feature
            out_feat = QgsFeature(out_fields)
            out_feat.setGeometry(lfp_out)
            out_attrs = [
                cid,
                sub_area_km2,
                round(res["length_km"], 3),
                round(res["river_km"], 3),
                round(res["ext_km"], 3),
                (
                    round(res["lc_km"], 3)
                    if res.get("lc_km") is not None
                    else None
                ),
                res["reaches"],
                slopes["elev_head_m"] if slopes else None,
                slopes["elev_out_m"] if slopes else None,
                slopes["elev_drop_m"] if slopes else None,
                slopes["nat_slope_mkm"] if slopes else None,
                slopes["nat_slope_pct"] if slopes else None,
                slopes["eq_slope_mkm"] if slopes else None,
                slopes["eq_slope_pct"] if slopes else None,
                slopes["cwc_slope_mkm"] if slopes else None,
                slopes["cwc_slope_pct"] if slopes else None,
                slopes["ts_slope_mkm"] if slopes else None,
                slopes["tc_kirpich_hr"] if slopes else None,
                slopes.get("tc_bransby_hr") if slopes else None,
                dem_title,
            ]
            out_feat.setAttributes(out_attrs)
            sink.addFeature(out_feat, FAST_INSERT)

            if lfp_sink is not None:
                lfp_f = QgsFeature(out_fields)
                lfp_f.setGeometry(lfp_out)
                lfp_f.setAttributes(out_attrs)
                lfp_sink.addFeature(lfp_f, FAST_INSERT)

            # 8. Write Chainage Points if enabled
            if chain_sink is not None and samples:
                valid_samp = [
                    (d, z, lon, lat)
                    for d, z, lon, lat in samples
                    if z is not None
                ]
                if len(valid_samp) >= 2:
                    if valid_samp[0][1] > valid_samp[-1][1]:
                        tot = samples[-1][0]
                        samples_ordered = [
                            (round(tot - d, 5), z, lon, lat)
                            for (d, z, lon, lat) in reversed(samples)
                        ]
                        valid_samp = [
                            (d, z, lon, lat)
                            for (d, z, lon, lat) in samples_ordered
                            if z is not None
                        ]
                    else:
                        samples_ordered = samples
                    z_dat = valid_samp[0][1]
                    prev_d_val = None
                    prev_di_val = None
                    for pt_idx, (d_km, z, lon, lat) in enumerate(
                        samples_ordered
                    ):
                        if z is None:
                            continue
                        d_m = d_km * 1000.0
                        li_km = (
                            abs(d_km - prev_d_val)
                            if prev_d_val is not None
                            else 0.0
                        )
                        di_m = round(z - z_dat, 3)
                        di_sum_m = (
                            round(prev_di_val + di_m, 3)
                            if prev_di_val is not None
                            else 0.0
                        )
                        li_x_di = (
                            round(li_km * di_sum_m, 4)
                            if prev_di_val is not None
                            else 0.0
                        )
                        role = (
                            "Outlet / Bridge Site"
                            if pt_idx == 0
                            else (
                                "Ridge / Headwater"
                                if pt_idx == len(samples_ordered) - 1
                                else "Station %d" % (pt_idx + 1)
                            )
                        )
                        cpf = QgsFeature(chain_fields)
                        cpf.setGeometry(
                            QgsGeometry.fromPointXY(QgsPointXY(lon, lat))
                        )
                        cpf.setAttributes(
                            [
                                cid,
                                pt_idx + 1,
                                round(d_km, 3),
                                round(d_m, 1),
                                round(li_km, 3),
                                round(z, 2),
                                di_m,
                                di_sum_m,
                                li_x_di,
                                role,
                            ]
                        )
                        chain_sink.addFeature(cpf, FAST_INSERT)
                        prev_d_val = d_km
                        prev_di_val = di_m

            processed_count += 1
            feedback.setProgress(int((i + 1) / total_targets * 100))

        feedback.pushInfo(
            "Successfully extracted longest flow path and slopes for %d "
            "subcatchment(s)." % processed_count
        )
        _Styler.attach(context, dest, 1, "lfp", None)
        if chain_dest:
            _Styler.attach(context, chain_dest, 2, "chainage", None)
        if sub_dest:
            _Styler.attach(context, sub_dest, 3, "catchment", None)

        res_dict = {self.OUTPUT: dest}
        if chain_dest:
            res_dict[self.OUT_CHAINAGE] = chain_dest
        if sub_dest:
            res_dict[self.OUT_SUBCATCHMENT] = sub_dest
        if lfp_dest:
            res_dict[self.OUT_LFP] = lfp_dest
        return res_dict
