# -*- coding: utf-8 -*-
"""Client for the Global Watersheds API by Matthew Heberger (mghydro.com).

Endpoints (MERIT-Hydro / MERIT-Basins data, latitude 60 S to 85 N):
  watershed_api        watershed boundary (one polygon)
  upstream_rivers_api  upstream river reaches (lines: comid, sorder)
  flowpath_api         downstream flow path (lines: comid, sorder)
"""

import json
import math

from qgis.core import (
    QgsBlockingNetworkRequest,
    QgsFeature,
    QgsGeometry,
    QgsNetworkAccessManager,
    QgsPointXY,
    QgsSettings,
)
from qgis.PyQt.QtCore import QByteArray, QObject, QTimer, QUrl
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

from .compat import log_exception

DEFAULT_BASE = "https://mghydro.com/app"
SETTINGS_PREFIX = "GlobalWatershedTracer/"
ENDPOINTS = {
    "watershed": "watershed_api",
    "rivers": "upstream_rivers_api",
    "flowpath": "flowpath_api",
}
LAT_MIN, LAT_MAX = -60.0, 85.0
HIGH_PRECISION_MAX_KM2 = 50000.0
DEFAULT_TIMEOUT_S = 600
USER_AGENT = b"QGIS-GlobalWatershedTracer/1.0 (QGIS plugin)"

_STATUS_ATTR = QNetworkRequest.Attribute.HttpStatusCodeAttribute
_NO_ERROR = QNetworkReply.NetworkError.NoError
_CANCELLED = QNetworkReply.NetworkError.OperationCanceledError


class ApiError(Exception):
    """A request that did not produce a usable result."""


def base_url():
    value = QgsSettings().value(SETTINGS_PREFIX + "base_url", DEFAULT_BASE)
    return (value or DEFAULT_BASE).rstrip("/")


def validate(lat, lon):
    """None when the outlet is inside the data coverage, else a message."""
    if lat is None or lon is None or math.isnan(lat) or math.isnan(lon):
        return "No coordinates."
    if not -180.0 <= lon <= 180.0:
        return "Longitude must be between -180 and 180."
    if not LAT_MIN <= lat <= LAT_MAX:
        return (
            "This point is outside the data coverage. MERIT-Hydro covers "
            "latitudes from 60\u00b0S to 85\u00b0N."
        )
    return None


def build_url(
    kind, lat, lon, precision="high", simplify=False, beautify=False, base=None
):
    params = "lat=%.6f&lng=%.6f&precision=%s&simplify=%s&beautify=%s" % (
        lat,
        lon,
        "high" if precision == "high" else "low",
        "true" if simplify else "false",
        "true" if beautify else "false",
    )
    return "%s/%s?%s" % (base or base_url(), ENDPOINTS[kind], params)


def error_message(status, kind):
    """Plain-language explanation for the documented status codes."""
    what = "flow path" if kind == "flowpath" else "watershed"
    if status == 400:
        return "The service rejected the coordinates (HTTP 400)."
    if status == 404:
        return (
            "No %s found here (HTTP 404). The point may be over the sea, "
            "on an island without data or outside 60\u00b0S to 85\u00b0N. "
            "Click on or close to a river and try again." % what
        )
    if status and int(status) >= 500:
        return (
            "The service could not create this %s (HTTP %s). Try a point "
            "slightly up or downstream." % (what, status)
        )
    return "Unexpected answer from the service (HTTP %s)." % status


# ------------------------------------------------------------------ cache


class ResponseCache(object):
    """Small in-memory cache so repeated requests do not hit the server."""

    def __init__(self, size=40):
        self.size = size
        self._data = {}
        self._order = []

    def get(self, url):
        return self._data.get(url)

    def put(self, url, text):
        if url in self._data:
            self._order.remove(url)
        self._data[url] = text
        self._order.append(url)
        while len(self._order) > self.size:
            self._data.pop(self._order.pop(0), None)


CACHE = ResponseCache()


# ------------------------------------------------------------------ GeoJSON


def _ring(coords):
    return [QgsPointXY(float(c[0]), float(c[1])) for c in coords]


