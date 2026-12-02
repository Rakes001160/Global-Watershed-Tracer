# -*- coding: utf-8 -*-
"""Longest flow path of a catchment from its drainage network.

The drainage reaches form a tree that drains to the outlet. The longest
flow path follows that network from the outlet to the most distant
headwater (Dijkstra on the reach graph, lengths on the WGS 84 ellipsoid)
and can be extended from the headwater to the catchment boundary, in the
direction the stream was flowing from, so it starts on the divide.
"""

import heapq
import math

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsGeometry,
    QgsPointXY,
    QgsProject,
)

WGS84 = QgsCoordinateReferenceSystem("EPSG:4326")

KEY_DIGITS = 6
MAX_EXTENSION_DEG = 0.5


def _parts(geom):
    if geom.isMultipart():
        return [p for p in geom.asMultiPolyline() if len(p) >= 2]
    line = geom.asPolyline()
    return [line] if len(line) >= 2 else []


def _key(point):
    return (round(point.x(), KEY_DIGITS), round(point.y(), KEY_DIGITS))


def build_graph(items, da):
    """Edges (start_key, end_key, points, length_m) and adjacency."""
    edges, adjacency = [], {}
    for geom, _props in items:
        for part in _parts(geom):
            a, b = _key(part[0]), _key(part[-1])
            if a == b:
                continue
            length = da.measureLine(part)
            idx = len(edges)
            edges.append((a, b, part, length))
            adjacency.setdefault(a, []).append((b, idx))
            adjacency.setdefault(b, []).append((a, idx))
    return edges, adjacency


def _nearest_node(adjacency, lat, lon):
    coslat = math.cos(math.radians(lat)) ** 2
    return min(
        adjacency, key=lambda k: (k[0] - lon) ** 2 * coslat + (k[1] - lat) ** 2
    )


def find_drainage_outlet(
    items, catchment_geom=None, da=None, outlet_hint=None
):
    """Finds or confirms (lat, lon) outlet from drainage reaches and optional
    catchment polygon.
    """
    if not items:
        return None

    edges, adjacency = build_graph(items, da) if da else ([], {})

    # 1. If outlet_hint is provided by user, snap to nearest river node or
    # vertex
    if outlet_hint is not None and len(outlet_hint) >= 2:
        h_lat, h_lon = float(outlet_hint[0]), float(outlet_hint[1])
        if adjacency:
            best_node = _nearest_node(adjacency, h_lat, h_lon)
            return best_node[1], best_node[0]  # lat, lon
        best_pt = None
        min_d = float("inf")
        for geom, _ in items:
            if geom and not geom.isEmpty():
                for v in geom.vertices():
                    d = (v.x() - h_lon) ** 2 + (v.y() - h_lat) ** 2
                    if d < min_d:
                        min_d = d
                        best_pt = (v.y(), v.x())
        if best_pt:
            return best_pt
        return h_lat, h_lon

    def _get_order(props):
        if isinstance(props, dict):
            for k in (
                "sorder",
                "strahler",
                "order",
                "STREAM_ORDER",
                "Order",
                "stream_order",
            ):
                if k in props and props[k] is not None:
                    try:
                        return int(props[k])
                    except (ValueError, TypeError):
                        pass
        return 1

    max_order = max((_get_order(p) for _, p in items), default=1)
    sorted_items = sorted(items, key=lambda x: _get_order(x[1]), reverse=True)

    # 2. If catchment boundary is provided, find intersection on highest stream
    # order reaches
    if catchment_geom is not None and not catchment_geom.isEmpty():
        boundary = QgsGeometry(catchment_geom.constGet().boundary())
        # Check boundary intersection with highest stream order reaches first
        # (avoids headwaters!)
        for geom, _ in sorted_items:
            if geom and not geom.isEmpty():
                inter = geom.intersection(boundary)
                if inter and not inter.isEmpty():
                    for v in inter.vertices():
                        return v.y(), v.x()

        # If no direct intersection, find node on highest-order reaches closest
        # to boundary
        high_order_nodes = []
        for geom, p in sorted_items:
            if _get_order(p) == max_order and geom and not geom.isEmpty():
                poly = (
                    geom.asPolyline()
                    if not geom.isMultipart()
                    else geom.asMultiPolyline()[0]
                )
                if poly:
                    high_order_nodes.append((poly[-1].y(), poly[-1].x()))
                    high_order_nodes.append((poly[0].y(), poly[0].x()))

        if high_order_nodes:
            best = min(
                high_order_nodes,
                key=lambda pt: boundary.distance(
                    QgsGeometry.fromPointXY(QgsPointXY(pt[1], pt[0]))
                ),
            )
            return best[0], best[1]

        leaves = [
            k for k, neighbors in adjacency.items() if len(neighbors) == 1
        ]
        candidates = leaves if leaves else list(adjacency.keys())
        best = min(
            candidates,
            key=lambda k: boundary.distance(
                QgsGeometry.fromPointXY(QgsPointXY(k[0], k[1]))
            ),
        )
        return best[1], best[0]  # lat, lon

    # 3. Fallback without catchment geometry
    g0 = sorted_items[0][0]
    if g0 and not g0.isEmpty():
        poly = (
            g0.asPolyline()
            if not g0.isMultipart()
            else g0.asMultiPolyline()[0]
        )
        if poly:
            return poly[-1].y(), poly[-1].x()
    return None


