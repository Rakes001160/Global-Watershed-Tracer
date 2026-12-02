# -*- coding: utf-8 -*-
"""Design peak discharge from catchment characteristics.

Pure functions, no QGIS imports, so every formula can be tested directly.
Units: area km2, rainfall mm, intensity mm/h, time h, discharge m3/s.

Rational Method
    Q = C i A / 3.6
    C  runoff coefficient (0-1), i rainfall intensity (mm/h) for a storm
    lasting the time of concentration, A area (km2). 3.6 converts
    mm/h x km2 to m3/s.

SCS (NRCS) Curve Number runoff with the SCS triangular unit hydrograph
    S   = 25400 / CN - 254                    potential retention (mm)
    Ia  = lambda * S                          initial abstraction (mm)
    Q   = (P - Ia)^2 / (P - Ia + S), P > Ia   runoff depth (mm), else 0
    tL  = 0.6 Tc                              lag (h)
    Tp  = D / 2 + tL                          time to peak (h)
    qp  = 0.208 A Q / Tp                      peak (m3/s)
    Tb  = 2.67 Tp                             base time (h)
    Source: USDA NRCS National Engineering Handbook, Part 630,
    Chapters 10 and 16. 0.208 is the SI form of the peak rate factor 484.
    The triangle's volume equals Q x A, which the tests check.
"""

import math

PEAK_FACTOR = 0.208  # SI peak rate factor (484 in US units)
BASE_RATIO = 2.67  # Tb / Tp for the SCS triangular unit hydrograph
LAG_RATIO = 0.6  # lag = 0.6 Tc


class DesignFloodError(ValueError):
    """Raised for inputs the formulas cannot use."""


def _positive(name, value):
    if value is None or not math.isfinite(value) or value <= 0:
        raise DesignFloodError("%s must be greater than 0." % name)
    return float(value)


def rational_peak(c, intensity_mm_h, area_km2):
    """Rational Method peak discharge in m3/s."""
    if c is None or not 0 < c <= 1:
        raise DesignFloodError("Runoff coefficient C must be between 0 and 1.")
    i = _positive("Rainfall intensity", intensity_mm_h)
    a = _positive("Catchment area", area_km2)
    return c * i * a / 3.6


def scs_runoff_depth(p_mm, cn, ia_ratio=0.2):
    """SCS Curve Number runoff depth Q (mm); returns (Q, S, Ia)."""
    if cn is None or not 0 < cn <= 100:
        raise DesignFloodError("Curve Number must be between 1 and 100.")
    if ia_ratio is None or not 0 <= ia_ratio < 1:
        raise DesignFloodError("Ia ratio must be at least 0 and below 1.")
    p = _positive("Rainfall depth", p_mm)
    s = 25400.0 / cn - 254.0
    ia = ia_ratio * s
    q = (p - ia) ** 2 / (p - ia + s) if p > ia else 0.0
    return q, s, ia


def scs_triangular(area_km2, runoff_mm, tc_h, storm_h):
    """Peak, timing and base of the SCS triangular hydrograph.

    Returns dict with qp (m3/s), tp, tl, tb (h) and volume_m3.
    """
    a = _positive("Catchment area", area_km2)
    tc = _positive("Time of concentration", tc_h)
    d = _positive("Storm duration", storm_h)
    if runoff_mm is None or runoff_mm < 0:
        raise DesignFloodError("Runoff depth cannot be negative.")
    tl = LAG_RATIO * tc
    tp = d / 2.0 + tl
    qp = PEAK_FACTOR * a * runoff_mm / tp
    tb = BASE_RATIO * tp
    return {
        "qp": qp,
        "tl": tl,
        "tp": tp,
        "tb": tb,
        "volume_m3": 0.5 * qp * tb * 3600.0,
    }


def triangle_ordinates(qp, tp, tb, step_h=None):
    """[(t_h, q_m3s)] along the triangular hydrograph, ending at Tb."""
    if tb <= 0 or tp <= 0:
        return [(0.0, 0.0)]
    step = step_h or tb / 60.0
    out, t = [], 0.0
    while t < tb:
        q = qp * t / tp if t <= tp else qp * (tb - t) / (tb - tp)
        out.append((round(t, 4), max(0.0, q)))
        t += step
    if not out or out[-1][0] < tb:
        out.append((round(tb, 4), 0.0))
    if all(abs(t - tp) > 1e-9 for t, _ in out):  # always include the peak
        out.append((round(tp, 4), qp))
        out.sort()
    return out


def warnings_for(area_km2, method, storm_h=None, tc_h=None, runoff_mm=None):
    """Plain-language cautions shown with the result."""
    notes = []
    if method in ("rational", "both"):
        notes.append(
            "The Rational Method is meant for small catchments. Check the "
            "size limit in the guideline you design to."
        )
    if method in ("scs", "both"):
        notes.append(
            "The SCS triangular hydrograph treats the whole storm as one "
            "block of rain. For a design flood, split the design storm into "
            "short blocks and route them, as your guideline requires."
        )
        if runoff_mm is not None and runoff_mm == 0:
            notes.append(
                "Rainfall does not exceed the initial abstraction, so the "
                "SCS method gives no runoff."
            )
    return notes
