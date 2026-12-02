# -*- coding: utf-8 -*-
"""
Build Pro — In-Algorithm Pro Showcase Tab with Live Animation Player.
Injects a '⭐ Upgrade to Pro' tab directly next to the 'Log' tab in Processing Algorithm Dialogs.
Includes real live looping animation GIF previews from sample styles.
"""
import os
from qgis.core import Qgis, QgsMessageLog
from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QFont, QDesktopServices, QIcon, QPixmap, QMovie
from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, 
    QFrame, QScrollArea, QTabWidget, QMessageBox
)

try:
    from . import pro_gate
    from .pro_dialog import ProUpgradeDialog, PURCHASE_URL
except (ImportError, ValueError):
    import pro_gate
    from pro_dialog import ProUpgradeDialog, PURCHASE_URL

SAMPLES_DIR = os.path.join(os.path.dirname(__file__), "samples")
LOCAL_MASTER_SAMPLES = r"C:\AA_Development\Build Pro\samples"
ICON_FLOW = os.path.join(os.path.dirname(__file__), "flow_animation", "icon.png")

SAMPLE_FILES = [
    {
        "id": "cinema",
        "title": "🎬 Cinema Map (Legend & Orders)",
        "file": os.path.join(SAMPLES_DIR, "sample_cinema.gif"),
        "desc": "Full cartographic landscape layout with dynamic legend, scale bar, 3D compass, and Strahler stream orders."
    },
    {
        "id": "neon",
        "title": "🌊 Neon Flow (Dark Mode)",
        "file": os.path.join(SAMPLES_DIR, "sample_neon.gif"),
        "desc": "High-contrast glowing cyan water pulses radiating outward across the drainage network."
    },
    {
        "id": "satellite",
        "title": "🛰️ Satellite Topo (Terrain Drape)",
        "file": os.path.join(SAMPLES_DIR, "sample_satellite.gif"),
        "desc": "Flow routing draped directly over real satellite imagery and mountain topography."
    }
]