def orient_streams_downstream(items, outlet=None, da=None, dem_layer=None):
    """Intelligently detects flow direction for each individual stream segment.

    1. Analyzes each individual stream reach independently.
    2. Identifies lines oriented Downstream -> Upstream.
    3. Selectively reverses only those incorrectly oriented lines.
    4. Leaves lines that are already oriented Upstream -> Downstream
    completely untouched.
    5. Preserves all coordinates, geometry topology, and feature attributes.

    Uses Topological Network Connectivity (Dijkstra network distance from
    catchment outlet)
    combined with optional DEM elevation sampling.
    """
    if not items:
        return items

    if da is None:
        da = QgsDistanceArea()
        da.setEllipsoid("WGS84")

    # 1. Build graph of all stream reaches
    edges, adjacency = [], {}
    for item_idx, (geom, _props) in enumerate(items):
        if not geom or geom.isEmpty():
            continue
        for part_idx, part in enumerate(_parts(geom)):
            a, b = _key(part[0]), _key(part[-1])
            if a == b:
                continue
            length = da.measureLine(part)
            edge_idx = len(edges)
            edges.append((a, b, part, length, item_idx, part_idx))
            adjacency.setdefault(a, []).append((b, edge_idx))
            adjacency.setdefault(b, []).append((a, edge_idx))

    if not edges:
        return items

    # 2. Find outlet node
    out_lat, out_lon = None, None
    if outlet is not None:
        if isinstance(outlet, (list, tuple)) and len(outlet) >= 2:
            out_lat, out_lon = float(outlet[0]), float(outlet[1])
        elif isinstance(outlet, QgsPointXY):
            out_lat, out_lon = float(outlet.y()), float(outlet.x())

    if out_lat is None or out_lon is None:
        out_cand = find_drainage_outlet(items, None, da)
        if out_cand:
            out_lat, out_lon = out_cand
        else:
            out_lon, out_lat = edges[0][0]

    coslat = math.cos(math.radians(out_lat)) ** 2
    outlet_node = _nearest_node(adjacency, out_lat, out_lon)

    # 3. Dijkstra network distance from outlet for connected component
    dist = {outlet_node: 0.0}
    heap = [(0.0, outlet_node)]
    while heap:
        d, u = heapq.heappop(heap)
        if d > dist.get(u, math.inf):
            continue
        for v, idx in adjacency.get(u, []):
            nd = d + edges[idx][3]
            if nd < dist.get(v, math.inf):
                dist[v] = nd
                heapq.heappush(heap, (nd, v))

    # 4. Handle any disconnected components (secondary branches/tributaries)
    visited = set(dist.keys())
    all_nodes = set(adjacency.keys())
    unvisited = all_nodes - visited

    while unvisited:
        comp_nodes = set()
        queue = [next(iter(unvisited))]
        while queue:
            curr = queue.pop(0)
            if curr in comp_nodes:
                continue
            comp_nodes.add(curr)
            for v, _idx in adjacency.get(curr, []):
                if v not in comp_nodes:
                    queue.append(v)
        unvisited -= comp_nodes

        # Find downstream exit of this disconnected component
        if visited:
            comp_exit = min(
                comp_nodes,
                key=lambda n: min(
                    (n[0] - v[0]) ** 2 * coslat + (n[1] - v[1]) ** 2
                    for v in visited
                ),
            )
        else:
            comp_exit = min(
                comp_nodes,
                key=lambda n: (n[0] - out_lon) ** 2 * coslat
                + (n[1] - out_lat) ** 2,
            )

        comp_dist = {comp_exit: 0.0}
        comp_heap = [(0.0, comp_exit)]
        while comp_heap:
            d, u = heapq.heappop(comp_heap)
            if d > comp_dist.get(u, math.inf):
                continue
            for v, idx in adjacency.get(u, []):
                if v in comp_nodes:
                    nd = d + edges[idx][3]
                    if nd < comp_dist.get(v, math.inf):
                        comp_dist[v] = nd
                        heapq.heappush(comp_heap, (nd, v))
        dist.update(comp_dist)
        visited.update(comp_nodes)

    # 5. Helper to sample DEM elevation if dem_layer is provided
    xform_dem = None
    if dem_layer is not None and hasattr(dem_layer, "crs"):
        try:
            if dem_layer.crs() != WGS84:
                xform_dem = QgsCoordinateTransform(
                    WGS84, dem_layer.crs(), QgsProject.instance()
                )
        except Exception:
            xform_dem = None

    def _sample_dem(pt):
        if dem_layer is None or not hasattr(dem_layer, "dataProvider"):
            return None
        try:
            p = xform_dem.transform(pt) if xform_dem else pt
            val, ok = dem_layer.dataProvider().sample(p, 1)
            return (
                float(val)
                if (ok and val is not None and math.isfinite(val))
                else None
            )
        except Exception:
            return None

    # 6. Evaluate and orient each part
    item_parts = {i: [] for i in range(len(items))}

    for a, b, part, _length, item_idx, _part_idx in edges:
        d_a = dist.get(a)
        d_b = dist.get(b)

        # In Upstream -> Downstream:
        # Start (a) must be UPSTREAM (higher dist from outlet along network)
        # End (b) must be DOWNSTREAM (lower dist from outlet along network)
        # If d_a < d_b: start is closer to outlet than end -> REVERSED!
        needs_reverse = False
        if d_a is not None and d_b is not None and abs(d_a - d_b) > 0.01:
            needs_reverse = d_a < d_b

        # Optional DEM elevation check
        if dem_layer is not None:
            z_a = _sample_dem(part[0])
            z_b = _sample_dem(part[-1])
            if z_a is not None and z_b is not None:
                # If elevation difference is significant (> 1.0 m)
                # Water flows downhill: z_start > z_end. If z_a < z_b, it flows
                # uphill -> REVERSED!
                if (z_b - z_a) > 1.0:
                    needs_reverse = True
                elif (z_a - z_b) > 1.0:
                    needs_reverse = False

        if needs_reverse:
            item_parts[item_idx].append(list(reversed(part)))
        else:
            item_parts[item_idx].append(part)

    # 7. Reconstruct geometries preserving original structure, CRS, and
    # properties
    oriented_items = []
    for item_idx, (orig_geom, props) in enumerate(items):
        parts = item_parts.get(item_idx, [])
        if not parts:
            oriented_items.append((orig_geom, props))
        elif orig_geom.isMultipart():
            oriented_items.append(
                (QgsGeometry.fromMultiPolylineXY(parts), props)
            )
        else:
            oriented_items.append(
                (QgsGeometry.fromPolylineXY(parts[0]), props)
            )

    return oriented_items


