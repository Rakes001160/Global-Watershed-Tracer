# -*- coding: utf-8 -*-
"""Elevation profile along a downstream flow path (needs a DEM layer or Cloud
DEM).
"""

import csv
import math

from qgis.core import (
    QgsCoordinateTransform,
    QgsCsException,
    QgsPointXY,
    QgsProject,
)
from qgis.gui import QgsVertexMarker
from qgis.PyQt.QtCore import QPointF, QRectF, Qt, pyqtSignal
from qgis.PyQt.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from qgis.PyQt.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import api
from .results import WGS84, haversine_m
from .hydro import compute_slopes_and_tc

MAX_SAMPLES = 2500

CLOUD_DEM_CATALOG = {
    "copernicus_90m": {
        "title": "Copernicus Global DSM 90m (Cloud)",
        "model": "copernicus_90m",
        "resolution": "90m",
    },
    "copernicus_30m": {
        "title": "Copernicus Global DSM 30m (Cloud)",
        "model": "copernicus_30m",
        "resolution": "30m",
    },
    "srtm_30m": {
        "title": "SRTM 30m (Cloud)",
        "model": "srtm_30m",
        "resolution": "30m",
    },
    "srtm_90m": {
        "title": "SRTM 90m (Cloud)",
        "model": "srtm_90m",
        "resolution": "90m",
    },
    "alos_30m": {
        "title": "ALOS World 3D 30m (Cloud)",
        "model": "alos_30m",
        "resolution": "30m",
    },
    "nasadem_30m": {
        "title": "NASADEM Global 30m (Cloud)",
        "model": "nasadem_30m",
        "resolution": "30m",
    },
}


def interpolate_stations_along_line(
    line_geom, interval_m=500.0, max_points=2500
):
    """Interpolates points at exact regular geodesic intervals (meters) along a
    WGS84 polyline.

    Returns: [(dist_km, point_wgs84), ...]
    Always includes station 0 (0 km) and the exact endpoint (L km).
    """
    if line_geom is None or line_geom.isEmpty():
        return []

    if line_geom.isMultipart():
        parts = line_geom.asMultiPolyline()
        pts = [p for part in parts for p in part] if parts else []
    else:
        pts = line_geom.asPolyline()

    if len(pts) < 2:
        return []

    cum = [0.0]
    for a, b in zip(pts[:-1], pts[1:]):
        cum.append(cum[-1] + haversine_m(a.y(), a.x(), b.y(), b.x()))
    total_m = cum[-1]
    if total_m <= 0:
        return [(0.0, pts[0])]

    if interval_m is None or interval_m <= 0:
        interval_m = 500.0

    if total_m / interval_m > max_points:
        interval_m = total_m / max_points

    targets = []
    curr = 0.0
    while curr < total_m - 1e-4:
        targets.append(curr)
        curr += interval_m
    if not targets or abs(targets[-1] - total_m) > 1e-2:
        targets.append(total_m)

    stations = []
    seg_idx = 0
    for target in targets:
        while seg_idx < len(cum) - 2 and cum[seg_idx + 1] < target:
            seg_idx += 1
        d0 = cum[seg_idx]
        d1 = cum[seg_idx + 1]
        p0 = pts[seg_idx]
        p1 = pts[seg_idx + 1]
        if d1 > d0:
            t = (target - d0) / (d1 - d0)
            t = max(0.0, min(1.0, t))
            x = p0.x() + t * (p1.x() - p0.x())
            y = p0.y() + t * (p1.y() - p0.y())
        else:
            x, y = p0.x(), p0.y()
        stations.append((round(target / 1000.0, 5), QgsPointXY(x, y)))
    return stations


