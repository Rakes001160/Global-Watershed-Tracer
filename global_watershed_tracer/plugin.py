# -*- coding: utf-8 -*-
"""Global Watershed Tracer: main plugin class.

initGui() does the smallest amount of work that can possibly fail: it
registers the Processing provider and adds the toolbar icon and menu
entries. The dock panel is heavy (layer combos, signals, network objects)
so it is built on first use instead of at QGIS startup. That way a problem
in the panel can never stop the plugin from appearing.

Nothing here hides errors: if something fails, QGIS reports it.
"""

import os

from qgis.core import QgsApplication
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon

from .compat import QAction, log_exception
from .provider import WatershedProvider

MENU = "Global Watershed Tracer"
PROVIDER_ID = "globalwatershedtracer"


def _alive(obj):
    """False when the C++ side of a Qt object is already gone."""
    if obj is None:
        return False
    try:
        from qgis.PyQt import sip

        return not sip.isdeleted(obj)
    except (ImportError, TypeError, RuntimeError):
        return True


class GlobalWatershedTracerPlugin(object):

    def __init__(self, iface):
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.provider = None
        self.action = None
        self.actions = []
        self.dock = None
        self.panel = None
        self.tool = None
        self._dialogs = []
        self._previous_tool = None

    # ------------------------------------------------------------ startup

    def initProcessing(self):
        """Register the Processing provider (QGIS may call this on its own).

        Safe to call more than once: a provider is only added when the
        registry does not already have a live one.
        """
        registry = QgsApplication.processingRegistry()
        if _alive(self.provider) and registry.providerById(PROVIDER_ID):
            return
        existing = registry.providerById(PROVIDER_ID)
        if existing is not None and _alive(existing):
            registry.removeProvider(existing)
        self.provider = WatershedProvider()
        registry.addProvider(self.provider)

    def initGui(self):
        """Toolbar icon and menu entries. Deliberately kept light."""
        self.initProcessing()
        mw = self.iface.mainWindow()
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))

        if not _alive(self.action):
            self.action = QAction(
                icon, "Catchment Delineation & Longest Flow Path", mw
            )
            self.action.setObjectName("GlobalWatershedTracerCatchment")
            self.action.setToolTip(
                "Global Watershed Tracer: delineate a catchment with its "
                "drainage lines and longest flow path"
            )
            self.action.triggered.connect(self.run_catchment)
            self.iface.addToolBarIcon(self.action)

        if not self.actions:
            down = QAction(icon, "Downstream Flow Path Tracer", mw)
            down.triggered.connect(self.run_downstream)
            quick = QAction(icon, "Click-on-map panel (quick mode)", mw)
            quick.triggered.connect(self.show)
            pro_act = QAction(icon, "⭐ Upgrade to Pro (Flow Animation & 3D)", mw)
            from qgis.PyQt.QtCore import QUrl
            from qgis.PyQt.QtGui import QDesktopServices
            pro_act.triggered.connect(lambda: QDesktopServices.openUrl(QUrl("https://github.com/Rakes001160/Global-Watershed-Tracer")))
            self.actions = [self.action, down, quick, pro_act]
            for act in self.actions:
                self.iface.addPluginToMenu(MENU, act)

        # Hook processing toolbox dialogs for Pro tab showcase
        try:
            import processing
            if hasattr(processing, "createAlgorithmDialog") and not getattr(processing.createAlgorithmDialog, "_gwt_pro_hooked", False):
                orig_create = processing.createAlgorithmDialog
                def _gwt_patched_create(algOrName, parameters={}):
                    dlg = orig_create(algOrName, parameters)
                    if dlg is not None and hasattr(dlg, "algorithm"):
                        alg = dlg.algorithm()
                        alg_id = alg.id() if hasattr(alg, "id") else ""
                        if "globalwatershedtracer" in alg_id or "catchment" in alg_id or "downstream" in alg_id:
                            try:
                                from .pro_tab import inject_pro_tab
                                inject_pro_tab(dlg, self.iface, self)
                            except Exception as exc:
                                log_exception("inject_pro_tab hook", exc)
                    return dlg
                _gwt_patched_create._gwt_pro_hooked = True
                _gwt_patched_create._gwt_orig = orig_create
                processing.createAlgorithmDialog = _gwt_patched_create
        except Exception as exc:
            log_exception("processing dialog hook", exc)

    # ------------------------------------------------------------ panel

    def _build_panel(self):
        """Create the dock on first use, not at QGIS startup."""
        from qgis.gui import QgsDockWidget

        from .panel import WatershedPanel
        from .tool import OutletTool

        if self.panel is None or not _alive(self.panel):
            self.panel = WatershedPanel(self.iface, self._toggle_tool)
        if self.tool is None or not _alive(self.tool):
            self.tool = OutletTool(
                self.canvas,
                self.panel.run_at_map_point,
                self.panel.set_mode,
                self.panel.controller.cancel,
            )
            self.tool.deactivated.connect(self._tool_off)
        if self.dock is None or not _alive(self.dock):
            self.dock = QgsDockWidget(
                "Global Watersheds", self.iface.mainWindow()
            )
            self.dock.setObjectName("GlobalWatershedTracerDock")
            self.dock.setWidget(self.panel)
            self.iface.addDockWidget(
                Qt.DockWidgetArea.RightDockWidgetArea, self.dock
            )
        return self.dock

    def show(self):
        dock = self._build_panel()
        dock.show()
        dock.raise_()
        self.panel.pick.setChecked(True)

    # ------------------------------------------------------------ dialogs

    def run_catchment(self):
        return self.open_dialog("catchment")

    def run_downstream(self):
        return self.open_dialog("downstream")

    def open_dialog(self, name):
        """Open a tool in the standard Processing dialog (non-modal)."""
        from processing.gui.AlgorithmDialog import AlgorithmDialog

        registry = QgsApplication.processingRegistry()
        alg = registry.createAlgorithmById("%s:%s" % (PROVIDER_ID, name))
        if alg is None:
            self.initProcessing()
            alg = registry.createAlgorithmById("%s:%s" % (PROVIDER_ID, name))
        if alg is None:
            return None
        self._dialogs = [d for d in self._dialogs if _alive(d)]
        dialog = AlgorithmDialog(alg, False, self.iface.mainWindow())
        try:
            from .pro_tab import inject_pro_tab
            inject_pro_tab(dialog, self.iface, self)
        except Exception as exc:
            log_exception("open_dialog inject_pro_tab", exc)
        self._dialogs.append(dialog)
        dialog.show()
        return dialog

    # ------------------------------------------------------------ map tool

    def _toggle_tool(self, on):
        if on:
            if self.canvas.mapTool() is not self.tool:
                self._previous_tool = self.canvas.mapTool()
                self.canvas.setMapTool(self.tool)
        elif self.canvas.mapTool() is self.tool:
            if self._previous_tool is not None:
                self.canvas.setMapTool(self._previous_tool)
            else:
                self.canvas.unsetMapTool(self.tool)

    def _tool_off(self):
        if _alive(self.panel):
            self.panel.pick.blockSignals(True)
            self.panel.pick.setChecked(False)
            self.panel.pick.blockSignals(False)

    # ------------------------------------------------------------ unload

    def unload(self):
        for dialog in self._dialogs:
            if _alive(dialog):
                dialog.close()
        self._dialogs = []

        if _alive(self.tool) and self.canvas.mapTool() is self.tool:
            self.canvas.unsetMapTool(self.tool)
        self.tool = None

        if _alive(self.panel):
            self.panel.unload()
        self.panel = None

        if _alive(self.dock):
            self.iface.removeDockWidget(self.dock)
            self.dock.setWidget(None)
            self.dock.deleteLater()
        self.dock = None

        if _alive(self.action):
            self.iface.removeToolBarIcon(self.action)
        for act in self.actions:
            if _alive(act):
                self.iface.removePluginMenu(MENU, act)
                act.deleteLater()
        self.action = None
        self.actions = []

        registry = QgsApplication.processingRegistry()
        existing = registry.providerById(PROVIDER_ID)
        if existing is not None and _alive(existing):
            registry.removeProvider(existing)
        self.provider = None