def _boundary_point(points, catchment):
    """Where the headwater, extended upslope, meets the catchment divide."""
    head = points[0]
    if not catchment.contains(QgsGeometry.fromPointXY(head)):
        return None
    boundary = QgsGeometry(catchment.constGet().boundary())
    ref = points[min(len(points) - 1, 5)]
    coslat = max(0.05, math.cos(math.radians(head.y())))
    dx = (head.x() - ref.x()) * coslat
    dy = head.y() - ref.y()
    norm = math.hypot(dx, dy)
    if norm > 0:
        end = QgsPointXY(
            head.x() + dx / norm * MAX_EXTENSION_DEG / coslat,
            head.y() + dy / norm * MAX_EXTENSION_DEG,
        )
        hits = QgsGeometry.fromPolylineXY([head, end]).intersection(boundary)
        if not hits.isEmpty():
            best = min(
                hits.vertices(),
                key=lambda v: (v.x() - head.x()) ** 2
                + (v.y() - head.y()) ** 2,
            )
            return QgsPointXY(best.x(), best.y())
    near = boundary.nearestPoint(QgsGeometry.fromPointXY(head))
    return None if near.isEmpty() else near.asPoint()


def _cut_at_outlet(points, lat, lon):
    """End the path at the outlet (the last reach may run past it)."""
    line = QgsGeometry.fromPolylineXY(points)
    outlet = QgsGeometry.fromPointXY(QgsPointXY(lon, lat))
    position = line.lineLocatePoint(outlet)
    if position <= 0:
        return points
    cut = line.constGet().curveSubstring(0, position)
    pts = [QgsPointXY(v.x(), v.y()) for v in cut.vertices()]
    return pts if len(pts) >= 2 else points


