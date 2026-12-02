# -*- coding: utf-8 -*-
"""
Build Pro — Modern Upgrade & Licensing Dialog.
Styled with a side-by-side SaaS comparison card (Free vs Pro) inspired by modern SaaS interfaces.
"""
from qgis.PyQt.QtCore import Qt, QUrl
from qgis.PyQt.QtGui import QFont, QDesktopServices
from qgis.PyQt.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QFrame, QMessageBox, QWidget, QScrollArea
)
try:
    from . import pro_gate
except (ImportError, ValueError):
    import pro_gate

PURCHASE_URL = "https://rzp.io/rzp/build-pro"  # Live Razorpay Payment Page


class ProUpgradeDialog(QDialog):
    """Modern SaaS-style side-by-side pricing & plan dialog."""

    def __init__(self, feature_name="Flow Animation & 3D Tools", parent=None):
        super().__init__(parent)
        self.setWindowTitle("Build Pro — Upgrade Your Plan")
        self.setMinimumWidth(760)
        self.setMinimumHeight(620)
        self.setWindowFlags(self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint)
        self._build_ui(feature_name)

    def _build_ui(self, feature_name):
        main_layout = QVBoxLayout(self)
        main_layout.setSpacing(16)
        main_layout.setContentsMargins(24, 24, 24, 24)

        # Header Title & Subtitle
        header_layout = QVBoxLayout()
        header_layout.setSpacing(4)
        
        title = QLabel("Upgrade your plan")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        title.setFont(QFont("Segoe UI", 18, QFont.Weight.Bold))
        title.setStyleSheet("color: #111827;")
        header_layout.addWidget(title)

        subtitle = QLabel("Unlock advanced hydrology animation, 3D watershed blocks, and automated cartography.")
        subtitle.setAlignment(Qt.AlignmentFlag.AlignCenter)
        subtitle.setStyleSheet("color: #6b7280; font-size: 10pt;")
        header_layout.addWidget(subtitle)
        main_layout.addLayout(header_layout)

        # Side-by-Side Comparison Container
        cards_layout = QHBoxLayout()
        cards_layout.setSpacing(18)

        # ----------------- LEFT CARD: FREE PLAN -----------------
        free_card = QFrame()
        free_card.setStyleSheet("""
            QFrame {
                background: #ffffff;
                border: 1.5px solid #e5e7eb;
                border-radius: 12px;
                padding: 18px;
            }
        """)
        free_layout = QVBoxLayout(free_card)
        free_layout.setSpacing(10)

        free_badge = QLabel("FREE")
        free_badge.setStyleSheet("color: #6b7280; font-weight: bold; font-size: 9pt; letter-spacing: 1px;")
        free_layout.addWidget(free_badge)

        free_title = QLabel("Global Watershed Tracer")
        free_title.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
        free_title.setStyleSheet("color: #1f2937;")
        free_layout.addWidget(free_title)

        free_price = QLabel("₹0 <span style='font-size: 9pt; color: #6b7280; font-weight: normal;'>/ month</span>")
        free_price.setStyleSheet("font-size: 16pt; font-weight: bold; color: #111827;")
        free_layout.addWidget(free_price)

        current_plan_btn = QPushButton("Your Current Plan")
        current_plan_btn.setEnabled(False)
        current_plan_btn.setStyleSheet("""
            QPushButton {
                background: #f3f4f6;
                color: #6b7280;
                border: 1px solid #d1d5db;
                border-radius: 6px;
                padding: 8px;
                font-weight: bold;
                font-size: 9pt;
            }
        """)
        free_layout.addWidget(current_plan_btn)

        free_features = QLabel(
            "<div style='line-height: 1.6; color: #374151; font-size: 9pt; margin-top: 8px;'>"
            "✓ &nbsp;Global Catchment Basin Delineation<br>"
            "✓ &nbsp;Upstream Drainage Area Calculation<br>"
            "✓ &nbsp;Longest Flow Path & Slope (Kirpich Tc)<br>"
            "✓ &nbsp;Standard HydroSHEDS API Integration<br>"
            "✓ &nbsp;Standard GeoJSON / Shapefile Export<br>"
            "<span style='color: #9ca3af;'>✕ &nbsp;Stream Flow Animations (GIF/Video)</span><br>"
            "<span style='color: #9ca3af;'>✕ &nbsp;Strahler Width-Scaled Symbology</span><br>"
            "<span style='color: #9ca3af;'>✕ &nbsp;3D Extruded Watershed Basins</span>"
            "</div>"
        )
        free_features.setWordWrap(True)
        free_layout.addWidget(free_features)
        free_layout.addStretch()
        cards_layout.addWidget(free_card)

        # ----------------- RIGHT CARD: PRO PLAN -----------------
        pro_card = QFrame()
        pro_card.setStyleSheet("""
            QFrame {
                background: #f8fafc;
                border: 2px solid #2563eb;
                border-radius: 12px;
                padding: 18px;
            }
        """)
        pro_layout = QVBoxLayout(pro_card)
        pro_layout.setSpacing(10)

        pro_header_row = QHBoxLayout()
        pro_badge = QLabel("PRO  •  RECOMMENDED")
        pro_badge.setStyleSheet("color: #2563eb; font-weight: bold; font-size: 9pt; letter-spacing: 1px;")
        pro_header_row.addWidget(pro_badge)
        pro_header_row.addStretch()
        pro_layout.addLayout(pro_header_row)

        pro_title = QLabel("Build Pro Hydrology Suite")
        pro_title.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
        pro_title.setStyleSheet("color: #1e3a8a;")
        pro_layout.addWidget(pro_title)

        pro_price = QLabel("₹300 <span style='font-size: 9pt; color: #6b7280; font-weight: normal;'>/ month</span>")
        pro_price.setStyleSheet("font-size: 16pt; font-weight: bold; color: #111827;")
        pro_layout.addWidget(pro_price)

        buy_btn = QPushButton("⚡  Upgrade to Pro (₹300)")
        buy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        buy_btn.setStyleSheet("""
            QPushButton {
                background: #2563eb;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                padding: 9px;
                font-weight: bold;
                font-size: 10pt;
            }
            QPushButton:hover {
                background: #1d4ed8;
            }
        """)
        buy_btn.clicked.connect(self._buy)
        pro_layout.addWidget(buy_btn)

        pro_features = QLabel(
            "<div style='line-height: 1.6; color: #1e293b; font-size: 9.5pt; margin-top: 8px;'>"
            "🌊 &nbsp;<b>Dynamic Stream Flow Direction Animation</b> (GIF & Frames)<br>"
            "📊 &nbsp;<b>Strahler Stream Order Classification</b> (1st to 7th order)<br>"
            "🎨 &nbsp;<b>Automated Width-Scaled Symbology</b> & Multi-ramp Styles<br>"
            "🏔️ &nbsp;<b>3D Extruded Watershed Basins</b> & Cake-Slice Block Cuts<br>"
            "🗺️ &nbsp;<b>High-Res Hillshade & Satellite Draping</b><br>"
            "🔒 &nbsp;<b>30-Day Guaranteed Offline Lease</b> (Works with no internet)<br>"
            "⚡ &nbsp;<b>Full Commercial & Consulting License</b>"
            "</div>"
        )
        pro_features.setWordWrap(True)
        pro_layout.addWidget(pro_features)

        delivery_note = QLabel(
            "<div style='background: #eff6ff; border: 1px solid #bfdbfe; border-radius: 6px; "
            "padding: 8px 10px; margin-top: 6px; font-size: 8.5pt; color: #1e40af; line-height: 1.45;'>"
            "<b>📦 Instant Delivery After Payment:</b><br>"
            "1. <b>build_pro.zip</b> downloads automatically to your PC.<br>"
            "2. Open QGIS → <b>Plugins → Manage &amp; Install → Install from ZIP</b>.<br>"
            "3. Enter your <b>Payment Email</b> below to unlock Pro immediately!"
            "</div>"
        )
        delivery_note.setWordWrap(True)
        pro_layout.addWidget(delivery_note)

        pro_layout.addStretch()
        cards_layout.addWidget(pro_card)

        main_layout.addLayout(cards_layout)

        # ----------------- BOTTOM SECTION: ACTIVATION / MANAGEMENT -----------------
        self.bottom_frame = QFrame()
        self.bottom_frame.setStyleSheet("""
            QFrame {
                background: #f1f5f9;
                border-radius: 8px;
                padding: 12px;
            }
        """)
        self.bottom_layout = QVBoxLayout(self.bottom_frame)
        self.bottom_layout.setSpacing(8)

        self._build_bottom_ui()
        main_layout.addWidget(self.bottom_frame)

    def _build_bottom_ui(self):
        # Clear previous layout items
        while self.bottom_layout.count():
            item = self.bottom_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

        is_active, license_info = pro_gate.verify_license()
        saved = pro_gate.get_saved_key()

        if is_active and isinstance(license_info, dict):
            # ── Active License State ──
            email_or_key = license_info.get("email") or license_info.get("license_key", saved)
            days = license_info.get("days_remaining", 30)
            machine = pro_gate.get_machine_name()

            active_card = QFrame()
            active_card.setStyleSheet("""
                QFrame {
                    background: #ffffff;
                    border: 1.5px solid #22c55e;
                    border-radius: 8px;
                    padding: 12px;
                }
            """)
            card_layout = QVBoxLayout(active_card)
            card_layout.setSpacing(8)

            status_header = QLabel(
                f"<div style='font-size: 10.5pt; color: #15803d; font-weight: bold;'>"
                f"✅ Pro License Active on this PC ({machine})"
                f"</div>"
            )
            card_layout.addWidget(status_header)

            details_lbl = QLabel(
                f"<div style='font-size: 9.5pt; color: #334155; line-height: 1.5;'>"
                f"Account: <b>{email_or_key}</b> &nbsp;|&nbsp; <b>{days} Days Remaining</b><br>"
                f"<span style='color: #64748b; font-size: 8.5pt;'>1-PC License Protection: To use this license on another computer, click Logout / Deactivate below.</span>"
                f"</div>"
            )
            details_lbl.setWordWrap(True)
            card_layout.addWidget(details_lbl)

            btn_row = QHBoxLayout()
            btn_row.setSpacing(8)

            self.btn_deactivate = QPushButton("🚪  Logout / Deactivate License on this PC")
            self.btn_deactivate.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_deactivate.setStyleSheet("""
                QPushButton {
                    background: #dc2626;
                    color: #ffffff;
                    border: none;
                    border-radius: 6px;
                    padding: 9px 16px;
                    font-weight: bold;
                    font-size: 9.5pt;
                }
                QPushButton:hover {
                    background: #b91c1c;
                }
            """)
            self.btn_deactivate.clicked.connect(self._deactivate)
            btn_row.addWidget(self.btn_deactivate, stretch=2)

            btn_close = QPushButton("Close")
            btn_close.setStyleSheet("""
                QPushButton {
                    background: #ffffff;
                    color: #475569;
                    border: 1px solid #cbd5e1;
                    border-radius: 6px;
                    padding: 9px 14px;
                    font-size: 9.5pt;
                }
                QPushButton:hover {
                    background: #f8fafc;
                }
            """)
            btn_close.clicked.connect(self.accept)
            btn_row.addWidget(btn_close, stretch=1)

            card_layout.addLayout(btn_row)
            self.bottom_layout.addWidget(active_card)

        else:
            # ── Inactive State (Activation Form) ──
            act_title = QLabel("Activate Pro — Enter License Key or Purchase Email:")
            act_title.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
            act_title.setStyleSheet("color: #1e293b;")
            self.bottom_layout.addWidget(act_title)

            act_row = QHBoxLayout()
            act_row.setSpacing(8)

            self.key_input = QLineEdit()
            self.key_input.setPlaceholderText("Enter License Key (PRO-XXXX-XXXX) or your payment Email")
            self.key_input.setText(saved)
            self.key_input.setStyleSheet("""
                QLineEdit {
                    background: #ffffff;
                    padding: 8px 12px;
                    border: 1.5px solid #cbd5e1;
                    border-radius: 6px;
                    font-size: 10pt;
                    font-family: Consolas, monospace;
                }
                QLineEdit:focus {
                    border-color: #2563eb;
                }
            """)
            act_row.addWidget(self.key_input, stretch=3)

            self.btn_activate = QPushButton("✓  Activate License")
            self.btn_activate.setCursor(Qt.CursorShape.PointingHandCursor)
            self.btn_activate.setStyleSheet("""
                QPushButton {
                    background: #16a34a;
                    color: #ffffff;
                    border: none;
                    border-radius: 6px;
                    padding: 9px 18px;
                    font-weight: bold;
                    font-size: 9.5pt;
                }
                QPushButton:hover {
                    background: #15803d;
                }
            """)
            self.btn_activate.clicked.connect(self._activate)
            act_row.addWidget(self.btn_activate, stretch=1)

            btn_cancel = QPushButton("Close")
            btn_cancel.setStyleSheet("""
                QPushButton {
                    background: #ffffff;
                    color: #475569;
                    border: 1px solid #cbd5e1;
                    border-radius: 6px;
                    padding: 9px 14px;
                    font-size: 9.5pt;
                }
                QPushButton:hover {
                    background: #f8fafc;
                }
            """)
            btn_cancel.clicked.connect(self.reject)
            act_row.addWidget(btn_cancel)

            self.bottom_layout.addLayout(act_row)

            self.status_label = QLabel("")
            self.status_label.setWordWrap(True)
            self.status_label.setStyleSheet("font-size: 9pt; padding-top: 2px;")
            self.bottom_layout.addWidget(self.status_label)

    def _deactivate(self):
        reply = QMessageBox.question(
            self,
            "Confirm Deactivation",
            "Are you sure you want to deactivate Build Pro on this computer?\n\n"
            "• This will release the license on the server.\n"
            "• You can then activate it on another computer.\n"
            "• Your remaining days are safely preserved in the cloud.\n\n"
            "Do you want to proceed?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.btn_deactivate.setEnabled(False)
            self.btn_deactivate.setText("Deactivating on server...")
            from qgis.PyQt.QtWidgets import QApplication
            QApplication.processEvents()

            ok, msg = pro_gate.deactivate_license()
            if ok:
                QMessageBox.information(
                    self,
                    "License Deactivated",
                    "Build Pro has been successfully deactivated from this computer!\n\n"
                    "Your subscription is now released. You can activate it on any other computer."
                )
                self._build_bottom_ui()
            else:
                self.btn_deactivate.setEnabled(True)
                self.btn_deactivate.setText("🚪  Logout / Deactivate License on this PC")
                QMessageBox.warning(self, "Deactivation Error", msg)

    def _activate(self):
        key = self.key_input.text().strip()
        if not key:
            self.status_label.setStyleSheet("color: #dc2626;")
            self.status_label.setText("⚠ Please enter your license key or payment email.")
            return

        self.btn_activate.setEnabled(False)
        self.btn_activate.setText("Verifying with server...")
        self.status_label.setText("")

        from qgis.PyQt.QtWidgets import QApplication
        QApplication.processEvents()

        ok, result = pro_gate.verify_license(key, force_refresh=True)
        self.btn_activate.setEnabled(True)
        self.btn_activate.setText("✓  Activate License")

        if ok:
            pro_gate.save_key(key)
            days = result.get("days_remaining", 30) if isinstance(result, dict) else 30
            QMessageBox.information(
                self, "Build Pro Activated!",
                f"Your Pro License has been verified successfully!\n\n"
                f"• Active on this computer\n"
                f"• {days} Days remaining\n"
                f"• All Pro features unlocked\n"
                f"Enjoy modeling!"
            )
            self._build_bottom_ui()
        else:
            self.status_label.setStyleSheet("color: #dc2626; font-weight: bold;")
            self.status_label.setText(f"❌ {result}")

    def _buy(self):
        QDesktopServices.openUrl(QUrl(PURCHASE_URL))
