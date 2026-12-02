# -*- coding: utf-8 -*-
"""Side panel with a Google Maps style search box and morphometry."""

import logging
import math
import os

from qgis.core import (
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCsException,
    QgsMapLayerType,
    QgsPointXY,
    QgsProject,
    QgsSettings,
    QgsWkbTypes,
)
from qgis.gui import (
    QgsCollapsibleGroupBox,
    QgsColorButton,
    QgsDoubleSpinBox,
    QgsSpinBox,
    QgsVertexMarker,
)
from qgis.PyQt.QtCore import QUrl, Qt, QTimer
from qgis.PyQt.QtGui import QColor, QDesktopServices, QIcon
from qgis.PyQt.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import api, results, styles
from .compat import (
    MSG_SUCCESS,
    MSG_WARNING,
    log_exception,
    run_dialog,
)
from .controller import (
    DOWNSTREAM,
    UPSTREAM,
    SLOPE_ONLY,
    EXISTING_BASIN,
    Controller,
)
from .core.coord_parser import parse as parse_coordinates
from .core import olc
from .geocoder import GeocodeTask, parse_query_as_coordinates

_LOG = logging.getLogger(__name__)

ICON_DIR = os.path.join(os.path.dirname(__file__), "icons")
S = api.SETTINGS_PREFIX
WEB_APP = "https://mghydro.com/watersheds/"
HELP_PAGE = "https://mghydro.com/watersheds/help.html"
SUPPORT = "https://buymeacoffee.com/mheberger"
CITATION = (
    "Heberger, Matthew. 2022. Global Watersheds (web application). "
    "https://mghydro.com/watersheds.\n\nData: MERIT-Hydro "
    "(hydro.iis.u-tokyo.ac.jp/~yamadai/MERIT_Hydro/) and MERIT-Basins "
    "(doi.org/10.6084/m9.figshare.c.5052635)."
)


def icon(name):
    path = os.path.join(ICON_DIR, name + ".svg")
    return QIcon(path) if os.path.exists(path) else QIcon()


def _bool(key, default):
    value = QgsSettings().value(S + key, default)
    if isinstance(value, str):
        return value.lower() in ("1", "true", "yes")
    return bool(value)


def _float(key, default):
    value = QgsSettings().value(S + key, default)
    try:
        return float(value)
    except (ValueError, TypeError):
        return default


def _color(key, default):
    val = QgsSettings().value(S + key, default)
    c = QColor(val)
    return c if c.isValid() else QColor(default)


def _is_dialog_alive(d):
    if d is None:
        return False
    try:
        from qgis.PyQt import sip

        if sip.isdeleted(d):
            return False
        if hasattr(d, "isVisible"):
            return d.isVisible()
        return True
    except (RuntimeError, ReferenceError, TypeError, AttributeError):
        return False