def geometry_from_geojson(geom):
    """QgsGeometry from a GeoJSON geometry dict (no string round trip)."""
    if not geom:
        return QgsGeometry()
    gtype = geom.get("type")
    c = geom.get("coordinates") or []
    if gtype == "Point":
        return QgsGeometry.fromPointXY(QgsPointXY(float(c[0]), float(c[1])))
    if gtype == "LineString":
        return QgsGeometry.fromPolylineXY(_ring(c))
    if gtype == "MultiLineString":
        return QgsGeometry.fromMultiPolylineXY([_ring(p) for p in c])
    if gtype == "Polygon":
        return QgsGeometry.fromPolygonXY([_ring(r) for r in c])
    if gtype == "MultiPolygon":
        return QgsGeometry.fromMultiPolygonXY(
            [[_ring(r) for r in poly] for poly in c]
        )
    return QgsGeometry()


def parse_collection(text):
    """List of (QgsGeometry, properties) from a FeatureCollection string."""
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ApiError(
            "The service returned data that is not GeoJSON."
        ) from exc
    if isinstance(data, dict) and data.get("type") == "Feature":
        data = {"features": [data]}
    if not isinstance(data, dict) or "features" not in data:
        raise ApiError("The service returned an unexpected answer.")
    out = []
    for feat in data.get("features") or []:
        geom = geometry_from_geojson(feat.get("geometry"))
        if geom.isNull() or geom.isEmpty():
            continue
        out.append((geom, feat.get("properties") or {}))
    return out


def clean(value):
    """None for Python None and for QGIS NULL (a QVariant), else value."""
    if value is None:
        return None
    is_null = getattr(value, "isNull", None)
    if callable(is_null) and is_null():
        return None
    return value


def prop(props, *names):
    """First non-empty property among names (case-insensitive)."""
    lowered = {str(k).lower(): v for k, v in (props or {}).items()}
    for name in names:
        value = lowered.get(name.lower())
        if value not in (None, ""):
            return value
    return None


def to_float(value, default=None):
    value = clean(value)
    try:
        if value is None or value == "":
            return default
        if isinstance(value, str):
            value = value.replace(",", "").replace(" ", "")
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def to_int(value, default=None):
    number = to_float(value)
    return default if number is None else int(round(number))


def make_features(items, fields, attribute_fn):
    """QgsFeatures with attributes from attribute_fn(geometry, props)."""
    out = []
    for geom, props in items:
        feat = QgsFeature(fields)
        feat.setGeometry(geom)
        feat.setAttributes(attribute_fn(geom, props))
        out.append(feat)
    return out


# ------------------------------------------------------------------ HTTP


def _request(url):
    req = QNetworkRequest(QUrl.fromEncoded(QByteArray(url.encode("ascii"))))
    req.setRawHeader(b"User-Agent", USER_AGENT)
    req.setRawHeader(b"Accept", b"application/json")
    return req


class _LongTimeout(object):
    """Raise QGIS' global network timeout while a request is created.

    QGIS aborts requests after its global timeout (60 s by default), but a
    large basin can take minutes the first time. The timer of each request
    is started when it is created, so the setting is restored at once.
    """

    def __init__(self, seconds):
        self.ms = int(seconds * 1000)
        self.old = None

    def __enter__(self):
        try:
            self.old = QgsNetworkAccessManager.timeout()
            if self.old and self.old < self.ms:
                QgsNetworkAccessManager.setTimeout(self.ms)
            else:
                self.old = None
        except AttributeError:
            self.old = None
        return self

    def __exit__(self, *exc):
        if self.old is not None:
            QgsNetworkAccessManager.setTimeout(self.old)
        return False