def longest_flow_path(items, outlet, da, catchment=None, extend=True):
    """Longest flow path from (lat, lon) outlet; dict or None."""
    edges, adjacency = build_graph(items, da)
    if not edges:
        return None
    lat, lon = outlet
    start = _nearest_node(adjacency, lat, lon)
    dist, prev = {start: 0.0}, {}
    heap = [(0.0, start)]
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist.get(node, math.inf):
            continue
        for other, idx in adjacency[node]:
            nd = d + edges[idx][3]
            if nd < dist.get(other, math.inf):
                dist[other] = nd
                prev[other] = (node, idx)
                heapq.heappush(heap, (nd, other))
    far = max(dist, key=dist.get)
    points, node, reaches = [], far, 0
    while node != start:
        parent, idx = prev[node]
        a, _b, part, _length = edges[idx]
        segment = list(part) if a == node else list(reversed(part))
        points.extend(segment if not points else segment[1:])
        node = parent
        reaches += 1
    if len(points) < 2:
        return None
    points = _cut_at_outlet(points, lat, lon)
    divide = None
    if extend and catchment is not None and not catchment.isEmpty():
        divide = _boundary_point(points, catchment)
        if divide is not None:
            points = [divide] + points
    geom = QgsGeometry.fromPolylineXY(points)
    total_m = da.measureLength(geom)
    ext_m = da.measureLine([divide, points[1]]) if divide else 0.0
    result = {
        "geometry": geom,
        "length_km": total_m / 1000.0,
        "river_km": (total_m - ext_m) / 1000.0,
        "ext_km": ext_m / 1000.0,
        "reaches": reaches,
        "head": points[0],
        "outlet": points[-1],
        "lc_km": None,
    }
    if catchment is not None and not catchment.isEmpty():
        result["lc_km"] = centroidal_length(geom, catchment, da)
    return result


def centroidal_length(path, catchment, da):
    """Lc: from the point on the path nearest the centroid to the outlet."""
    centroid = catchment.centroid()
    if centroid.isEmpty():
        return None
    position = path.lineLocatePoint(centroid)
    total = path.length()
    if position < 0 or total <= 0:
        return None
    rest = path.constGet().curveSubstring(position, total)
    pts = [QgsPointXY(v.x(), v.y()) for v in rest.vertices()]
    return da.measureLine(pts) / 1000.0 if len(pts) >= 2 else 0.0


