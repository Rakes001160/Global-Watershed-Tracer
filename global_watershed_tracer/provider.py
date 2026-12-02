# -*- coding: utf-8 -*-
"""Processing provider with the batch algorithms."""

import os

from qgis.core import QgsProcessingProvider
from qgis.PyQt.QtGui import QIcon

from .algorithms import FlowPathsAlgorithm, WatershedsAlgorithm
from .design_flood_alg import DesignFloodAlgorithm
from .delineation import (
    CatchmentAlgorithm,
    DownstreamAlgorithm,
    FlowPathSlopeAlgorithm,
)


class WatershedProvider(QgsProcessingProvider):

    def loadAlgorithms(self):
        self.addAlgorithm(CatchmentAlgorithm())
        self.addAlgorithm(DownstreamAlgorithm())
        self.addAlgorithm(FlowPathSlopeAlgorithm())
        self.addAlgorithm(DesignFloodAlgorithm())
        self.addAlgorithm(WatershedsAlgorithm())
        self.addAlgorithm(FlowPathsAlgorithm())

    def id(self):
        return "globalwatershedtracer"

    def name(self):
        return "Global Watershed Tracer"

    def longName(self):
        return "Global Watershed Tracer (Global Watersheds API, MERIT-Hydro)"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))