class Fetcher(QObject):
    """Asynchronous GET for the dock panel (never blocks QGIS)."""

    def __init__(self, parent=None):
        super(Fetcher, self).__init__(parent)
        self._reply = None
        self._timer = None
        self._callback = None
        self._timed_out = False
        self._cancelled = False

    @property
    def busy(self):
        return self._reply is not None

    def get(self, url, callback, timeout_s=DEFAULT_TIMEOUT_S):
        """callback(ok, text_or_message, status)."""
        cached = CACHE.get(url)
        if cached is not None:
            QTimer.singleShot(0, lambda: callback(True, cached, 200))
            return
        self.cancel()
        self._callback = callback
        self._timed_out = False
        self._cancelled = False
        with _LongTimeout(timeout_s + 30):
            reply = QgsNetworkAccessManager.instance().get(_request(url))
        self._reply = reply
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._on_timeout)
        self._timer.start(int(timeout_s * 1000))
        reply.finished.connect(lambda r=reply, u=url: self._finished(r, u))

    def _on_timeout(self):
        if self._reply is not None:
            self._timed_out = True
            self._reply.abort()

    def cancel(self):
        if self._reply is not None:
            self._cancelled = True
            reply, self._reply = self._reply, None
            try:
                reply.abort()
            except RuntimeError as exc:
                log_exception("cancel request", exc)
        if self._timer is not None:
            self._timer.stop()

    def _finished(self, reply, url):
        if self._timer is not None:
            self._timer.stop()
        callback = self._callback
        cancelled = self._cancelled and self._reply is None
        self._reply = None
        try:
            if cancelled or callback is None:
                return
            if self._timed_out:
                body, status = "", None
            else:
                status = reply.attribute(_STATUS_ATTR)
                body = bytes(reply.readAll()).decode("utf-8", "replace")
            if self._timed_out:
                callback(
                    False,
                    "The request took too long and was stopped. "
                    "Large basins can take a few minutes the first time;"
                    " the server keeps working, so try again in a "
                    "minute.",
                    None,
                )
            elif status is not None and int(status) == 200:
                CACHE.put(url, body)
                callback(True, body, 200)
            elif status is not None:
                callback(False, int(status), int(status))
            else:
                callback(
                    False, "Network error: %s" % reply.errorString(), None
                )
        finally:
            reply.deleteLater()


def get_json(url, timeout_s=10, user_agent=None):
    """GET a JSON document through QGIS' own network manager.

    Unlike urllib this uses the proxy, SSL and authentication settings the
    user configured in QGIS, so it also works on office networks. Only
    https:// addresses are accepted. Raises ApiError on any failure.
    """
    if not url.lower().startswith("https://"):
        raise ApiError("Only https:// addresses are allowed: %s" % url)
    req = _request(url)
    if user_agent:
        req.setRawHeader(b"User-Agent", user_agent.encode("ascii", "replace"))
    # Keep the caller's own limit (e.g. 4 s for typing in the search box)
    # instead of QGIS' global 60 s, so a slow service cannot freeze QGIS.
    if hasattr(req, "setTransferTimeout"):
        req.setTransferTimeout(int(timeout_s * 1000))
    request = QgsBlockingNetworkRequest()
    with _LongTimeout(timeout_s):
        request.get(req, True)
    reply = request.reply()
    status = reply.attribute(_STATUS_ATTR)
    if status is None or int(status) != 200:
        raise ApiError(
            request.errorMessage() or "HTTP %s from %s" % (status, url)
        )
    try:
        return json.loads(bytes(reply.content()).decode("utf-8", "replace"))
    except ValueError as exc:
        raise ApiError("Invalid JSON from %s: %s" % (url, exc))


def fetch_blocking(url, feedback=None, timeout_s=DEFAULT_TIMEOUT_S):
    """Synchronous GET for Processing algorithms (worker thread).

    Returns (status, text). Raises ApiError on network failure.
    """
    cached = CACHE.get(url)
    if cached is not None:
        return 200, cached
    request = QgsBlockingNetworkRequest()
    with _LongTimeout(timeout_s):
        error = request.get(_request(url), True, feedback)
    reply = request.reply()
    status = reply.attribute(_STATUS_ATTR)
    text = bytes(reply.content()).decode("utf-8", "replace")
    if status is None:
        raise ApiError(request.errorMessage() or "Network error")
    status = int(status)
    if status == 200:
        CACHE.put(url, text)
    elif error and not text and status == 0:
        raise ApiError(request.errorMessage() or "Network error")
    return status, text