def create_pro_tab_widget(parent_dialog, iface=None, plugin=None):
    """Creates a modern, high-converting Pro showcase tab with live animation player."""
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setStyleSheet("QScrollArea { background: #f8fafc; border: none; }")

    container = QWidget()
    container.setStyleSheet("background: #f8fafc;")
    layout = QVBoxLayout(container)
    layout.setContentsMargins(20, 16, 20, 24)
    layout.setSpacing(14)

    # ── 1. Header Banner ──────────────────────────────────────────────────
    header_frame = QFrame()
    header_frame.setStyleSheet("""
        QFrame {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #0f172a, stop:1 #1e3a8a);
            border-radius: 10px;
            padding: 12px;
        }
    """)
    h_layout = QHBoxLayout(header_frame)
    h_layout.setContentsMargins(12, 8, 12, 8)
    h_layout.setSpacing(14)

    # 3D Icon
    icon_lbl = QLabel()
    if os.path.exists(ICON_FLOW):
        pix = QPixmap(ICON_FLOW).scaled(64, 64, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        icon_lbl.setPixmap(pix)
    icon_lbl.setFixedSize(64, 64)
    h_layout.addWidget(icon_lbl)

    t_layout = QVBoxLayout()
    t_layout.setSpacing(3)
    h_title = QLabel("⭐ Build Pro — Flow Direction Animation & 3D Visualization")
    h_title.setFont(QFont("Segoe UI", 12, QFont.Weight.Bold))
    h_title.setStyleSheet("color: #ffffff; background: transparent;")
    h_sub = QLabel("Elevate your catchments from static lines to cinematic 4K animations, Strahler orders, and 3D extruded terrain blocks.")
    h_sub.setFont(QFont("Segoe UI", 9))
    h_sub.setStyleSheet("color: #93c5fd; background: transparent;")
    h_sub.setWordWrap(True)
    t_layout.addWidget(h_title)
    t_layout.addWidget(h_sub)
    h_layout.addLayout(t_layout, 1)

    layout.addWidget(header_frame)

    # ── 2. Live Animation Preview Screen ──────────────────────────────────
    player_box = QFrame()
    player_box.setStyleSheet("""
        QFrame#PlayerBox {
            background: #020617;
            border: 1.5px solid #1e293b;
            border-radius: 12px;
        }
    """)
    player_box.setObjectName("PlayerBox")
    p_layout = QVBoxLayout(player_box)
    p_layout.setContentsMargins(14, 10, 14, 14)
    p_layout.setSpacing(10)

    # Player Header bar
    bar_layout = QHBoxLayout()
    bar_layout.setContentsMargins(4, 2, 4, 2)
    dots_lbl = QLabel("🔴 🟡 🟢")
    dots_lbl.setStyleSheet("font-size: 8pt; background: transparent;")
    bar_layout.addWidget(dots_lbl)

    bar_title = QLabel("LIVE ANIMATION PREVIEW")
    bar_title.setFont(QFont("Segoe UI", 8, QFont.Weight.Bold))
    bar_title.setStyleSheet("color: #38bdf8; letter-spacing: 1px; background: transparent;")
    bar_layout.addWidget(bar_title)
    bar_layout.addStretch(1)

    fps_badge = QLabel("⚡ 60 FPS • GIF/MP4")
    fps_badge.setFont(QFont("Segoe UI", 8))
    fps_badge.setStyleSheet("color: #94a3b8; background: #1e293b; border-radius: 4px; padding: 2px 6px;")
    bar_layout.addWidget(fps_badge)
    p_layout.addLayout(bar_layout)

    # Animation Display Area
    preview_lbl = QLabel()
    preview_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    preview_lbl.setMinimumHeight(280)
    preview_lbl.setStyleSheet("background: #090d16; border-radius: 8px;")
    p_layout.addWidget(preview_lbl)

    # Sample Description label
    sample_desc_lbl = QLabel()
    sample_desc_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    sample_desc_lbl.setFont(QFont("Segoe UI", 9))
    sample_desc_lbl.setStyleSheet("color: #cbd5e1; background: transparent; padding: 2px;")
    p_layout.addWidget(sample_desc_lbl)

    # Style Switcher Buttons
    style_btns_layout = QHBoxLayout()
    style_btns_layout.setSpacing(8)

    active_movie = [None]
    style_buttons = []

    def set_sample(idx):
        sample = SAMPLE_FILES[idx]
        gif_path = sample["file"]
        sample_desc_lbl.setText(sample["desc"])

        if active_movie[0]:
            active_movie[0].stop()

        if os.path.exists(gif_path):
            movie = QMovie(gif_path)
            preview_lbl.setMovie(movie)
            movie.start()
            active_movie[0] = movie
        else:
            preview_lbl.setText("Sample animation preview loading...")

        # Update button active styles
        for i, btn in enumerate(style_buttons):
            if i == idx:
                btn.setStyleSheet("""
                    QPushButton {
                        background: #0284c7;
                        color: #ffffff;
                        border: 1.5px solid #38bdf8;
                        border-radius: 6px;
                        padding: 6px 12px;
                        font-weight: bold;
                    }
                """)
            else:
                btn.setStyleSheet("""
                    QPushButton {
                        background: #1e293b;
                        color: #94a3b8;
                        border: 1px solid #334155;
                        border-radius: 6px;
                        padding: 6px 12px;
                        font-weight: normal;
                    }
                    QPushButton:hover {
                        background: #334155;
                        color: #ffffff;
                    }
                """)

    for i, s in enumerate(SAMPLE_FILES):
        btn = QPushButton(s["title"])
        btn.setFont(QFont("Segoe UI", 9))
        btn.clicked.connect(lambda checked, idx=i: set_sample(idx))
        style_buttons.append(btn)
        style_btns_layout.addWidget(btn)

    p_layout.addLayout(style_btns_layout)

    more_styles_lbl = QLabel(
        "✨ Previewing 3 of 12+ visualization outputs (Electric Blue, Neon Firefly, Deep Ocean, "
        "Cyan Scientific, Dark Terrain, Realistic River, 3D Illuminated &amp; MP4/GIF/Poster exports) — "
        "<b>Upgrade to Pro to unlock all styles!</b>"
    )
    more_styles_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    more_styles_lbl.setWordWrap(True)
    more_styles_lbl.setStyleSheet(
        "color: #93c5fd; font-size: 8.5pt; padding-top: 4px; background: transparent;"
    )
    p_layout.addWidget(more_styles_lbl)

    layout.addWidget(player_box)

    # Initialize with first sample
    set_sample(0)

    # Stop movie when dialog closes to free CPU/RAM
    try:
        if hasattr(parent_dialog, "finished") and hasattr(parent_dialog.finished, "connect"):
            parent_dialog.finished.connect(lambda: active_movie[0].stop() if active_movie[0] else None)
        elif hasattr(parent_dialog, "destroyed") and hasattr(parent_dialog.destroyed, "connect"):
            parent_dialog.destroyed.connect(lambda: active_movie[0].stop() if active_movie[0] else None)
    except Exception as exc:
        QgsMessageLog.logMessage(f"BuildPro tab cleanup: {exc}", "BuildPro", Qgis.MessageLevel.Info)

    # ── 3. Status Banner ──────────────────────────────────────────────────
    is_active = pro_gate.is_pro()
    lease = pro_gate._load_offline_lease()
    days_left = lease.get("days_remaining", 30) if lease else 30

    status_card = QFrame()
    s_layout = QHBoxLayout(status_card)
    s_layout.setContentsMargins(14, 10, 14, 10)

    if is_active:
        status_card.setStyleSheet("""
            QFrame {
                background: #ecfdf5;
                border: 1.5px solid #a7f3d0;
                border-radius: 8px;
            }
        """)
        st_text = QLabel(f"✅ <b>Build Pro Tier Active</b> — {days_left} Days Remaining on 30-Day Guaranteed Offline Lease")
        st_text.setStyleSheet("color: #065f46; font-size: 10pt; background: transparent;")
        s_layout.addWidget(st_text, 1)

        btn_launch = QPushButton("🚀 Launch Flow Animation Tool")
        btn_launch.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        btn_launch.setStyleSheet("""
            QPushButton {
                background: #059669;
                color: #ffffff;
                border-radius: 6px;
                padding: 7px 16px;
                border: none;
            }
            QPushButton:hover { background: #047857; }
        """)
        if plugin:
            btn_launch.clicked.connect(lambda: _launch_pro(parent_dialog, plugin))
        s_layout.addWidget(btn_launch)
    else:
        status_card.setStyleSheet("""
            QFrame {
                background: #eff6ff;
                border: 1.5px solid #bfdbfe;
                border-radius: 8px;
            }
        """)
        st_text = QLabel("⭐ <b>You are on the Free Tier</b> — Unlock flow animation, Strahler ordering, and 3D terrain blocks.")
        st_text.setStyleSheet("color: #1e40af; font-size: 9.5pt; background: transparent;")
        s_layout.addWidget(st_text, 1)

        btn_buy = QPushButton("⭐ Upgrade Now — ₹300/mo")
        btn_buy.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
        btn_buy.setStyleSheet("""
            QPushButton {
                background: #2563eb;
                color: #ffffff;
                border-radius: 6px;
                padding: 7px 16px;
                border: none;
            }
            QPushButton:hover { background: #1d4ed8; }
        """)
        btn_buy.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(PURCHASE_URL)))
        s_layout.addWidget(btn_buy)

    layout.addWidget(status_card)

    # ── 4. Key Pro Capabilities ───────────────────────────────────────────
    grid_title = QLabel("Included with Build Pro:")
    grid_title.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
    grid_title.setStyleSheet("color: #1e293b;")
    layout.addWidget(grid_title)

    features = [
        ("🌊 Animated Flow Direction (MP4 & GIF)", "High-resolution animations showing water routing outward from headwaters to outlet. Perfect for client presentations and reports."),
        ("🌿 Strahler Stream Ordering", "Automatic topological stream classification (Orders 1 to 6+) with proportional width-scaled symbology and smooth vector curves."),
        ("🏔️ 3D Extruded Catchment Blocks", "Convert 2D catchments into stunning 3D terrain elevation block models with shaded relief and boundary draping."),
        ("⏱️ Travel Distance & Time-Area Curves", "Outward flow distance routing, time-area hydrograph export (CSV and PNG charts), and velocity estimation in hours."),
        ("🔒 100% Guaranteed 30-Day Offline Lease", "Cryptographic local pass ensures you can run full Pro animations out in the field without requiring internet connectivity."),
        ("🎬 Integrated Cinema Map Furniture", "Automatic non-overlapping dynamic legends, 3D compass needles, scale bars, and custom title templates.")
    ]

    for title, desc in features:
        item_frame = QFrame()
        item_frame.setStyleSheet("""
            QFrame {
                background: #ffffff;
                border: 1px solid #e2e8f0;
                border-radius: 8px;
                padding: 8px;
            }
        """)
        i_layout = QVBoxLayout(item_frame)
        i_layout.setSpacing(3)
        i_layout.setContentsMargins(12, 6, 12, 6)

        f_title = QLabel(title)
        f_title.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
        f_title.setStyleSheet("color: #0f172a; background: transparent;")

        f_desc = QLabel(desc)
        f_desc.setFont(QFont("Segoe UI", 9))
        f_desc.setStyleSheet("color: #64748b; background: transparent;")
        f_desc.setWordWrap(True)

        i_layout.addWidget(f_title)
        i_layout.addWidget(f_desc)
        layout.addWidget(item_frame)

    # ── 5. Bottom Action Row ──────────────────────────────────────────────
    btn_row = QHBoxLayout()
    btn_row.setSpacing(12)

    btn_license = QPushButton("🔑 Enter / Manage Pro License")
    btn_license.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
    btn_license.setStyleSheet("""
        QPushButton {
            background: #ffffff;
            color: #334155;
            border: 1px solid #cbd5e1;
            border-radius: 6px;
            padding: 8px 16px;
        }
        QPushButton:hover { background: #f1f5f9; }
    """)
    btn_license.clicked.connect(lambda: _open_license_dialog(parent_dialog, plugin))
    btn_row.addWidget(btn_license)

    btn_pricing = QPushButton("⭐ Upgrade to Pro — ₹300 / Month")
    btn_pricing.setFont(QFont("Segoe UI", 9, QFont.Weight.Bold))
    btn_pricing.setStyleSheet("""
        QPushButton {
            background: #2563eb;
            color: #ffffff;
            border-radius: 6px;
            padding: 8px 18px;
        }
        QPushButton:hover { background: #1d4ed8; }
    """)
    btn_pricing.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(PURCHASE_URL)))
    btn_row.addWidget(btn_pricing)

    layout.addLayout(btn_row)
    layout.addStretch(1)

    scroll.setWidget(container)
    return scroll