# ------------------------------------------------------------------ slopes &
# AI


def interp_elevation_at_dist(valid_points, target_d):
    """Linear interpolation of elevation (m) along [(dist_km, z_m)] at target_d
    (km).
    """
    if not valid_points:
        return None
    if target_d <= valid_points[0][0]:
        return valid_points[0][1]
    if target_d >= valid_points[-1][0]:
        return valid_points[-1][1]
    for i in range(len(valid_points) - 1):
        d0, z0 = valid_points[i]
        d1, z1 = valid_points[i + 1]
        if d0 <= target_d <= d1:
            if d1 == d0:
                return z0
            return z0 + (target_d - d0) / (d1 - d0) * (z1 - z0)
    return valid_points[-1][1]


def compute_slopes_and_tc(samples, area_km2=None):
    """Computes Natural Slope, 10-85% Equivalent Slope, Taylor-Schwarz Slope,

    and Time of Concentration (Tc) metrics from elevation profile samples.
    samples: [(cum_dist_km, z_m, lon, lat), ...]
    """
    if not samples:
        return None
    valid = [(d, z) for d, z, _, _ in samples if z is not None]
    if len(valid) < 2:
        return None

    total_len_km = samples[-1][0]
    if total_len_km <= 0:
        return None

    # Handle flow path orientation:
    # If line is digitized downstream-to-upstream (outlet to headwater),
    # reverse samples so station 0 is always headwater and station L is outlet.
    if valid[0][1] < valid[-1][1]:
        samples = [
            (round(total_len_km - d, 4), z, lon, lat)
            for d, z, lon, lat in reversed(samples)
        ]
        valid = [(d, z) for d, z, _, _ in samples if z is not None]

    z_start = valid[0][1]
    z_end = valid[-1][1]
    elev_drop = max(0.0, z_start - z_end)
    min_elev = min(z for _, z in valid)
    max_elev = max(z for _, z in valid)
    mean_elev = sum(z for _, z in valid) / len(valid)

    # 1. Natural Slope (overall delta_Z / Length)
    nat_slope_mkm = elev_drop / total_len_km
    nat_slope_pct = (elev_drop / (total_len_km * 1000.0)) * 100.0
    nat_slope_dim = elev_drop / (total_len_km * 1000.0)

    # 2. 10-85% Equivalent Slope (USGS / TR-55 / CWC Standard)
    # Distance measured from headwater (0) to outlet (L):
    # 10% point from outlet is at d = 0.90 * L
    # 85% point from outlet is at d = 0.15 * L
    d_85_from_out = 0.15 * total_len_km
    d_10_from_out = 0.90 * total_len_km
    z_85 = interp_elevation_at_dist(valid, d_85_from_out)
    z_10 = interp_elevation_at_dist(valid, d_10_from_out)

    chord_drop = (
        max(0.0, z_85 - z_10)
        if (z_85 is not None and z_10 is not None)
        else elev_drop
    )
    chord_len_km = 0.75 * total_len_km
    eq_slope_mkm = (
        chord_drop / chord_len_km if chord_len_km > 0 else nat_slope_mkm
    )
    eq_slope_pct = (
        (chord_drop / (chord_len_km * 1000.0)) * 100.0
        if chord_len_km > 0
        else nat_slope_pct
    )
    eq_slope_dim = eq_slope_pct / 100.0

    # 3. Taylor-Schwarz Equivalent Uniform Slope (1952)
    # S_ts = (L / sum(l_i / sqrt(S_i)))^2
    sum_terms = 0.0
    for i in range(len(valid) - 1):
        d0, z0 = valid[i]
        d1, z1 = valid[i + 1]
        li_m = (d1 - d0) * 1000.0
        if li_m <= 0:
            continue
        dzi_m = max(0.0, z0 - z1)
        si_dim = max(0.00001, dzi_m / li_m)
        sum_terms += li_m / math.sqrt(si_dim)

    ts_slope_mkm = nat_slope_mkm
    ts_slope_pct = nat_slope_pct
    if sum_terms > 0:
        total_m = total_len_km * 1000.0
        ts_dim = (total_m / sum_terms) ** 2
        ts_slope_mkm = ts_dim * 1000.0
        ts_slope_pct = ts_dim * 100.0

    # 4. CWC Equivalent Slope Method (Central Water Commission, Table A-1
    # standard):
    # S_cwc = sum( L_i * (D_{i-1} + D_i) ) / L^2
    # where D_i = Z_i - Z_datum (datum is bed elevation at downstream outlet)
    z_datum = z_end
    cwc_sum = 0.0
    for i in range(len(valid) - 1):
        d0, z0 = valid[i]
        d1, z1 = valid[i + 1]
        li_km = abs(d1 - d0)
        d_prev = z0 - z_datum
        d_curr = z1 - z_datum
        cwc_sum += li_km * (d_prev + d_curr)

    cwc_slope_mkm = nat_slope_mkm
    cwc_slope_pct = nat_slope_pct
    if total_len_km > 0:
        cwc_val = cwc_sum / (total_len_km**2)
        cwc_slope_mkm = max(0.0, cwc_val)
        cwc_slope_pct = cwc_slope_mkm / 10.0

    # 5. Time of Concentration (Tc) Estimators
    # Use effective slope (10-85% equivalent slope preferred)
    eff_slope_dim = (
        eq_slope_dim if eq_slope_dim > 0.00001 else max(0.0001, nat_slope_dim)
    )
    eff_slope_mkm = max(
        0.1, eq_slope_mkm if eq_slope_mkm > 0.1 else nat_slope_mkm
    )

    # Kirpich formula (1940): Tc (hr) = 0.0195 * L^0.77 * S^(-0.385) / 60
    tc_kirpich_min = (
        0.0195 * ((total_len_km * 1000.0) ** 0.77) * (eff_slope_dim**-0.385)
    )
    tc_kirpich_hr = tc_kirpich_min / 60.0

    # Bransby-Williams formula:
    #   Tc (minutes) = 58 * L / (A^0.1 * S^0.2)
    # with L in km, A in km2 and S in m/km. (The equivalent 14.6 form needs
    # S in m/m.) Earlier versions used 14.6 with S in m/km and called the
    # result hours, which overstated Tc about 15 times.
    tc_bransby_hr = None
    if area_km2 is not None and area_km2 > 0:
        tc_bransby_min = (58.0 * total_len_km) / (
            (area_km2**0.1) * (eff_slope_mkm**0.2)
        )
        tc_bransby_hr = tc_bransby_min / 60.0

    # FAA formula: Tc (hr)
    tc_faa_hr = (
        (1.8 * (1.1 - 0.4) * math.sqrt(total_len_km * 3280.84))
        / (max(0.1, eq_slope_pct) ** 0.333)
        / 60.0
    )

    # SCS/NRCS Lag Time (hr)
    t_lag_hr = 0.6 * tc_kirpich_hr

    return {
        "elev_head_m": round(z_start, 1),
        "elev_out_m": round(z_end, 1),
        "elev_drop_m": round(elev_drop, 1),
        "min_elev_m": round(min_elev, 1),
        "max_elev_m": round(max_elev, 1),
        "mean_elev_m": round(mean_elev, 1),
        "nat_slope_mkm": round(nat_slope_mkm, 2),
        "nat_slope_pct": round(nat_slope_pct, 2),
        "eq_slope_mkm": round(eq_slope_mkm, 2),
        "eq_slope_pct": round(eq_slope_pct, 2),
        "cwc_slope_mkm": round(cwc_slope_mkm, 3),
        "cwc_slope_pct": round(cwc_slope_pct, 3),
        "ts_slope_mkm": round(ts_slope_mkm, 2),
        "ts_slope_pct": round(ts_slope_pct, 2),
        "tc_kirpich_hr": round(tc_kirpich_hr, 2),
        "tc_kirpich_min": round(tc_kirpich_min, 1),
        "tc_bransby_hr": (
            round(tc_bransby_hr, 2) if tc_bransby_hr is not None else None
        ),
        "tc_faa_hr": round(tc_faa_hr, 2),
        "t_lag_hr": round(t_lag_hr, 2),
        "chord_10_85": (
            (
                (d_85_from_out, z_85),
                (d_10_from_out, z_10),
            )
            if (z_85 is not None and z_10 is not None)
            else None
        ),
        "samples": samples,
    }


