# -*- coding: utf-8 -*-
"""Runs one delineation or flow path trace and builds the result layers."""

import math
import time

from qgis.core import QgsApplication, QgsProject, QgsTask, QgsWkbTypes
from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal

from . import api, hydro, results, styles
from .compat import log, log_exception

UPSTREAM, DOWNSTREAM, SLOPE_ONLY, EXISTING_BASIN = (
    "upstream",
    "downstream",
    "slope_only",
    "existing_basin",
)


class RunResult(object):
    def __init__(self, mode, lat, lon, opts):
        self.mode = mode
        self.click = (
            (lat, lon) if (lat is not None and lon is not None) else None
        )
        self.opts = dict(opts)
        self.urls = []
        self.items = {}
        self.layers = {}
        self.group = None
        self.summary = ""
        self.snapped = None
        self.path = None
        self.samples = None
        self.lfp_samples = None
        self.metrics = {}

    @property
    def title(self):
        if self.mode == UPSTREAM:
            what = "Watershed"
        elif self.mode == DOWNSTREAM:
            what = "Flow path"
        elif self.mode == EXISTING_BASIN:
            what = "Basin: %s" % self.opts.get("catchment_name", "Custom")
        else:
            what = "Flow Path Slopes"
        if self.click and len(self.click) >= 2:
            return "%s %.5f, %.5f" % (what, self.click[0], self.click[1])
        return what


def _parse(task, text):
    """Runs in a worker thread: JSON -> [(QgsGeometry, props)]."""
    return api.parse_collection(text)