def _launch_pro(parent_dialog, plugin):
    """Launches Flow Direction Animation tool directly from the tab."""
    if plugin and hasattr(plugin, "_run_flow_animation"):
        plugin._run_flow_animation()
    else:
        QMessageBox.information(
            parent_dialog,
            "Build Pro",
            "Please open Flow Animation (PRO) from the top 'Build Pro' menu!"
        )


def _open_license_dialog(parent_dialog, plugin):
    """Opens the Manage License modal dialog."""
    dlg = ProUpgradeDialog(feature_name="Flow Animation & 3D Visualization", parent=parent_dialog)
    dlg.exec()


def inject_pro_tab(dialog, iface=None, plugin=None):
    """Finds the algorithm QTabWidget and appends the '⭐ Upgrade to Pro' tab."""
    if dialog is None:
        return False
    try:
        tabs = dialog.findChildren(QTabWidget)
        if not tabs:
            return False
        tw = tabs[0]
        # Avoid duplicate tab
        for i in range(tw.count()):
            if "pro" in tw.tabText(i).lower():
                return True
        pro_widget = create_pro_tab_widget(dialog, iface=iface, plugin=plugin)
        tw.addTab(pro_widget, "⭐ Upgrade to Pro")
        return True
    except Exception as e:
        print("Build Pro tab injection exception:", e)
        return False