class WatershedPanel(QWidget):

    def __init__(self, iface, tool_toggler, parent=None):
        super(WatershedPanel, self).__init__(parent)
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.tool_toggler = tool_toggler
        self.controller = Controller(iface, self)
        self.controller.status.connect(self.show_status)
        self.controller.finished.connect(self._finished)
        self.profile_dialogs = []
        self._marker = None
        self._search_task = None
        self.selected_point = None

        self.search_timer = QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.timeout.connect(self.trigger_search)

        self._build()
        self._auto_detect_dem()
        self.populate_line_layers()
        results.QgsProject.instance().layersAdded.connect(
            self.populate_line_layers
        )
        results.QgsProject.instance().layersRemoved.connect(
            self.populate_line_layers
        )
        if hasattr(self.iface, "currentLayerChanged"):
            self.iface.currentLayerChanged.connect(
                self._on_current_layer_changed
            )
        self.canvas.xyCoordinates.connect(self._pointer)
        self.canvas.scaleChanged.connect(self._zoom)
        self._zoom(self.canvas.scale())

    # --------------------------------------------------------------- UI

    def _build(self):
        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(6)

        # -----------------------------------------------------------
        # Omnibox Location Search Bar (Google Maps / Earth style)
        # -----------------------------------------------------------
        search_box = QFrame()
        search_box.setObjectName("OmniboxFrame")
        search_box.setStyleSheet(
            "QFrame#OmniboxFrame { background: palette(base); border: 1.5px "
            "solid #1976d2;"
            " border-radius: 6px; padding: 2px 4px; }"
            "QLineEdit { border: none; background: transparent; font-size: "
            "9.5pt; padding: 4px; }"
            "QToolButton { border: none; background: transparent; padding: "
            "2px; }"
        )
        search_lay = QHBoxLayout(search_box)
        search_lay.setContentsMargins(4, 2, 4, 2)
        search_lay.setSpacing(4)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(
            "🔍 Search place, river, address, or coords..."
        )
        self.search_input.setClearButtonEnabled(True)
        self.search_input.returnPressed.connect(self.execute_search)
        self.search_input.textChanged.connect(self.on_search_text_changed)

        self.search_btn = QToolButton()
        self.search_btn.setText("➔")
        self.search_btn.setToolTip("Search location (Enter)")
        self.search_btn.setStyleSheet(
            "font-weight: bold; font-size: 11pt; color: #1976d2;"
        )
        self.search_btn.clicked.connect(self.execute_search)

        search_lay.addWidget(self.search_input, 1)
        search_lay.addWidget(self.search_btn, 0)
        lay.addWidget(search_box)

        # Suggestions Dropdown List
        self.search_results_list = QListWidget()
        self.search_results_list.setStyleSheet(
            "QListWidget { background: palette(base); border: 1px solid "
            "palette(mid);"
            " border-radius: 4px; font-size: 9pt; } "
            "QListWidget::item { padding: 4px 6px; border-bottom: 1px solid "
            "rgba(0,0,0,0.05); } "
            "QListWidget::item:hover { background: #e3f2fd; color: #0d47a1; } "
            "QListWidget::item:selected { background: #1976d2; color: white; }"
        )
        self.search_results_list.itemClicked.connect(
            self.on_search_result_selected
        )
        self.search_results_list.setVisible(False)
        lay.addWidget(self.search_results_list)

        # One-click Action Banner when a location is located
        self.locate_banner = QFrame()
        self.locate_banner.setStyleSheet(
            "QFrame { background: #e8f5e9; border: 1px solid #81c784; "
            "border-radius: 4px; padding: 4px; }"
        )
        lb_lay = QHBoxLayout(self.locate_banner)
        lb_lay.setContentsMargins(6, 4, 6, 4)
        lb_lay.setSpacing(6)
        self.locate_label = QLabel("📍 Location Ready")
        self.locate_label.setStyleSheet("font-weight: bold; color: #1b5e20;")
        self.locate_run_btn = QPushButton("🌊 Delineate Here")
        self.locate_run_btn.setStyleSheet(
            "QPushButton { background: #2e7d32; color: white; font-weight: "
            "bold;"
            " border-radius: 3px; padding: 4px 8px; }"
            "QPushButton:hover { background: #1b5e20; }"
        )
        self.locate_run_btn.clicked.connect(self.run_at_selected_location)
        self.locate_close_btn = QToolButton()
        self.locate_close_btn.setText("✕")
        self.locate_close_btn.setStyleSheet("border:none; color:#555;")
        self.locate_close_btn.clicked.connect(
            lambda: self.locate_banner.setVisible(False)
        )

        lb_lay.addWidget(self.locate_label, 1)
        lb_lay.addWidget(self.locate_run_btn, 0)
        lb_lay.addWidget(self.locate_close_btn, 0)
        self.locate_banner.setVisible(False)
        lay.addWidget(self.locate_banner)

        # -----------------------------------------------------------
        # Mode Selection
        # -----------------------------------------------------------
        self.mode = QComboBox()
        self.mode.addItem(
            icon("upstream"),
            "Upstream - Catchment Delineation (API)",
            UPSTREAM,
        )
        self.mode.addItem(
            icon("downstream"),
            "Downstream - Flow Path Tracer (API)",
            DOWNSTREAM,
        )
        self.mode.addItem(
            icon("flowpath"),
            "Existing Flow Path - Extract Slopes (CWC & USGS)",
            SLOPE_ONLY,
        )
        self.mode.addItem(
            icon("upstream"),
            "Existing Catchment & Drainage - Compute Slopes & LFP",
            EXISTING_BASIN,
        )
        self.mode.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.mode.setMinimumContentsLength(14)
        self.mode.setToolTip(
            "Select tool mode: Online Delineation, Downstream Tracer, Extract "
            "Slopes from line, or Compute from existing Catchment & Drainage"
        )
        self.mode.currentIndexChanged.connect(self._mode_changed)
        lay.addWidget(self.mode)

        # -----------------------------------------------------------
        # Delineation Action Box (for Upstream & Downstream modes)
        # -----------------------------------------------------------
        self.delineate_box = QWidget()
        dl_lay = QVBoxLayout(self.delineate_box)
        dl_lay.setContentsMargins(0, 0, 0, 0)
        dl_lay.setSpacing(5)

        # Primary Action: Pick Outlet Button
        self.pick = QPushButton(icon("pick"), "📍 Pick Outlet on Map")
        self.pick.setCheckable(True)
        self.pick.setToolTip(
            "Activate map tool, then click on any river or stream"
        )
        self.pick.setStyleSheet(
            "QPushButton { font-weight: bold; padding: 6px; } "
            "QPushButton:checked { background-color: #1b5e20; color: white; "
            "border-radius: 4px; }"
        )
        self.pick.toggled.connect(self._on_pick_toggled)
        dl_lay.addWidget(self.pick)

        # Secondary Actions: Coordinates & Map Centre
        quick_row = QHBoxLayout()
        quick_row.setSpacing(4)
        enter = QPushButton(icon("keyboard"), "Coordinates")
        enter.setToolTip(
            "Enter coordinates, Plus Code, MGRS, UTM or Google Maps URL"
        )
        enter.clicked.connect(self.enter_coordinates)
        centre = QPushButton(icon("target"), "Map Centre")
        centre.setToolTip("Delineate from current map canvas centre")
        centre.clicked.connect(self.use_centre)
        quick_row.addWidget(enter)
        quick_row.addWidget(centre)
        dl_lay.addLayout(quick_row)

        # Live Coordinates & Zoom Badge (uncongested single line)
        self.pointer_label = QLabel(
            "Click map, search place, or enter coords to delineate"
        )
        self.pointer_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.pointer_label.setStyleSheet(
            "color: palette(mid); font-size: 8pt; margin: 2px 0;"
        )
        dl_lay.addWidget(self.pointer_label)
        lay.addWidget(self.delineate_box)

        # -----------------------------------------------------------
        # Existing Flow Path Slope Extraction Box
        # -----------------------------------------------------------
        self.slope_box = QWidget()
        slp_lay = QVBoxLayout(self.slope_box)
        slp_lay.setContentsMargins(0, 0, 0, 0)
        slp_lay.setSpacing(5)

        slp_lay.addWidget(QLabel("<b>Select Flow Path Line Layer:</b>"))
        line_row = QHBoxLayout()
        line_row.setSpacing(4)
        self.flowpath_layer_combo = QComboBox()
        self.flowpath_layer_combo.setToolTip(
            "Select any line layer loaded in QGIS to extract slopes"
        )
        self.btn_refresh_flowpaths = QToolButton()
        self.btn_refresh_flowpaths.setText("🔄")
        self.btn_refresh_flowpaths.setToolTip(
            "Refresh line layers from project"
        )
        self.btn_refresh_flowpaths.clicked.connect(self.populate_line_layers)
        self.btn_select_line_canvas = QToolButton()
        self.btn_select_line_canvas.setText("🎯")
        self.btn_select_line_canvas.setToolTip(
            "Select line feature directly on map canvas"
        )
        self.btn_select_line_canvas.clicked.connect(
            self._select_line_on_canvas
        )
        line_row.addWidget(self.flowpath_layer_combo, 1)
        line_row.addWidget(self.btn_refresh_flowpaths)
        line_row.addWidget(self.btn_select_line_canvas)
        slp_lay.addLayout(line_row)

        feat_row = QHBoxLayout()
        feat_row.addWidget(QLabel("Features:"))
        self.slope_features_all = QRadioButton("All Features")
        self.slope_features_selected = QRadioButton("Only Selected")
        self.slope_features_all.setChecked(True)
        feat_group = QButtonGroup(self)
        feat_group.addButton(self.slope_features_all)
        feat_group.addButton(self.slope_features_selected)
        feat_row.addWidget(self.slope_features_all)
        feat_row.addWidget(self.slope_features_selected)
        feat_row.addStretch(1)
        slp_lay.addLayout(feat_row)

        dem_slp_row = QHBoxLayout()
        dem_slp_row.addWidget(QLabel("Elevation DEM:"))
        self.slope_dem = QComboBox()
        self.slope_dem.setToolTip(
            "Select Cloud DEM (Copernicus 90m/30m, SRTM, ALOS) or Local DEM "
            "raster"
        )
        dem_slp_row.addWidget(self.slope_dem, 1)
        slp_lay.addLayout(dem_slp_row)

        chain_row = QHBoxLayout()
        chain_row.addWidget(QLabel("Chainage every:"))
        self.slope_chainage_spin = QDoubleSpinBox()
        self.slope_chainage_spin.setRange(1.0, 100000.0)
        self.slope_chainage_spin.setValue(500.0)
        self.slope_chainage_spin.setDecimals(1)
        self.slope_chainage_spin.setSingleStep(50.0)
        self.slope_chainage_spin.setToolTip(
            "Geodesic station interval along flow path line"
        )
        self.slope_chainage_unit = QComboBox()
        self.slope_chainage_unit.addItem("meters", 1.0)
        self.slope_chainage_unit.addItem("kilometers", 1000.0)
        self.slope_chainage_unit.setCurrentIndex(0)
        chain_row.addWidget(self.slope_chainage_spin, 1)
        chain_row.addWidget(self.slope_chainage_unit, 0)
        slp_lay.addLayout(chain_row)

        self.chk_create_chainage_pts = QCheckBox(
            "Generate Chainage Points Layer (CWC Table A-1)"
        )
        self.chk_create_chainage_pts.setChecked(True)
        self.chk_create_chainage_pts.setToolTip(
            "Creates a styled point layer with Table A-1 station data (Sr_No, "
            "Chainage_km, Li, Elev, Di, Li*Di, Role)"
        )
        slp_lay.addWidget(self.chk_create_chainage_pts)

        self.chk_open_profile = QCheckBox(
            "Open Longitudinal Profile & CSV Plot"
        )
        self.chk_open_profile.setChecked(True)
        self.chk_open_profile.setToolTip(
            "Automatically open interactive elevation profile and Table A-1 "
            "export dialog upon completion"
        )
        slp_lay.addWidget(self.chk_open_profile)

        area_row = QHBoxLayout()
        area_row.addWidget(QLabel("Catchment Area (opt):"))
        self.slope_area_spin = QDoubleSpinBox()
        self.slope_area_spin.setRange(0.0, 10000000.0)
        self.slope_area_spin.setDecimals(2)
        self.slope_area_spin.setSuffix(" km²")
        self.slope_area_spin.setSpecialValueText("Auto / None")
        self.slope_area_spin.setToolTip(
            "Optional catchment area in km² used to calculate "
            "Bransby-Williams Tc"
        )
        area_row.addWidget(self.slope_area_spin, 1)
        slp_lay.addLayout(area_row)

        self.btn_extract_slope = QPushButton("⚡ Extract Slopes & CWC Method")
        self.btn_extract_slope.setStyleSheet(
            "QPushButton { font-weight: bold; padding: 7px; background-color: "
            "#00695c; color: white; border-radius: 4px; } "
            "QPushButton:hover { background-color: #00796b; }"
        )
        self.btn_extract_slope.setToolTip(
            "Sample DEM elevation along the selected line and calculate CWC "
            "Equivalent Slope, USGS 10-85% slope, Natural slope, and Tc."
        )
        self.btn_extract_slope.clicked.connect(
            self.extract_slopes_for_selected_layer
        )
        slp_lay.addWidget(self.btn_extract_slope)

        self.slope_box.setVisible(False)
        lay.addWidget(self.slope_box)

        # -----------------------------------------------------------
        # Existing Catchment & Drainage Line Extraction Box
        # -----------------------------------------------------------
        self.basin_box = QWidget()
        bsn_lay = QVBoxLayout(self.basin_box)
        bsn_lay.setContentsMargins(0, 0, 0, 0)
        bsn_lay.setSpacing(5)

        bsn_lay.addWidget(QLabel("<b>Select Subcatchment Polygon Layer:</b>"))
        cat_row = QHBoxLayout()
        cat_row.setSpacing(4)
        self.basin_catchment_combo = QComboBox()
        self.basin_catchment_combo.setToolTip(
            "Select Subcatchment polygon layer loaded in QGIS"
        )
        self.btn_refresh_catchments = QToolButton()
        self.btn_refresh_catchments.setText("🔄")
        self.btn_refresh_catchments.setToolTip(
            "Refresh polygon layers from project"
        )
        self.btn_refresh_catchments.clicked.connect(self.populate_basin_layers)
        cat_row.addWidget(self.basin_catchment_combo, 1)
        cat_row.addWidget(self.btn_refresh_catchments)
        bsn_lay.addLayout(cat_row)

        cat_fld_row = QHBoxLayout()
        cat_fld_row.addWidget(QLabel("Catchment ID Field:"))
        self.basin_cat_id_field_combo = QComboBox()
        self.basin_cat_id_field_combo.setToolTip(
            "Field in Subcatchment Polygon layer identifying each subcatchment"
        )
        self.basin_cat_id_field_combo.currentIndexChanged.connect(
            self.populate_basin_cat_values
        )
        cat_fld_row.addWidget(self.basin_cat_id_field_combo, 1)
        bsn_lay.addLayout(cat_fld_row)

        cat_val_row = QHBoxLayout()
        cat_val_row.addWidget(QLabel("Select Catchment ID:"))
        self.basin_cat_val_combo = QComboBox()
        self.basin_cat_val_combo.setToolTip(
            "Select specific Catchment ID to process (or [All Subcatchments])"
        )
        cat_val_row.addWidget(self.basin_cat_val_combo, 1)
        bsn_lay.addLayout(cat_val_row)

        bsn_lay.addWidget(QLabel("<b>Select Drainage Lines Layer:</b>"))
        dr_row = QHBoxLayout()
        dr_row.setSpacing(4)
        self.basin_drainage_combo = QComboBox()
        self.basin_drainage_combo.setToolTip(
            "Select Drainage stream/river lines layer loaded in QGIS"
        )
        self.btn_refresh_drainage = QToolButton()
        self.btn_refresh_drainage.setText("🔄")
        self.btn_refresh_drainage.setToolTip(
            "Refresh line layers from project"
        )
        self.btn_refresh_drainage.clicked.connect(self.populate_basin_layers)
        dr_row.addWidget(self.basin_drainage_combo, 1)
        dr_row.addWidget(self.btn_refresh_drainage)
        bsn_lay.addLayout(dr_row)

        dr_fld_row = QHBoxLayout()
        dr_fld_row.addWidget(QLabel("Drainage ID Field:"))
        self.basin_dr_id_field_combo = QComboBox()
        self.basin_dr_id_field_combo.setToolTip(
            "Field in Drainage Line layer matching the Catchment ID"
        )
        dr_fld_row.addWidget(self.basin_dr_id_field_combo, 1)
        bsn_lay.addLayout(dr_fld_row)

        self.basin_catchment_combo.currentIndexChanged.connect(
            self.populate_basin_cat_fields
        )
        self.basin_drainage_combo.currentIndexChanged.connect(
            self.populate_basin_dr_fields
        )

        dem_bsn_row = QHBoxLayout()
        dem_bsn_row.addWidget(QLabel("Elevation DEM:"))
        self.basin_dem = QComboBox()
        self.basin_dem.setToolTip(
            "Select Cloud DEM (Copernicus 90m/30m, SRTM, ALOS) or Local DEM "
            "raster"
        )
        dem_bsn_row.addWidget(self.basin_dem, 1)
        bsn_lay.addLayout(dem_bsn_row)

        chain_bsn_row = QHBoxLayout()
        chain_bsn_row.addWidget(QLabel("Chainage every:"))
        self.basin_chainage_spin = QDoubleSpinBox()
        self.basin_chainage_spin.setRange(1.0, 100000.0)
        self.basin_chainage_spin.setValue(500.0)
        self.basin_chainage_spin.setDecimals(1)
        self.basin_chainage_spin.setSingleStep(50.0)
        self.basin_chainage_spin.setToolTip(
            "Geodesic station interval along flow path line"
        )
        self.basin_chainage_unit = QComboBox()
        self.basin_chainage_unit.addItem("meters", 1.0)
        self.basin_chainage_unit.addItem("kilometers", 1000.0)
        self.basin_chainage_unit.setCurrentIndex(0)
        chain_bsn_row.addWidget(self.basin_chainage_spin, 1)
        chain_bsn_row.addWidget(self.basin_chainage_unit, 0)
        bsn_lay.addLayout(chain_bsn_row)

        self.chk_basin_chainage_pts = QCheckBox(
            "Generate Chainage Points Layer (CWC Table A-1)"
        )
        self.chk_basin_chainage_pts.setChecked(True)
        self.chk_basin_chainage_pts.setToolTip(
            "Creates a styled point layer with Table A-1 station data (Sr_No, "
            "Chainage_km, Li, Elev, Di, Li*Di, Role)"
        )
        bsn_lay.addWidget(self.chk_basin_chainage_pts)

        self.chk_basin_open_profile = QCheckBox(
            "Open Longitudinal Profile & CSV Plot"
        )
        self.chk_basin_open_profile.setChecked(True)
        self.chk_basin_open_profile.setToolTip(
            "Automatically open interactive elevation profile and Table A-1 "
            "export dialog upon completion"
        )
        bsn_lay.addWidget(self.chk_basin_open_profile)

        self.btn_extract_basin = QPushButton(
            "⚡ Compute Longest Flow Path & CWC Slopes"
        )
        self.btn_extract_basin.setStyleSheet(
            "QPushButton { font-weight: bold; padding: 7px; background-color: "
            "#1565c0; color: white; border-radius: 4px; } "
            "QPushButton:hover { background-color: #0d47a1; }"
        )
        self.btn_extract_basin.setToolTip(
            "Trace Longest Flow Path from drainage network to catchment "
            "divide, sample DEM elevations, and calculate CWC Table A-1 "
            "slope, Tc, and morphometrics."
        )
        self.btn_extract_basin.clicked.connect(
            self.extract_basin_for_selected_layers
        )
        bsn_lay.addWidget(self.btn_extract_basin)

        self.basin_box.setVisible(False)
        lay.addWidget(self.basin_box)

        # -----------------------------------------------------------
        # Results & Morphometry Card
        # -----------------------------------------------------------
        self.result_frame = QFrame()
        self.result_frame.setObjectName("ResultCard")
        rf = QVBoxLayout(self.result_frame)
        rf.setContentsMargins(8, 8, 8, 8)
        rf.setSpacing(6)

        # Progress / Status Header
        status_row = QHBoxLayout()
        self.result = QLabel("")
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        status_row.addWidget(self.result, 1)
        self.cancel_btn = QToolButton()
        self.cancel_btn.setText("Cancel")
        self.cancel_btn.clicked.connect(self.controller.cancel)
        self.cancel_btn.setVisible(False)
        status_row.addWidget(self.cancel_btn, 0, Qt.AlignmentFlag.AlignTop)
        rf.addLayout(status_row)

        # Detailed Morphometrics View
        self.metrics_label = QLabel("")
        self.metrics_label.setWordWrap(True)
        self.metrics_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.metrics_label.setVisible(False)
        rf.addWidget(self.metrics_label)

        # Action Buttons Row within Card
        self.card_actions = QHBoxLayout()
        self.card_actions.setSpacing(4)
        self.zoom_btn = QToolButton()
        self.zoom_btn.setText("🔍 Zoom")
        self.zoom_btn.setToolTip("Zoom to the catchment extent")
        self.zoom_btn.clicked.connect(self.zoom_to_results)
        self.copy_rep_btn = QToolButton()
        self.copy_rep_btn.setText("📋 Report")
        self.copy_rep_btn.setToolTip(
            "Copy basin morphometry report to clipboard"
        )
        self.copy_rep_btn.clicked.connect(self.copy_report)
        self.profile_btn = QToolButton()
        self.profile_btn.setText("📈 Profile")
        self.profile_btn.setToolTip("Open elevation profile plot")
        self.profile_btn.clicked.connect(self.show_profile)
        self.profile_btn.setVisible(False)

        self.card_actions.addWidget(self.zoom_btn)
        self.card_actions.addWidget(self.copy_rep_btn)
        self.card_actions.addWidget(self.profile_btn)
        self.card_actions.addStretch(1)
        rf.addLayout(self.card_actions)

        self.result_frame.setVisible(False)
        lay.addWidget(self.result_frame)

        # -----------------------------------------------------------
        # Collapsible Section 1: ⚙ Delineation Options
        # -----------------------------------------------------------
        self.opts_box = QgsCollapsibleGroupBox("⚙ Delineation Options")
        self.opts_box.setCollapsed(True)
        grid = QVBoxLayout(self.opts_box)
        grid.setSpacing(4)

        prec_row = QHBoxLayout()
        prec_row.addWidget(QLabel("Precision:"))
        self.high = QRadioButton("Higher")
        self.low = QRadioButton("Lower (faster)")
        self.high.setToolTip(
            "Higher: boundary passes precisely through your outlet. Auto "
            "lower above 50,000 km²."
        )
        self.low.setToolTip(
            "Lower: built from unit catchments (approx 40 km² each)."
        )
        p_group = QButtonGroup(self)
        p_group.addButton(self.high)
        p_group.addButton(self.low)
        (
            self.high
            if QgsSettings().value(S + "precision", "high") == "high"
            else self.low
        ).setChecked(True)
        prec_row.addWidget(self.high)
        prec_row.addWidget(self.low)
        prec_row.addStretch(1)
        grid.addLayout(prec_row)

        self.simplify = QCheckBox("Simplify lines (faster)")
        self.simplify.setChecked(_bool("simplify", True))
        self.beautify = QCheckBox("Beautify curves (smoother)")
        self.beautify.setChecked(_bool("beautify", False))
        self.rivers = QCheckBox("Add drainage lines")
        self.rivers.setChecked(_bool("rivers", True))
        self.reverse_drainage = QCheckBox(
            "Reverse drainage lines (upstream to downstream)"
        )
        self.reverse_drainage.setChecked(_bool("reverse_drainage", True))
        self.reverse_drainage.setToolTip(
            "Orient drainage line vertices from upstream headwaters down to "
            "downstream confluence/outlet (matches QGIS Reverse Line "
            "Direction)."
        )
        self.rivers.toggled.connect(self.reverse_drainage.setEnabled)
        self.lfp = QCheckBox("Longest flow path (to divide)")
        self.lfp.setChecked(_bool("lfp", True))
        self.main_only = QCheckBox("Only main drainage (largest 4 orders)")
        self.main_only.setChecked(_bool("main_only", True))
        self.profile = QCheckBox("Flow path profile plot")
        self.profile.setChecked(_bool("profile", False))

        self.dem = QComboBox()
        self.dem.setToolTip(
            "Select Elevation DEM: Choose from instant Cloud DEMs (Copernicus "
            "90m/30m, SRTM, ALOS) "
            "or select any local raster layer in your QGIS project."
        )
        self.populate_dem_combo()
        QgsProject.instance().layersAdded.connect(self.populate_dem_combo)
        QgsProject.instance().layersRemoved.connect(self.populate_dem_combo)
        dem_row = QHBoxLayout()
        dem_row.addSpacing(16)
        dem_row.addWidget(QLabel("Elevation DEM:"))
        dem_row.addWidget(self.dem, 1)

        delineate_chain_row = QHBoxLayout()
        delineate_chain_row.addSpacing(16)
        delineate_chain_row.addWidget(QLabel("Chainage every:"))
        self.delineate_chainage_spin = QDoubleSpinBox()
        self.delineate_chainage_spin.setRange(1.0, 100000.0)
        self.delineate_chainage_spin.setValue(500.0)
        self.delineate_chainage_spin.setDecimals(1)
        self.delineate_chainage_spin.setSingleStep(50.0)
        self.delineate_chainage_unit = QComboBox()
        self.delineate_chainage_unit.addItem("meters", 1.0)
        self.delineate_chainage_unit.addItem("kilometers", 1000.0)
        self.delineate_chainage_unit.setCurrentIndex(0)
        delineate_chain_row.addWidget(self.delineate_chainage_spin, 1)
        delineate_chain_row.addWidget(self.delineate_chainage_unit, 0)

        self.chk_delineate_chainage_pts = QCheckBox(
            "Add chainage points layer (CWC Table A-1)"
        )
        self.chk_delineate_chainage_pts.setChecked(True)

        self.keep = QCheckBox("Keep earlier results")
        self.keep.setChecked(_bool("keep", False))

        for w in (
            self.simplify,
            self.beautify,
            self.rivers,
            self.reverse_drainage,
            self.lfp,
            self.main_only,
            self.profile,
        ):
            grid.addWidget(w)
        grid.addLayout(dem_row)
        grid.addLayout(delineate_chain_row)
        grid.addWidget(self.chk_delineate_chainage_pts)
        grid.addWidget(self.keep)
        lay.addWidget(self.opts_box)

        # -----------------------------------------------------------
        # Collapsible Section 2: 🎨 Symbology & Style
        # -----------------------------------------------------------
        self.style_box = QgsCollapsibleGroupBox("🎨 Symbology & Layer Style")
        self.style_box.setCollapsed(True)
        sg = QGridLayout(self.style_box)
        sg.setSpacing(4)
        d = styles.DEFAULT

        # Smart Color Theme Preset Dropdown (space-saving single selector)
        sg.addWidget(QLabel("Color Theme:"), 0, 0)
        self.theme_combo = QComboBox()
        self.theme_combo.addItem(
            "Classic Hydrology (Green 18% / Cyan / Blue)", "classic"
        )
        self.theme_combo.addItem(
            "Hydro Blue (Soft Blue 18% / Cyan / Navy)", "hydro_blue"
        )
        self.theme_combo.addItem(
            "Emerald & Turquoise (Emerald 18% / Mint / Blue)", "emerald"
        )
        self.theme_combo.addItem(
            "High-Contrast Satellite (Neon Green 18% / Cyan / Blue)",
            "satellite",
        )
        self.theme_combo.currentIndexChanged.connect(
            self._on_theme_preset_changed
        )
        sg.addWidget(self.theme_combo, 0, 1, 1, 2)

        # Drainage line width (default: 0.8) & color
        sg.addWidget(QLabel("Drainage Line:"), 1, 0)
        self.spin_drainage_w = QgsDoubleSpinBox()
        self.spin_drainage_w.setRange(0.1, 10.0)
        self.spin_drainage_w.setSingleStep(0.1)
        self.spin_drainage_w.setValue(
            _float("drainage_width", d["drainage_width"])
        )
        self.spin_drainage_w.setSuffix(" mm")
        self.btn_drainage_c = QgsColorButton()
        self.btn_drainage_c.setColor(
            _color("drainage_color", d["drainage_color"])
        )
        self.btn_drainage_c.setColorDialogTitle("Select Drainage Line Colour")
        sg.addWidget(self.spin_drainage_w, 1, 1)
        sg.addWidget(self.btn_drainage_c, 1, 2)

        # Longest flow path width (default: 1.0) & color
        sg.addWidget(QLabel("Longest Flow Path:"), 2, 0)
        self.spin_lfp_w = QgsDoubleSpinBox()
        self.spin_lfp_w.setRange(0.1, 10.0)
        self.spin_lfp_w.setSingleStep(0.1)
        self.spin_lfp_w.setValue(_float("lfp_width", d["lfp_width"]))
        self.spin_lfp_w.setSuffix(" mm")
        self.btn_lfp_c = QgsColorButton()
        self.btn_lfp_c.setColor(_color("lfp_color", d["lfp_color"]))
        self.btn_lfp_c.setColorDialogTitle("Select Longest Flow Path Colour")
        sg.addWidget(self.spin_lfp_w, 2, 1)
        sg.addWidget(self.btn_lfp_c, 2, 2)

        # Catchment fill color & opacity (default: 18%)
        sg.addWidget(QLabel("Catchment Fill:"), 3, 0)
        self.spin_catchment_op = QgsSpinBox()
        self.spin_catchment_op.setRange(0, 100)
        self.spin_catchment_op.setSingleStep(5)
        init_op = QgsSettings().value(
            S + "catchment_opacity", d["catchment_opacity"]
        )
        try:
            init_op = int(init_op)
            if init_op == 40:
                init_op = 18
        except Exception:
            init_op = 18
        self.spin_catchment_op.setValue(init_op)
        self.spin_catchment_op.setSuffix(" %")
        self.btn_catchment_c = QgsColorButton()
        self.btn_catchment_c.setColor(
            _color("catchment_color", d["catchment_color"])
        )
        self.btn_catchment_c.setColorDialogTitle(
            "Select Catchment Fill Colour"
        )
        sg.addWidget(self.spin_catchment_op, 3, 1)
        sg.addWidget(self.btn_catchment_c, 3, 2)

        # Catchment outline width & color
        sg.addWidget(QLabel("Catchment Outline:"), 4, 0)
        self.spin_outline_w = QgsDoubleSpinBox()
        self.spin_outline_w.setRange(0.1, 5.0)
        self.spin_outline_w.setSingleStep(0.1)
        self.spin_outline_w.setValue(
            _float("outline_width", d["outline_width"])
        )
        self.spin_outline_w.setSuffix(" mm")
        self.btn_outline_c = QgsColorButton()
        self.btn_outline_c.setColor(
            _color("outline_color", d["outline_color"])
        )
        self.btn_outline_c.setColorDialogTitle(
            "Select Catchment Outline Colour"
        )
        sg.addWidget(self.spin_outline_w, 4, 1)
        sg.addWidget(self.btn_outline_c, 4, 2)

        # Label Area
        self.chk_label_area = QCheckBox("Label catchment area on polygon")
        self.chk_label_area.setChecked(_bool("label_area", d["label_area"]))
        sg.addWidget(self.chk_label_area, 5, 0, 1, 3)

        # Style Apply & Reset Buttons
        style_btns = QHBoxLayout()
        self.apply_style_btn = QPushButton("Apply to Active Layers")
        self.apply_style_btn.setToolTip(
            "Instantly update active layer symbology and layer tree legend"
        )
        self.apply_style_btn.clicked.connect(self.apply_current_styles)
        self.reset_style_btn = QPushButton("Reset Defaults")
        self.reset_style_btn.setToolTip(
            "Reset to defaults (Catchment 18% fill, Drainage 0.8 mm, LFP 1.0 "
            "mm)"
        )
        self.reset_style_btn.clicked.connect(self.reset_default_styles)
        style_btns.addWidget(self.apply_style_btn)
        style_btns.addWidget(self.reset_style_btn)
        sg.addLayout(style_btns, 6, 0, 1, 3)

        lay.addWidget(self.style_box)

        # -----------------------------------------------------------
        # Bottom Bar: Downloads & Actions
        # -----------------------------------------------------------
        dl_row = QHBoxLayout()
        dl_row.setSpacing(4)
        self.save_btn = QToolButton()
        self.save_btn.setText("Save Results")
        self.save_btn.setIcon(icon("download"))
        self.save_btn.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self.save_btn.setPopupMode(
            QToolButton.ToolButtonPopupMode.InstantPopup
        )
        save_menu = QMenu(self)
        for fmt in results.FORMATS:
            save_menu.addAction(fmt).triggered.connect(
                lambda _=False, f=fmt: self.save_results(f)
            )
        self.save_btn.setMenu(save_menu)

        self.delete_btn = QPushButton(icon("delete"), "Delete")
        self.delete_btn.setObjectName("GWTDelete")
        self.delete_btn.setToolTip("Remove current result layers")
        self.delete_btn.clicked.connect(self.delete_results)

        more = QToolButton()
        more.setText("More ▾")
        more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        mm = QMenu(self)
        mm.addAction("Copy API link").triggered.connect(self.copy_link)
        mm.addAction("Delete all results").triggered.connect(self.delete_all)
        mm.addAction("Show elevation profile").triggered.connect(
            self.show_profile
        )
        mm.addSeparator()
        mm.addAction("Open Global Watersheds Web App").triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl(WEB_APP))
        )
        mm.addAction("Help and limitations").triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl(HELP_PAGE))
        )
        mm.addAction("How to cite").triggered.connect(self.show_citation)
        mm.addAction("Support the free service").triggered.connect(
            lambda: QDesktopServices.openUrl(QUrl(SUPPORT))
        )
        more.setMenu(mm)

        dl_row.addWidget(self.save_btn)
        dl_row.addWidget(self.delete_btn)
        dl_row.addWidget(more)
        lay.addLayout(dl_row)

        credit = QLabel(
            "Data: <a href='%s'>Global Watersheds</a> (MERIT-Hydro). "
            "Cite: Matthew Heberger (2022)." % WEB_APP
        )
        credit.setWordWrap(True)
        credit.setOpenExternalLinks(True)
        credit.setStyleSheet("color: palette(mid); font-size: 8pt;")
        lay.addWidget(credit)
        lay.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        scroll.setWidget(inner)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        self.setStyleSheet(
            "#GWTDelete { color: #b3261e; border: 1px solid #e46962;"
            " border-radius: 4px; padding: 4px 8px; background:"
            " rgba(220, 53, 69, 0.08); }"
        )
        self._mode_changed()
        self._update_buttons()

    # --------------------------------------------------------------- Omnibox
    # Search Logic

    def on_search_text_changed(self, text):
        text = text.strip()
        if not text:
            self.search_results_list.clear()
            self.search_results_list.setVisible(False)
            return
        # Debounce auto-search suggestions by 350ms
        self.search_timer.start(350)

    def execute_search(self):
        self.search_timer.stop()
        self.trigger_search()

    def trigger_search(self):
        query = self.search_input.text().strip()
        if not query or len(query) < 2:
            return

        center_ll = self._to_wgs84_quiet(self.canvas.center())

        # Fast offline coordinates check
        coords = parse_query_as_coordinates(query, center_ll)
        if coords:
            self.populate_search_results(coords)
            return

        # Background geocoding task (coordinates + local vector layers + online
        # geocoding)
        if self._search_task is not None:
            self._search_task.cancel()
            self._search_task = None

        self._search_task = GeocodeTask(
            query, center_ll, self.on_search_results_ready
        )
        QgsApplication.taskManager().addTask(self._search_task)

    def on_search_results_ready(self, results_list):
        self.populate_search_results(results_list)

    def populate_search_results(self, results_list):
        self.search_results_list.clear()
        if not results_list:
            self.search_results_list.setVisible(False)
            return

        for res in results_list[:6]:
            item = QListWidgetItem(res.display_text())
            item.setData(Qt.ItemDataRole.UserRole, res)
            self.search_results_list.addItem(item)

        self.search_results_list.setVisible(True)
        h = min(160, self.search_results_list.count() * 28 + 6)
        self.search_results_list.setFixedHeight(h)

    def on_search_result_selected(self, item):
        res = item.data(Qt.ItemDataRole.UserRole)
        if not res:
            return
        self.search_results_list.setVisible(False)
        self.fly_to_location(res.lat, res.lon, res.title)

    def fly_to_location(self, lat, lon, title=""):
        self.selected_point = (lat, lon)
        src_crs = QgsCoordinateReferenceSystem("EPSG:4326")
        dst_crs = self.canvas.mapSettings().destinationCrs()
        pt_wgs = QgsPointXY(lon, lat)
        pt_canvas = pt_wgs
        if dst_crs != src_crs:
            try:
                xform = QgsCoordinateTransform(
                    src_crs, dst_crs, QgsProject.instance()
                )
                pt_canvas = xform.transform(pt_wgs)
            except Exception:
                _LOG.debug("Ignored failure in: step", exc_info=True)

        self.canvas.setCenter(pt_canvas)
        if self.canvas.scale() > 100000:
            self.canvas.zoomScale(50000)
        self.canvas.refresh()

        self.show_map_marker(pt_canvas)
        self.locate_label.setText(
            "📍 %s (%.4f, %.4f)" % (title[:22], lat, lon)
        )
        self.locate_banner.setVisible(True)
        self.show_status(
            "Located %s at %.5f, %.5f" % (title, lat, lon), "info"
        )

    def run_at_selected_location(self):
        if self.selected_point:
            self.run_at(self.selected_point[0], self.selected_point[1])
            self.locate_banner.setVisible(False)

    def show_map_marker(self, pt_canvas):
        self.clear_map_marker()
        try:
            self._marker = QgsVertexMarker(self.canvas)
            self._marker.setCenter(pt_canvas)
            self._marker.setColor(QColor("#d7191c"))
            self._marker.setFillColor(QColor(255, 255, 255, 210))
            self._marker.setIconSize(13)
            self._marker.setIconType(QgsVertexMarker.IconType.ICON_DOUBLE_TRIANGLE)
            self._marker.setPenWidth(2)
        except Exception:
            self._marker = None

    def clear_map_marker(self):
        if self._marker is not None:
            try:
                self.canvas.scene().removeItem(self._marker)
            except Exception:
                _LOG.debug(
                    "Ignored failure in: "
                    "self.canvas.scene().removeItem(self._marker)",
                    exc_info=True,
                )
            self._marker = None

    # --------------------------------------------------------------- State &
    # Options

    def _on_pick_toggled(self, checked):
        if checked:
            self.pick.setText("📍 Click river on map (active)")
        else:
            self.pick.setText("📍 Pick Outlet on Map")
        self.tool_toggler(checked)

    def current_styles(self):
        return {
            "drainage_width": self.spin_drainage_w.value(),
            "drainage_color": self.btn_drainage_c.color().name(),
            "lfp_width": self.spin_lfp_w.value(),
            "lfp_color": self.btn_lfp_c.color().name(),
            "catchment_color": self.btn_catchment_c.color().name(),
            "catchment_opacity": self.spin_catchment_op.value(),
            "outline_color": self.btn_outline_c.color().name(),
            "outline_width": self.spin_outline_w.value(),
            "label_area": self.chk_label_area.isChecked(),
            "flowpath_width": self.spin_lfp_w.value(),
            "flowpath_color": self.btn_lfp_c.color().name(),
        }

    def options(self):
        opts = {
            "precision": "high" if self.high.isChecked() else "low",
            "simplify": self.simplify.isChecked(),
            "beautify": self.beautify.isChecked(),
            "rivers": self.rivers.isChecked(),
            "reverse_drainage": self.reverse_drainage.isChecked(),
            "main_only": self.main_only.isChecked(),
            "profile": self.profile.isChecked(),
            "keep": self.keep.isChecked(),
            "lfp": self.lfp.isChecked(),
        }
        opts.update(self.current_styles())
        dem_data = self.dem.currentData() if hasattr(self, "dem") else None
        opts["dem_option"] = dem_data
        opts["dem_layer"] = (
            dem_data.get("layer")
            if isinstance(dem_data, dict) and dem_data.get("type") == "layer"
            else None
        )
        unit_mult = (
            1000.0
            if hasattr(self, "delineate_chainage_unit")
            and self.delineate_chainage_unit.currentIndex() == 1
            else 1.0
        )
        interval_val = (
            self.delineate_chainage_spin.value()
            if hasattr(self, "delineate_chainage_spin")
            else 500.0
        )
        opts["chainage_interval_m"] = interval_val * unit_mult
        opts["create_chainage_pts"] = (
            self.chk_delineate_chainage_pts.isChecked()
            if hasattr(self, "chk_delineate_chainage_pts")
            else True
        )
        s = QgsSettings()
        for key, value in opts.items():
            if key not in ("dem_layer", "dem_option"):
                s.setValue(S + key, value)
        opts["timeout_s"] = int(
            s.value(S + "timeout_s", api.DEFAULT_TIMEOUT_S)
        )
        return opts

    def populate_dem_combo(self):
        try:
            current = (
                self.dem.currentData()
                if hasattr(self, "dem") and self.dem is not None
                else None
            )
            self.dem.blockSignals(True)
            self.dem.clear()

            # Cloud DEMs
            self.dem.addItem(
                "🌐 Copernicus Global DSM 90m (Cloud - Default)",
                {
                    "type": "cloud",
                    "model": "copernicus_90m",
                    "name": "Copernicus Global DSM 90m (Cloud)",
                },
            )
            self.dem.addItem(
                "🌐 Copernicus Global DSM 30m (Cloud - High-Res 30m)",
                {
                    "type": "cloud",
                    "model": "copernicus_30m",
                    "name": "Copernicus Global DSM 30m (Cloud)",
                },
            )
            self.dem.addItem(
                "🌐 SRTM 30m (Cloud - NASA 1 arc-second)",
                {
                    "type": "cloud",
                    "model": "srtm_30m",
                    "name": "SRTM 30m (Cloud)",
                },
            )
            self.dem.addItem(
                "🌐 SRTM 90m (Cloud - NASA 3 arc-second)",
                {
                    "type": "cloud",
                    "model": "srtm_90m",
                    "name": "SRTM 90m (Cloud)",
                },
            )
            self.dem.addItem(
                "🌐 ALOS World 3D 30m (Cloud - JAXA)",
                {
                    "type": "cloud",
                    "model": "alos_30m",
                    "name": "ALOS World 3D 30m (Cloud)",
                },
            )
            self.dem.addItem(
                "🌐 NASADEM Global 30m (Cloud)",
                {
                    "type": "cloud",
                    "model": "nasadem_30m",
                    "name": "NASADEM Global 30m (Cloud)",
                },
            )

            # Local QGIS Raster Layers
            proj = QgsProject.instance()
            raster_layers = [
                lyr
                for lyr in proj.mapLayers().values()
                if hasattr(lyr, "type")
                and lyr.type() == QgsMapLayerType.RasterLayer
            ]
            if raster_layers:
                self.dem.insertSeparator(self.dem.count())
                for lyr in raster_layers:
                    self.dem.addItem(
                        "📁 [Layer] " + lyr.name(),
                        {"type": "layer", "layer": lyr, "name": lyr.name()},
                    )

            # None option
            self.dem.insertSeparator(self.dem.count())
            self.dem.addItem(
                "✖ None (Skip slope & do not create slope fields)",
                {"type": "none", "name": "None"},
            )

            # Restore selection
            restored = False
            if current and isinstance(current, dict):
                for i in range(self.dem.count()):
                    d = self.dem.itemData(i)
                    if (
                        d
                        and isinstance(d, dict)
                        and d.get("name") == current.get("name")
                    ):
                        self.dem.setCurrentIndex(i)
                        restored = True
                        break
            if not restored:
                self.dem.setCurrentIndex(0)
            self.dem.blockSignals(False)

            if hasattr(self, "slope_dem") and self.slope_dem is not None:
                self.slope_dem.blockSignals(True)
                self.slope_dem.clear()
                for i in range(self.dem.count()):
                    d = self.dem.itemData(i)
                    txt = self.dem.itemText(i)
                    if d and isinstance(d, dict) and d.get("type") != "none":
                        self.slope_dem.addItem(txt, d)
                self.slope_dem.setCurrentIndex(0)
                self.slope_dem.blockSignals(False)
                try:
                    self.slope_dem.currentIndexChanged.disconnect(
                        self._on_slope_dem_changed
                    )
                except (TypeError, RuntimeError):
                    pass  # was not connected
                self.slope_dem.currentIndexChanged.connect(
                    self._on_slope_dem_changed
                )

            if hasattr(self, "basin_dem") and self.basin_dem is not None:
                self.basin_dem.blockSignals(True)
                self.basin_dem.clear()
                for i in range(self.dem.count()):
                    d = self.dem.itemData(i)
                    txt = self.dem.itemText(i)
                    if d and isinstance(d, dict) and d.get("type") != "none":
                        self.basin_dem.addItem(txt, d)
                self.basin_dem.setCurrentIndex(0)
                self.basin_dem.blockSignals(False)
        except Exception:
            try:
                self.dem.blockSignals(False)
            except Exception:
                _LOG.debug(
                    "Ignored failure in: self.dem.blockSignals(False)",
                    exc_info=True,
                )

    def _on_slope_dem_changed(self, index):
        if not hasattr(self, "slope_dem") or not hasattr(self, "dem"):
            return
        d = self.slope_dem.currentData()
        if d and isinstance(d, dict):
            for i in range(self.dem.count()):
                d2 = self.dem.itemData(i)
                if (
                    d2
                    and isinstance(d2, dict)
                    and d2.get("name") == d.get("name")
                ):
                    self.dem.blockSignals(True)
                    self.dem.setCurrentIndex(i)
                    self.dem.blockSignals(False)
                    break

    def _auto_detect_dem(self):
        self.populate_dem_combo()

    def _on_theme_preset_changed(self, index):
        themes = [
            {
                "drainage_c": "#00dfff",
                "drainage_w": 0.8,
                "lfp_c": "#000df6",
                "lfp_w": 1.0,
                "catchment_c": "#0fff00",
                "op": 18,
                "outline_c": "#ffffff",
                "outline_w": 0.8,
            },
            {
                "drainage_c": "#00e5ff",
                "drainage_w": 0.8,
                "lfp_c": "#0d47a1",
                "lfp_w": 1.0,
                "catchment_c": "#42a5f5",
                "op": 18,
                "outline_c": "#ffffff",
                "outline_w": 0.8,
            },
            {
                "drainage_c": "#1abc9c",
                "drainage_w": 0.8,
                "lfp_c": "#2980b9",
                "lfp_w": 1.0,
                "catchment_c": "#2ecc71",
                "op": 18,
                "outline_c": "#ffffff",
                "outline_w": 0.8,
            },
            {
                "drainage_c": "#00ffff",
                "drainage_w": 0.8,
                "lfp_c": "#0022ff",
                "lfp_w": 1.2,
                "catchment_c": "#00ff66",
                "op": 18,
                "outline_c": "#ffffff",
                "outline_w": 1.0,
            },
        ]
        if 0 <= index < len(themes):
            t = themes[index]
            self.spin_drainage_w.setValue(t["drainage_w"])
            self.btn_drainage_c.setColor(QColor(t["drainage_c"]))
            self.spin_lfp_w.setValue(t["lfp_w"])
            self.btn_lfp_c.setColor(QColor(t["lfp_c"]))
            self.btn_catchment_c.setColor(QColor(t["catchment_c"]))
            self.spin_catchment_op.setValue(t["op"])
            self.spin_outline_w.setValue(t["outline_w"])
            self.btn_outline_c.setColor(QColor(t["outline_c"]))

    def apply_current_styles(self):
        style = self.current_styles()
        run = self.controller.last
        if run and run.layers:
            if (
                "watershed" in run.layers
                and run.layers["watershed"] is not None
            ):
                styles.style_catchment(run.layers["watershed"], style)
            if "rivers" in run.layers and run.layers["rivers"] is not None:
                styles.style_drainage(run.layers["rivers"], style)
            if "lfp" in run.layers and run.layers["lfp"] is not None:
                styles.style_lfp(run.layers["lfp"], style)
            if "flowpath" in run.layers and run.layers["flowpath"] is not None:
                styles.style_flowpath(run.layers["flowpath"], style)
            if "points" in run.layers and run.layers["points"] is not None:
                results.style_points(run.layers["points"])
            self.canvas.refresh()
            self.show_status(
                "Symbology applied to active layers & TOC legend refreshed.",
                "ok",
            )
        else:
            self.show_status("No active watershed layers to update.", "info")

    def reset_default_styles(self):
        d = styles.DEFAULT
        if hasattr(self, "theme_combo"):
            self.theme_combo.blockSignals(True)
            self.theme_combo.setCurrentIndex(0)
            self.theme_combo.blockSignals(False)
        self.spin_drainage_w.setValue(d["drainage_width"])
        self.btn_drainage_c.setColor(QColor(d["drainage_color"]))
        self.spin_lfp_w.setValue(d["lfp_width"])
        self.btn_lfp_c.setColor(QColor(d["lfp_color"]))
        self.btn_catchment_c.setColor(QColor(d["catchment_color"]))
        self.spin_catchment_op.setValue(d["catchment_opacity"])
        self.spin_outline_w.setValue(d["outline_width"])
        self.btn_outline_c.setColor(QColor(d["outline_color"]))
        self.chk_label_area.setChecked(d["label_area"])
        self.show_status(
            "Restored defaults: Catchment fill 18%, Drainage 0.8 mm, Flow "
            "path 1.0 mm.",
            "info",
        )

    def current_mode(self):
        return self.mode.currentData()

    def set_mode(self, mode):
        for idx in range(self.mode.count()):
            if self.mode.itemData(idx) == mode:
                self.mode.setCurrentIndex(idx)
                break

    def _mode_changed(self, *args):
        m = self.current_mode()
        is_upstream = m == UPSTREAM
        is_slope_only = m == SLOPE_ONLY
        is_existing_basin = m == EXISTING_BASIN

        if is_slope_only:
            if hasattr(self, "delineate_box"):
                self.delineate_box.setVisible(False)
            if hasattr(self, "slope_box"):
                self.slope_box.setVisible(True)
            if hasattr(self, "basin_box"):
                self.basin_box.setVisible(False)
            if hasattr(self, "opts_box"):
                self.opts_box.setVisible(False)
            self.populate_line_layers()
        elif is_existing_basin:
            if hasattr(self, "delineate_box"):
                self.delineate_box.setVisible(False)
            if hasattr(self, "slope_box"):
                self.slope_box.setVisible(False)
            if hasattr(self, "basin_box"):
                self.basin_box.setVisible(True)
            if hasattr(self, "opts_box"):
                self.opts_box.setVisible(False)
            self.populate_basin_layers()
        else:
            if hasattr(self, "delineate_box"):
                self.delineate_box.setVisible(True)
            if hasattr(self, "slope_box"):
                self.slope_box.setVisible(False)
            if hasattr(self, "basin_box"):
                self.basin_box.setVisible(False)
            if hasattr(self, "opts_box"):
                self.opts_box.setVisible(True)
            for w in (
                self.rivers,
                self.reverse_drainage,
                self.main_only,
                self.lfp,
            ):
                w.setEnabled(is_upstream)

        self.profile.setEnabled(True)
        self.dem.setEnabled(True)
        self.profile_btn.setVisible(True)

    def populate_basin_layers(self):
        if not hasattr(self, "basin_catchment_combo") or not hasattr(
            self, "basin_drainage_combo"
        ):
            return
        proj = results.QgsProject.instance()

        curr_cat = self.basin_catchment_combo.currentData()
        self.basin_catchment_combo.blockSignals(True)
        self.basin_catchment_combo.clear()
        poly_layers = [
            lyr
            for lyr in proj.mapLayers().values()
            if hasattr(lyr, "geometryType")
            and lyr.geometryType() == QgsWkbTypes.GeometryType.PolygonGeometry
            and lyr.isValid()
        ]
        if not poly_layers:
            self.basin_catchment_combo.addItem(
                "No polygon layers in project", None
            )
        else:
            sel_i = 0
            for i, lyr in enumerate(poly_layers):
                cnt = lyr.featureCount()
                txt = "%s (%d feature%s)" % (
                    lyr.name(),
                    cnt,
                    "s" if cnt != 1 else "",
                )
                self.basin_catchment_combo.addItem(txt, lyr.id())
                if lyr.id() == curr_cat:
                    sel_i = i
            self.basin_catchment_combo.setCurrentIndex(sel_i)
        self.basin_catchment_combo.blockSignals(False)

        curr_dr = self.basin_drainage_combo.currentData()
        self.basin_drainage_combo.blockSignals(True)
        self.basin_drainage_combo.clear()
        line_layers = [
            lyr
            for lyr in proj.mapLayers().values()
            if hasattr(lyr, "geometryType")
            and lyr.geometryType() == QgsWkbTypes.GeometryType.LineGeometry
            and lyr.isValid()
        ]
        if not line_layers:
            self.basin_drainage_combo.addItem(
                "No line layers in project", None
            )
        else:
            sel_j = 0
            for j, lyr in enumerate(line_layers):
                cnt = lyr.featureCount()
                txt = "%s (%d feature%s)" % (
                    lyr.name(),
                    cnt,
                    "s" if cnt != 1 else "",
                )
                self.basin_drainage_combo.addItem(txt, lyr.id())
                if lyr.id() == curr_dr:
                    sel_j = j
            self.basin_drainage_combo.setCurrentIndex(sel_j)
        self.basin_drainage_combo.blockSignals(False)

        has_both = bool(poly_layers and line_layers)
        if hasattr(self, "btn_extract_basin"):
            self.btn_extract_basin.setEnabled(has_both)

        self.populate_basin_cat_fields()
        self.populate_basin_dr_fields()

    def populate_basin_cat_fields(self):
        if not hasattr(self, "basin_cat_id_field_combo") or not hasattr(
            self, "basin_catchment_combo"
        ):
            return
        cat_id = self.basin_catchment_combo.currentData()
        self.basin_cat_id_field_combo.blockSignals(True)
        self.basin_cat_id_field_combo.clear()
        if not cat_id:
            self.basin_cat_id_field_combo.blockSignals(False)
            self.populate_basin_cat_values()
            return
        cat_layer = results.QgsProject.instance().mapLayer(cat_id)
        if cat_layer and cat_layer.isValid():
            fields = [f.name() for f in cat_layer.fields()]
            sel_idx = 0
            for i, f_name in enumerate(fields):
                self.basin_cat_id_field_combo.addItem(f_name, f_name)
                if f_name.lower() in (
                    "cat_id",
                    "catchment_id",
                    "subcat_id",
                    "id",
                    "sub_id",
                    "basin_id",
                    "gridcode",
                ):
                    sel_idx = i
            if fields:
                self.basin_cat_id_field_combo.setCurrentIndex(sel_idx)
        self.basin_cat_id_field_combo.blockSignals(False)
        self.populate_basin_cat_values()

    def populate_basin_dr_fields(self):
        if not hasattr(self, "basin_dr_id_field_combo") or not hasattr(
            self, "basin_drainage_combo"
        ):
            return
        dr_id = self.basin_drainage_combo.currentData()
        self.basin_dr_id_field_combo.blockSignals(True)
        self.basin_dr_id_field_combo.clear()
        if not dr_id:
            self.basin_dr_id_field_combo.blockSignals(False)
            return
        dr_layer = results.QgsProject.instance().mapLayer(dr_id)
        if dr_layer and dr_layer.isValid():
            fields = [f.name() for f in dr_layer.fields()]
            sel_idx = 0
            cur_cat_fld = (
                self.basin_cat_id_field_combo.currentText()
                if hasattr(self, "basin_cat_id_field_combo")
                else ""
            )
            for i, f_name in enumerate(fields):
                self.basin_dr_id_field_combo.addItem(f_name, f_name)
                if cur_cat_fld and f_name.lower() == cur_cat_fld.lower():
                    sel_idx = i
                elif f_name.lower() in (
                    "cat_id",
                    "catchment_id",
                    "subcat_id",
                    "id",
                    "sub_id",
                    "basin_id",
                    "gridcode",
                ):
                    sel_idx = i
            if fields:
                self.basin_dr_id_field_combo.setCurrentIndex(sel_idx)
        self.basin_dr_id_field_combo.blockSignals(False)

    def populate_basin_cat_values(self):
        if not hasattr(self, "basin_cat_val_combo") or not hasattr(
            self, "basin_catchment_combo"
        ):
            return
        cat_id = self.basin_catchment_combo.currentData()
        field_name = (
            self.basin_cat_id_field_combo.currentText()
            if hasattr(self, "basin_cat_id_field_combo")
            else ""
        )
        self.basin_cat_val_combo.blockSignals(True)
        self.basin_cat_val_combo.clear()
        self.basin_cat_val_combo.addItem("[All Subcatchments]", "__ALL__")
        if cat_id and field_name:
            cat_layer = results.QgsProject.instance().mapLayer(cat_id)
            if (
                cat_layer
                and cat_layer.isValid()
                and field_name in [f.name() for f in cat_layer.fields()]
            ):
                vals = set()
                for feat in cat_layer.getFeatures():
                    v = feat[field_name]
                    if v is not None:
                        s_val = str(v).strip()
                        if s_val:
                            vals.add(s_val)

                def _sort_key(k):
                    try:
                        return (0, float(k))
                    except ValueError:
                        return (1, k)

                for val in sorted(list(vals), key=_sort_key):
                    self.basin_cat_val_combo.addItem(f"Catchment {val}", val)
        self.basin_cat_val_combo.blockSignals(False)

    def extract_basin_for_selected_layers(self):
        cat_id = self.basin_catchment_combo.currentData()
        dr_id = self.basin_drainage_combo.currentData()
        if not cat_id or not dr_id:
            self.show_status(
                "Please select both a Subcatchment polygon layer and a "
                "Drainage lines layer.",
                "error",
            )
            return
        proj = results.QgsProject.instance()
        cat_layer = proj.mapLayer(cat_id)
        dr_layer = proj.mapLayer(dr_id)
        if (
            cat_layer is None
            or not cat_layer.isValid()
            or dr_layer is None
            or not dr_layer.isValid()
        ):
            self.show_status("Selected layers are not valid.", "error")
            return

        dem_data = (
            self.basin_dem.currentData()
            if hasattr(self, "basin_dem")
            else None
        )
        if not dem_data or (
            isinstance(dem_data, dict) and dem_data.get("type") == "none"
        ):
            self.show_status(
                "Please select an Elevation DEM (Cloud DEM or Local DEM).",
                "warning",
            )
            return

        unit_mult = (
            1000.0
            if hasattr(self, "basin_chainage_unit")
            and self.basin_chainage_unit.currentIndex() == 1
            else 1.0
        )
        interval_val = (
            self.basin_chainage_spin.value()
            if hasattr(self, "basin_chainage_spin")
            else 500.0
        )
        interval_m = interval_val * unit_mult
        add_pts = (
            self.chk_basin_chainage_pts.isChecked()
            if hasattr(self, "chk_basin_chainage_pts")
            else True
        )

        target_cid = (
            self.basin_cat_val_combo.currentData()
            if hasattr(self, "basin_cat_val_combo")
            else None
        )
        cat_fld = (
            self.basin_cat_id_field_combo.currentText()
            if hasattr(self, "basin_cat_id_field_combo")
            else None
        )
        dr_fld = (
            self.basin_dr_id_field_combo.currentText()
            if hasattr(self, "basin_dr_id_field_combo")
            else None
        )

        ok = self.controller.extract_existing_basin_slopes(
            cat_layer,
            dr_layer,
            dem_data,
            interval_m=interval_m,
            add_chainage_layer=add_pts,
            target_cat_id=target_cid,
            cat_id_field=cat_fld,
            dr_id_field=dr_fld,
        )
        if (
            ok
            and hasattr(self, "chk_basin_open_profile")
            and self.chk_basin_open_profile.isChecked()
        ):
            self.show_profile()

    def populate_line_layers(self):
        try:
            if not hasattr(self, "flowpath_layer_combo"):
                return
            curr_id = self.flowpath_layer_combo.currentData()
            self.flowpath_layer_combo.blockSignals(True)
            self.flowpath_layer_combo.clear()
            proj = results.QgsProject.instance()
            line_layers = [
                lyr
                for lyr in proj.mapLayers().values()
                if hasattr(lyr, "geometryType")
                and lyr.geometryType() == QgsWkbTypes.GeometryType.LineGeometry
                and lyr.isValid()
            ]
            if not line_layers:
                self.flowpath_layer_combo.addItem(
                    "No line layers found in project", None
                )
                if hasattr(self, "btn_extract_slope"):
                    self.btn_extract_slope.setEnabled(False)
                self.flowpath_layer_combo.blockSignals(False)
                return

            if hasattr(self, "btn_extract_slope"):
                self.btn_extract_slope.setEnabled(True)
            sel_idx = 0
            for i, lyr in enumerate(line_layers):
                cnt = lyr.featureCount()
                txt = "%s (%d feature%s)" % (
                    lyr.name(),
                    cnt,
                    "s" if cnt != 1 else "",
                )
                self.flowpath_layer_combo.addItem(txt, lyr.id())
                if lyr.id() == curr_id:
                    sel_idx = i
            self.flowpath_layer_combo.setCurrentIndex(sel_idx)
            self.flowpath_layer_combo.blockSignals(False)
        except Exception:
            try:
                self.flowpath_layer_combo.blockSignals(False)
            except Exception:
                _LOG.debug(
                    "Ignored failure in: "
                    "self.flowpath_layer_combo.blockSignals(False)",
                    exc_info=True,
                )

    def _on_current_layer_changed(self, layer):
        if not hasattr(self, "flowpath_layer_combo") or layer is None:
            return
        if (
            hasattr(layer, "geometryType")
            and layer.geometryType() == QgsWkbTypes.GeometryType.LineGeometry
        ):
            for i in range(self.flowpath_layer_combo.count()):
                if self.flowpath_layer_combo.itemData(i) == layer.id():
                    self.flowpath_layer_combo.setCurrentIndex(i)
                    break

    def _select_line_on_canvas(self):
        lyr_id = self.flowpath_layer_combo.currentData()
        if not lyr_id:
            return
        layer = results.QgsProject.instance().mapLayer(lyr_id)
        if layer is not None:
            self.iface.setActiveLayer(layer)
            if hasattr(self.iface, "actionSelect"):
                self.iface.actionSelect().trigger()
            self.show_status(
                "Click on the flow path line in map canvas to select it.",
                "info",
            )

    def extract_slopes_for_selected_layer(self):
        lyr_id = self.flowpath_layer_combo.currentData()
        if not lyr_id:
            self.show_status(
                "Please select a line layer from the dropdown.", "error"
            )
            return
        layer = results.QgsProject.instance().mapLayer(lyr_id)
        if layer is None or not layer.isValid():
            self.show_status("Selected line layer is not valid.", "error")
            return
        dem_data = (
            self.slope_dem.currentData()
            if hasattr(self, "slope_dem")
            else (self.dem.currentData() if hasattr(self, "dem") else None)
        )
        if not dem_data or (
            isinstance(dem_data, dict) and dem_data.get("type") == "none"
        ):
            self.show_status(
                "Please select an Elevation DEM (Cloud DEM or Local DEM) to "
                "extract slopes.",
                "warning",
            )
            return
        unit_mult = (
            1000.0
            if hasattr(self, "slope_chainage_unit")
            and self.slope_chainage_unit.currentIndex() == 1
            else 1.0
        )
        interval_val = (
            self.slope_chainage_spin.value()
            if hasattr(self, "slope_chainage_spin")
            else 500.0
        )
        interval_m = interval_val * unit_mult
        add_pts = (
            self.chk_create_chainage_pts.isChecked()
            if hasattr(self, "chk_create_chainage_pts")
            else True
        )
        selected_only = (
            self.slope_features_selected.isChecked()
            if hasattr(self, "slope_features_selected")
            else False
        )
        area_km2 = (
            self.slope_area_spin.value()
            if hasattr(self, "slope_area_spin")
            and self.slope_area_spin.value() > 0
            else None
        )

        ok = self.controller.extract_flowpath_slopes(
            layer,
            dem_data,
            area_km2=area_km2,
            interval_m=interval_m,
            add_chainage_layer=add_pts,
            selected_only=selected_only,
        )
        if (
            ok
            and hasattr(self, "chk_open_profile")
            and self.chk_open_profile.isChecked()
        ):
            self.show_profile()

    def _update_buttons(self):
        has = self.controller.last is not None
        self.save_btn.setEnabled(has)
        self.delete_btn.setEnabled(has)
        self.zoom_btn.setEnabled(has)
        self.copy_rep_btn.setEnabled(has)

    def show_status(self, text, kind):
        colours = {
            "error": "#f8d7da",
            "ok": "#e8f5e9",
            "busy": "#e8f0fe",
            "info": "#eef2f5",
        }
        self.result.setText(
            ("✔ " if kind == "ok" else "⚠ " if kind == "error" else "") + text
        )
        self.result.setVisible(bool(text))
        self.result_frame.setVisible(bool(text))
        self.result_frame.setStyleSheet(
            "QFrame#ResultCard { background: %s; border: 1px solid "
            "palette(mid);"
            " border-radius: 6px; } QLabel { color: #202124; border: 0; }"
            % colours.get(kind, "#eef2f5")
        )
        self.cancel_btn.setVisible(kind == "busy")
        self._update_buttons()

    def _finished(self, run):
        self.clear_map_marker()
        self._update_buttons()
        self.show_results_card(run)
        if run.opts.get("profile"):
            self.show_profile()

    def show_results_card(self, run):
        if run is None:
            self.metrics_label.setVisible(False)
            return

        m = run.metrics or {}
        if run.mode == UPSTREAM:
            area_str = results.fmt_area(m.get("area_km2"))
            perim_str = results.fmt_km(m.get("perim_km"))
            lfp_str = (
                results.fmt_km(m.get("lfp_km")) if m.get("lfp_km") else "-"
            )
            river_str = (
                results.fmt_km(m.get("lfp_river_km"))
                if m.get("lfp_river_km")
                else "-"
            )
            ext_str = (
                results.fmt_km(m.get("lfp_ext_km"))
                if m.get("lfp_ext_km")
                else "-"
            )
            lc_str = results.fmt_km(m.get("lc_km")) if m.get("lc_km") else "-"
            reaches_count = m.get("reaches", 0)
            total_rivers_str = results.fmt_km(m.get("total_stream_km", 0))
            max_order = m.get("max_order", 0)
            dd_str = (
                ("%.2f km/km²" % m["drainage_density"])
                if m.get("drainage_density")
                else "-"
            )
            kc_str = (
                ("%.2f" % m["compactness"]) if m.get("compactness") else "-"
            )
            rf_str = (
                ("%.2f" % m["form_factor"]) if m.get("form_factor") else "-"
            )
            re_str = (
                ("%.2f (%s)" % (m["elong_ratio"], m.get("shape_desc", "")))
                if m.get("elong_ratio")
                else "-"
            )
            rc_str = ("%.2f" % m["circ_ratio"]) if m.get("circ_ratio") else "-"

            has_slope = m.get("nat_slope_mkm") is not None
            elev_str = (
                (
                    "%d m \u2192 %d m (Drop: %d m)"
                    % (m["elev_head_m"], m["elev_out_m"], m["elev_drop_m"])
                )
                if has_slope
                else "-"
            )
            nat_s_str = (
                (
                    "%.2f m/km (%.2f%%)"
                    % (m["nat_slope_mkm"], m["nat_slope_pct"])
                )
                if has_slope
                else "-"
            )
            eq_s_str = (
                ("%.2f m/km (%.2f%%)" % (m["eq_slope_mkm"], m["eq_slope_pct"]))
                if has_slope
                else "-"
            )
            cwc_s_str = (
                (
                    "%.3f m/km (%.3f%%)"
                    % (m["cwc_slope_mkm"], m["cwc_slope_pct"])
                )
                if has_slope and m.get("cwc_slope_mkm") is not None
                else "-"
            )
            ts_s_str = (
                ("%.2f m/km" % m.get("ts_slope_mkm", 0.0))
                if has_slope and m.get("ts_slope_mkm")
                else "-"
            )
            tc_kirpich = (
                (
                    "%.1f hr (%.0f min)"
                    % (
                        m["tc_kirpich_hr"],
                        m.get("tc_kirpich_min", m["tc_kirpich_hr"] * 60),
                    )
                )
                if has_slope and m.get("tc_kirpich_hr")
                else "-"
            )
            tc_bransby = (
                ("%.1f hr" % m["tc_bransby_hr"])
                if has_slope and m.get("tc_bransby_hr")
                else "-"
            )
            dem_str = m.get("dem_name") or "None"

            slope_rows = ""
            if has_slope:
                slope_rows = """
              <tr>
                <td style="color:#d84315;">Elev Head \u2192 Outlet:</td>
                <td style="text-align:right;">{elev}</td>
              </tr>
              <tr style="background:#e8f5e9;">
                <td style="color:#00695c; padding:2px 4px;"><b>CWC Eq. Slope
                  (Table A-1):</b></td>
                <td style="text-align:right; color:#00695c; font-weight:bold;
                  padding:2px 4px;">{cwc_s}</td>
              </tr>
              <tr>
                <td style="color:#e65100;"><b>Natural Slope
                  (S<sub>nat</sub>):</b></td>
                <td style="text-align:right;"><b>{nat_s}</b></td>
              </tr>
              <tr>
                <td style="color:#e65100;"><b>10-85% Eq. Slope
                  (S<sub>eq</sub>):</b></td>
                <td style="text-align:right;"><b
                  style="color:#b23c00;">{eq_s}</b></td>
              </tr>
              <tr>
                <td style="color:#555;">Taylor-Schwarz Slope:</td>
                <td style="text-align:right;">{ts_s}</td>
              </tr>
              <tr>
                <td style="color:#00695c;"><b>Time of Conc. (Kirpich
                  T<sub>c</sub>):</b></td>
                <td style="text-align:right;"><b>{tc_k}</b></td>
              </tr>
              <tr>
                <td style="color:#555;">Time of Conc. (Bransby
                  T<sub>c</sub>):</td>
                <td style="text-align:right;">{tc_b}</td>
              </tr>
              <tr>
                <td style="color:#666; font-size:8pt;">Elevation Source
                  (DEM):</td>
                <td style="text-align:right; font-size:8pt;
                  color:#666;">{dem}</td>
              </tr>
                """.format(
                    elev=elev_str,
                    cwc_s=cwc_s_str,
                    nat_s=nat_s_str,
                    eq_s=eq_s_str,
                    ts_s=ts_s_str,
                    tc_k=tc_kirpich,
                    tc_b=tc_bransby,
                    dem=dem_str,
                )

            ai_box = ""
            if m.get("flood_regime"):
                badge_bg = (
                    "#2e7d32"
                    if "Low" in m["flood_regime"]
                    else (
                        "#e65100" if "High" in m["flood_regime"] else "#1976d2"
                    )
                )
                ai_box = """
                <div style="margin-top:6px; padding:6px; background:#f4f6f8;
                  border:1px solid #cfd8dc; border-radius:4px;
                  font-size:8.5pt;">
                  <b>AI Flood / Runoff Regime:</b>
                  <span style="background:{bg}; color:white; padding:1px 5px;
                    border-radius:3px; font-weight:bold;
                    font-size:8pt;">{regime}</span>
                  <div style="margin-top:3px; color:#37474f; font-size:8pt;
                    line-height:1.25;">{insight}</div>
                </div>
                """.format(
                    bg=badge_bg,
                    regime=m["flood_regime"],
                    insight=m.get("ai_insight", ""),
                )
            elif not has_slope:
                ai_box = """
                <div style="margin-top:6px; padding:5px 8px;
                  background:#fff8e1; border:1px solid #ffe082;
                  border-radius:4px; font-size:8pt; color:#6d4c41;">
                  💡 <b>DEM Slope & Elevation:</b> Select an Elevation DEM in
                    Options (instant Cloud DEM or custom local raster) to
                    calculate Natural Slope, 10-85% Equivalent Slope, and Time
                    of Concentration (Tc).
                </div>
                """

            html = """
            <table style="width:100%; border-collapse:collapse;
              margin-top:4px; font-size:9pt;">
              <tr>
                <td style="color:#2e7d32;"><b>Catchment Area:</b></td>
                <td style="text-align:right;"><b>{area}</b></td>
              </tr>
              <tr>
                <td style="color:#555;">Perimeter:</td>
                <td style="text-align:right;">{perim}</td>
              </tr>
              <tr>
                <td style="color:#0d47a1;"><b>Longest Flow Path:</b></td>
                <td style="text-align:right;"><b>{lfp}</b></td>
              </tr>
              <tr>
                <td style="color:#666; font-size:8pt;">└ Stream / Divide
                  Ext:</td>
                <td style="text-align:right; font-size:8pt;">{river} /
                  {ext}</td>
              </tr>
              {slope_rows}
              <tr>
                <td style="color:#555;">Centroidal Length (L<sub>c</sub>):</td>
                <td style="text-align:right;">{lc}</td>
              </tr>
              <tr>
                <td style="color:#555;">Drainage Reaches:</td>
                <td style="text-align:right;">{reaches} ({total_rivers})</td>
              </tr>
              <tr>
                <td style="color:#555;">Max Strahler Order:</td>
                <td style="text-align:right;">Order {order}</td>
              </tr>
              <tr>
                <td style="color:#555;">Drainage Density (D<sub>d</sub>):</td>
                <td style="text-align:right;">{dd}</td>
              </tr>
              <tr>
                <td style="color:#555;">Compactness Ratio (K<sub>c</sub>):</td>
                <td style="text-align:right;">{kc}</td>
              </tr>
              <tr>
                <td style="color:#555;">Form Factor (R<sub>f</sub>):</td>
                <td style="text-align:right;">{rf}</td>
              </tr>
              <tr>
                <td style="color:#555;">Elongation Ratio (R<sub>e</sub>):</td>
                <td style="text-align:right;">{re}</td>
              </tr>
              <tr>
                <td style="color:#555;">Circularity Ratio (R<sub>c</sub>):</td>
                <td style="text-align:right;">{rc}</td>
              </tr>
            </table>
            {ai_box}
            """.format(
                area=area_str,
                perim=perim_str,
                lfp=lfp_str,
                river=river_str,
                ext=ext_str,
                slope_rows=slope_rows,
                lc=lc_str,
                reaches=reaches_count,
                total_rivers=total_rivers_str,
                order=max_order,
                dd=dd_str,
                kc=kc_str,
                rf=rf_str,
                re=re_str,
                rc=rc_str,
                ai_box=ai_box,
            )
            self.metrics_label.setText(html)
            self.metrics_label.setVisible(True)
            self.profile_btn.setVisible(True)
            self.profile_btn.setText(
                "📈 LFP Profile" if has_slope else "📈 Profile"
            )
        elif run.mode == SLOPE_ONLY:
            lyr_name = m.get("layer_name") or "Flow Path"
            cnt = m.get("processed_count", 1)
            len_str = (
                ("%.3f km" % m["length_km"]) if m.get("length_km") else "-"
            )
            elev_str = (
                (
                    "%d m \u2192 %d m (Drop: %d m)"
                    % (m["elev_head_m"], m["elev_out_m"], m["elev_drop_m"])
                )
                if m.get("elev_head_m") is not None
                else "-"
            )
            cwc_s_str = (
                (
                    "%.3f m/km (%.3f%%)"
                    % (m["cwc_slope_mkm"], m["cwc_slope_pct"])
                )
                if m.get("cwc_slope_mkm") is not None
                else "-"
            )
            eq_s_str = (
                ("%.2f m/km (%.2f%%)" % (m["eq_slope_mkm"], m["eq_slope_pct"]))
                if m.get("eq_slope_mkm") is not None
                else "-"
            )
            nat_s_str = (
                (
                    "%.2f m/km (%.2f%%)"
                    % (m["nat_slope_mkm"], m["nat_slope_pct"])
                )
                if m.get("nat_slope_mkm") is not None
                else "-"
            )
            ts_s_str = (
                ("%.2f m/km" % m.get("ts_slope_mkm", 0.0))
                if m.get("ts_slope_mkm")
                else "-"
            )
            tc_kirpich = (
                (
                    "%.1f hr (%.0f min)"
                    % (
                        m["tc_kirpich_hr"],
                        m.get("tc_kirpich_min", m["tc_kirpich_hr"] * 60),
                    )
                )
                if m.get("tc_kirpich_hr")
                else "-"
            )
            tc_bransby = (
                ("%.1f hr" % m["tc_bransby_hr"])
                if m.get("tc_bransby_hr")
                else None
            )
            dem_str = m.get("dem_name") or "None"

            bransby_row = ""
            if tc_bransby:
                bransby_row = (
                    '<tr><td style="color:#555;">Time of Conc. (Bransby '
                    "T<sub>c</sub>):</td><td "
                    'style="text-align:right;">%s</td></tr>' % tc_bransby
                )

            html = """
            <table style="width:100%; border-collapse:collapse;
              margin-top:4px; font-size:9pt;">
              <tr>
                <td style="color:#0d47a1; font-weight:bold;">Flow Path
                  Layer:</td>
                <td style="text-align:right;"><b>{name}</b> ({cnt} feat)</td>
              </tr>
              <tr>
                <td>Total Length:</td>
                <td style="text-align:right;"><b>{length}</b></td>
              </tr>
              <tr>
                <td style="color:#d84315;">Elev Head \u2192 Outlet:</td>
                <td style="text-align:right;">{elev}</td>
              </tr>
              <tr style="background:#e8f5e9;">
                <td style="color:#00695c; padding:2px 4px;"><b>CWC Eq. Slope
                  (Table A-1):</b></td>
                <td style="text-align:right; color:#00695c; font-weight:bold;
                  padding:2px 4px;">{cwc_s}</td>
              </tr>
              <tr style="background:#fff3e0;">
                <td style="color:#e65100; padding:2px 4px;"><b>10-85% Eq.
                  Slope (USGS):</b></td>
                <td style="text-align:right; color:#b23c00; font-weight:bold;
                  padding:2px 4px;">{eq_s}</td>
              </tr>
              <tr>
                <td style="color:#555;">Natural Slope (S<sub>nat</sub>):</td>
                <td style="text-align:right;">{nat_s}</td>
              </tr>
              <tr>
                <td style="color:#555;">Taylor-Schwarz Slope:</td>
                <td style="text-align:right;">{ts_s}</td>
              </tr>
              <tr>
                <td style="color:#00695c;"><b>Time of Conc. (Kirpich
                  T<sub>c</sub>):</b></td>
                <td style="text-align:right;"><b>{tc_k}</b></td>
              </tr>
              {bransby}
              <tr>
                <td style="color:#666; font-size:8pt;">Elevation DEM:</td>
                <td style="text-align:right; font-size:8pt;
                  color:#666;">{dem}</td>
              </tr>
            </table>
            """.format(
                name=lyr_name,
                cnt=cnt,
                length=len_str,
                elev=elev_str,
                cwc_s=cwc_s_str,
                eq_s=eq_s_str,
                nat_s=nat_s_str,
                ts_s=ts_s_str,
                tc_k=tc_kirpich,
                bransby=bransby_row,
                dem=dem_str,
            )
            self.metrics_label.setText(html)
            self.metrics_label.setVisible(True)
            self.result_frame.setVisible(True)
            self.profile_btn.setVisible(True)
            self.profile_btn.setText("📈 Bed Profile")
        else:
            reaches_count = m.get("reaches", 0)
            total_km_str = results.fmt_km(m.get("total_km", 0))
            miles_str = "{:,.0f} mi".format(m.get("total_miles", 0))
            end_coords = (
                ("%.4f, %.4f" % m["end"]) if m.get("end") else "Sea / Boundary"
            )

            html = """
            <table style="width:100%; border-collapse:collapse;
              margin-top:4px; font-size:9pt;">
              <tr>
                <td style="color:#0d47a1;"><b>Total River Length:</b></td>
                <td style="text-align:right;"><b>{total_km} ({miles})</b></td>
              </tr>
              <tr>
                <td style="color:#555;">Downstream Reaches:</td>
                <td style="text-align:right;">{reaches}</td>
              </tr>
              <tr>
                <td style="color:#555;">Path Terminus:</td>
                <td style="text-align:right;">{end}</td>
              </tr>
            </table>
            """.format(
                total_km=total_km_str,
                miles=miles_str,
                reaches=reaches_count,
                end=end_coords,
            )
            self.metrics_label.setText(html)
            self.metrics_label.setVisible(True)
            self.profile_btn.setVisible(True)
            self.profile_btn.setText("📈 Profile")

    def zoom_to_results(self):
        run = self.controller.last
        if run is None or not run.layers:
            return
        rect = results.extent_in_canvas(
            [
                run.layers.get("watershed")
                or run.layers.get("flowpath")
                or run.layers.get("lfp")
            ],
            self.canvas,
        )
        if rect is not None:
            self.canvas.setExtent(rect)
            self.canvas.refresh()

    def copy_report(self):
        run = self.controller.last
        if run is None:
            return
        m = run.metrics or {}
        if run.mode == UPSTREAM:
            lines = [
                "### Global Watershed Tracer - Basin Morphometry & Slope "
                "Report",
                "- **Outlet Location:** %.5f, %.5f" % run.click,
            ]
            if run.snapped:
                lines.append(
                    "- **Snapped Outlet:** %.5f, %.5f (moved %.1f m)"
                    % (run.snapped[0], run.snapped[1], m.get("moved_m", 0.0))
                )
            lines.extend(
                [
                    "- **Catchment Area:** %s"
                    % results.fmt_area(m.get("area_km2")),
                    "- **Perimeter:** %s" % results.fmt_km(m.get("perim_km")),
                    "- **Longest Flow Path:** %s (Stream: %s, Divide Ext: %s)"
                    % (
                        results.fmt_km(m.get("lfp_km")),
                        results.fmt_km(m.get("lfp_river_km")),
                        results.fmt_km(m.get("lfp_ext_km")),
                    ),
                    "- **Centroidal Flow Length (Lc):** %s"
                    % results.fmt_km(m.get("lc_km")),
                ]
            )
            if m.get("nat_slope_mkm") is not None:
                lines.extend(
                    [
                        "- **Elevation Range:** %d m (headwater) \u2192 %d m "
                        "(outlet), Total Drop: %d m"
                        % (
                            m["elev_head_m"],
                            m["elev_out_m"],
                            m["elev_drop_m"],
                        ),
                        "- **CWC Equivalent Slope (Table A-1):** %.3f m/km "
                        "(%.3f%%)"
                        % (
                            m.get("cwc_slope_mkm", 0.0),
                            m.get("cwc_slope_pct", 0.0),
                        ),
                        "- **Natural Slope (S_nat):** %.2f m/km (%.2f%%)"
                        % (m["nat_slope_mkm"], m["nat_slope_pct"]),
                        "- **10-85%% Equivalent Slope (S_eq):** %.2f m/km "
                        "(%.2f%%)" % (m["eq_slope_mkm"], m["eq_slope_pct"]),
                        "- **Taylor-Schwarz Slope (S_ts):** %.2f m/km"
                        % (m.get("ts_slope_mkm") or 0.0),
                        "- **Time of Concentration (Kirpich):** %.2f hr (%.0f "
                        "min)"
                        % (
                            m["tc_kirpich_hr"],
                            m.get("tc_kirpich_min", m["tc_kirpich_hr"] * 60),
                        ),
                    ]
                )
                if m.get("tc_bransby_hr"):
                    lines.append(
                        "- **Time of Concentration (Bransby-Williams):** %.2f "
                        "hr" % m["tc_bransby_hr"]
                    )
                lines.append(
                    "- **DEM Used for Slopes:** %s"
                    % (m.get("dem_name") or "None")
                )

            lines.extend(
                [
                    "- **Drainage Network:** %d reaches, %s total length "
                    "(Strahler max order %d)"
                    % (
                        m.get("reaches", 0),
                        results.fmt_km(m.get("total_stream_km")),
                        m.get("max_order", 0),
                    ),
                    "- **Drainage Density (Dd):** %s km/km²"
                    % (m.get("drainage_density") or "-"),
                    "- **Gravelius Compactness Ratio (Kc):** %s"
                    % (m.get("compactness") or "-"),
                    "- **Horton Form Factor (Rf):** %s"
                    % (m.get("form_factor") or "-"),
                    "- **Miller Circularity Ratio (Rc):** %s"
                    % (m.get("circ_ratio") or "-"),
                    "- **Schumm Elongation Ratio (Re):** %s (%s)"
                    % (m.get("elong_ratio") or "-", m.get("shape_desc", "")),
                ]
            )
            if m.get("flood_regime"):
                lines.append(
                    "- **AI Hydrological Regime:** %s" % m["flood_regime"]
                )
            if m.get("ai_insight"):
                lines.append(
                    "- **AI Diagnostic Insight:** %s" % m["ai_insight"]
                )
        elif run.mode == SLOPE_ONLY:
            lines = [
                "### Global Watershed Tracer - Flow Path Slope Report (CWC & "
                "USGS)",
                "- **Flow Path Layer:** %s"
                % (m.get("layer_name") or "Vector Line"),
                "- **Total Features Processed:** %d"
                % m.get("processed_count", 1),
                "- **Total Length:** %s km"
                % ("%.3f" % m.get("length_km", 0.0)),
                "- **Elevation Range:** %d m (headwater) \u2192 %d m "
                "(outlet), Total Drop: %d m"
                % (
                    m.get("elev_head_m", 0),
                    m.get("elev_out_m", 0),
                    m.get("elev_drop_m", 0),
                ),
                "- **CWC Equivalent Slope (Table A-1):** %.3f m/km (%.3f%%)"
                % (m.get("cwc_slope_mkm", 0.0), m.get("cwc_slope_pct", 0.0)),
                "- **10-85%% Equivalent Slope (USGS / TR-55):** %.2f m/km "
                "(%.2f%%)"
                % (m.get("eq_slope_mkm", 0.0), m.get("eq_slope_pct", 0.0)),
                "- **Natural Slope (S_nat):** %.2f m/km (%.2f%%)"
                % (m.get("nat_slope_mkm", 0.0), m.get("nat_slope_pct", 0.0)),
                "- **Taylor-Schwarz Slope (S_ts):** %.2f m/km"
                % (m.get("ts_slope_mkm", 0.0)),
                "- **Time of Concentration (Kirpich):** %.2f hr (%.0f min)"
                % (m.get("tc_kirpich_hr", 0.0), m.get("tc_kirpich_min", 0.0)),
            ]
            if m.get("tc_bransby_hr"):
                lines.append(
                    "- **Time of Concentration (Bransby-Williams):** %.2f hr "
                    "(Catchment Area: %.2f km²)"
                    % (m["tc_bransby_hr"], m.get("area_km2", 0.0))
                )
            lines.append(
                "- **DEM Used for Slopes:** %s" % (m.get("dem_name") or "None")
            )
        else:
            lines = [
                "### Global Watershed Tracer - Downstream Path Report",
                "- **Source:** %.5f, %.5f" % run.click,
                "- **River Reaches:** %d" % m.get("reaches", 0),
                "- **Total Length:** %s (%.0f miles)"
                % (results.fmt_km(m.get("total_km")), m.get("total_miles", 0)),
            ]
            if m.get("end"):
                lines.append("- **Path Terminus:** %.5f, %.5f" % m["end"])

        text = "\n".join(lines)
        QApplication.clipboard().setText(text)
        self.iface.messageBar().pushMessage(
            "Global Watershed Tracer",
            "Basin morphometry & slope report copied to clipboard.",
            MSG_SUCCESS,
            4,
        )

    # ---------------------------------------------------------------
    # Coordinates & Input

    def run_at(self, lat, lon):
        return self.controller.run(
            self.current_mode(), lat, lon, self.options()
        )

    def run_at_map_point(self, point):
        ll = self._to_wgs84(point)
        if ll is not None:
            self.run_at(*ll)

    def _to_wgs84(self, point, crs=None):
        src = crs or self.canvas.mapSettings().destinationCrs()
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        try:
            if src != wgs:
                point = QgsCoordinateTransform(
                    src, wgs, QgsProject.instance()
                ).transform(point)
        except QgsCsException:
            self.show_status(
                "Could not convert this point to latitude and longitude.",
                "error",
            )
            return None
        return point.y(), point.x()

    def use_centre(self):
        ll = self._to_wgs84(self.canvas.center())
        if ll is not None:
            self.run_at(*ll)

    def coordinates_from_text(self, text):
        from qgis.core import QgsPointXY

        for hit in parse_coordinates(text):
            if hit.lat is not None and hit.lon is not None:
                return hit.lat, hit.lon
            if hit.kind in ("utm", "mgrs", "crs_xy") and hit.crs:
                return self._to_wgs84(
                    QgsPointXY(hit.x, hit.y),
                    QgsCoordinateReferenceSystem(hit.crs),
                )
            if hit.kind == "xy":
                return self._to_wgs84(
                    QgsPointXY(hit.x, hit.y), QgsProject.instance().crs()
                )
            if hit.kind == "pluscode_short":
                c = self._to_wgs84(self.canvas.center())
                if c:
                    area = olc.decode(olc.recover_nearest(hit.code, *c))
                    return area.lat, area.lng
        return None

    def enter_coordinates(self, text=None):
        if not text:
            text, ok = QInputDialog.getText(
                self,
                "Enter Coordinates",
                "Latitude, longitude (or DMS, UTM, MGRS, Plus Code, Google "
                "Maps URL):",
            )
            if not ok or not text.strip():
                return
        ll = self.coordinates_from_text(text)
        if ll is None:
            self.show_status(
                "Could not read coordinates from \u201c%s\u201d." % text,
                "error",
            )
            return
        self.run_at(*ll)

    def _pointer(self, point):
        ll = self._to_wgs84_quiet(point)
        if ll:
            scale = self.canvas.scale()
            zoom = max(0.0, math.log(591657527.591555 / max(1.0, scale), 2))
            self.pointer_label.setText(
                "📍 %.4f, %.4f | Zoom %.1f" % (ll[0], ll[1], zoom)
            )

    def _to_wgs84_quiet(self, point):
        try:
            src = self.canvas.mapSettings().destinationCrs()
            wgs = QgsCoordinateReferenceSystem("EPSG:4326")
            if src != wgs:
                point = QgsCoordinateTransform(
                    src, wgs, QgsProject.instance()
                ).transform(point)
            return point.y(), point.x()
        except QgsCsException:
            return None

    def _zoom(self, scale):
        pass

    # --------------------------------------------------------------- Profile &
    # Export

    def show_profile(self):
        from .profile import (
            ProfileDialog,
            sample_profile,
            fetch_cloud_profile,
            profile_stats,
        )

        self.profile_dialogs = [
            d for d in self.profile_dialogs if _is_dialog_alive(d)
        ]
        run = self.controller.last
        if run is None:
            self.show_status(
                "Delineate a catchment or trace a flow path first.", "info"
            )
            return None

        dem_data = self.dem.currentData() if hasattr(self, "dem") else None

        if run.mode == UPSTREAM:
            lfp_layer = run.layers.get("lfp")
            if lfp_layer is None or lfp_layer.featureCount() == 0:
                self.show_status(
                    "No longest flow path available for this catchment.",
                    "info",
                )
                return None
            if run.lfp_samples is None:
                feat = next(lfp_layer.getFeatures(), None)
                if feat:
                    if isinstance(dem_data, dict):
                        if dem_data.get("type") == "cloud":
                            run.lfp_samples = fetch_cloud_profile(
                                feat.geometry(),
                                dem_data.get("model", "copernicus_90m"),
                            )
                        elif dem_data.get("type") == "layer" and dem_data.get(
                            "layer"
                        ):
                            run.lfp_samples = sample_profile(
                                feat.geometry(), dem_data["layer"]
                            )
            samples = run.lfp_samples
            if not samples:
                self.show_status(
                    "Select an Elevation DEM (Cloud or Local Layer) in "
                    "Options to view bed profile.",
                    "info",
                )
                return None
            area_val = run.metrics.get("area_km2")
            stats = profile_stats(samples, area_val)
            title = (
                "Longest Flow Path (Headwater \u2192 Outlet) - %s" % run.title
            )
            dlg = ProfileDialog(
                samples, title, self.canvas, stats, self.iface.mainWindow()
            )
            self.profile_dialogs.append(dlg)
            dlg.show()
            return dlg
        elif run.mode == SLOPE_ONLY:
            samples = run.lfp_samples
            if not samples:
                self.show_status(
                    "No elevation samples found for this flow path.", "info"
                )
                return None
            area_val = run.metrics.get("area_km2")
            stats = profile_stats(samples, area_val)
            lyr_name = run.metrics.get("layer_name") or "Flow Path"
            title = "Flow Path Bed Profile - %s" % lyr_name
            dlg = ProfileDialog(
                samples, title, self.canvas, stats, self.iface.mainWindow()
            )
            self.profile_dialogs.append(dlg)
            dlg.show()
            return dlg
        else:
            if run.path is None:
                self.show_status("Trace a flow path downstream first.", "info")
                return None
            if run.samples is None:
                if isinstance(dem_data, dict):
                    if dem_data.get("type") == "cloud":
                        run.samples = fetch_cloud_profile(
                            run.path, dem_data.get("model", "copernicus_90m")
                        )
                    elif dem_data.get("type") == "layer" and dem_data.get(
                        "layer"
                    ):
                        run.samples = sample_profile(
                            run.path, dem_data["layer"]
                        )
            if not run.samples:
                self.show_status(
                    "Select an Elevation DEM (Cloud or Local Layer) in "
                    "Options to plot elevation profile.",
                    "info",
                )
                return None
            stats = profile_stats(run.samples)
            title = "Downstream Flow Path - %s" % run.title
            dlg = ProfileDialog(
                run.samples, title, self.canvas, stats, self.iface.mainWindow()
            )
            self.profile_dialogs.append(dlg)
            dlg.show()
            return dlg

    def save_results(self, fmt, path=None):
        run = self.controller.last
        if run is None:
            return []
        driver, ext = results.FORMATS[fmt]
        if not path:
            default = "%s_%.4f_%.4f%s" % (
                run.mode,
                run.click[0],
                run.click[1],
                ext,
            )
            path, _ = QFileDialog.getSaveFileName(
                self,
                "Save results as %s" % fmt,
                default,
                "%s (*%s)" % (fmt, ext),
            )
            if not path:
                return []
        names = {k: v for k, v in run.layers.items() if v is not None}
        try:
            written = results.export_layers(names, path, fmt)
        except (IOError, OSError) as exc:
            self.iface.messageBar().pushMessage(
                "Global Watershed Tracer",
                "Could not save: %s" % exc,
                MSG_WARNING,
                8,
            )
            return []
        self.iface.messageBar().pushMessage(
            "Global Watershed Tracer",
            "Saved %d file(s): %s"
            % (len(written), ", ".join(os.path.basename(w) for w in written)),
            MSG_SUCCESS,
            6,
        )
        return written

    def copy_link(self):
        run = self.controller.last
        if run is not None and run.urls:
            QApplication.clipboard().setText("\n".join(run.urls))
            self.iface.messageBar().pushMessage(
                "Global Watershed Tracer", "API link copied.", MSG_SUCCESS, 3
            )

    def delete_results(self):
        self.clear_map_marker()
        self.locate_banner.setVisible(False)
        self.controller.delete_last()
        self._update_buttons()
        self.show_results_card(self.controller.last)
        self.show_status("", "info")

    def delete_all(self):
        self.clear_map_marker()
        self.locate_banner.setVisible(False)
        self.controller.delete_all()
        self._update_buttons()
        self.show_results_card(None)
        self.show_status("", "info")

    def show_citation(self):
        from qgis.PyQt.QtWidgets import QMessageBox

        box = QMessageBox(self)
        box.setWindowTitle("How to cite")
        box.setText(CITATION)
        box.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        run_dialog(box)

    def unload(self):
        try:
            self.clear_map_marker()
        except Exception:
            _LOG.debug(
                "Ignored failure in: self.clear_map_marker()", exc_info=True
            )
        try:
            self.controller.cancel(quiet=True)
        except Exception:
            _LOG.debug(
                "Ignored failure in: self.controller.cancel(quiet=True)",
                exc_info=True,
            )
        try:
            from qgis.PyQt import sip

            if (
                hasattr(self, "canvas")
                and self.canvas is not None
                and not sip.isdeleted(self.canvas)
            ):
                self.canvas.xyCoordinates.disconnect(self._pointer)
                self.canvas.scaleChanged.disconnect(self._zoom)
        except (TypeError, RuntimeError, ReferenceError, Exception) as exc:
            log_exception("disconnect canvas signals", exc)
        try:
            from qgis.PyQt import sip

            proj = QgsProject.instance()
            if proj is not None and not sip.isdeleted(proj):
                try:
                    proj.layersAdded.disconnect(self.populate_line_layers)
                except (TypeError, RuntimeError):
                    pass  # was not connected
                try:
                    proj.layersRemoved.disconnect(self.populate_line_layers)
                except (TypeError, RuntimeError):
                    pass  # was not connected
                try:
                    proj.layersAdded.disconnect(self.populate_dem_combo)
                except (TypeError, RuntimeError):
                    pass  # was not connected
                try:
                    proj.layersRemoved.disconnect(self.populate_dem_combo)
                except (TypeError, RuntimeError):
                    pass  # was not connected
        except Exception:
            _LOG.debug("Ignored failure in: step", exc_info=True)
        if hasattr(self, "iface") and hasattr(
            self.iface, "currentLayerChanged"
        ):
            try:
                self.iface.currentLayerChanged.disconnect(
                    self._on_current_layer_changed
                )
            except (TypeError, RuntimeError):
                pass  # was not connected
        for dlg in self.profile_dialogs:
            try:
                from qgis.PyQt import sip

                if not sip.isdeleted(dlg):
                    dlg.close()
            except (RuntimeError, ReferenceError, Exception):
                pass
        self.profile_dialogs = []
