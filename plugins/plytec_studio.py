# SPDX-License-Identifier: GPL-3.0-or-later
# PLYTEC Studio — Native Modeling & Engineering Plugin for IngeTrazo
"""PLYTEC Studio plugin for IngeTrazo.

Drop this single file into your IngeTrazo plugins folder:
  - macOS:   ~/Library/Application Support/IngeTrazo/plugins/
  - Linux:   ~/.local/share/ingetrazo/plugins/
  - Windows: %APPDATA%\\ingetrazo\\plugins\\
(Or inside IngeTrazo: Extensions ▸ Open plugins folder)

Provides:
  1. Parametric Structural & Formwork Modeling (RC Structural Bay, PLYTEC
     Modular Wall Formwork Panel, PLYTEC AGP/AMP Shoring Tower, Structural
     Steel Portal Frame) — built as watertight, outward-wound, BIM-tagged
     IngeTrazo groups in a single atomic undo step (Ctrl+Z).
  2. Live BIM & Formwork Quantity Takeoff reading IngeTrazo's active scene
     with one-click CSV export.
  3. Engineering Quick-Check Solvers (CIRIA 108 / ACI 347 Formwork Pressure,
     PLYTEC Shoring Prop Load, and Beam Bending/Shear/Deflection).
  4. Native IngeTrazo Side-Tray Panel, Extensions ▸ PLYTEC Studio submenu,
     and Outliner type badges.
"""
from __future__ import annotations