def fetch_cloud_profile(
    line_geom, dem_type="copernicus_90m", interval_m=500.0, max_points=250
):
    """Fetch elevation profile along line_geom at exact chainage intervals
    using Cloud Elevation API.

    Returns [(distance_km, elevation_m or None, lon, lat)] or [] on error.
    """
    stations = interpolate_stations_along_line(
        line_geom, interval_m=interval_m, max_points=max_points
    )
    if not stations:
        return []

    sample_pts = [p for _, p in stations]
    sample_dists = [d for d, _ in stations]

    elevations = []
    chunk_size = 100
    for i in range(0, len(sample_pts), chunk_size):
        chunk = sample_pts[i:i + chunk_size]
        lat_str = ",".join("{:.5f}".format(p.y()) for p in chunk)
        lon_str = ",".join("{:.5f}".format(p.x()) for p in chunk)
        url = (
            "https://api.open-meteo.com/v1/elevation?latitude=%s&longitude=%s"
            % (lat_str, lon_str)
        )
        try:
            data = api.get_json(
                url,
                timeout_s=12,
                user_agent="QGIS-GlobalWatershedTracer/1.5",
            )
            chunk_elevs = data.get("elevation", [])
            elevations.extend(chunk_elevs)
        except Exception:
            return []

    if len(elevations) != len(sample_pts):
        return []

    out = []
    for d_km, elev, p in zip(sample_dists, elevations, sample_pts):
        val = float(elev) if elev is not None and math.isfinite(elev) else None
        out.append((d_km, val, p.x(), p.y()))
    return out


def sample_profile(line_geom, dem_layer, band=1, interval_m=500.0):
    """[(distance_km, elevation_m or None, lon, lat)] at regular chainage along
    a
    WGS84 line.
    """
    if line_geom is None or line_geom.isEmpty() or dem_layer is None:
        return []

    stations = interpolate_stations_along_line(
        line_geom, interval_m=interval_m, max_points=MAX_SAMPLES
    )
    if not stations:
        return []

    xform = None
    if dem_layer.crs() != WGS84:
        xform = QgsCoordinateTransform(
            WGS84, dem_layer.crs(), QgsProject.instance()
        )
    provider = dem_layer.dataProvider()
    out = []
    for d_km, p in stations:
        try:
            q = xform.transform(p) if xform else QgsPointXY(p)
            value, ok = provider.sample(q, band)
        except QgsCsException:
            value, ok = None, False
        if not ok or value is None or not math.isfinite(value):
            value = None
        out.append((d_km, value, p.x(), p.y()))
    return out


def profile_stats(samples, area_km2=None):
    elev = [(d, z) for d, z, _, _ in samples if z is not None]
    if len(elev) < 2:
        return None
    length = samples[-1][0]
    start, end = elev[0][1], elev[-1][1]
    drop = max(0.0, start - end)
    covered = elev[-1][0] - elev[0][0]

    slopes = compute_slopes_and_tc(samples, area_km2) or {}
    if slopes.get("samples"):
        samples = slopes["samples"]
        elev = [(d, z) for d, z, _, _ in samples if z is not None]
        length = samples[-1][0]
        start, end = elev[0][1], elev[-1][1]
        drop = max(0.0, start - end)
        covered = elev[-1][0] - elev[0][0]

    return {
        "length_km": length,
        "start_m": start,
        "end_m": end,
        "max_m": max(z for _, z in elev),
        "min_m": min(z for _, z in elev),
        "drop_m": drop,
        "covered_km": covered,
        "natural_slope_m_per_km": slopes.get(
            "nat_slope_mkm", (drop / covered if covered > 0 else 0.0)
        ),
        "natural_slope_pct": slopes.get(
            "nat_slope_pct",
            (drop / (covered * 1000.0) * 100.0 if covered > 0 else 0.0),
        ),
        "eq_slope_mkm": slopes.get(
            "eq_slope_mkm", (drop / covered if covered > 0 else 0.0)
        ),
        "eq_slope_pct": slopes.get(
            "eq_slope_pct",
            (drop / (covered * 1000.0) * 100.0 if covered > 0 else 0.0),
        ),
        "cwc_slope_mkm": slopes.get("cwc_slope_mkm", 0.0),
        "cwc_slope_pct": slopes.get("cwc_slope_pct", 0.0),
        "ts_slope_mkm": slopes.get("ts_slope_mkm", 0.0),
        "tc_kirpich_hr": slopes.get("tc_kirpich_hr", 0.0),
        "tc_bransby_hr": slopes.get("tc_bransby_hr"),
        "chord_10_85": slopes.get("chord_10_85"),
        "valid": len(elev),
        "total": len(samples),
    }


