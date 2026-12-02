# -*- coding: utf-8 -*-
"""Global Watershed Tracer for QGIS.

Author: RAKESH SOLANKI
"""


def classFactory(iface):
    from .plugin import GlobalWatershedTracerPlugin

    return GlobalWatershedTracerPlugin(iface)