class Controller(QObject):
    """status(text, kind) with kind in info, busy, ok, error."""

    status = pyqtSignal(str, str)
    finished = pyqtSignal(object)

    def __init__(self, iface, parent=None):
        super(Controller, self).__init__(parent)
        self.iface = iface
        self.fetcher = api.Fetcher(self)
        self.runs = []
        self._run = None
        self._steps = []
        self._task = None
        self._started = 0.0
        self._label = ""
        self._ticker = QTimer(self)
        self._ticker.setInterval(1000)
        self._ticker.timeout.connect(self._tick)

    @property
    def busy(self):
        return self._run is not None

    @property
    def last(self):
        return self.runs[-1] if self.runs else None

    # --------------------------------------------------------------- run

    def run(self, mode, lat, lon, opts):
        problem = api.validate(lat, lon)
        if problem:
            self.status.emit(problem, "error")
            return False
        self.cancel(quiet=True)
        run = RunResult(mode, lat, lon, opts)
        if mode == UPSTREAM:
            self._steps = ["watershed"] + (
                ["rivers"] if opts.get("rivers") else []
            )
        else:
            self._steps = ["flowpath"]
        self._run = run
        self._started = time.time()
        self._ticker.start()
        self._next_step()
        return True

    def extract_flowpath_slopes(
        self,
        layer,
        dem_opt,
        area_km2=None,
        interval_m=500.0,
        add_chainage_layer=True,
        selected_only=False,
    ):
        """Extracts elevation profile and computes slopes (CWC, USGS 10-85%,
        Natural, Tc)

        for an existing line vector layer from the project, updating
        its attribute fields.
        """
        if layer is None or not layer.isValid():
            self.status.emit("Selected layer is invalid.", "error")
            return False
        if layer.geometryType() != QgsWkbTypes.GeometryType.LineGeometry:
            self.status.emit("Selected layer is not a line layer.", "error")
            return False
        if layer.featureCount() == 0:
            self.status.emit(
                "Selected line layer contains no features.", "error"
            )
            return False
        if not dem_opt or (
            isinstance(dem_opt, dict) and dem_opt.get("type") == "none"
        ):
            self.status.emit(
                "Please select a DEM (Cloud DEM or Local DEM) to extract "
                "slopes.",
                "error",
            )
            return False

        if interval_m is None or interval_m <= 0:
            interval_m = 500.0

        self.cancel(quiet=True)
        run = RunResult(
            SLOPE_ONLY,
            None,
            None,
            {
                "dem_option": dem_opt,
                "area_km2": area_km2,
                "chainage_interval_m": interval_m,
                "create_chainage_pts": add_chainage_layer,
            },
        )
        self._run = run
        self._started = time.time()
        self.status.emit("Sampling elevation profile from DEM...", "busy")

        from .profile import (
            sample_profile,
            fetch_cloud_profile,
            CLOUD_DEM_CATALOG,
        )

        # Determine features to process: selected if requested, else all
        if selected_only:
            features = list(layer.selectedFeatures())
            if not features:
                self.status.emit(
                    "No features selected in line layer. Please select "
                    "features on canvas or choose 'All features'.",
                    "error",
                )
                self._run = None
                return False
        else:
            features = (
                list(layer.selectedFeatures())
                if layer.selectedFeatureCount() > 0
                else list(layer.getFeatures())
            )

        if not features:
            self.status.emit("No features found to process in layer.", "error")
            self._run = None
            return False

        # Transform to WGS84 for sampling if necessary
        layer_crs = layer.crs()
        wgs84 = results.WGS84
        xform = (
            results.QgsCoordinateTransform(
                layer_crs, wgs84, results.QgsProject.instance()
            )
            if layer_crs != wgs84
            else None
        )

        # Determine DEM name & parameters
        dem_name = "Cloud Global DEM"
        is_cloud = False
        cloud_model = "copernicus_90m"
        dem_layer = None

        if isinstance(dem_opt, dict):
            opt_type = dem_opt.get("type")
            if opt_type == "cloud":
                is_cloud = True
                cloud_model = dem_opt.get("model", "copernicus_90m")
                dem_name = dem_opt.get("name") or CLOUD_DEM_CATALOG.get(
                    cloud_model, {}
                ).get("title", "Cloud Global DEM")
            elif opt_type == "layer":
                dem_layer = dem_opt.get("layer")
                if dem_layer is not None:
                    dem_name = dem_layer.name()
        elif isinstance(dem_opt, str):
            if dem_opt.startswith("cloud:"):
                is_cloud = True
                cloud_model = dem_opt.split(":", 1)[1]
                dem_name = CLOUD_DEM_CATALOG.get(cloud_model, {}).get(
                    "title", "Cloud Global DEM"
                )
            elif dem_opt != "none":
                dem_layer = results.QgsProject.instance().mapLayer(dem_opt)
                if dem_layer is not None:
                    dem_name = dem_layer.name()

        # Ensure slope fields exist in layer
        existing_names = set(layer.fields().names())
        slope_defs = results.slope_field_definitions()
        if "length_km" not in existing_names:
            slope_defs = [
                results.make_field("length_km", "double", 20, 3)
            ] + slope_defs

        fields_to_add = [
            f for f in slope_defs if f.name() not in existing_names
        ]
        if fields_to_add:
            layer.dataProvider().addAttributes(fields_to_add)
            layer.updateFields()

        attr_changes = {}
        primary_samples = None
        primary_slopes = None
        processed_count = 0

        for feat in features:
            geom = feat.geometry()
            if geom is None or geom.isEmpty():
                continue
            geom_wgs = results.QgsGeometry(geom)
            if xform is not None:
                if not results.transform_in_place(geom_wgs, xform, "feature"):
                    continue

            if is_cloud:
                samples = fetch_cloud_profile(
                    geom_wgs, cloud_model, interval_m=interval_m
                )
            elif dem_layer is not None:
                samples = sample_profile(
                    geom_wgs, dem_layer, interval_m=interval_m
                )
            else:
                samples = None

            if not samples:
                continue

            slopes = hydro.compute_slopes_and_tc(samples, area_km2)
            if not slopes:
                continue

            if slopes.get("samples"):
                samples = slopes["samples"]

            if primary_samples is None:
                primary_samples = samples
                primary_slopes = slopes

            length_km = round(samples[-1][0], 3)

            feat_changes = {}
            f_map = {
                "length_km": length_km,
                "elev_head_m": slopes["elev_head_m"],
                "elev_out_m": slopes["elev_out_m"],
                "elev_drop_m": slopes["elev_drop_m"],
                "nat_slp_mkm": slopes["nat_slope_mkm"],
                "nat_slp_pct": slopes["nat_slope_pct"],
                "eq_slp_mkm": slopes["eq_slope_mkm"],
                "eq_slp_pct": slopes["eq_slope_pct"],
                "cwc_slp_mkm": slopes["cwc_slope_mkm"],
                "cwc_slp_pct": slopes["cwc_slope_pct"],
                "ts_slp_mkm": slopes["ts_slope_mkm"],
                "tc_kirpich_hr": slopes["tc_kirpich_hr"],
                "tc_bransby_hr": slopes.get("tc_bransby_hr"),
                "dem_used": dem_name,
            }
            for fn, fval in f_map.items():
                idx = layer.fields().lookupField(fn)
                if idx >= 0 and fval is not None:
                    feat_changes[idx] = fval

            if feat_changes:
                attr_changes[feat.id()] = feat_changes
            processed_count += 1

        if attr_changes:
            layer.dataProvider().changeAttributeValues(attr_changes)
            layer.triggerRepaint()

        if not primary_slopes:
            self.status.emit(
                "Could not compute slopes. Check DEM coverage and line "
                "coordinates.",
                "error",
            )
            self._run = None
            return False

        if add_chainage_layer and primary_samples:
            chain_layer = results.make_chainage_points_layer(
                primary_samples,
                name="Chainage Stations (%.0fm) - %s"
                % (interval_m, layer.name()),
            )
            if chain_layer:
                results.QgsProject.instance().addMapLayer(chain_layer)
                run.layers["chainage_points"] = chain_layer

        run.lfp_samples = primary_samples
        run.layers["lfp"] = layer
        run.metrics = {
            "mode": SLOPE_ONLY,
            "layer_name": layer.name(),
            "processed_count": processed_count,
            "length_km": round(primary_samples[-1][0], 3),
            "area_km2": area_km2,
            "elev_head_m": primary_slopes["elev_head_m"],
            "elev_out_m": primary_slopes["elev_out_m"],
            "elev_drop_m": primary_slopes["elev_drop_m"],
            "nat_slope_mkm": primary_slopes["nat_slope_mkm"],
            "nat_slope_pct": primary_slopes["nat_slope_pct"],
            "eq_slope_mkm": primary_slopes["eq_slope_mkm"],
            "eq_slope_pct": primary_slopes["eq_slope_pct"],
            "cwc_slope_mkm": primary_slopes["cwc_slope_mkm"],
            "cwc_slope_pct": primary_slopes["cwc_slope_pct"],
            "ts_slope_mkm": primary_slopes["ts_slope_mkm"],
            "tc_kirpich_hr": primary_slopes["tc_kirpich_hr"],
            "tc_kirpich_min": primary_slopes["tc_kirpich_min"],
            "tc_bransby_hr": primary_slopes["tc_bransby_hr"],
            "dem_name": dem_name,
            "has_slope": True,
        }
        self.last = run
        self.runs.append(run)
        self._run = None
        self.status.emit(
            "Slopes extracted! CWC Eq. Slope: %.3f m/km (%.3f%%), 10-85%% Eq. "
            "Slope: %.2f m/km."
            % (
                primary_slopes["cwc_slope_mkm"],
                primary_slopes["cwc_slope_pct"],
                primary_slopes["eq_slope_mkm"],
            ),
            "ok",
        )
        self.finished.emit(run)
        return True

    def extract_existing_basin_slopes(
        self,
        catchment_layer,
        drainage_layer,
        dem_opt,
        interval_m=500.0,
        add_chainage_layer=True,
        outlet_point=None,
        target_cat_id=None,
        cat_id_field=None,
        dr_id_field=None,
        extend_to_divide=True,
    ):
        """Processes user-provided Catchment polygon and Drainage line layers:

        traces the Longest Flow Path, samples DEM at chainage interval,
        calculates
        CWC Table A-1 Equivalent Slope, 10-85% slope, Tc, and morphometrics.
        Can optionally filter by specific Subcatchment ID.
        """
        if catchment_layer is None or not catchment_layer.isValid():
            self.status.emit("Selected Catchment layer is invalid.", "error")
            return False
        if drainage_layer is None or not drainage_layer.isValid():
            self.status.emit(
                "Selected Drainage lines layer is invalid.", "error"
            )
            return False
        if catchment_layer.geometryType() != QgsWkbTypes.GeometryType.PolygonGeometry:
            self.status.emit(
                "Catchment layer must be a Polygon layer.", "error"
            )
            return False
        if drainage_layer.geometryType() != QgsWkbTypes.GeometryType.LineGeometry:
            self.status.emit("Drainage layer must be a Line layer.", "error")
            return False
        if (
            catchment_layer.featureCount() == 0
            or drainage_layer.featureCount() == 0
        ):
            self.status.emit(
                "Catchment and Drainage layers must contain features.", "error"
            )
            return False

        if interval_m is None or interval_m <= 0:
            interval_m = 500.0

        filter_cat = (
            target_cat_id is not None
            and str(target_cat_id).strip() != ""
            and str(target_cat_id).strip() != "__ALL__"
        )
        target_cat_str = str(target_cat_id).strip() if filter_cat else None

        self.cancel(quiet=True)
        run = RunResult(
            EXISTING_BASIN,
            None,
            None,
            {
                "dem_option": dem_opt,
                "catchment_name": (
                    ("%s (ID: %s)" % (catchment_layer.name(), target_cat_str))
                    if filter_cat
                    else catchment_layer.name()
                ),
                "chainage_interval_m": interval_m,
                "create_chainage_pts": add_chainage_layer,
                "target_cat_id": target_cat_str,
            },
        )
        self._run = run
        self._started = time.time()
        self.status.emit(
            "Processing existing Catchment & Drainage lines...", "busy"
        )

        proj = results.QgsProject.instance()
        wgs84 = results.WGS84
        ctx = proj.transformContext()

        ws_crs = catchment_layer.crs()
        ws_xform = (
            results.QgsCoordinateTransform(ws_crs, wgs84, ctx)
            if ws_crs != wgs84
            else None
        )
        catchment_parts = []
        for feat in catchment_layer.getFeatures():
            if filter_cat and cat_id_field:
                val = feat[cat_id_field]
                if val is None or str(val).strip() != target_cat_str:
                    continue
            g = feat.geometry()
            if g and not g.isEmpty():
                gw = results.QgsGeometry(g)
                if ws_xform:
                    if not results.transform_in_place(gw, ws_xform, "feature"):
                        continue
                catchment_parts.append(gw)
        if not catchment_parts:
            self.status.emit(
                (
                    "Could not find matching geometry for Catchment ID '%s'."
                    % target_cat_str
                    if filter_cat
                    else "Could not read geometry from Catchment layer."
                ),
                "error",
            )
            self._run = None
            return False
        catchment_wgs = results.QgsGeometry.unaryUnion(catchment_parts)

        dr_crs = drainage_layer.crs()
        dr_xform = (
            results.QgsCoordinateTransform(dr_crs, wgs84, ctx)
            if dr_crs != wgs84
            else None
        )
        rivers = []
        for feat in drainage_layer.getFeatures():
            if filter_cat and dr_id_field:
                val = feat[dr_id_field]
                if val is None or str(val).strip() != target_cat_str:
                    continue
            g = feat.geometry()
            if g and not g.isEmpty():
                gw = results.QgsGeometry(g)
                if dr_xform:
                    if not results.transform_in_place(gw, dr_xform, "feature"):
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
            self.status.emit(
                (
                    "No drainage lines found matching Catchment ID '%s'."
                    % target_cat_str
                    if filter_cat
                    else "Could not read geometry from Drainage layer."
                ),
                "error",
            )
            self._run = None
            return False

        da = results.distance_area()
        area_km2 = round(da.measureArea(catchment_wgs) / 1000000.0, 3)
        perim_km = round(da.measurePerimeter(catchment_wgs) / 1000.0, 3)
        total_drainage_km = sum(
            da.measureLine(p) / 1000.0
            for g, _ in rivers
            for p in hydro._parts(g)
        )

        original_click = None
        if outlet_point:
            original_click = (outlet_point.y(), outlet_point.x())
        outlet = hydro.find_drainage_outlet(
            rivers, catchment_wgs, da, outlet_hint=original_click
        )
        if not outlet:
            self.status.emit(
                "Could not locate outlet along drainage network.", "error"
            )
            self._run = None
            return False
        run.click = original_click
        run.snapped = outlet

        from .profile import (
            sample_profile,
            fetch_cloud_profile,
            CLOUD_DEM_CATALOG,
        )

        dem_name = None
        samples = None
        is_cloud = False
        cloud_model = "copernicus_90m"
        dem_layer = None

        if isinstance(dem_opt, dict):
            opt_type = dem_opt.get("type")
            if opt_type == "cloud":
                is_cloud = True
                cloud_model = dem_opt.get("model", "copernicus_90m")
                dem_name = dem_opt.get("name") or CLOUD_DEM_CATALOG.get(
                    cloud_model, {}
                ).get("title", "Cloud Global DEM")
            elif opt_type == "layer":
                dem_layer = dem_opt.get("layer")
                if dem_layer is not None:
                    dem_name = dem_layer.name()
        elif isinstance(dem_opt, str):
            if dem_opt.startswith("cloud:"):
                is_cloud = True
                cloud_model = dem_opt.split(":", 1)[1]
                dem_name = CLOUD_DEM_CATALOG.get(cloud_model, {}).get(
                    "title", "Cloud Global DEM"
                )
            elif dem_opt != "none":
                dem_layer = proj.mapLayer(dem_opt)
                if dem_layer is not None:
                    dem_name = dem_layer.name()

        # The DEM is resolved first so the orientation step can use it.
        # (It used to be resolved afterwards, so a DEM was never used here.)
        if run.opts.get("reverse_drainage", True):
            rivers = hydro.orient_streams_downstream(
                rivers,
                outlet=outlet,
                da=da,
                dem_layer=dem_layer,
            )

        res = hydro.longest_flow_path(
            rivers, outlet, da, catchment_wgs, extend=extend_to_divide
        )
        if not res:
            self.status.emit(
                "Could not trace longest flow path through drainage lines.",
                "error",
            )
            self._run = None
            return False

        has_slope = False
        slopes = None
        if is_cloud:
            samples = fetch_cloud_profile(
                res["geometry"], cloud_model, interval_m=interval_m
            )
        elif dem_layer is not None:
            samples = sample_profile(
                res["geometry"], dem_layer, interval_m=interval_m
            )

        if samples:
            slopes = hydro.compute_slopes_and_tc(samples, area_km2)
            has_slope = bool(slopes)
            run.lfp_samples = samples

        morph = hydro.compute_ai_morphometrics(
            area_km2,
            perim_km,
            res["length_km"],
            slopes["eq_slope_mkm"] if slopes else None,
            total_drainage_km,
            len(rivers),
        )

        drainage_density = (
            round(total_drainage_km / area_km2, 3) if area_km2 > 0 else None
        )
        compactness = (
            round(0.282 * (perim_km / math.sqrt(area_km2)), 3)
            if area_km2 > 0
            else None
        )

        from .delineation import lfp_fields

        lfp_title = (
            ("Longest flow path - ID %s" % target_cat_str)
            if filter_cat
            else ("Longest flow path - %s" % catchment_layer.name())
        )
        lfp_f_list = (
            [results.make_field("catchment_id", "text", 50)]
            if filter_cat
            else []
        ) + lfp_fields(has_slope=has_slope)
        lfp_lyr = results._memory_layer(
            "MultiLineString", lfp_title, lfp_f_list
        )
        lfp_attrs = ([target_cat_str] if filter_cat else []) + [
            round(res["length_km"], 3),
            round(res["river_km"], 3),
            round(res["ext_km"], 3),
            None if res["lc_km"] is None else round(res["lc_km"], 3),
            res["reaches"],
            res["head"].y(),
            res["head"].x(),
            res["outlet"].y(),
            res["outlet"].x(),
        ]
        if has_slope:
            lfp_attrs.extend(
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
                    slopes.get("tc_bransby_hr"),
                    dem_name or "Cloud Global DEM",
                ]
            )
        lf_feat = results.QgsFeature(lfp_lyr.fields())
        lf_feat.setGeometry(res["geometry"])
        lf_feat.setAttributes(lfp_attrs)
        lfp_lyr.dataProvider().addFeatures([lf_feat])
        lfp_lyr.updateExtents()
        styles.style_lfp(lfp_lyr, run.opts)
        run.layers["lfp"] = lfp_lyr

        if add_chainage_layer and samples:
            chain_title = (
                (
                    "Chainage Stations (%.0fm) - ID %s"
                    % (interval_m, target_cat_str)
                )
                if filter_cat
                else (
                    "Chainage Stations (%.0fm) - %s"
                    % (interval_m, catchment_layer.name())
                )
            )
            chain_lyr = results.make_chainage_points_layer(
                samples,
                name=chain_title,
                cat_id=target_cat_str if filter_cat else None,
            )
            if chain_lyr:
                run.layers["chainage_points"] = chain_lyr

        ws_title = (
            ("Catchment - ID %s" % target_cat_str)
            if filter_cat
            else ("Catchment - %s" % catchment_layer.name())
        )
        ws_f_list = (
            [results.make_field("catchment_id", "text", 50)]
            if filter_cat
            else []
        ) + results.watershed_fields(has_slope=has_slope)
        ws_lyr = results._memory_layer("MultiPolygon", ws_title, ws_f_list)
        ws_attrs = ([target_cat_str] if filter_cat else []) + [
            area_km2,
            perim_km,
            area_km2,
            "Custom/Imported",
            compactness,
            morph.get("form_factor"),
            morph.get("circ_ratio"),
            morph.get("elong_ratio"),
            drainage_density,
            round(res["length_km"], 3),
            morph.get("regime"),
        ]
        if has_slope:
            ws_attrs.extend(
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
                    slopes.get("tc_bransby_hr"),
                    dem_name or "Cloud Global DEM",
                ]
            )
        ws_feat = results.QgsFeature(ws_lyr.fields())
        ws_feat.setGeometry(catchment_wgs)
        ws_feat.setAttributes(ws_attrs)
        ws_lyr.dataProvider().addFeatures([ws_feat])
        ws_lyr.updateExtents()
        styles.style_catchment(ws_lyr, run.opts)
        run.layers["watershed"] = ws_lyr

        pt_lyr = results.make_points_layer(
            original_click, outlet, "Outlet point"
        )
        results.style_points(pt_lyr)
        run.layers["points"] = pt_lyr

        run.metrics = {
            "mode": EXISTING_BASIN,
            "area_km2": area_km2,
            "perim_km": perim_km,
            "lfp_km": round(res["length_km"], 3),
            "lfp_river_km": round(res["river_km"], 3),
            "lfp_ext_km": round(res["ext_km"], 3),
            "lc_km": (
                round(res["lc_km"], 3)
                if res.get("lc_km") is not None
                else None
            ),
            "reaches": len(rivers),
            "total_stream_km": total_drainage_km,
            "drainage_density": drainage_density,
            "compactness": compactness,
            "form_factor": morph.get("form_factor"),
            "circ_ratio": morph.get("circ_ratio"),
            "elong_ratio": morph.get("elong_ratio"),
            "flood_regime": morph.get("regime"),
            "has_slope": has_slope,
        }
        if has_slope:
            run.metrics.update(
                {
                    "elev_head_m": slopes["elev_head_m"],
                    "elev_out_m": slopes["elev_out_m"],
                    "elev_drop_m": slopes["elev_drop_m"],
                    "nat_slope_mkm": slopes["nat_slope_mkm"],
                    "nat_slope_pct": slopes["nat_slope_pct"],
                    "eq_slope_mkm": slopes["eq_slope_mkm"],
                    "eq_slope_pct": slopes["eq_slope_pct"],
                    "cwc_slope_mkm": slopes["cwc_slope_mkm"],
                    "cwc_slope_pct": slopes["cwc_slope_pct"],
                    "ts_slope_mkm": slopes["ts_slope_mkm"],
                    "tc_kirpich_hr": slopes["tc_kirpich_hr"],
                    "tc_kirpich_min": slopes["tc_kirpich_min"],
                    "tc_bransby_hr": slopes.get("tc_bransby_hr"),
                    "dem_name": dem_name,
                }
            )

        ordered = [
            run.layers.get(k)
            for k in ("points", "chainage_points", "lfp", "watershed")
        ]
        ordered = [lyr for lyr in ordered if lyr is not None]
        run.group = results.add_to_project(run.title, ordered)

        summary_text = "Basin '%s' processed! Area: %s. LFP: %s (Lc: %s)." % (
            catchment_layer.name(),
            results.fmt_area(area_km2),
            results.fmt_km(res["length_km"]),
            results.fmt_km(res["lc_km"]) if res.get("lc_km") else "-",
        )
        if has_slope:
            summary_text += (
                " CWC Eq. Slope: %.3f m/km (%.3f%%). 10-85%% Eq. Slope: %.2f "
                "m/km. Kirpich Tc: %.2f hr."
                % (
                    slopes["cwc_slope_mkm"],
                    slopes["cwc_slope_pct"],
                    slopes["eq_slope_mkm"],
                    slopes["tc_kirpich_hr"],
                )
            )
        run.summary = summary_text

        self.runs.append(run)
        self._run = None

        if self.iface:
            canvas = self.iface.mapCanvas()
            rect = results.extent_in_canvas([ws_lyr], canvas)
            if rect is not None and run.opts.get("zoom", True):
                canvas.setExtent(rect)
                canvas.refresh()

        self.status.emit(summary_text, "ok")
        self.finished.emit(run)
        return True

    def cancel(self, quiet=False):
        if self._run is None:
            return
        self._run = None
        self._steps = []
        self.fetcher.cancel()
        self._ticker.stop()
        if not quiet:
            self.status.emit("Cancelled.", "info")

    def _tick(self):
        if self._run is not None:
            seconds = int(time.time() - self._started)
            extra = (
                " Large basins can take a few minutes the first time."
                if seconds >= 15
                else ""
            )
            self.status.emit(
                "%s\u2026 %d s.%s" % (self._label, seconds, extra), "busy"
            )

    def _next_step(self):
        run = self._run
        if run is None:
            return
        if not self._steps:
            self._build(run)
            return
        kind = self._steps.pop(0)
        self._label = {
            "watershed": "Delineating the watershed",
            "rivers": "Getting the upstream rivers",
            "flowpath": "Tracing the flow path downstream",
        }[kind]
        self.status.emit(self._label + "\u2026", "busy")
        opts = run.opts
        url = api.build_url(
            kind,
            run.click[0],
            run.click[1],
            opts.get("precision", "high"),
            opts.get("simplify", False),
            opts.get("beautify", False),
        )
        run.urls.append(url)
        self.fetcher.get(
            url,
            lambda ok, data, status, k=kind, r=run: self._fetched(
                r, k, ok, data, status
            ),
            opts.get("timeout_s", api.DEFAULT_TIMEOUT_S),
        )

    def _fetched(self, run, kind, ok, data, status):
        if run is not self._run:
            return
        if not ok:
            if kind == "rivers" and run.items.get("watershed"):
                self.status.emit(
                    "The watershed is ready but the rivers could not be "
                    "loaded: %s"
                    % (
                        api.error_message(status, kind)
                        if isinstance(data, int)
                        else data
                    ),
                    "error",
                )
                self._steps = []
                self._next_step()
                return
            message = (
                api.error_message(status, kind)
                if isinstance(data, int)
                else data
            )
            self._fail(message)
            return
        task = QgsTask.fromFunction(
            "Reading %s" % kind,
            _parse,
            data,
            on_finished=lambda exc, items=None, k=kind, r=run: self._parsed(
                r, k, exc, items
            ),
        )
        self._task = task
        QgsApplication.taskManager().addTask(task)

    def _parsed(self, run, kind, exc, items):
        self._task = None
        if run is not self._run:
            return
        if exc is not None:
            self._fail(str(exc))
            return
        if not items and kind in ("watershed", "flowpath"):
            self._fail(api.error_message(404, kind))
            return
        run.items[kind] = items or []
        self._next_step()

    def _fail(self, message):
        self._run = None
        self._steps = []
        self._ticker.stop()
        self.status.emit(message, "error")

    # --------------------------------------------------------------- build

    def _build(self, run):
        self._ticker.stop()
        self._run = None
        try:
            self._make_layers(run)
        except Exception as exc:  # never leave the panel stuck
            log_exception("building result layers", exc)
            self.status.emit(
                "Could not build the result layers: %s" % exc, "error"
            )
            return
        if not run.opts.get("keep") and self.runs:
            for old in self.runs:
                results.remove_group(old.group)
            self.runs = []
        ordered = [
            run.layers.get(k)
            for k in (
                "points",
                "chainage_points",
                "lfp",
                "flowpath",
                "rivers",
                "watershed",
            )
        ]
        ordered = [lyr for lyr in ordered if lyr is not None]
        run.group = results.add_to_project(run.title, ordered)
        self.runs.append(run)
        canvas = self.iface.mapCanvas()
        rect = results.extent_in_canvas(
            [run.layers.get("watershed") or run.layers.get("flowpath")], canvas
        )
        if rect is not None and run.opts.get("zoom", True):
            canvas.setExtent(rect)
            canvas.refresh()
        self.status.emit(run.summary, "ok")
        self.finished.emit(run)

    def _make_layers(self, run):
        da = results.distance_area()
        lat, lon = run.click
        if run.mode == UPSTREAM:
            ws = results.make_watershed_layer(
                run.items["watershed"],
                run.click,
                run.opts.get("precision", "high"),
                "Catchment",
                da,
            )
            styles.style_catchment(ws, run.opts)
            run.layers["watershed"] = ws
            feat = next(ws.getFeatures(), None)
            items = run.items.get("watershed") or []
            log(
                "Watershed properties from the service: %s"
                % (items[0][1] if items else {})
            )

            def value(name):
                return api.to_float(feat[name]) if feat else None

            area_api, area_calc = value("area_km2"), value("area_calc")
            perim = value("perim_km")
            out_lat, out_lon = value("out_lat"), value("out_lon")
            if out_lat is not None and out_lon is not None:
                run.snapped = (out_lat, out_lon)
            if area_api is not None:
                parts = ["Catchment area: %s" % results.fmt_area(area_api)]
                if area_calc is not None:
                    parts[0] += " (measured %s)" % results.fmt_area(area_calc)
            else:
                parts = [
                    "Catchment area: %s (measured)"
                    % results.fmt_area(area_calc)
                ]
            parts[0] += ", perimeter %s." % results.fmt_km(perim)
            area = area_calc if area_calc is not None else area_api
            moved = 0.0
            if run.snapped:
                moved = results.haversine_m(
                    lat, lon, run.snapped[0], run.snapped[1]
                )
                parts.append(
                    "Outlet moved to %.5f, %.5f (%s from your "
                    "point)."
                    % (
                        run.snapped[0],
                        run.snapped[1],
                        results.fmt_km(moved / 1000.0),
                    )
                )
            compactness = None
            if area and area > 0 and perim and perim > 0:
                compactness = round(0.282 * (perim / math.sqrt(area)), 3)

            run.metrics = {
                "mode": UPSTREAM,
                "area_km2": area,
                "area_api": area_api,
                "area_calc": area_calc,
                "perim_km": perim,
                "click": run.click,
                "snapped": run.snapped,
                "moved_m": moved,
                "reaches": 0,
                "total_stream_km": 0.0,
                "max_order": 0,
                "lfp_km": None,
                "lfp_river_km": None,
                "lfp_ext_km": None,
                "lc_km": None,
                "drainage_density": None,
                "compactness": compactness,
                "form_factor": None,
            }
            if (
                run.opts.get("precision") == "high"
                and area_calc
                and area_calc > api.HIGH_PRECISION_MAX_KM2
            ):
                parts.append(
                    "Lower precision was used because the "
                    "watershed is larger than 50,000 km\u00b2."
                )
            rivers_items = run.items.get("rivers")
            if rivers_items is not None:
                rev_dr = run.opts.get("reverse_drainage", True)
                outlet_pt = run.snapped or run.click
                dem_lyr = run.opts.get("dem_layer")
                rv = results.make_reach_layer(
                    rivers_items,
                    "Drainage lines",
                    da,
                    reverse_drainage=rev_dr,
                    outlet=outlet_pt,
                    dem_layer=dem_lyr,
                )
                styles.style_drainage(rv, run.opts)
                total = sum(
                    api.to_float(f["length_km"], 0.0) for f in rv.getFeatures()
                )
                orders = [
                    int(v)
                    for v in (
                        api.to_float(f["sorder"]) for f in rv.getFeatures()
                    )
                    if v is not None
                ]
                run.metrics["reaches"] = rv.featureCount()
                run.metrics["total_stream_km"] = total
                run.metrics["max_order"] = max(orders) if orders else 0
                if area and area > 0:
                    run.metrics["drainage_density"] = round(total / area, 3)
                parts.append(
                    "%s drainage reach(es), %s in total%s."
                    % (
                        "{:,}".format(rv.featureCount()),
                        results.fmt_km(total),
                        (
                            ", highest stream order %d" % max(orders)
                            if orders
                            else ""
                        ),
                    )
                )
                if run.opts.get("main_only", True):
                    results.main_rivers_filter(rv)
                run.layers["rivers"] = rv
                if run.opts.get("lfp", True) and rivers_items:
                    lfp = self._longest_flow_path(run, rivers_items, ws, da)
                    if lfp is not None:
                        run.layers["lfp"] = lfp[0]
                        parts.append(lfp[1])
                        res = lfp[2]
                        run.metrics["lfp_km"] = res["length_km"]
                        run.metrics["lfp_river_km"] = res["river_km"]
                        run.metrics["lfp_ext_km"] = res["ext_km"]
                        run.metrics["lc_km"] = res["lc_km"]

                        # Compute comprehensive AI morphometrics & regime
                        morph = hydro.compute_ai_morphometrics(
                            area,
                            perim,
                            res["length_km"],
                            run.metrics.get("eq_slope_mkm"),
                            run.metrics.get("total_stream_km"),
                            run.metrics.get("reaches", 0),
                        )
                        run.metrics.update(morph)

                        # Sync enriched attributes to catchment polygon layer
                        if ws and ws.featureCount() > 0:
                            feat = next(ws.getFeatures(), None)
                            if feat:
                                fid = feat.id()
                                if run.metrics.get("has_slope"):
                                    existing_fields = {
                                        f.name() for f in ws.fields()
                                    }
                                    slope_defs = (
                                        results.slope_field_definitions()
                                    )
                                    new_fields = [
                                        sf
                                        for sf in slope_defs
                                        if sf.name() not in existing_fields
                                    ]
                                    if new_fields:
                                        ws.dataProvider().addAttributes(
                                            new_fields
                                        )
                                        ws.updateFields()
                                    fields = ws.fields()
                                    changes = {}
                                    attr_map = {
                                        "compactness": run.metrics.get(
                                            "compactness"
                                        ),
                                        "form_factor": run.metrics.get(
                                            "form_factor"
                                        ),
                                        "circ_ratio": run.metrics.get(
                                            "circ_ratio"
                                        ),
                                        "elong_ratio": run.metrics.get(
                                            "elong_ratio"
                                        ),
                                        "drain_density": run.metrics.get(
                                            "drain_density"
                                        ),
                                        "lfp_km": run.metrics.get("lfp_km"),
                                        "elev_head_m": run.metrics.get(
                                            "elev_head_m"
                                        ),
                                        "elev_out_m": run.metrics.get(
                                            "elev_out_m"
                                        ),
                                        "elev_drop_m": run.metrics.get(
                                            "elev_drop_m"
                                        ),
                                        "nat_slp_mkm": run.metrics.get(
                                            "nat_slope_mkm"
                                        ),
                                        "nat_slp_pct": run.metrics.get(
                                            "nat_slope_pct"
                                        ),
                                        "eq_slp_mkm": run.metrics.get(
                                            "eq_slope_mkm"
                                        ),
                                        "eq_slp_pct": run.metrics.get(
                                            "eq_slope_pct"
                                        ),
                                        "cwc_slp_mkm": run.metrics.get(
                                            "cwc_slope_mkm"
                                        ),
                                        "cwc_slp_pct": run.metrics.get(
                                            "cwc_slope_pct"
                                        ),
                                        "ts_slp_mkm": run.metrics.get(
                                            "ts_slope_mkm"
                                        ),
                                        "tc_kirpich_hr": run.metrics.get(
                                            "tc_kirpich_hr"
                                        ),
                                        "tc_bransby_hr": run.metrics.get(
                                            "tc_bransby_hr"
                                        ),
                                        "flood_regime": run.metrics.get(
                                            "flood_regime"
                                        ),
                                        "dem_used": run.metrics.get("dem_name")
                                        or "None",
                                    }
                                    for field_name, val in attr_map.items():
                                        idx = fields.lookupField(field_name)
                                        if idx >= 0 and val is not None:
                                            changes[idx] = val
                                    if changes:
                                        dp = ws.dataProvider()
                                        dp.changeAttributeValues(
                                            {fid: changes}
                                        )
                                else:
                                    # Sync base morphometrics only (no slope
                                    # fields created!)
                                    fields = ws.fields()
                                    changes = {}
                                    for field_name in [
                                        "compactness",
                                        "form_factor",
                                        "circ_ratio",
                                        "elong_ratio",
                                        "drain_density",
                                        "lfp_km",
                                        "flood_regime",
                                    ]:
                                        idx = fields.lookupField(field_name)
                                        val = run.metrics.get(field_name)
                                        if idx >= 0 and val is not None:
                                            changes[idx] = val
                                    if changes:
                                        dp = ws.dataProvider()
                                        dp.changeAttributeValues(
                                            {fid: changes}
                                        )
        else:
            fp = results.make_flowpath_layer(
                run.items["flowpath"], "Downstream flow path", da, run.click
            )
            styles.style_flowpath(fp, run.opts)
            run.layers["flowpath"] = fp
            total = sum(
                api.to_float(f["length_km"], 0.0) for f in fp.getFeatures()
            )
            run.path = results.order_flowpath(run.items["flowpath"], lat, lon)[
                0
            ]
            end = (
                run.path.asPolyline()[-1]
                if not run.path.isNull() and run.path.asPolyline()
                else None
            )
            run.metrics = {
                "mode": DOWNSTREAM,
                "click": run.click,
                "reaches": fp.featureCount(),
                "total_km": total,
                "total_miles": total * 0.621371,
                "end": (end.y(), end.x()) if end else None,
            }
            text = (
                "Found %s river reach(es) downstream of coordinates: "
                "%.3f, %.3f. Total length: %s (%s miles)."
                % (
                    "{:,}".format(fp.featureCount()),
                    lat,
                    lon,
                    results.fmt_km(total),
                    "{:,.0f}".format(total * 0.621371),
                )
            )
            if end is not None:
                text += " The path ends at %.4f, %.4f." % (end.y(), end.x())
            parts = [text]
        run.layers["points"] = results.make_points_layer(
            run.click, run.snapped, "Outlet point"
        )
        results.style_points(run.layers["points"])
        run.summary = " ".join(parts)

    def _longest_flow_path(self, run, rivers_items, catchment_layer, da):
        feat = next(catchment_layer.getFeatures(), None)
        catchment = feat.geometry() if feat is not None else None
        res = hydro.longest_flow_path(
            rivers_items,
            run.snapped or run.click,
            da,
            catchment,
            run.opts.get("extend_lfp", True),
        )
        if res is None:
            return None
        from .delineation import lfp_fields
        from .profile import (
            sample_profile,
            fetch_cloud_profile,
            CLOUD_DEM_CATALOG,
        )

        interval_m = run.opts.get("chainage_interval_m", 500.0)
        dem_opt = run.opts.get("dem_option") or run.opts.get("dem_layer")
        samples = None
        dem_name = None

        if isinstance(dem_opt, dict):
            opt_type = dem_opt.get("type")
            if opt_type == "cloud":
                model_key = dem_opt.get("model", "copernicus_90m")
                dem_name = dem_opt.get("name") or CLOUD_DEM_CATALOG.get(
                    model_key, {}
                ).get("title", "Cloud Global DEM")
                samples = fetch_cloud_profile(
                    res["geometry"], model_key, interval_m=interval_m
                )
            elif opt_type == "layer":
                dem_layer = dem_opt.get("layer")
                if dem_layer is not None:
                    dem_name = dem_layer.name()
                    samples = sample_profile(
                        res["geometry"], dem_layer, interval_m=interval_m
                    )
        elif isinstance(dem_opt, str):
            if dem_opt.startswith("cloud:"):
                model_key = dem_opt.split(":", 1)[1]
                dem_name = CLOUD_DEM_CATALOG.get(model_key, {}).get(
                    "title", "Cloud Global DEM"
                )
                samples = fetch_cloud_profile(
                    res["geometry"], model_key, interval_m=interval_m
                )
            elif dem_opt != "none":
                # Check if it matches a project layer by id or name
                proj = results.QgsProject.instance()
                layer_obj = proj.mapLayer(dem_opt)
                if layer_obj is not None:
                    dem_name = layer_obj.name()
                    samples = sample_profile(
                        res["geometry"], layer_obj, interval_m=interval_m
                    )
        elif dem_opt is not None:
            # Treated as QgsMapLayer directly
            dem_name = dem_opt.name()
            samples = sample_profile(
                res["geometry"], dem_opt, interval_m=interval_m
            )

        slopes = None
        if samples:
            run.lfp_samples = samples
            area_val = run.metrics.get("area_km2") if run.metrics else None
            slopes = hydro.compute_slopes_and_tc(samples, area_val)
            if run.opts.get("create_chainage_pts", True):
                chain_layer = results.make_chainage_points_layer(
                    samples,
                    name="Chainage Stations (%.0fm)" % interval_m,
                )
                if chain_layer is not None:
                    run.layers["chainage_points"] = chain_layer
            if slopes:
                run.metrics["has_slope"] = True
                run.metrics["elev_head_m"] = slopes["elev_head_m"]
                run.metrics["elev_out_m"] = slopes["elev_out_m"]
                run.metrics["elev_drop_m"] = slopes["elev_drop_m"]
                run.metrics["nat_slope_mkm"] = slopes["nat_slope_mkm"]
                run.metrics["nat_slope_pct"] = slopes["nat_slope_pct"]
                run.metrics["eq_slope_mkm"] = slopes["eq_slope_mkm"]
                run.metrics["eq_slope_pct"] = slopes["eq_slope_pct"]
                run.metrics["cwc_slope_mkm"] = slopes["cwc_slope_mkm"]
                run.metrics["cwc_slope_pct"] = slopes["cwc_slope_pct"]
                run.metrics["ts_slope_mkm"] = slopes["ts_slope_mkm"]
                run.metrics["tc_kirpich_hr"] = slopes["tc_kirpich_hr"]
                run.metrics["tc_kirpich_min"] = slopes["tc_kirpich_min"]
                run.metrics["tc_bransby_hr"] = slopes["tc_bransby_hr"]
                run.metrics["dem_name"] = dem_name
        if slopes is None:
            run.metrics["has_slope"] = False

        has_slope = bool(slopes)
        layer = results._memory_layer(
            "MultiLineString",
            "Longest flow path",
            lfp_fields(has_slope=has_slope),
        )

        attrs = [
            round(res["length_km"], 3),
            round(res["river_km"], 3),
            round(res["ext_km"], 3),
            None if res["lc_km"] is None else round(res["lc_km"], 3),
            res["reaches"],
            res["head"].y(),
            res["head"].x(),
            res["outlet"].y(),
            res["outlet"].x(),
        ]
        if has_slope:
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

        f = results.QgsFeature(layer.fields())
        f.setGeometry(res["geometry"])
        f.setAttributes(attrs)
        layer.dataProvider().addFeatures([f])
        layer.updateExtents()
        styles.style_lfp(layer, run.opts)
        text = (
            "Longest flow path: %s (%s along the drainage + %s to the "
            "boundary)."
            % (
                results.fmt_km(res["length_km"]),
                results.fmt_km(res["river_km"]),
                results.fmt_km(res["ext_km"]),
            )
        )
        if slopes:
            text += (
                " Elevation: %.0f m \u2192 %.0f m (Drop: %.0f m). "
                "Natural slope: %.2f m/km (%.2f%%). 10-85%% Eq. slope: %.2f "
                "m/km (%.2f%%). "
                "Kirpich Tc: %.1f hr."
                % (
                    slopes["elev_head_m"],
                    slopes["elev_out_m"],
                    slopes["elev_drop_m"],
                    slopes["nat_slope_mkm"],
                    slopes["nat_slope_pct"],
                    slopes["eq_slope_mkm"],
                    slopes["eq_slope_pct"],
                    slopes["tc_kirpich_hr"],
                )
            )
        return layer, text, res

    # --------------------------------------------------------------- tidy

    def delete_last(self):
        if self.runs:
            run = self.runs.pop()
            results.remove_group(run.group)
            return True
        return False

    def delete_all(self):
        while self.runs:
            results.remove_group(self.runs.pop().group)
        root = QgsProject.instance().layerTreeRoot()
        group = root.findGroup(results.GROUP_NAME)
        if group is not None and not group.children():
            root.removeChildNode(group)