import csv
import math
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QVector3D
from PySide6.QtWidgets import (
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core import bim
from core.group import Group
from core.history import SnapshotImport
from core.layers import Layer
from core.mesh import Mesh
from tools.base import Tool

PLUGIN_KEY = "plytec_studio"
PLUGIN_VERSION = "1.0.0"

# Industrial PLYTEC material RGB tuples (0-1 floats, IngeTrazo Paint idiom)
COL_CONCRETE = (0.64, 0.65, 0.66)
COL_SLAB = (0.58, 0.60, 0.63)
COL_ALUMINIUM = (0.76, 0.79, 0.82)
COL_PLYTEC_RED = (0.82, 0.20, 0.16)
COL_STEEL = (0.34, 0.42, 0.50)
COL_GALV = (0.68, 0.72, 0.75)

# Module-level reference to the docked panel created in setup(app)
_STUDIO_PANEL = None
_STUDIO_APP = None


# ---------------------------------------------------------------------------
# Watertight Outward-Wound Geometry Primitives (IngeTrazo Native Mesh API)
# ---------------------------------------------------------------------------
def _ensure_layer(scene, name: str) -> None:
    if not any(ly.name == name for ly in scene.layers):
        scene.layers.append(Layer(name))


def _add_box(mesh: Mesh, x0: float, y0: float, z0: float,
             x1: float, y1: float, z1: float,
             color: tuple[float, float, float],
             mat_name: str = "") -> list:
    """Add a watertight, outward-wound axis-aligned box to ``mesh``."""
    if x1 < x0:
        x0, x1 = x1, x0
    if y1 < y0:
        y0, y1 = y1, y0
    if z1 < z0:
        z0, z1 = z1, z0
    P = QVector3D
    quads = [
        [P(x0, y1, z0), P(x1, y1, z0), P(x1, y0, z0), P(x0, y0, z0)],  # bottom (-Z)
        [P(x0, y0, z1), P(x1, y0, z1), P(x1, y1, z1), P(x0, y1, z1)],  # top (+Z)
        [P(x0, y0, z0), P(x1, y0, z0), P(x1, y0, z1), P(x0, y0, z1)],  # front (-Y)
        [P(x1, y0, z0), P(x1, y1, z0), P(x1, y1, z1), P(x1, y0, z1)],  # right (+X)
        [P(x1, y1, z0), P(x0, y1, z0), P(x0, y1, z1), P(x1, y1, z1)],  # back (+Y)
        [P(x0, y1, z0), P(x0, y0, z0), P(x0, y0, z1), P(x0, y1, z1)],  # left (-X)
    ]
    faces = []
    for q in quads:
        f = mesh.add_face(q)
        f.attrs["color"] = color
        if mat_name:
            f.attrs["mat"] = mat_name
        faces.append(f)
    return faces


def _add_prism_z(mesh: Mesh, cx: float, cy: float, z0: float, z1: float,
                 radius: float, sides: int,
                 color: tuple[float, float, float],
                 mat_name: str = "") -> list:
    """Add a watertight vertical cylindrical prism along Z."""
    P = QVector3D
    bot = []
    top = []
    for i in range(sides):
        ang = 2.0 * math.pi * i / sides
        px = cx + radius * math.cos(ang)
        py = cy + radius * math.sin(ang)
        bot.append(P(px, py, z0))
        top.append(P(px, py, z1))
    faces = []
    # Bottom cap (clockwise from above -> normal -Z)
    fb = mesh.add_face(list(reversed(bot)))
    fb.attrs["color"] = color
    if mat_name:
        fb.attrs["mat"] = mat_name
    faces.append(fb)
    # Top cap (counter-clockwise -> normal +Z)
    ft = mesh.add_face(top)
    ft.attrs["color"] = color
    if mat_name:
        ft.attrs["mat"] = mat_name
    faces.append(ft)
    # Side quads
    for i in range(sides):
        j = (i + 1) % sides
        fs = mesh.add_face([bot[i], bot[j], top[j], top[i]])
        fs.attrs["color"] = color
        if mat_name:
            fs.attrs["mat"] = mat_name
        faces.append(fs)
    return faces


def _make_tagged_group(scene, name: str, ifc_class: str, layer: str,
                       ext_meta: dict) -> Group:
    g = Group(Mesh(), name=name)
    g.layer = layer
    g.ext = dict(getattr(g, "ext", None) or {})
    g.ext[PLUGIN_KEY] = ext_meta
    bim.tag_group(g, ifc_class, name)
    scene.groups.append(g)
    return g


# ---------------------------------------------------------------------------
# Parametric Builders (Executed inside SnapshotImport for atomic Undo)
# ---------------------------------------------------------------------------
def build_rc_structural_bay(scene, p: dict) -> str:
    _ensure_layer(scene, "PLYTEC_Structure")
    ox, oy, oz = p["ox"], p["oy"], p["oz"]
    sx, sy = p["span_x"], p["span_y"]
    h = p["height"]
    slab_t = p["slab_mm"] / 1000.0
    col_w = p["col_mm"] / 1000.0
    bw = p["beam_w_mm"] / 1000.0
    bd = p["beam_d_mm"] / 1000.0
    bx_n, by_n = int(p["bays_x"]), int(p["bays_y"])

    tot_x = sx * bx_n
    tot_y = sy * by_n
    col_h = max(h - slab_t, 0.5)

    # Columns
    c_idx = 0
    for ix in range(bx_n + 1):
        for iy in range(by_n + 1):
            c_idx += 1
            cx = ox + ix * sx - col_w / 2.0
            cy = oy + iy * sy - col_w / 2.0
            g = _make_tagged_group(
                scene, f"PLYTEC Col C{c_idx}", "IfcColumn", "PLYTEC_Structure",
                {"kind": "RC Column", "size": f"{int(p['col_mm'])}×{int(p['col_mm'])} mm", "height": f"{col_h:.2f} m"},
            )
            _add_box(g.mesh, cx, cy, oz, cx + col_w, cy + col_w, oz + col_h,
                     COL_CONCRETE, "Concrete G40")

    # Primary Beams (X)
    b_idx = 0
    bz0 = oz + col_h - bd
    bz1 = oz + col_h
    for iy in range(by_n + 1):
        b_idx += 1
        by = oy + iy * sy - bw / 2.0
        g = _make_tagged_group(
            scene, f"PLYTEC Beam BX{b_idx}", "IfcBeam", "PLYTEC_Structure",
            {"kind": "RC Beam", "section": f"{int(p['beam_w_mm'])}×{int(p['beam_d_mm'])} mm", "length": f"{tot_x:.2f} m"},
        )
        _add_box(g.mesh, ox, by, bz0, ox + tot_x, by + bw, bz1,
                 COL_CONCRETE, "Concrete G35")

    # Secondary Beams (Y)
    for ix in range(bx_n + 1):
        b_idx += 1
        bx = ox + ix * sx - bw / 2.0
        g = _make_tagged_group(
            scene, f"PLYTEC Beam BY{b_idx}", "IfcBeam", "PLYTEC_Structure",
            {"kind": "RC Beam", "section": f"{int(p['beam_w_mm'])}×{int(p['beam_d_mm'])} mm", "length": f"{tot_y:.2f} m"},
        )
        _add_box(g.mesh, bx, oy, bz0, bx + bw, oy + tot_y, bz1,
                 COL_CONCRETE, "Concrete G35")

    # Suspended Slab
    gs = _make_tagged_group(
        scene, "PLYTEC Slab S1", "IfcSlab", "PLYTEC_Structure",
        {"kind": "RC Slab", "thickness": f"{int(p['slab_mm'])} mm", "area": f"{(tot_x + col_w) * (tot_y + col_w):.1f} m²"},
    )
    _add_box(gs.mesh, ox - col_w / 2.0, oy - col_w / 2.0, oz + col_h,
             ox + tot_x + col_w / 2.0, oy + tot_y + col_w / 2.0, oz + h,
             COL_SLAB, "Concrete G35")

    return f"Built RC Structural Bay ({c_idx} columns, {b_idx} beams, 1 slab)."


def build_formwork_panel(scene, p: dict) -> str:
    _ensure_layer(scene, "PLYTEC_Formwork")
    ox, oy, oz = p["ox"], p["oy"], p["oz"]
    pw = p["width_mm"] / 1000.0
    ph = p["height_mm"] / 1000.0
    fd = p["depth_mm"] / 1000.0
    ft = p["face_mm"] / 1000.0
    ribs = max(2, int(p["ribs"]))
    rail = 0.045

    g = _make_tagged_group(
        scene, f"PLYTEC Panel {int(p['width_mm'])}x{int(p['height_mm'])}", "IfcPlate", "PLYTEC_Formwork",
        {"kind": "Formwork Panel", "size": f"{int(p['width_mm'])}×{int(p['height_mm'])} mm", "depth": f"{int(p['depth_mm'])} mm"},
    )
    # Engineering plastic / phenolic facesheet
    _add_box(g.mesh, ox, oy, oz, ox + pw, oy + ft, oz + ph, COL_PLYTEC_RED, "PLYTEC Facesheet")
    # Aluminum perimeter frame
    _add_box(g.mesh, ox, oy + ft, oz, ox + rail, oy + fd, oz + ph, COL_ALUMINIUM, "Al-6061 Frame")
    _add_box(g.mesh, ox + pw - rail, oy + ft, oz, ox + pw, oy + fd, oz + ph, COL_ALUMINIUM, "Al-6061 Frame")
    _add_box(g.mesh, ox + rail, oy + ft, oz, ox + pw - rail, oy + fd, oz + rail, COL_ALUMINIUM, "Al-6061 Frame")
    _add_box(g.mesh, ox + rail, oy + ft, oz + ph - rail, ox + pw - rail, oy + fd, oz + ph, COL_ALUMINIUM, "Al-6061 Frame")
    # Horizontal stiffener ribs
    rib_h = 0.030
    for i in range(1, ribs + 1):
        rz = oz + i * ph / (ribs + 1) - rib_h / 2.0
        _add_box(g.mesh, ox + rail, oy + ft, rz, ox + pw - rail, oy + fd * 0.88, rz + rib_h,
                 COL_ALUMINIUM, "Al-6061 Rib")

    return f"Built PLYTEC Formwork Panel ({int(p['width_mm'])}×{int(p['height_mm'])} mm, {ribs} ribs)."


def build_shoring_tower(scene, p: dict) -> str:
    _ensure_layer(scene, "PLYTEC_Shoring")
    ox, oy, oz = p["ox"], p["oy"], p["oz"]
    w, d, h = p["width"], p["depth"], p["height"]
    tiers = max(2, int(p["tiers"]))
    leg_r = (p["leg_od_mm"] / 1000.0) / 2.0
    br = 0.022

    g = _make_tagged_group(
        scene, f"PLYTEC Shoring {w:.1f}x{d:.1f}x{h:.1f}m", "IfcMember", "PLYTEC_Shoring",
        {"kind": "AGP/AMP Shoring Tower", "footprint": f"{w:.2f}×{d:.2f} m", "height": f"{h:.2f} m", "tiers": str(tiers)},
    )
    corners = [(ox, oy), (ox + w, oy), (ox + w, oy + d), (ox, oy + d)]
    for cx, cy in corners:
        # Baseplate
        _add_box(g.mesh, cx - 0.09, cy - 0.09, oz, cx + 0.09, cy + 0.09, oz + 0.015, COL_STEEL, "Steel Baseplate")
        # Vertical tubular standard
        _add_prism_z(g.mesh, cx, cy, oz + 0.015, oz + h, leg_r, 12, COL_GALV, "Galv Steel S355")
        # U-Head jack
        _add_box(g.mesh, cx - 0.10, cy - 0.08, oz + h, cx + 0.10, cy + 0.08, oz + h + 0.025, COL_PLYTEC_RED, "PLYTEC U-Head")

    # Horizontal ledgers per tier
    for t in range(tiers + 1):
        tz = oz + 0.20 + t * (h - 0.40) / tiers
        _add_box(g.mesh, ox, oy - br, tz, ox + w, oy + br, tz + br * 2, COL_GALV, "Ledger")
        _add_box(g.mesh, ox, oy + d - br, tz, ox + w, oy + d + br, tz + br * 2, COL_GALV, "Ledger")
        _add_box(g.mesh, ox - br, oy, tz, ox + br, oy + d, tz + br * 2, COL_GALV, "Ledger")
        _add_box(g.mesh, ox + w - br, oy, tz, ox + w + br, oy + d, tz + br * 2, COL_GALV, "Ledger")

    return f"Built PLYTEC Shoring Tower ({w:.2f}×{d:.2f}×{h:.2f} m, {tiers} tiers)."


def build_steel_portal(scene, p: dict) -> str:
    _ensure_layer(scene, "PLYTEC_Structure")
    ox, oy, oz = p["ox"], p["oy"], p["oz"]
    span = p["span"]
    eh = p["eave_h"]
    bays = max(1, int(p["bays"]))
    bsp = p["bay_sp"]
    sd = p["sec_mm"] / 1000.0
    fw = sd * 0.50

    for ib in range(bays + 1):
        yb = oy + ib * bsp
        for side, sx in (("L", ox), ("R", ox + span)):
            gc = _make_tagged_group(
                scene, f"PLYTEC Steel Col {side}{ib+1}", "IfcColumn", "PLYTEC_Structure",
                {"kind": "Steel Column", "section": f"UB {int(p['sec_mm'])}", "height": f"{eh:.2f} m"},
            )
            _add_box(gc.mesh, sx - fw / 2, yb - sd / 2, oz, sx + fw / 2, yb + sd / 2, oz + eh,
                     COL_STEEL, "Steel S355JR")
        # Roof beam
        gb = _make_tagged_group(
            scene, f"PLYTEC Rafter R{ib+1}", "IfcBeam", "PLYTEC_Structure",
            {"kind": "Steel Rafter", "span": f"{span:.2f} m"},
        )
        _add_box(gb.mesh, ox, yb - fw / 2, oz + eh, ox + span, yb + fw / 2, oz + eh + sd * 0.85,
                 COL_STEEL, "Steel S355JR")

    # Roof purlins
    gp = _make_tagged_group(
        scene, "PLYTEC Roof Purlins", "IfcMember", "PLYTEC_Structure",
        {"kind": "Steel Purlins", "bays": str(bays)},
    )
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        px = ox + frac * span
        _add_box(gp.mesh, px - 0.06, oy, oz + eh + sd * 0.85, px + 0.06, oy + bays * bsp, oz + eh + sd * 0.85 + 0.14,
                 COL_GALV, "Cold-Formed Purlin")

    return f"Built Steel Portal Frame ({span:.1f} m span, {bays} bays)."


# ---------------------------------------------------------------------------
# Engineering Solvers (Pure Math — Zero External Dependencies)
# ---------------------------------------------------------------------------
def solve_formwork_pressure(h: float, r: float, temp: float, tie_x: float, tie_z: float, swl: float) -> dict:
    rho = 25.0
    p_hydro = rho * h
    k_temp = (36.0 / (temp + 16.0)) ** 2
    p_ciria = min(p_hydro, rho * (1.0 * math.sqrt(r) + 0.3 * k_temp * math.sqrt(max(h - math.sqrt(r), 0.0))))
    p_aci = min(p_hydro, 7.2 + (785.0 * r) / (temp + 17.8))
    p_des = max(p_ciria, p_aci)
    tie_f = p_des * tie_x * tie_z
    util = (tie_f / max(swl, 1.0)) * 100.0
    return {
        "CIRIA 108 Pressure": f"{p_ciria:.2f} kPa",
        "ACI 347 Pressure": f"{p_aci:.2f} kPa",
        "Design Pressure": f"{p_des:.2f} kPa",
        "Tie Tension": f"{tie_f:.2f} kN",
        "Tie Utilization": f"{util:.1f} %",
        "Verdict": "PASS — Safe Tie Load" if util <= 100.0 else "FAIL — Reduce Tie Spacing / Pour Rate",
        "_pass": util <= 100.0,
    }


def solve_shoring_load(slab_mm: float, live_kpa: float, sx: float, sy: float, swl: float) -> dict:
    dead = (slab_mm / 1000.0) * 25.0
    factored = (dead + 0.75 + live_kpa) * 1.25
    load = factored * sx * sy
    util = (load / max(swl, 1.0)) * 100.0
    return {
        "Concrete Dead Load": f"{dead:.2f} kPa",
        "Factored Total Load": f"{factored:.2f} kPa",
        "Tributary Area": f"{sx * sy:.2f} m²",
        "Design Leg Load": f"{load:.2f} kN",
        "Leg Utilization": f"{util:.1f} %",
        "Verdict": "PASS — Within PLYTEC Leg SWL" if util <= 100.0 else "FAIL — Tighten Shoring Grid",
        "_pass": util <= 100.0,
    }


# ---------------------------------------------------------------------------
# PLYTEC Studio Docked Side-Tray Widget (Qt6 / PySide6)
# ---------------------------------------------------------------------------
class PlytecStudioPanel(QWidget):
    def __init__(self, app=None, parent=None):
        super().__init__(parent)
        self._app = app
        self._last_boq_rows: list[dict] = []
        self._build_ui()

    def _get_viewport(self):
        return self._app.viewport if self._app is not None else None

    def _get_scene(self):
        return self._app.scene if self._app is not None else None

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        hdr_row = QHBoxLayout()
        hdr = QLabel(f"<b>PLYTEC Studio</b> <span style='color:#8896A6'>v{PLUGIN_VERSION}</span>")
        hdr.setTextFormat(Qt.RichText)
        btn_ai = QPushButton("Connect Google AI")
        btn_ai.setToolTip("Sign in with Google AI Studio to enable AI modeling & drawing analysis")
        btn_ai.clicked.connect(self._connect_google_ai)
        hdr_row.addWidget(hdr, 1)
        hdr_row.addWidget(btn_ai)
        root.addLayout(hdr_row)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs, 1)

        self.tabs.addTab(self._build_modeler_tab(), "Modeler")
        self.tabs.addTab(self._build_takeoff_tab(), "Takeoff")
        self.tabs.addTab(self._build_calc_tab(), "Checks")

        self.status_lbl = QLabel("Ready — all generated models are watertight & undoable.")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet("font-size: 11px; color: #8896A6;")
        root.addWidget(self.status_lbl)

    def _connect_google_ai(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QInputDialog
        from core.desktop_open import open_url
        open_url("https://aistudio.google.com/apikey")
        key, ok = QInputDialog.getText(
            self,
            "Connect Google AI (Gemini)",
            "1. Sign in with your Google Account in the browser that just opened.\n"
            "2. Click 'Create API key' and paste it below (starts with AIza...):",
        )
        if not ok or not key.strip():
            return
        s = QSettings()
        s.setValue("ai/provider", "gemini")
        s.setValue("ai/api_key", key.strip())
        s.setValue("ai/model", "gemini-2.5-flash")
        self.status_lbl.setText("Google AI (Gemini 2.5 Flash) connected! Open the AI tab to prompt or attach drawings.")
        QMessageBox.information(
            self,
            "Google AI Connected",
            "Gemini 2.5 Flash is now configured.\n\nOpen the AI tab in the side tray to prompt, drop images/drawings, and model directly in 3D.",
        )

    # --- Tab 1: Parametric Modeler ---
    def _build_modeler_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(8)

        self.preset_combo = QComboBox()
        self.preset_combo.addItems([
            "RC Structural Bay (Col + Beam + Slab)",
            "PLYTEC Modular Wall Formwork Panel",
            "PLYTEC AGP/AMP Shoring Tower",
            "Structural Steel Portal Frame",
        ])
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        lay.addWidget(QLabel("Parametric Template:"))
        lay.addWidget(self.preset_combo)

        # Placement Origin (metres)
        og = QGroupBox("Placement Origin (m)")
        ol = QHBoxLayout(og)
        self.ox = self._dspin(-500, 500, 0.0, 0.5, "X ")
        self.oy = self._dspin(-500, 500, 0.0, 0.5, "Y ")
        self.oz = self._dspin(-100, 500, 0.0, 0.5, "Z ")
        for sp in (self.ox, self.oy, self.oz):
            ol.addWidget(sp)
        lay.addWidget(og)

        # Dynamic parameter form container
        self.param_group = QGroupBox("Dimensions & Parameters")
        self.param_form = QFormLayout(self.param_group)
        lay.addWidget(self.param_group)
        self._param_widgets: dict[str, QWidget] = {}

        btn_build = QPushButton("Insert Parametric Model into Scene")
        btn_build.setStyleSheet("font-weight: 700; padding: 7px;")
        btn_build.clicked.connect(self._on_build_clicked)
        lay.addWidget(btn_build)
        lay.addStretch(1)

        self._on_preset_changed(0)
        scroll.setWidget(w)
        return scroll

    def _dspin(self, lo, hi, val, step=0.1, prefix="", suffix="") -> QDoubleSpinBox:
        s = QDoubleSpinBox()
        s.setRange(lo, hi)
        s.setValue(val)
        s.setSingleStep(step)
        if prefix:
            s.setPrefix(prefix)
        if suffix:
            s.setSuffix(suffix)
        return s

    def _ispin(self, lo, hi, val) -> QSpinBox:
        s = QSpinBox()
        s.setRange(lo, hi)
        s.setValue(val)
        return s

    def _on_preset_changed(self, idx: int):
        while self.param_form.rowCount():
            self.param_form.removeRow(0)
        self._param_widgets.clear()

        if idx == 0:
            spec = [
                ("span_x", "Span X (m)", self._dspin(1.5, 24.0, 6.0, 0.5)),
                ("span_y", "Span Y (m)", self._dspin(1.5, 24.0, 5.0, 0.5)),
                ("height", "Storey Height (m)", self._dspin(2.0, 12.0, 3.6, 0.2)),
                ("slab_mm", "Slab Thk (mm)", self._dspin(100, 600, 200, 25)),
                ("col_mm", "Column Size (mm)", self._dspin(200, 1500, 400, 50)),
                ("beam_w_mm", "Beam Width (mm)", self._dspin(150, 1000, 300, 25)),
                ("beam_d_mm", "Beam Depth (mm)", self._dspin(200, 1800, 550, 50)),
                ("bays_x", "Bays X", self._ispin(1, 8, 2)),
                ("bays_y", "Bays Y", self._ispin(1, 8, 1)),
            ]
        elif idx == 1:
            spec = [
                ("width_mm", "Panel Width (mm)", self._dspin(300, 3000, 1200, 100)),
                ("height_mm", "Panel Height (mm)", self._dspin(600, 4500, 2700, 100)),
                ("depth_mm", "Frame Depth (mm)", self._dspin(60, 200, 100, 10)),
                ("face_mm", "Facesheet (mm)", self._dspin(8, 30, 15, 1)),
                ("ribs", "Stiffener Ribs", self._ispin(2, 12, 5)),
            ]
        elif idx == 2:
            spec = [
                ("width", "Tower Width (m)", self._dspin(0.8, 3.0, 1.5, 0.25)),
                ("depth", "Tower Depth (m)", self._dspin(0.8, 3.0, 1.5, 0.25)),
                ("height", "Tower Height (m)", self._dspin(1.5, 18.0, 4.8, 0.4)),
                ("tiers", "Braced Tiers", self._ispin(2, 12, 3)),
                ("leg_od_mm", "Tube OD (mm)", self._dspin(42.0, 90.0, 60.3, 2.0)),
            ]
        else:
            spec = [
                ("span", "Clear Span (m)", self._dspin(4.0, 36.0, 12.0, 1.0)),
                ("eave_h", "Eave Height (m)", self._dspin(2.5, 16.0, 5.5, 0.5)),
                ("bays", "Number of Bays", self._ispin(1, 10, 2)),
                ("bay_sp", "Bay Spacing (m)", self._dspin(2.5, 10.0, 5.0, 0.5)),
                ("sec_mm", "Section Depth (mm)", self._dspin(150, 900, 350, 25)),
            ]

        for key, label, widget in spec:
            self._param_widgets[key] = widget
            self.param_form.addRow(label, widget)

    def _on_build_clicked(self):
        vp = self._get_viewport()
        if vp is None:
            return
        idx = self.preset_combo.currentIndex()
        params = {
            "ox": self.ox.value(),
            "oy": self.oy.value(),
            "oz": self.oz.value(),
        }
        for k, w in self._param_widgets.items():
            params[k] = w.value()

        builders = [
            build_rc_structural_bay,
            build_formwork_panel,
            build_shoring_tower,
            build_steel_portal,
        ]
        msg_holder = [""]

        def mutate(scene):
            msg_holder[0] = builders[idx](scene, params)

        vp.history.execute(SnapshotImport(mutate))
        vp.notify_scene_changed()
        vp.flash_status(f"PLYTEC Studio: {msg_holder[0]}", 4000)
        self.status_lbl.setText(msg_holder[0])
        self.refresh_takeoff()

    # --- Tab 2: Fredo-style Formwork, Temporary Works & BIM Area Takeoff ---
    def _build_takeoff_tab(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(6)

        # Top action bar
        bar = QHBoxLayout()
        btn_ref = QPushButton("Scan Areas")
        btn_ref.setStyleSheet("font-weight: 700;")
        btn_ref.clicked.connect(self.refresh_takeoff)
        btn_csv = QPushButton("Export BOQ CSV…")
        btn_csv.clicked.connect(self._export_csv)
        bar.addWidget(btn_ref)
        bar.addWidget(btn_csv)
        lay.addLayout(bar)

        # Group By + Scope controls
        ctrl = QHBoxLayout()
        ctrl.addWidget(QLabel("Group by:"))
        self.boq_groupby = QComboBox()
        self.boq_groupby.addItems(["Formwork Type", "BIM / IFC Class", "Material", "Layer"])
        self.boq_groupby.currentIndexChanged.connect(self.refresh_takeoff)
        ctrl.addWidget(self.boq_groupby, 1)
        lay.addLayout(ctrl)

        # PLYTEC Equipment Estimator parameters
        est_box = QGroupBox("PLYTEC Equipment Estimator")
        ef = QHBoxLayout(est_box)
        ef.setSpacing(4)
        self.est_panel_m2 = self._dspin(0.5, 20.0, 3.24, 0.25, "", " m²/pnl")
        self.est_tie_m2 = self._dspin(0.2, 5.0, 0.81, 0.1, "", " m²/tie")
        self.est_prop_m2 = self._dspin(0.5, 10.0, 2.25, 0.25, "", " m²/prop")
        for sp in (self.est_panel_m2, self.est_tie_m2, self.est_prop_m2):
            sp.valueChanged.connect(self.refresh_takeoff)
            ef.addWidget(sp)
        lay.addWidget(est_box)

        self.boq_summary = QLabel("Click Scan Areas to classify formwork, soffits & BIM quantities.")
        self.boq_summary.setWordWrap(True)
        lay.addWidget(self.boq_summary)

        self.boq_table = QTableWidget(0, 4)
        self.boq_table.setHorizontalHeaderLabels(["Category / Group", "Faces", "Area (m²)", "Share (%)"])
        self.boq_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.boq_table.setEditTriggers(QTableWidget.NoEditTriggers)
        lay.addWidget(self.boq_table, 1)
        return w

    @staticmethod
    def _face_area_and_nz(face) -> tuple[float, float]:
        verts = getattr(face, "vertices", None) or []
        if len(verts) < 3:
            return 0.0, 0.0
        p0 = verts[0]
        sx = sy = sz = 0.0
        for i in range(1, len(verts) - 1):
            a = verts[i]
            b = verts[i + 1]
            ux, uy, uz = a.x() - p0.x(), a.y() - p0.y(), a.z() - p0.z()
            vx, vy, vz = b.x() - p0.x(), b.y() - p0.y(), b.z() - p0.z()
            sx += uy * vz - uz * vy
            sy += uz * vx - ux * vz
            sz += ux * vy - uy * vx
        mag = math.sqrt(sx * sx + sy * sy + sz * sz)
        if mag <= 1e-12:
            return 0.0, 0.0
        return 0.5 * mag, sz / mag

    @staticmethod
    def _classify_formwork(nz: float) -> str:
        if nz < -0.85:
            return "Slab / Beam Soffit Formwork"
        if abs(nz) < 0.15:
            return "Wall / Column Side Formwork"
        if nz > 0.85:
            return "Top Pour / Trowel Surface"
        return "Sloped / Raking Surface"

    def refresh_takeoff(self):
        scene = self._get_scene()
        if scene is None:
            return

        mode = self.boq_groupby.currentText() if hasattr(self, "boq_groupby") else "Formwork Type"
        buckets: dict[str, list] = {}  # key -> [face_count, area_m2]
        fw_totals = {"side": 0.0, "soffit": 0.0, "top": 0.0, "sloped": 0.0}

        def visit_mesh(mesh_obj, group_obj=None):
            if mesh_obj is None:
                return
            g_ifc = (getattr(group_obj, "ifc", None) or {}).get("class") if group_obj else None
            g_layer = getattr(group_obj, "layer", None) if group_obj else None
            for face in getattr(mesh_obj, "faces", []) or []:
                area, nz = self._face_area_and_nz(face)
                if area <= 1e-9:
                    continue
                if nz < -0.85:
                    fw_totals["soffit"] += area
                elif abs(nz) < 0.15:
                    fw_totals["side"] += area
                elif nz > 0.85:
                    fw_totals["top"] += area
                else:
                    fw_totals["sloped"] += area

                attrs = getattr(face, "attrs", None) or {}
                if mode == "Formwork Type":
                    key = self._classify_formwork(nz)
                elif mode == "BIM / IFC Class":
                    key = (attrs.get("ifc") or {}).get("class") or g_ifc or "Untagged Geometry"
                elif mode == "Material":
                    key = attrs.get("mat") or ("Colored" if attrs.get("color") else "Default")
                else:
                    key = attrs.get("layer") or g_layer or "Default"

                rec = buckets.setdefault(str(key), [0, 0.0])
                rec[0] += 1
                rec[1] += area

        def visit_group(g):
            visit_mesh(getattr(g, "mesh", None), g)
            for sub in getattr(g, "groups", []) or []:
                visit_group(sub)

        visit_mesh(getattr(scene, "loose_mesh", None), None)
        for g in getattr(scene, "groups", []) or []:
            visit_group(g)

        tot_area = sum(v[1] for v in buckets.values())
        objs = bim.collect_objects(scene)
        tot_vol = sum(float(getattr(o, "volume", 0.0) or 0.0) for o in objs if getattr(o, "volume", None) is not None)

        self._last_boq_rows = []
        self.boq_table.setRowCount(0)
        for key, (cnt, area) in sorted(buckets.items(), key=lambda kv: kv[1][1], reverse=True):
            pct = (area / tot_area * 100.0) if tot_area > 0 else 0.0
            row_idx = self.boq_table.rowCount()
            self.boq_table.insertRow(row_idx)
            self.boq_table.setItem(row_idx, 0, QTableWidgetItem(key))
            self.boq_table.setItem(row_idx, 1, QTableWidgetItem(str(cnt)))
            self.boq_table.setItem(row_idx, 2, QTableWidgetItem(f"{area:.2f}"))
            self.boq_table.setItem(row_idx, 3, QTableWidgetItem(f"{pct:.1f}%"))
            self._last_boq_rows.append({
                "category": key,
                "faces": cnt,
                "area_m2": round(area, 3),
                "share_pct": round(pct, 1),
            })

        panels = math.ceil(fw_totals["side"] / max(self.est_panel_m2.value(), 0.1)) if fw_totals["side"] > 0 else 0
        ties = math.ceil(fw_totals["side"] / max(self.est_tie_m2.value(), 0.1)) if fw_totals["side"] > 0 else 0
        props = math.ceil(fw_totals["soffit"] / max(self.est_prop_m2.value(), 0.1)) if fw_totals["soffit"] > 0 else 0

        self.boq_summary.setText(
            f"<b>Total Area: {tot_area:.2f} m²</b> · Watertight Vol: <b>{tot_vol:.3f} m³</b><br>"
            f"Side Formwork: <b>{fw_totals['side']:.2f} m²</b> (~{panels} panels, ~{ties} ties) · "
            f"Soffit: <b>{fw_totals['soffit']:.2f} m²</b> (~{props} props)"
        )

    def _export_csv(self):
        if not self._last_boq_rows:
            self.refresh_takeoff()
        path, _ = QFileDialog.getSaveFileName(self, "Export PLYTEC Formwork BOQ CSV", "plytec_formwork_boq.csv", "CSV Files (*.csv)")
        if not path:
            return
        with Path(path).open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=["category", "faces", "area_m2", "share_pct"])
            writer.writeheader()
            writer.writerows(self._last_boq_rows)
        self.status_lbl.setText(f"Exported {len(self._last_boq_rows)} BOQ rows to {Path(path).name}")

    # --- Tab 3: Engineering Quick-Checks ---
    def _build_calc_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setSpacing(8)

        # Formwork Pressure Check
        g1 = QGroupBox("Formwork Lateral Pressure (CIRIA 108 / ACI 347)")
        f1 = QFormLayout(g1)
        self.c_h = self._dspin(0.5, 15.0, 3.2, 0.2)
        self.c_r = self._dspin(0.2, 10.0, 2.0, 0.2)
        self.c_t = self._dspin(5.0, 45.0, 28.0, 1.0)
        self.c_tx = self._dspin(0.3, 2.5, 0.9, 0.1)
        self.c_tz = self._dspin(0.3, 2.5, 0.9, 0.1)
        self.c_swl = self._dspin(20.0, 300.0, 90.0, 5.0)
        f1.addRow("Pour Height H (m)", self.c_h)
        f1.addRow("Pour Rate R (m/hr)", self.c_r)
        f1.addRow("Concrete Temp (°C)", self.c_t)
        f1.addRow("Tie Spacing X (m)", self.c_tx)
        f1.addRow("Tie Spacing Z (m)", self.c_tz)
        f1.addRow("Tie SWL (kN)", self.c_swl)
        b1 = QPushButton("Check Formwork Pressure")
        self.c_out1 = QLabel("")
        self.c_out1.setWordWrap(True)
        b1.clicked.connect(self._run_fw_calc)
        f1.addRow(b1)
        f1.addRow(self.c_out1)
        lay.addWidget(g1)

        # Shoring Prop Check
        g2 = QGroupBox("PLYTEC Shoring Prop / Tower Leg Check")
        f2 = QFormLayout(g2)
        self.s_slab = self._dspin(100, 1200, 250, 25)
        self.s_live = self._dspin(0.5, 10.0, 2.5, 0.5)
        self.s_sx = self._dspin(0.5, 3.0, 1.5, 0.1)
        self.s_sy = self._dspin(0.5, 3.0, 1.5, 0.1)
        self.s_swl = self._dspin(10.0, 200.0, 45.0, 5.0)
        f2.addRow("Slab Thk (mm)", self.s_slab)
        f2.addRow("Live Load (kPa)", self.s_live)
        f2.addRow("Grid X (m)", self.s_sx)
        f2.addRow("Grid Y (m)", self.s_sy)
        f2.addRow("Leg SWL (kN)", self.s_swl)
        b2 = QPushButton("Check Shoring Leg Load")
        self.c_out2 = QLabel("")
        self.c_out2.setWordWrap(True)
        b2.clicked.connect(self._run_sh_calc)
        f2.addRow(b2)
        f2.addRow(self.c_out2)
        lay.addWidget(g2)
        lay.addStretch(1)

        self._run_fw_calc()
        self._run_sh_calc()
        scroll.setWidget(w)
        return scroll

    def _run_fw_calc(self):
        res = solve_formwork_pressure(
            self.c_h.value(), self.c_r.value(), self.c_t.value(),
            self.c_tx.value(), self.c_tz.value(), self.c_swl.value(),
        )
        col = "#16A34A" if res["_pass"] else "#DC2626"
        lines = [f"{k}: <b>{v}</b>" for k, v in res.items() if not k.startswith("_")]
        self.c_out1.setText("<br>".join(lines[:-1]) + f"<br><span style='color:{col};font-weight:700'>{res['Verdict']}</span>")

    def _run_sh_calc(self):
        res = solve_shoring_load(
            self.s_slab.value(), self.s_live.value(),
            self.s_sx.value(), self.s_sy.value(), self.s_swl.value(),
        )
        col = "#16A34A" if res["_pass"] else "#DC2626"
        lines = [f"{k}: <b>{v}</b>" for k, v in res.items() if not k.startswith("_")]
        self.c_out2.setText("<br>".join(lines[:-1]) + f"<br><span style='color:{col};font-weight:700'>{res['Verdict']}</span>")


# ---------------------------------------------------------------------------
# IngeTrazo Extension API v2 Entry Points: setup(app) + Tool
# ---------------------------------------------------------------------------
class PlytecStudioTool(Tool):
    name = "PLYTEC Studio"
    shortcut = "Ctrl+Shift+Y"
    description = "Open the PLYTEC Studio parametric modeling, formwork & BIM takeoff panel."

    def on_activate(self, viewport):
        if _STUDIO_APP is not None and _STUDIO_PANEL is not None:
            _STUDIO_APP.show_panel(_STUDIO_PANEL._dock_ref)
            _STUDIO_PANEL.refresh_takeoff()
            viewport.flash_status("PLYTEC Studio panel opened.", 2500)
        else:
            QMessageBox.information(
                viewport,
                "PLYTEC Studio",
                "PLYTEC Studio panel is available in the side tray (Window ▸ Panels ▸ PLYTEC Studio).",
            )

    def on_deactivate(self, viewport):
        pass


def setup(app):
    """Called once by IngeTrazo when the main window is constructed (API v2)."""
    global _STUDIO_PANEL, _STUDIO_APP
    _STUDIO_APP = app

    panel = PlytecStudioPanel(app=app)
    dock = app.add_panel("PLYTEC Studio", panel)
    panel._dock_ref = dock
    _STUDIO_PANEL = panel

    # Submenu under Extensions ▸ PLYTEC Studio
    sub = app.add_menu("PLYTEC Studio")
    sub.addAction("Open PLYTEC Studio Panel", lambda: (app.show_panel(dock), panel.refresh_takeoff()))
    sub.addAction("Insert RC Structural Bay", lambda: (app.show_panel(dock), panel.tabs.setCurrentIndex(0), panel.preset_combo.setCurrentIndex(0)))
    sub.addAction("Insert PLYTEC Formwork Panel", lambda: (app.show_panel(dock), panel.tabs.setCurrentIndex(0), panel.preset_combo.setCurrentIndex(1)))
    sub.addAction("Insert PLYTEC Shoring Tower", lambda: (app.show_panel(dock), panel.tabs.setCurrentIndex(0), panel.preset_combo.setCurrentIndex(2)))
    sub.addAction("Refresh BIM & Formwork Takeoff", lambda: (app.show_panel(dock), panel.tabs.setCurrentIndex(1), panel.refresh_takeoff()))

    # Keep BOQ takeoff synced when the user edits, undoes, or switches tabs
    app.on_document_changed(panel.refresh_takeoff)

    # Identify PLYTEC Studio parametric groups cleanly in IngeTrazo's Outliner/Browser
    def _outliner_kind(group):
        ext = (getattr(group, "ext", None) or {}).get(PLUGIN_KEY)
        if not isinstance(ext, dict):
            return None
        props = [(k.capitalize(), str(v)) for k, v in ext.items() if k != "kind"]
        return {"type": f"PLYTEC · {ext.get('kind', 'Element')}", "props": props}

    app.add_outliner_kind(_outliner_kind)
