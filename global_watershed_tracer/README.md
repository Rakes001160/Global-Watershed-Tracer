# Global Watershed Tracer for QGIS

Click anywhere on Earth to delineate the **upstream watershed** and its river
network, or to trace the **flow path downstream** to the sea. The plugin uses
the free [Global Watersheds](https://mghydro.com/watersheds/) API by Matthew
Heberger, based on MERIT-Hydro and MERIT-Basins (latitude 60°S to 85°N).

## Catchment Delineation & Longest Flow Path (toolbar button)
A standard Processing dialog: pick the outlet on the map, run, and get
* **Catchment**: fill `#0fff00` (opacity 40 %), white outline, label
  `Catchment Area : 3040 Km2` (bold black on yellow)
* **Drainage lines**: `#00dfff`, 0.86 mm, with Strahler order
* **Longest flow path**: `#000df6`, 9.8 mm; from the outlet along the
  drainage network to the farthest headwater, extended upslope to the divide.
  Fields `length_km`, `river_km`, `ext_km`, `lc_km` (from the point nearest the
  centroid to the outlet)
* **Outlet point**
Colours, widths and opacity are under Advanced Parameters. The Plugins menu
also has the **Downstream Flow Path Tracer** dialog.

## Design Peak Discharge (Processing Toolbox > Global Watershed Tracer)
Estimates the design peak of every catchment in a layer made by this plugin
(the *Catchment* or *Longest flow path* output, or the output of *Calculate
Flow Path Slopes*), or of one catchment whose area and Tc you type in.

* **Rational Method:** Q = C i A / 3.6 (C runoff coefficient, i rainfall
  intensity in mm/h for a storm lasting Tc, A in km²). Meant for small
  catchments: check the size limit in your design guideline.
* **SCS Curve Number:** S = 25400/CN - 254, Ia = λS,
  Q = (P - Ia)² / (P - Ia + S), with the SCS triangular unit hydrograph:
  lag = 0.6 Tc, Tp = D/2 + lag, qp = 0.208 A Q / Tp, Tb = 2.67 Tp
  (USDA NRCS National Engineering Handbook, Part 630).
* Tc from Kirpich or Bransby-Williams (fields written when a DEM is used),
  or your own value.
* Outputs: a results table, the hydrograph ordinates and an HTML report with
  a hydrograph chart for each catchment.
* C, rainfall, CN and storm duration have no defaults on purpose: they
  depend on your site, soil, land use and return period.

The SCS hydrograph treats the whole storm as one block of rain. For a design
flood, split the storm into short blocks as your guideline requires. Results
are estimates for checking and preliminary design.

## Click-on-map panel (Plugins menu)
* **Upstream - Delineate watershed** or **Downstream - Trace flow path**
  (keys **U/W** and **D/F** while the map tool is active, **Esc** cancels)
* Options: higher or lower precision, simplify, beautify, upstream rivers,
  show only the main rivers, flow path profile plot (choose a DEM),
  keep earlier results
* Location: click on the map, enter coordinates (decimal degrees, DMS, UTM,
  MGRS, Plus Code or a Google Maps link) or use the map centre
* Pointer latitude/longitude and zoom level
* Result summary: watershed area (service and measured), perimeter, snapped
  outlet, river reaches and their length; or the number of reaches and the
  total length downstream
* Downloads: GeoPackage, Shapefile, KML or GeoJSON (all river reaches)
* Copy the API link, delete results, how to cite, support the service

## Processing Toolbox (Global Watershed Tracer > Batch)
* **Delineate watersheds for points**: one watershed (and optional upstream
  rivers) per point
* **Trace flow paths downstream for points**

Requests are made one at a time with a pause between them. The service is
free and run by one person; for thousands of watersheds use his open-source
[delineator](https://github.com/mheberger/delineator) package.

## What the API does not offer
The web app also has HydroSHEDS and USGS data sources, watersheds for lakes
or coastlines drawn by hand, map overlays and a watershed data report. These
are not part of the public API, so they are not in this plugin.

## Accuracy
Automated delineation can be wrong in flat land, deserts, karst, glaciers,
cities and near canals. Always check the results. Click on or close to a
river, and use higher precision for small watersheds.

## Credit and citation
Heberger, Matthew. 2022. Global Watersheds (web application).
https://mghydro.com/watersheds. Data: MERIT-Hydro and MERIT-Basins.
This plugin is not affiliated with mghydro.com.

## Licence
GNU General Public License v2 or later. Author: RAKESH SOLANKI.
