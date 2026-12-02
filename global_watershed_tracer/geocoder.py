# -*- coding: utf-8 -*-
"""Unified Omnibox Geocoder and Coordinate Parser.

Replicates the single-bar location search of Google Maps and Google Earth Pro
inside QGIS:
 1. Coordinate Parsing: Decimal degrees, DMS, UTM, MGRS, Plus Code, Google
 Maps links.
 2. Forward Geocoding: Global places, addresses, rivers, and landmarks via
 Photon & Nominatim.
 3. Local Feature Indexing: Active vector layer attributes in the current
 project.
"""

import logging
import urllib.parse

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsPointXY,
    QgsProject,
    QgsTask,
)

from . import api
from .core.coord_parser import parse as parse_coords
from .core.url_parser import parse_url, looks_like_url

_LOG = logging.getLogger(__name__)

WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")
USER_AGENT = "QGIS-GlobalWatershedTracer/1.2 (OmniboxGeocoder)"


class SearchResult(object):
    """A standardized location search result."""

    def __init__(
        self, title, subtitle, lat, lon, kind="place", zoom=None, extent=None
    ):
        self.title = str(title)
        self.subtitle = str(subtitle)
        self.lat = float(lat)
        self.lon = float(lon)
        self.kind = kind  # "coord", "river", "place", "layer"
        self.zoom = zoom
        self.extent = extent

    def icon_symbol(self):
        if self.kind == "coord":
            return "🧭"
        elif self.kind == "river":
            return "🌊"
        elif self.kind == "layer":
            return "🗺"
        return "📍"

    def display_text(self):
        return "%s %s — %s" % (self.icon_symbol(), self.title, self.subtitle)


def parse_query_as_coordinates(text, canvas_center=None, project_crs=None):
    """Parse the query as coordinates, Plus Code, MGRS, UTM or a map URL."""
    text = (text or "").strip()
    if not text:
        return []

    results = []

    # 1. Map URL check (Google Maps, Google Earth, OSM, etc.)
    if looks_like_url(text):
        for hit in parse_url(text):
            if hit.lat is not None and hit.lon is not None:
                results.append(
                    SearchResult(
                        title="Map Link Location",
                        subtitle="%.5f, %.5f" % (hit.lat, hit.lon),
                        lat=hit.lat,
                        lon=hit.lon,
                        kind="coord",
                    )
                )
        if results:
            return results

    # 2. General coordinate parser (DD, DMS, UTM, MGRS, Plus Code)
    hits = parse_coords(text)
    for hit in hits:
        lat, lon = hit.lat, hit.lon
        if lat is None or lon is None:
            # Try to resolve projected coordinates
            if hit.kind in ("utm", "mgrs", "crs_xy") and hit.crs:
                try:
                    src = QgsCoordinateReferenceSystem(hit.crs)
                    pt = QgsCoordinateTransform(
                        src, WGS84, QgsProject.instance()
                    ).transform(QgsPointXY(hit.x, hit.y))
                    lat, lon = pt.y(), pt.x()
                except Exception:
                    _LOG.debug("Ignored failure in: step", exc_info=True)
                    continue
            elif hit.kind == "xy" and project_crs:
                try:
                    pt = QgsCoordinateTransform(
                        project_crs, WGS84, QgsProject.instance()
                    ).transform(QgsPointXY(hit.x, hit.y))
                    lat, lon = pt.y(), pt.x()
                except Exception:
                    _LOG.debug("Ignored failure in: step", exc_info=True)
                    continue
            elif hit.kind == "pluscode_short" and canvas_center:
                from .core import olc

                try:
                    area = olc.decode(
                        olc.recover_nearest(hit.code, *canvas_center)
                    )
                    lat, lon = area.lat, area.lng
                except Exception:
                    _LOG.debug("Ignored failure in: step", exc_info=True)
                    continue

        if lat is not None and lon is not None:
            # Determine readable label
            label = "Coordinates (%s)" % hit.kind.upper()
            if hit.kind == "latlon":
                label = "Lat/Lon Coordinates"
            elif hit.kind == "pluscode":
                label = "Plus Code"

            results.append(
                SearchResult(
                    title="%.5f, %.5f" % (lat, lon),
                    subtitle=label,
                    lat=lat,
                    lon=lon,
                    kind="coord",
                )
            )

    return results