class ProfileWidget(QWidget):
    """Elevation (m) against distance downstream (km)."""

    hovered = pyqtSignal(int)
    left = pyqtSignal()

    def __init__(self, samples, stats=None, parent=None):
        super(ProfileWidget, self).__init__(parent)
        self.samples = samples
        self.points = [(d, z) for d, z, _, _ in samples]
        self.valid = [(d, z) for d, z in self.points if z is not None]
        self.stats = stats if stats is not None else profile_stats(samples)
        self.hover = None
        self.setMouseTracking(True)
        self.setMinimumSize(580, 320)

    def _frame(self):
        return QRectF(
            64, 16, max(10, self.width() - 84), max(10, self.height() - 52)
        )

    def _ranges(self):
        dmax = self.points[-1][0] if self.points else 1.0
        zs = [z for _, z in self.valid] or [0.0, 1.0]
        zmin, zmax = min(zs), max(zs)
        pad = max(1.0, (zmax - zmin) * 0.08)
        return 0.0, max(dmax, 1e-6), zmin - pad, zmax + pad

    @staticmethod
    def _ticks(lo, hi, n=6):
        span = hi - lo
        if span <= 0:
            return [lo]
        raw = span / n
        mag = 10 ** math.floor(math.log10(raw))
        step = min(
            (m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw),
            default=mag * 10,
        )
        first = math.ceil(lo / step) * step
        return [first + i * step for i in range(int((hi - first) / step) + 1)]

    def _xy(self, d, z, frame, rng):
        d0, d1, z0, z1 = rng
        x = frame.left() + (d - d0) / (d1 - d0) * frame.width()
        y = frame.bottom() - (z - z0) / (z1 - z0) * frame.height()
        return QPointF(x, y)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pal = self.palette()
        painter.fillRect(self.rect(), pal.base())
        frame = self._frame()
        text = pal.text().color()
        grid = QColor(text)
        grid.setAlpha(40)
        small = QFont(self.font())
        small.setPointSizeF(max(7.0, small.pointSizeF() - 1))
        painter.setFont(small)
        if len(self.valid) < 2:
            painter.setPen(text)
            painter.drawText(
                frame,
                int(Qt.AlignmentFlag.AlignCenter),
                "No elevation values along this path.\n"
                "Check that the DEM covers the flow path.",
            )
            return
        rng = self._ranges()
        for d in self._ticks(rng[0], rng[1]):
            p = self._xy(d, rng[2], frame, rng)
            painter.setPen(QPen(grid, 1))
            painter.drawLine(
                QPointF(p.x(), frame.top()), QPointF(p.x(), frame.bottom())
            )
            painter.setPen(text)
            painter.drawText(
                QRectF(p.x() - 40, frame.bottom() + 4, 80, 16),
                int(Qt.AlignmentFlag.AlignHCenter),
                "{:,.0f}".format(d) if rng[1] > 20 else "{:,.1f}".format(d),
            )
        for z in self._ticks(rng[2], rng[3]):
            p = self._xy(rng[0], z, frame, rng)
            painter.setPen(QPen(grid, 1))
            painter.drawLine(
                QPointF(frame.left(), p.y()), QPointF(frame.right(), p.y())
            )
            painter.setPen(text)
            painter.drawText(
                QRectF(0, p.y() - 8, frame.left() - 6, 16),
                int(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                ),
                "{:,.0f}".format(z),
            )
        painter.drawText(
            QRectF(frame.left(), self.height() - 18, frame.width(), 16),
            int(Qt.AlignmentFlag.AlignHCenter),
            "Distance along flow path (km) [Headwater \u2192 Outlet]",
        )
        painter.save()
        painter.translate(12, frame.center().y())
        painter.rotate(-90)
        painter.drawText(
            QRectF(-80, -8, 160, 16),
            int(Qt.AlignmentFlag.AlignCenter),
            "Elevation (m)",
        )
        painter.restore()

        # River bed profile line and area fill
        line = QPainterPath()
        area = QPainterPath()
        started = False
        for d, z in self.valid:
            p = self._xy(d, z, frame, rng)
            if not started:
                line.moveTo(p)
                area.moveTo(QPointF(p.x(), frame.bottom()))
                area.lineTo(p)
                started = True
            else:
                line.lineTo(p)
                area.lineTo(p)
        last = self._xy(self.valid[-1][0], rng[2], frame, rng)
        area.lineTo(QPointF(last.x(), frame.bottom()))
        area.closeSubpath()
        painter.fillPath(area, QColor(31, 120, 180, 45))
        painter.setPen(QPen(QColor("#1f78b4"), 1.8))
        painter.drawPath(line)

        # 10-85% Equivalent Slope chord line
        has_eq = bool(self.stats and self.stats.get("chord_10_85"))
        has_cwc = bool(self.stats and self.stats.get("cwc_slope_mkm"))

        if has_eq:
            pt_85, pt_10 = self.stats["chord_10_85"]
            p_85 = self._xy(pt_85[0], pt_85[1], frame, rng)
            p_10 = self._xy(pt_10[0], pt_10[1], frame, rng)
            painter.setPen(QPen(QColor("#e65100"), 2.0, Qt.PenStyle.DashLine))
            painter.drawLine(p_85, p_10)
            painter.setBrush(QColor("#e65100"))
            painter.drawEllipse(p_85, 3.5, 3.5)
            painter.drawEllipse(p_10, 3.5, 3.5)

        # CWC Equivalent Slope line (Table A-1)
        if has_cwc and len(self.valid) >= 2:
            cwc_s = self.stats["cwc_slope_mkm"]
            z_out = self.valid[-1][1]
            tot_l = self.valid[-1][0]
            z_cwc_head = z_out + (cwc_s * tot_l)
            p_head = self._xy(0.0, z_cwc_head, frame, rng)
            p_out = self._xy(tot_l, z_out, frame, rng)
            painter.setPen(
                QPen(QColor("#00897b"), 1.8, Qt.PenStyle.DashDotLine)
            )
            painter.drawLine(p_head, p_out)

        # Draw sleek legend badge
        if has_eq or has_cwc:
            leg_w = 250
            leg_h = 58 if (has_eq and has_cwc) else 42
            leg_rect = QRectF(
                frame.right() - leg_w - 6, frame.top() + 6, leg_w, leg_h
            )
            painter.setBrush(QColor(255, 255, 255, 230))
            painter.setPen(QPen(QColor(180, 180, 180), 1))
            painter.drawRoundedRect(leg_rect, 4, 4)

            # Item 1: River profile
            painter.setPen(QPen(QColor("#1f78b4"), 2))
            painter.drawLine(
                QPointF(leg_rect.left() + 8, leg_rect.top() + 12),
                QPointF(leg_rect.left() + 26, leg_rect.top() + 12),
            )
            painter.setPen(text)
            painter.drawText(
                QRectF(leg_rect.left() + 32, leg_rect.top() + 5, 210, 14),
                int(Qt.AlignmentFlag.AlignLeft),
                "Bed Elevation Profile",
            )

            curr_y = leg_rect.top() + 28
            if has_eq:
                painter.setPen(
                    QPen(QColor("#e65100"), 2, Qt.PenStyle.DashLine)
                )
                painter.drawLine(
                    QPointF(leg_rect.left() + 8, curr_y),
                    QPointF(leg_rect.left() + 26, curr_y),
                )
                painter.setPen(QColor("#b23c00"))
                eq_txt = "10-85%% Eq. Slope: %.2f m/km (%.2f%%)" % (
                    self.stats.get("eq_slope_mkm", 0.0),
                    self.stats.get("eq_slope_pct", 0.0),
                )
                painter.drawText(
                    QRectF(leg_rect.left() + 32, curr_y - 7, 210, 14),
                    int(Qt.AlignmentFlag.AlignLeft),
                    eq_txt,
                )
                curr_y += 16

            if has_cwc:
                painter.setPen(
                    QPen(QColor("#00897b"), 2, Qt.PenStyle.DashDotLine)
                )
                painter.drawLine(
                    QPointF(leg_rect.left() + 8, curr_y),
                    QPointF(leg_rect.left() + 26, curr_y),
                )
                painter.setPen(QColor("#00695c"))
                cwc_txt = "CWC Eq. Slope: %.3f m/km (%.3f%%)" % (
                    self.stats.get("cwc_slope_mkm", 0.0),
                    self.stats.get("cwc_slope_pct", 0.0),
                )
                painter.drawText(
                    QRectF(leg_rect.left() + 32, curr_y - 7, 210, 14),
                    int(Qt.AlignmentFlag.AlignLeft),
                    cwc_txt,
                )

        painter.setPen(QPen(text, 1))
        painter.drawRect(frame)
        if self.hover is not None:
            d, z = self.points[self.hover]
            if z is not None:
                p = self._xy(d, z, frame, rng)
                painter.setPen(
                    QPen(QColor("#d7191c"), 1, Qt.PenStyle.DashLine)
                )
                painter.drawLine(
                    QPointF(p.x(), frame.top()), QPointF(p.x(), frame.bottom())
                )
                painter.setBrush(QColor("#d7191c"))
                painter.drawEllipse(p, 3.5, 3.5)
                label = "{:,.1f} km   {:,.0f} m".format(d, z)
                painter.setPen(text)
                x = min(p.x() + 8, frame.right() - 180)
                painter.drawText(
                    QRectF(x, frame.top() + 4, 176, 16),
                    int(Qt.AlignmentFlag.AlignLeft),
                    label,
                )

    def mouseMoveEvent(self, event):
        if not self.points:
            return
        frame = self._frame()
        pos = event.position() if hasattr(event, "position") else event.pos()
        if not frame.contains(pos):
            return
        rng = self._ranges()
        d = rng[0] + (pos.x() - frame.left()) / frame.width() * (
            rng[1] - rng[0]
        )
        best = min(
            range(len(self.points)), key=lambda i: abs(self.points[i][0] - d)
        )
        if best != self.hover:
            self.hover = best
            self.update()
            self.hovered.emit(best)

    def leaveEvent(self, event):
        self.hover = None
        self.update()
        self.left.emit()


