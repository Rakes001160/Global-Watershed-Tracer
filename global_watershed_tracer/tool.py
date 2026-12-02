# -*- coding: utf-8 -*-
"""Map tool: click to delineate; U/W upstream, D/F downstream, Esc cancel."""

from qgis.gui import QgsMapToolEmitPoint
from qgis.PyQt.QtCore import Qt


class OutletTool(QgsMapToolEmitPoint):

    def __init__(self, canvas, on_point, on_mode, on_cancel):
        super(OutletTool, self).__init__(canvas)
        self._on_point = on_point
        self._on_mode = on_mode
        self._on_cancel = on_cancel
        self.setCursor(Qt.CursorShape.CrossCursor)

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._on_point(event.mapPoint())

    def keyPressEvent(self, event):
        key = event.key()
        if key in (Qt.Key.Key_U, Qt.Key.Key_W):
            self._on_mode("upstream")
        elif key in (Qt.Key.Key_D, Qt.Key.Key_F):
            self._on_mode("downstream")
        elif key == Qt.Key.Key_Escape:
            self._on_cancel()
        else:
            event.ignore()
            return
        event.accept()