def compute_ai_morphometrics(
    area_km2,
    perim_km,
    lfp_km,
    slope_mkm=None,
    total_stream_km=None,
    reaches_count=0,
):
    """Computes comprehensive hydrological morphometrics and AI diagnostic
    insights.
    """
    m = {
        "compactness": None,
        "form_factor": None,
        "circ_ratio": None,
        "elong_ratio": None,
        "drain_density": None,
        "stream_freq": None,
        "drain_texture": None,
        "overland_flow_km": None,
        "relief_ratio": None,
        "ruggedness": None,
        "shape_desc": "Unknown",
        "flood_regime": "Moderate",
        "ai_insight": "",
    }
    if not area_km2 or area_km2 <= 0:
        return m

    if perim_km and perim_km > 0:
        # Gravelius Compactness Kc = 0.282 * P / sqrt(A)
        m["compactness"] = round(0.282 * (perim_km / math.sqrt(area_km2)), 3)
        # Miller Circularity Ratio Rc = 4 * pi * A / P^2
        m["circ_ratio"] = round((4.0 * math.pi * area_km2) / (perim_km**2), 3)

    if lfp_km and lfp_km > 0:
        # Horton Form Factor Rf = A / L^2
        m["form_factor"] = round(area_km2 / (lfp_km**2), 3)
        # Schumm Elongation Ratio Re = (2 / L) * sqrt(A / pi)
        m["elong_ratio"] = round(
            (2.0 / lfp_km) * math.sqrt(area_km2 / math.pi), 3
        )

    if total_stream_km is not None and total_stream_km > 0:
        # Horton Drainage Density Dd = sum(L) / A
        dd = total_stream_km / area_km2
        m["drain_density"] = round(dd, 3)
        # Length of Overland Flow Lg = 1 / (2 * Dd)
        if dd > 0:
            m["overland_flow_km"] = round(1.0 / (2.0 * dd), 3)

    if reaches_count and reaches_count > 0:
        # Stream Frequency Fs = N / A
        m["stream_freq"] = round(reaches_count / area_km2, 3)
        # Drainage Texture T = N / P
        if perim_km and perim_km > 0:
            m["drain_texture"] = round(reaches_count / perim_km, 3)

    re = m["elong_ratio"]
    eq_s = slope_mkm or 0.0

    if re is not None:
        if re >= 0.75:
            m["shape_desc"] = "Circular / Broad"
            if eq_s >= 10.0:
                m["flood_regime"] = "High (Flashy Peak)"
                m["ai_insight"] = (
                    "Circular geometry with steep equivalent slope induces "
                    "rapid runoff concentration, "
                    "high peak discharge volume, and short lag time. Elevated "
                    "flash flood vulnerability."
                )
            else:
                m["flood_regime"] = "Moderate-High (Fast Response)"
                m["ai_insight"] = (
                    "Broad basin shape concentrates tributary flows "
                    "synchronously, producing steep rising limb hydrographs."
                )
        elif re >= 0.60:
            m["shape_desc"] = "Oval / Moderately Elongated"
            m["flood_regime"] = "Moderate (Balanced)"
            m["ai_insight"] = (
                "Sub-circular morphology with moderate channel slope yields "
                "balanced hydrograph crest timing and moderate peak "
                "attenuation."
            )
        else:
            m["shape_desc"] = "Elongated Basin"
            m["flood_regime"] = "Low (Attenuated Peak)"
            m["ai_insight"] = (
                "Elongated catchment profile staggers tributary arrival "
                "times, moderating peak runoff and extending hydrograph lag "
                "time."
            )
    else:
        m["ai_insight"] = (
            "Delineated basin ready for hydrological and hydraulic routing."
        )

    return m