class ProfileDialog(QDialog):
    """Non-modal window with the chart, statistics and export buttons."""

    def __init__(self, samples, title, canvas, stats=None, parent=None):
        super(ProfileDialog, self).__init__(parent)
        self.setWindowTitle("Elevation Profile: %s" % title)
        self.samples = samples
        self.canvas = canvas
        self.marker = None
        self.stats = stats if stats is not None else profile_stats(samples)
        self.chart = ProfileWidget(samples, self.stats, self)
        self.chart.hovered.connect(self._show_on_map)
        self.chart.left.connect(self._hide_marker)
        info = QLabel(self._stats_text(self.stats))
        info.setWordWrap(True)
        info.setStyleSheet(
            "padding: 4px; background: palette(base); border: 1px solid "
            "palette(mid); border-radius: 4px; font-size: 9pt;"
        )
        save_png = QPushButton("Save image\u2026")
        save_png.clicked.connect(self.save_image)
        save_csv = QPushButton("Export CSV\u2026")
        save_csv.clicked.connect(self.save_csv)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        buttons = QHBoxLayout()
        buttons.addWidget(save_png)
        buttons.addWidget(save_csv)
        buttons.addStretch(1)
        buttons.addWidget(close)
        lay = QVBoxLayout(self)
        lay.addWidget(self.chart, 1)
        lay.addWidget(info)
        lay.addLayout(buttons)
        self.resize(780, 480)

    @staticmethod
    def _stats_text(s):
        if not s:
            return (
                "Too few elevation values. Load a DEM that covers the "
                "flow path."
            )
        text = (
            "<b>Path Length:</b> {:,.1f} km &nbsp;|&nbsp; "
            "<b>Elevation Drop:</b> {:,.0f} m ({:,.0f} m \u2192 {:,.0f} m)<br>"
            "<b>Natural Slope:</b> {:,.2f} m/km ({:,.2f}%) &nbsp;|&nbsp; "
            "<b>10-85% Eq. Slope (USGS):</b> <span style='color:#e65100; "
            "font-weight:bold;'>{:,.2f} m/km ({:,.2f}%)</span><br>"
            "<b>CWC Eq. Slope (Table A-1):</b> <span style='color:#00695c; "
            "font-weight:bold;'>{:,.3f} m/km ({:,.3f}%)</span> &nbsp;|&nbsp; "
            "<b>Kirpich T<sub>c</sub>:</b> {:,.1f} hr"
        ).format(
            s["length_km"],
            s["drop_m"],
            s["start_m"],
            s["end_m"],
            s["natural_slope_m_per_km"],
            s["natural_slope_pct"],
            s.get("eq_slope_mkm", 0.0),
            s.get("eq_slope_pct", 0.0),
            s.get("cwc_slope_mkm", 0.0),
            s.get("cwc_slope_pct", 0.0),
            s.get("tc_kirpich_hr", 0.0),
        )
        if s.get("tc_bransby_hr") is not None:
            text += (
                " &nbsp;|&nbsp; <b>Bransby-Williams T<sub>c</sub>:</b> "
                "{:,.1f} hr".format(s["tc_bransby_hr"])
            )
        if s["valid"] < s["total"]:
            text += (
                "<br><span style='color:#888; font-size:8pt;'>%d of %d points "
                "lacked DEM value; slope calculated from %.1f km "
                "covered.</span>"
                % (s["total"] - s["valid"], s["total"], s["covered_km"])
            )
        return text

    def _show_on_map(self, index):
        if self.canvas is None:
            return
        _, _, lon, lat = self.samples[index]
        dst = self.canvas.mapSettings().destinationCrs()
        pt = QgsPointXY(lon, lat)
        if dst != WGS84:
            try:
                pt = QgsCoordinateTransform(
                    WGS84, dst, QgsProject.instance()
                ).transform(pt)
            except QgsCsException:
                return
        if self.marker is None:
            self.marker = QgsVertexMarker(self.canvas)
            self.marker.setColor(QColor("#d7191c"))
            self.marker.setFillColor(QColor(255, 255, 255, 200))
            self.marker.setIconSize(12)
            self.marker.setPenWidth(3)
        self.marker.setCenter(pt)
        self.marker.show()

    def _hide_marker(self):
        if self.marker is not None:
            self.marker.hide()

    def closeEvent(self, event):
        if self.marker is not None and self.canvas is not None:
            self.canvas.scene().removeItem(self.marker)
            self.marker = None
        super(ProfileDialog, self).closeEvent(event)

    def save_image(self, path=None):
        if not path:
            path, _ = QFileDialog.getSaveFileName(
                self,
                "Save profile image",
                "flow_path_profile.png",
                "PNG image (*.png)",
            )
        if path:
            self.chart.grab().save(path)
        return path

    def save_csv(self, path=None):
        if not path:
            path, _ = QFileDialog.getSaveFileName(
                self,
                "Export Table A-1 CWC & Elevation Profile",
                "flow_path_table_a1.csv",
                "CSV (*.csv)",
            )
        if path:
            valid = [(d, z) for d, z, _, _ in self.samples if z is not None]
            samples_to_export = self.samples
            if valid and valid[0][1] > valid[-1][1]:
                total_d = self.samples[-1][0]
                samples_to_export = [
                    (round(total_d - d, 5), z, lon, lat)
                    for (d, z, lon, lat) in reversed(self.samples)
                ]
                valid = [
                    (d, z) for d, z, _, _ in samples_to_export if z is not None
                ]
            z_datum = valid[0][1] if valid else 0.0

            with open(path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                if self.stats:
                    writer.writerow(
                        [
                            "# Global Watershed Tracer - CWC Table A-1 & "
                            "Longitudinal Profile"
                        ]
                    )
                    writer.writerow(
                        [
                            "# Bridge Site / Outlet Reduced Level (m)",
                            "%.3f" % z_datum,
                        ]
                    )
                    writer.writerow(
                        [
                            "# Total Length (km)",
                            "%.3f" % self.stats.get("length_km", 0.0),
                        ]
                    )
                    writer.writerow(
                        [
                            "# Elevation Drop (m)",
                            "%.1f" % self.stats.get("drop_m", 0.0),
                        ]
                    )
                    writer.writerow(
                        [
                            "# CWC Equivalent Slope Table A-1 (m/km)",
                            "%.3f" % self.stats.get("cwc_slope_mkm", 0.0),
                        ]
                    )
                    writer.writerow(
                        [
                            "# CWC Equivalent Slope Table A-1 (%)",
                            "%.3f" % self.stats.get("cwc_slope_pct", 0.0),
                        ]
                    )
                    writer.writerow(
                        [
                            "# 10-85% Equivalent Slope USGS (m/km)",
                            "%.2f" % self.stats.get("eq_slope_mkm", 0.0),
                        ]
                    )
                    writer.writerow(
                        [
                            "# Natural Slope (m/km)",
                            "%.2f"
                            % self.stats.get("natural_slope_m_per_km", 0.0),
                        ]
                    )
                    writer.writerow(
                        [
                            "# Kirpich Tc (hours)",
                            "%.2f" % self.stats.get("tc_kirpich_hr", 0.0),
                        ]
                    )
                    writer.writerow([])

                writer.writerow(
                    [
                        "Sr_No",
                        "Chainage_km",
                        "Li_km",
                        "Elevation_m",
                        "Elevation_diff_Di_m",
                        "Di_prev_plus_Di_m",
                        "Li_times_Di_sum_km_m",
                        "Longitude",
                        "Latitude",
                    ]
                )

                prev_d = None
                prev_di = None
                total_sum = 0.0

                for idx, (d, z, lon, lat) in enumerate(samples_to_export):
                    li_km = abs(d - prev_d) if prev_d is not None else 0.0
                    di_m = (z - z_datum) if z is not None else 0.0
                    di_sum_m = (prev_di + di_m) if prev_di is not None else 0.0
                    li_x_di = (
                        (li_km * di_sum_m) if prev_di is not None else 0.0
                    )
                    total_sum += li_x_di

                    writer.writerow(
                        [
                            idx + 1,
                            "%.3f" % d,
                            "%.3f" % li_km,
                            "" if z is None else "%.3f" % z,
                            "%.3f" % di_m,
                            "%.3f" % di_sum_m,
                            "%.3f" % li_x_di,
                            "%.6f" % lon,
                            "%.6f" % lat,
                        ]
                    )
                    prev_d = d
                    prev_di = di_m

                writer.writerow([])
                writer.writerow(
                    [
                        "Total Sum Li*(Di-1 + Di)",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "%.3f" % total_sum,
                    ]
                )
                cwc_slope = (
                    (total_sum / (self.samples[-1][0] ** 2))
                    if self.samples[-1][0] > 0
                    else 0.0
                )
                writer.writerow(
                    [
                        "CWC Equivalent Slope (m/km)",
                        "",
                        "",
                        "",
                        "",
                        "",
                        "%.3f" % cwc_slope,
                    ]
                )
        return path