def search_local_layers(query, max_results=3):
    """Search loaded vector layers for matching attribute values."""
    query_str = (query or "").strip().lower()
    if len(query_str) < 2:
        return []

    results = []
    project = QgsProject.instance()
    for layer in project.mapLayers().values():
        if layer.type() != layer.VectorLayer:
            continue
        crs = layer.crs()
        xform = None
        if crs != WGS84:
            xform = QgsCoordinateTransform(crs, WGS84, project)

        # prioritize name-like fields
        candidate_fields = [
            f.name()
            for f in layer.fields()
            if any(
                k in f.name().lower()
                for k in (
                    "name",
                    "nom",
                    "river",
                    "riv",
                    "stream",
                    "label",
                    "title",
                    "id",
                )
            )
        ]
        if not candidate_fields:
            candidate_fields = [
                f.name() for f in layer.fields() if f.isNumeric() is False
            ][:3]

        count = 0
        for feat in layer.getFeatures():
            matched_val = None
            for fld in candidate_fields:
                val = feat[fld]
                if val is not None and query_str in str(val).lower():
                    matched_val = str(val)
                    break
            if matched_val:
                geom = feat.geometry()
                if geom and not geom.isEmpty():
                    pt = geom.centroid().asPoint()
                    try:
                        wgs_pt = xform.transform(pt) if xform else pt
                        results.append(
                            SearchResult(
                                title=matched_val,
                                subtitle="%s (Layer Feature)" % layer.name(),
                                lat=wgs_pt.y(),
                                lon=wgs_pt.x(),
                                kind="layer",
                            )
                        )
                        count += 1
                        if count >= max_results:
                            break
                    except Exception:
                        _LOG.debug("Ignored failure in: step", exc_info=True)
        if len(results) >= max_results:
            break

    return results


def geocode_online(query, bias_lat=None, bias_lon=None, max_results=5):
    """Forward geocode using Photon (Komoot OSM) with Nominatim fallback."""
    query_clean = (query or "").strip()
    if len(query_clean) < 2:
        return []

    results = []
    # 1. Try Photon API
    try:
        params = {"q": query_clean, "limit": max_results}
        if bias_lat is not None and bias_lon is not None:
            params["lat"] = "%.5f" % bias_lat
            params["lon"] = "%.5f" % bias_lon
        url = "https://photon.komoot.io/api/?" + urllib.parse.urlencode(params)
        data = api.get_json(url, timeout_s=4, user_agent=USER_AGENT)
        for feat in data.get("features", []):
            coords = feat.get("geometry", {}).get("coordinates", [])
            if len(coords) < 2:
                continue
            props = feat.get("properties", {})
            name = props.get("name") or props.get("street") or query_clean

            parts = []
            for k in ("city", "state", "country"):
                val = props.get(k)
                if val and val != name:
                    parts.append(val)
            sub = (
                ", ".join(parts) if parts else props.get("osm_value", "Place")
            )

            osm_val = props.get("osm_value", "")
            kind = (
                "river"
                if osm_val in ("river", "stream", "waterway", "canal")
                else "place"
            )

            results.append(
                SearchResult(
                    title=name,
                    subtitle=sub,
                    lat=coords[1],
                    lon=coords[0],
                    kind=kind,
                    extent=props.get("extent"),
                )
            )
    except Exception:
        _LOG.debug("Ignored failure in: step", exc_info=True)

    if results:
        return results

    # 2. Fallback to OpenStreetMap Nominatim
    try:
        params = {
            "q": query_clean,
            "format": "json",
            "limit": max_results,
            "addressdetails": 1,
        }
        url = (
            "https://nominatim.openstreetmap.org/search?"
            + urllib.parse.urlencode(params)
        )
        data = api.get_json(url, timeout_s=4, user_agent=USER_AGENT)
        for item in data:
            lat = float(item.get("lat"))
            lon = float(item.get("lon"))
            name = item.get("display_name", "")
            parts = [p.strip() for p in name.split(",")]
            title = parts[0] if parts else name
            subtitle = ", ".join(parts[1:4]) if len(parts) > 1 else ""
            category = item.get("class", "")
            kind = "river" if category == "waterway" else "place"

            results.append(
                SearchResult(
                    title=title,
                    subtitle=subtitle,
                    lat=lat,
                    lon=lon,
                    kind=kind,
                )
            )
    except Exception:
        _LOG.debug("Ignored failure in: step", exc_info=True)

    return results


class GeocodeTask(QgsTask):
    """Asynchronous background geocoder to keep UI smooth and responsive."""

    def __init__(self, query, bias_center, callback):
        super(GeocodeTask, self).__init__(
            "Omnibox Geocoder: %s" % query, QgsTask.Flag.CanCancel
        )
        self.query = query
        self.bias_center = bias_center
        self.callback = callback
        self.results = []

    def run(self):
        if self.isCanceled():
            return False

        # 1. Coordinate parser (instant, offline)
        coords = parse_query_as_coordinates(self.query, self.bias_center)
        self.results.extend(coords)

        if self.isCanceled():
            return False

        # 2. Local vector layer features
        local = search_local_layers(self.query, max_results=3)
        self.results.extend(local)

        if self.isCanceled():
            return False

        # 3. Online geocoder (if not pure coordinates)
        if not coords or len(coords) < 2:
            lat = self.bias_center[0] if self.bias_center else None
            lon = self.bias_center[1] if self.bias_center else None
            online = geocode_online(self.query, lat, lon, max_results=5)
            self.results.extend(online)

        return True

    def finished(self, result):
        if result and not self.isCanceled():
            self.callback(self.results)
