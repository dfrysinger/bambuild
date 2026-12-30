#!/usr/bin/env python3
"""Generate workspace/slicer_schema.json from Bambu Studio source and/or installed app bundle.

Supports two complementary sources (can be combined):
  1. `--source-dir /path/to/BambuStudio`: parses C++ PrintConfig.cpp & Tab.cpp for exact
     upstream types, bounds, enums, labels, tooltips, and object/plate override flags.
  2. `--app /Applications/BambuStudio.app`: introspects Resources/profiles/BBL/{process,machine,filament}/*.json
     to discover every key and observed enum value shipped in the installed build.

Zero external dependencies (Python 3 stdlib only).
"""
import argparse
import json
import os
import plistlib
import re
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)
from bambu_core.bambu_profiles import _SKIP_EXTRA_KEYS  # noqa: E402

DEFAULT_OUT = os.path.join(REPO_ROOT, "workspace", "slicer_schema.json")
DEFAULT_APP = os.environ.get("BSGUI_APP") or "/Applications/BambuStudio.app"

# Curated semantic metadata for Bambu Studio's core & advanced settings.
# Combined automatically with C++ source extraction (when --source-dir is passed) and
# live profile introspection (from --app) so every single key gets accurate type,
# unit, bounds, enum labels, scope legality, tab/group placement, and dependencies.
CURATED_FIELDS = [
    # ==================== QUALITY ====================
    {"key": "layer_height", "label": "Layer height", "tab": "quality", "group": "Layer height", "tier": "essential",
     "type": "float", "unit": "mm", "min": 0.04, "max": 0.64, "step": 0.02, "scopes": ["project"],
     "aliases": ["resolution", "thickness", "detail"],
     "tooltip": "Thickness of each printed layer (smaller = finer detail, slower print)."},
    {"key": "initial_layer_print_height", "label": "First layer height", "tab": "quality", "group": "Layer height", "tier": "essential",
     "type": "float", "unit": "mm", "min": 0.08, "max": 0.6, "step": 0.02, "scopes": ["project"],
     "aliases": ["first layer"],
     "tooltip": "Height of the first layer on the build plate for reliable bed adhesion."},
    {"key": "adaptive_layer_height", "label": "Adaptive layer height", "tab": "quality", "group": "Layer height", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"], "aliases": ["variable layer"],
     "tooltip": "Automatically vary layer height on curved slopes for smoother surfaces."},

    {"key": "line_width", "label": "Default line width", "tab": "quality", "group": "Line width", "tier": "standard",
     "type": "float_or_percent", "unit": "mm", "min": 0.1, "max": 2.0, "step": 0.02, "scopes": ["project", "object", "part"],
     "tooltip": "Default extrusion line width (mm or % of nozzle diameter)."},
    {"key": "initial_layer_line_width", "label": "First layer line width", "tab": "quality", "group": "Line width", "tier": "standard",
     "type": "float_or_percent", "unit": "mm", "min": 0.1, "max": 2.0, "step": 0.02, "scopes": ["project"]},
    {"key": "outer_wall_line_width", "label": "Outer wall width", "tab": "quality", "group": "Line width", "tier": "standard",
     "type": "float_or_percent", "unit": "mm", "min": 0.1, "max": 2.0, "step": 0.02, "scopes": ["project", "object", "part"]},
    {"key": "inner_wall_line_width", "label": "Inner wall width", "tab": "quality", "group": "Line width", "tier": "advanced",
     "type": "float_or_percent", "unit": "mm", "min": 0.1, "max": 2.0, "step": 0.02, "scopes": ["project", "object", "part"]},
    {"key": "top_surface_line_width", "label": "Top surface width", "tab": "quality", "group": "Line width", "tier": "advanced",
     "type": "float_or_percent", "unit": "mm", "min": 0.1, "max": 2.0, "step": 0.02, "scopes": ["project", "object", "part"]},
    {"key": "sparse_infill_line_width", "label": "Sparse infill width", "tab": "quality", "group": "Line width", "tier": "advanced",
     "type": "float_or_percent", "unit": "mm", "min": 0.1, "max": 2.0, "step": 0.02, "scopes": ["project", "object", "part"]},
    {"key": "internal_solid_infill_line_width", "label": "Solid infill width", "tab": "quality", "group": "Line width", "tier": "advanced",
     "type": "float_or_percent", "unit": "mm", "min": 0.1, "max": 2.0, "step": 0.02, "scopes": ["project", "object", "part"]},
    {"key": "support_line_width", "label": "Support width", "tab": "quality", "group": "Line width", "tier": "advanced",
     "type": "float_or_percent", "unit": "mm", "min": 0.1, "max": 2.0, "step": 0.02, "scopes": ["project", "object"]},

    {"key": "seam_position", "label": "Seam position", "tab": "quality", "group": "Seam", "tier": "essential",
     "type": "enum", "scopes": ["project", "object"], "aliases": ["z-seam", "z seam"],
     "enum_options": [
         {"value": "nearest", "label": "Nearest"},
         {"value": "aligned", "label": "Aligned"},
         {"value": "back", "label": "Back"},
         {"value": "random", "label": "Random"},
     ],
     "tooltip": "Controls where each perimeter loop starts and stops (the Z-seam)."},
    {"key": "seam_slope_type", "label": "Scarf joint seam", "tab": "quality", "group": "Seam", "tier": "standard",
     "type": "enum", "scopes": ["project", "object"], "aliases": ["scarf", "scarf seam"],
     "enum_options": [
         {"value": "none", "label": "None"},
         {"value": "external", "label": "Contour"},
         {"value": "all", "label": "Contour and hole"},
     ],
     "tooltip": "Tapered scarf ramp to hide vertical Z-seams on smooth curved walls."},
    {"key": "seam_slope_conditional", "label": "Conditional scarf", "tab": "quality", "group": "Seam", "tier": "advanced",
     "type": "bool", "scopes": ["project", "object"],
     "depends_on": {"seam_slope_type": {"ne": "none"}}},
    {"key": "seam_slope_start_height", "label": "Scarf start height", "tab": "quality", "group": "Seam", "tier": "advanced",
     "type": "percent", "unit": "%", "min": 0, "max": 100, "step": 5, "scopes": ["project", "object"],
     "depends_on": {"seam_slope_type": {"ne": "none"}}},
    {"key": "seam_slope_entire_loop", "label": "Scarf entire loop", "tab": "quality", "group": "Seam", "tier": "advanced",
     "type": "bool", "scopes": ["project", "object"],
     "depends_on": {"seam_slope_type": {"ne": "none"}}},
    {"key": "seam_slope_min_length", "label": "Scarf length", "tab": "quality", "group": "Seam", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 1, "max": 50, "step": 1, "scopes": ["project", "object"],
     "depends_on": {"seam_slope_type": {"ne": "none"}}},
    {"key": "seam_slope_steps", "label": "Scarf steps", "tab": "quality", "group": "Seam", "tier": "advanced",
     "type": "int", "min": 2, "max": 50, "step": 1, "scopes": ["project", "object"],
     "depends_on": {"seam_slope_type": {"ne": "none"}}},
    {"key": "seam_gap", "label": "Seam gap", "tab": "quality", "group": "Seam", "tier": "advanced",
     "type": "float_or_percent", "unit": "%", "min": 0, "max": 50, "step": 1, "scopes": ["project", "object"]},

    {"key": "elefant_foot_compensation", "label": "Elephant foot compensation", "tab": "quality", "group": "Precision", "tier": "essential",
     "type": "float", "unit": "mm", "min": 0.0, "max": 1.0, "step": 0.02, "scopes": ["project", "object"],
     "aliases": ["elephant foot", "first layer squish"],
     "tooltip": "Insets the first layer inward to prevent bottom-edge bulging."},
    {"key": "xy_hole_compensation", "label": "X-Y hole compensation", "tab": "quality", "group": "Precision", "tier": "standard",
     "type": "float", "unit": "mm", "min": -1.0, "max": 1.0, "step": 0.02, "scopes": ["project", "object"],
     "aliases": ["hole tolerance", "bolt fit"],
     "tooltip": "Grow or shrink inner holes to dial in bolt/bearing clearance."},
    {"key": "xy_contour_compensation", "label": "X-Y contour compensation", "tab": "quality", "group": "Precision", "tier": "standard",
     "type": "float", "unit": "mm", "min": -1.0, "max": 1.0, "step": 0.02, "scopes": ["project", "object"],
     "aliases": ["outer tolerance", "fit"]},
    {"key": "precise_outer_wall", "label": "Precise wall", "tab": "quality", "group": "Precision", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"]},
    {"key": "resolution", "label": "Resolution", "tab": "quality", "group": "Precision", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0.0, "max": 0.2, "step": 0.002, "scopes": ["project"]},
    {"key": "enable_arc_fitting", "label": "Arc fitting", "tab": "quality", "group": "Precision", "tier": "advanced",
     "type": "bool", "scopes": ["project"]},
    {"key": "slice_closing_radius", "label": "Slice gap closing radius", "tab": "quality", "group": "Precision", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0.0, "max": 0.5, "step": 0.005, "scopes": ["project", "object"]},

    {"key": "ironing_type", "label": "Ironing type", "tab": "quality", "group": "Ironing", "tier": "essential",
     "type": "enum", "scopes": ["project", "object", "part"], "aliases": ["smooth top", "ironing"],
     "enum_options": [
         {"value": "no ironing", "label": "No ironing"},
         {"value": "top", "label": "Top surfaces"},
         {"value": "topmost", "label": "Topmost surface"},
         {"value": "solid", "label": "All solid layers"},
     ],
     "tooltip": "Pass the hot nozzle over flat top surfaces for a glossy smooth finish."},
    {"key": "ironing_pattern", "label": "Ironing pattern", "tab": "quality", "group": "Ironing", "tier": "standard",
     "type": "enum", "scopes": ["project", "object", "part"],
     "depends_on": {"ironing_type": {"ne": "no ironing"}},
     "enum_options": [
         {"value": "zig-zag", "label": "Rectilinear"},
         {"value": "concentric", "label": "Concentric"},
     ]},
    {"key": "ironing_speed", "label": "Ironing speed", "tab": "quality", "group": "Ironing", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 5, "max": 150, "step": 5, "scopes": ["project", "object", "part"],
     "depends_on": {"ironing_type": {"ne": "no ironing"}}},
    {"key": "ironing_flow", "label": "Ironing flow", "tab": "quality", "group": "Ironing", "tier": "advanced",
     "type": "percent", "unit": "%", "min": 0, "max": 40, "step": 1, "scopes": ["project", "object", "part"],
     "depends_on": {"ironing_type": {"ne": "no ironing"}}},
    {"key": "ironing_spacing", "label": "Ironing line spacing", "tab": "quality", "group": "Ironing", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0.05, "max": 0.5, "step": 0.01, "scopes": ["project", "object", "part"],
     "depends_on": {"ironing_type": {"ne": "no ironing"}}},

    {"key": "wall_generator", "label": "Wall generator", "tab": "quality", "group": "Wall generator", "tier": "standard",
     "type": "enum", "scopes": ["project", "object"], "aliases": ["arachne", "thin walls"],
     "enum_options": [
         {"value": "classic", "label": "Classic"},
         {"value": "arachne", "label": "Arachne"},
     ],
     "tooltip": "Arachne produces variable-width walls for crisp thin details and text."},
    {"key": "wall_sequence", "label": "Order of walls", "tab": "quality", "group": "Wall generator", "tier": "standard",
     "type": "enum", "scopes": ["project", "object"],
     "enum_options": [
         {"value": "inner wall/outer wall", "label": "Inner / Outer"},
         {"value": "outer wall/inner wall", "label": "Outer / Inner"},
     ]},
    {"key": "bridge_flow", "label": "Bridge flow", "tab": "quality", "group": "Bridging", "tier": "advanced",
     "type": "float", "min": 0.5, "max": 1.5, "step": 0.05, "scopes": ["project", "object"]},
    {"key": "thick_bridges", "label": "Thick bridges", "tab": "quality", "group": "Bridging", "tier": "advanced",
     "type": "bool", "scopes": ["project", "object"]},
    {"key": "detect_overhang_wall", "label": "Detect overhang walls", "tab": "quality", "group": "Overhangs", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"]},

    # Z contouring (OrcaSlicer 2.4+ C++ feature; gated by engine probe so hidden on Bambu Studio)
    {"key": "zaa_enabled", "label": "Z contouring", "tab": "quality", "group": "Z contouring", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"], "aliases": ["z-aliasing", "z anti-aliasing", "stair stepping"],
     "tooltip": "Z-axis anti-aliasing (OrcaSlicer 2.4+): contours shallow sloped top surfaces using micro-Z adjustments to smooth out stair-stepping."},
    {"key": "zaa_min_z", "label": "Minimum Z height", "tab": "quality", "group": "Z contouring", "tier": "standard",
     "type": "float", "unit": "mm", "min": 0.01, "max": 0.4, "step": 0.01, "scopes": ["project", "object"],
     "depends_on": {"zaa_enabled": "1"},
     "tooltip": "Minimum local contoured layer height allowed when Z contouring is active."},
    {"key": "zaa_minimize_perimeter_height", "label": "Minimize wall height angle", "tab": "quality", "group": "Z contouring", "tier": "standard",
     "type": "float", "unit": "°", "min": 0, "max": 90, "step": 1, "scopes": ["project", "object"],
     "depends_on": {"zaa_enabled": "1"},
     "tooltip": "Maximum slope angle (degrees) where Z contouring reduces outer wall height to blend shallow slopes smoothly."},
    {"key": "zaa_dont_alternate_fill_direction", "label": "Don't alternate fill direction", "tab": "quality", "group": "Z contouring", "tier": "advanced",
     "type": "bool", "scopes": ["project", "object"],
     "depends_on": {"zaa_enabled": "1"},
     "tooltip": "Keep top surface infill direction consistent across Z-contoured layers for a more uniform sheen."},

    # ==================== STRENGTH ====================
    {"key": "wall_loops", "label": "Wall loops", "tab": "strength", "group": "Walls", "tier": "essential",
     "type": "int", "min": 0, "max": 25, "step": 1, "scopes": ["project", "object", "part"],
     "aliases": ["perimeters", "shells", "walls"],
     "tooltip": "Number of perimeter loops — the biggest lever for part strength."},
    {"key": "detect_thin_wall", "label": "Detect thin wall", "tab": "strength", "group": "Walls", "tier": "standard",
     "type": "bool", "scopes": ["project", "object", "part"]},
    {"key": "top_shell_layers", "label": "Top shell layers", "tab": "strength", "group": "Top/bottom shells", "tier": "essential",
     "type": "int", "min": 0, "max": 30, "step": 1, "scopes": ["project", "object", "part"],
     "aliases": ["top layers"]},
    {"key": "top_shell_thickness", "label": "Top shell thickness", "tab": "strength", "group": "Top/bottom shells", "tier": "standard",
     "type": "float", "unit": "mm", "min": 0.0, "max": 10.0, "step": 0.1, "scopes": ["project", "object", "part"]},
    {"key": "bottom_shell_layers", "label": "Bottom shell layers", "tab": "strength", "group": "Top/bottom shells", "tier": "essential",
     "type": "int", "min": 0, "max": 30, "step": 1, "scopes": ["project", "object", "part"],
     "aliases": ["bottom layers"]},
    {"key": "bottom_shell_thickness", "label": "Bottom shell thickness", "tab": "strength", "group": "Top/bottom shells", "tier": "standard",
     "type": "float", "unit": "mm", "min": 0.0, "max": 10.0, "step": 0.1, "scopes": ["project", "object", "part"]},
    {"key": "top_surface_pattern", "label": "Top surface pattern", "tab": "strength", "group": "Top/bottom shells", "tier": "standard",
     "type": "enum", "scopes": ["project", "object", "part"],
     "enum_options": [
         {"value": "monotonic", "label": "Monotonic"},
         {"value": "monotonicline", "label": "Monotonic line"},
         {"value": "zig-zag", "label": "Rectilinear"},
         {"value": "alignedrectilinear", "label": "Aligned rectilinear"},
         {"value": "concentric", "label": "Concentric"},
         {"value": "hilbertcurve", "label": "Hilbert curve"},
         {"value": "archimedeanchords", "label": "Archimedean chords"},
         {"value": "octagramspiral", "label": "Octagram spiral"},
     ]},
    {"key": "bottom_surface_pattern", "label": "Bottom surface pattern", "tab": "strength", "group": "Top/bottom shells", "tier": "standard",
     "type": "enum", "scopes": ["project", "object", "part"],
     "enum_options": [
         {"value": "monotonic", "label": "Monotonic"},
         {"value": "monotonicline", "label": "Monotonic line"},
         {"value": "zig-zag", "label": "Rectilinear"},
         {"value": "concentric", "label": "Concentric"},
         {"value": "hilbertcurve", "label": "Hilbert curve"},
         {"value": "archimedeanchords", "label": "Archimedean chords"},
         {"value": "octagramspiral", "label": "Octagram spiral"},
     ]},

    {"key": "sparse_infill_density", "label": "Sparse infill density", "tab": "strength", "group": "Sparse infill", "tier": "essential",
     "type": "percent", "unit": "%", "min": 0, "max": 100, "step": 5, "scopes": ["project", "object", "part"],
     "aliases": ["infill", "infill percent", "fill density"],
     "tooltip": "Percentage of internal volume filled with sparse infill."},
    {"key": "sparse_infill_pattern", "label": "Sparse infill pattern", "tab": "strength", "group": "Sparse infill", "tier": "essential",
     "type": "enum", "scopes": ["project", "object", "part"], "aliases": ["gyroid", "grid", "infill pattern"],
     "enum_options": [
         {"value": "grid", "label": "Grid"},
         {"value": "gyroid", "label": "Gyroid"},
         {"value": "crosshatch", "label": "Cross Hatch"},
         {"value": "cubic", "label": "Cubic"},
         {"value": "adaptivecubic", "label": "Adaptive Cubic"},
         {"value": "supportcubic", "label": "Support Cubic"},
         {"value": "triangles", "label": "Triangles"},
         {"value": "tri-hexagon", "label": "Tri-Hexagon"},
         {"value": "honeycomb", "label": "Honeycomb"},
         {"value": "3dhoneycomb", "label": "3D Honeycomb"},
         {"value": "zig-zag", "label": "Rectilinear"},
         {"value": "line", "label": "Line"},
         {"value": "concentric", "label": "Concentric"},
         {"value": "lightning", "label": "Lightning"},
     ]},
    {"key": "infill_wall_overlap", "label": "Infill/wall overlap", "tab": "strength", "group": "Sparse infill", "tier": "advanced",
     "type": "percent", "unit": "%", "min": 0, "max": 60, "step": 1, "scopes": ["project", "object", "part"]},
    {"key": "infill_direction", "label": "Infill direction", "tab": "strength", "group": "Sparse infill", "tier": "advanced",
     "type": "float", "unit": "°", "min": 0, "max": 180, "step": 15, "scopes": ["project", "object", "part"]},
    {"key": "infill_combination", "label": "Infill combination", "tab": "strength", "group": "Sparse infill", "tier": "advanced",
     "type": "bool", "scopes": ["project", "object", "part"]},

    # ==================== SPEED ====================
    {"key": "initial_layer_speed", "label": "First layer speed", "tab": "speed", "group": "Initial layer", "tier": "standard",
     "type": "float", "unit": "mm/s", "min": 10, "max": 200, "step": 5, "scopes": ["project"]},
    {"key": "initial_layer_infill_speed", "label": "First layer infill speed", "tab": "speed", "group": "Initial layer", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 10, "max": 250, "step": 5, "scopes": ["project"]},
    {"key": "outer_wall_speed", "label": "Outer wall speed", "tab": "speed", "group": "Other layers", "tier": "essential",
     "type": "float", "unit": "mm/s", "min": 10, "max": 500, "step": 10, "scopes": ["project", "object", "part"],
     "tooltip": "Slower outer walls improve surface gloss and dimensional accuracy."},
    {"key": "inner_wall_speed", "label": "Inner wall speed", "tab": "speed", "group": "Other layers", "tier": "standard",
     "type": "float", "unit": "mm/s", "min": 10, "max": 600, "step": 10, "scopes": ["project", "object", "part"]},
    {"key": "sparse_infill_speed", "label": "Sparse infill speed", "tab": "speed", "group": "Other layers", "tier": "standard",
     "type": "float", "unit": "mm/s", "min": 10, "max": 600, "step": 10, "scopes": ["project", "object", "part"]},
    {"key": "internal_solid_infill_speed", "label": "Solid infill speed", "tab": "speed", "group": "Other layers", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 10, "max": 600, "step": 10, "scopes": ["project", "object", "part"]},
    {"key": "top_surface_speed", "label": "Top surface speed", "tab": "speed", "group": "Other layers", "tier": "standard",
     "type": "float", "unit": "mm/s", "min": 10, "max": 400, "step": 10, "scopes": ["project", "object", "part"]},
    {"key": "bridge_speed", "label": "Bridge speed", "tab": "speed", "group": "Other layers", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 5, "max": 200, "step": 5, "scopes": ["project", "object"]},
    {"key": "gap_infill_speed", "label": "Gap infill speed", "tab": "speed", "group": "Other layers", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 10, "max": 400, "step": 10, "scopes": ["project", "object"]},
    {"key": "support_speed", "label": "Support speed", "tab": "speed", "group": "Other layers", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 10, "max": 400, "step": 10, "scopes": ["project", "object"]},
    {"key": "travel_speed", "label": "Travel speed", "tab": "speed", "group": "Travel", "tier": "standard",
     "type": "float", "unit": "mm/s", "min": 50, "max": 1000, "step": 25, "scopes": ["project"]},
    {"key": "slow_down_for_curled_perimeters", "label": "Slow down for overhangs", "tab": "speed", "group": "Overhang speed", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"]},
    {"key": "overhang_1_4_speed", "label": "Overhang 10–25% speed", "tab": "speed", "group": "Overhang speed", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 0, "max": 300, "step": 5, "scopes": ["project", "object"]},
    {"key": "overhang_2_4_speed", "label": "Overhang 25–50% speed", "tab": "speed", "group": "Overhang speed", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 0, "max": 300, "step": 5, "scopes": ["project", "object"]},
    {"key": "overhang_3_4_speed", "label": "Overhang 50–75% speed", "tab": "speed", "group": "Overhang speed", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 0, "max": 300, "step": 5, "scopes": ["project", "object"]},
    {"key": "overhang_4_4_speed", "label": "Overhang 75–100% speed", "tab": "speed", "group": "Overhang speed", "tier": "advanced",
     "type": "float", "unit": "mm/s", "min": 0, "max": 300, "step": 5, "scopes": ["project", "object"]},
    {"key": "default_acceleration", "label": "Normal printing accel", "tab": "speed", "group": "Acceleration", "tier": "advanced",
     "type": "float", "unit": "mm/s²", "min": 500, "max": 25000, "step": 500, "scopes": ["project", "object"]},
    {"key": "outer_wall_acceleration", "label": "Outer wall accel", "tab": "speed", "group": "Acceleration", "tier": "advanced",
     "type": "float", "unit": "mm/s²", "min": 500, "max": 20000, "step": 500, "scopes": ["project", "object"]},
    {"key": "initial_layer_acceleration", "label": "First layer accel", "tab": "speed", "group": "Acceleration", "tier": "advanced",
     "type": "float", "unit": "mm/s²", "min": 100, "max": 10000, "step": 100, "scopes": ["project"]},

    # ==================== SUPPORT ====================
    {"key": "enable_support", "label": "Enable support", "tab": "support", "group": "Support", "tier": "essential",
     "type": "bool", "scopes": ["project", "object"], "aliases": ["supports", "overhang support"],
     "tooltip": "Generate removable support structures under steep overhangs."},
    {"key": "support_type", "label": "Support type", "tab": "support", "group": "Support", "tier": "essential",
     "type": "enum", "scopes": ["project", "object"], "aliases": ["tree support", "normal support"],
     "depends_on": {"enable_support": "1"},
     "enum_options": [
         {"value": "normal(auto)", "label": "Normal (auto)"},
         {"value": "tree(auto)", "label": "Tree (auto)"},
         {"value": "normal(manual)", "label": "Normal (manual)"},
         {"value": "tree(manual)", "label": "Tree (manual)"},
     ]},
    {"key": "support_style", "label": "Support style", "tab": "support", "group": "Support", "tier": "standard",
     "type": "enum", "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"},
     "enum_options": [
         {"value": "default", "label": "Default"},
         {"value": "grid", "label": "Grid"},
         {"value": "snug", "label": "Snug"},
         {"value": "tree_slim", "label": "Tree slim"},
         {"value": "tree_strong", "label": "Tree strong"},
         {"value": "tree_hybrid", "label": "Tree hybrid"},
         {"value": "tree_organic", "label": "Tree organic"},
     ]},
    {"key": "support_threshold_angle", "label": "Threshold angle", "tab": "support", "group": "Support", "tier": "essential",
     "type": "int", "unit": "°", "min": 1, "max": 85, "step": 5, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "support_on_build_plate_only", "label": "On build plate only", "tab": "support", "group": "Support", "tier": "essential",
     "type": "bool", "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "support_critical_regions_only", "label": "Critical regions only", "tab": "support", "group": "Support", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "support_remove_small_overhang", "label": "Remove small overhangs", "tab": "support", "group": "Support", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "support_filament", "label": "Support base filament", "tab": "support", "group": "Filament for supports", "tier": "standard",
     "type": "int", "min": 0, "max": 16, "step": 1, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"},
     "tooltip": "0 = same as model, 1..N = dedicated filament slot."},
    {"key": "support_interface_filament", "label": "Support interface filament", "tab": "support", "group": "Filament for supports", "tier": "standard",
     "type": "int", "min": 0, "max": 16, "step": 1, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"},
     "tooltip": "0 = default, 1..N = dedicated breakaway/PVA interface filament."},
    {"key": "support_top_z_distance", "label": "Top Z distance", "tab": "support", "group": "Advanced support", "tier": "standard",
     "type": "float", "unit": "mm", "min": 0.0, "max": 1.0, "step": 0.02, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "support_bottom_z_distance", "label": "Bottom Z distance", "tab": "support", "group": "Advanced support", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0.0, "max": 1.0, "step": 0.02, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "support_interface_top_layers", "label": "Top interface layers", "tab": "support", "group": "Advanced support", "tier": "advanced",
     "type": "int", "min": 0, "max": 10, "step": 1, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "support_interface_spacing", "label": "Top interface spacing", "tab": "support", "group": "Advanced support", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0.0, "max": 2.0, "step": 0.05, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "support_object_xy_distance", "label": "Support/object XY distance", "tab": "support", "group": "Advanced support", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0.0, "max": 3.0, "step": 0.05, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1"}},
    {"key": "tree_support_branch_angle", "label": "Tree branch angle", "tab": "support", "group": "Tree support", "tier": "advanced",
     "type": "int", "unit": "°", "min": 10, "max": 75, "step": 5, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1", "support_type": {"contains": "tree"}}},
    {"key": "tree_support_branch_diameter", "label": "Tree branch diameter", "tab": "support", "group": "Tree support", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 1.0, "max": 15.0, "step": 0.5, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1", "support_type": {"contains": "tree"}}},
    {"key": "tree_support_wall_count", "label": "Tree wall loops", "tab": "support", "group": "Tree support", "tier": "advanced",
     "type": "int", "min": 0, "max": 5, "step": 1, "scopes": ["project", "object"],
     "depends_on": {"enable_support": "1", "support_type": {"contains": "tree"}}},
    {"key": "raft_layers", "label": "Raft layers", "tab": "support", "group": "Raft", "tier": "standard",
     "type": "int", "min": 0, "max": 10, "step": 1, "scopes": ["project", "object"], "aliases": ["raft"]},

    # ==================== OTHERS (ADHESION, PRIME TOWER, SPECIAL, PLATE) ====================
    {"key": "curr_bed_type", "label": "Bed plate type", "tab": "others", "group": "Bed adhesion", "tier": "essential",
     "type": "enum", "scopes": ["project", "plate"], "aliases": ["build plate", "pei", "supertack", "smooth plate"],
     "enum_options": [
         {"value": "Textured PEI Plate", "label": "Textured PEI Plate"},
         {"value": "High Temp Plate", "label": "Smooth PEI / High Temp"},
         {"value": "Cool Plate", "label": "Cool Plate"},
         {"value": "Supertack Plate", "label": "SuperTack Plate"},
         {"value": "Engineering Plate", "label": "Engineering Plate"},
     ]},
    {"key": "brim_type", "label": "Brim type", "tab": "others", "group": "Bed adhesion", "tier": "essential",
     "type": "enum", "scopes": ["project", "object"], "aliases": ["adhesion", "brim", "mouse ears"],
     "enum_options": [
         {"value": "auto_brim", "label": "Auto"},
         {"value": "no_brim", "label": "No brim"},
         {"value": "outer_only", "label": "Outer brim only"},
         {"value": "inner_only", "label": "Inner brim only"},
         {"value": "outer_and_inner", "label": "Outer & inner"},
         {"value": "brim_ears", "label": "Mouse ear"},
     ]},
    {"key": "brim_width", "label": "Brim width", "tab": "others", "group": "Bed adhesion", "tier": "essential",
     "type": "float", "unit": "mm", "min": 0.0, "max": 30.0, "step": 1.0, "scopes": ["project", "object"],
     "depends_on": {"brim_type": {"ne": "no_brim"}}},
    {"key": "brim_object_gap", "label": "Brim-object gap", "tab": "others", "group": "Bed adhesion", "tier": "standard",
     "type": "float", "unit": "mm", "min": 0.0, "max": 2.0, "step": 0.05, "scopes": ["project", "object"],
     "depends_on": {"brim_type": {"ne": "no_brim"}}},
    {"key": "skirt_loops", "label": "Skirt loops", "tab": "others", "group": "Bed adhesion", "tier": "standard",
     "type": "int", "min": 0, "max": 10, "step": 1, "scopes": ["project"]},

    {"key": "enable_prime_tower", "label": "Enable prime tower", "tab": "others", "group": "Prime tower", "tier": "essential",
     "type": "bool", "scopes": ["project"], "aliases": ["wipe tower", "purge tower"]},
    {"key": "prime_tower_width", "label": "Prime tower width", "tab": "others", "group": "Prime tower", "tier": "standard",
     "type": "float", "unit": "mm", "min": 10, "max": 100, "step": 5, "scopes": ["project"],
     "depends_on": {"enable_prime_tower": "1"}},
    {"key": "prime_volume", "label": "Prime volume", "tab": "others", "group": "Prime tower", "tier": "advanced",
     "type": "float", "unit": "mm³", "min": 2, "max": 150, "step": 5, "scopes": ["project"],
     "depends_on": {"enable_prime_tower": "1"}},
    {"key": "prime_tower_brim_width", "label": "Prime tower brim width", "tab": "others", "group": "Prime tower", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0, "max": 15, "step": 1, "scopes": ["project"],
     "depends_on": {"enable_prime_tower": "1"}},
    {"key": "flush_into_infill", "label": "Flush into infill", "tab": "others", "group": "Flush options", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"], "aliases": ["purge into infill"]},
    {"key": "flush_into_support", "label": "Flush into support", "tab": "others", "group": "Flush options", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"]},
    {"key": "flush_into_objects", "label": "Flush into object", "tab": "others", "group": "Flush options", "tier": "advanced",
     "type": "bool", "scopes": ["object"]},
    {"key": "flush_multiplier", "label": "Flush multiplier", "tab": "others", "group": "Flush options", "tier": "standard",
     "type": "float", "min": 0.0, "max": 3.0, "step": 0.1, "scopes": ["project"]},
    {"key": "flush_volumes_matrix", "label": "Flushing volumes (mm³)", "tab": "others", "group": "Flush options", "tier": "standard",
     "type": "matrix", "unit": "mm³", "min": 0, "max": 900, "step": 10, "scopes": ["project"],
     "aliases": ["purge matrix", "color change waste"],
     "tooltip": "Purge volume in mm³ when transitioning from one filament slot to another."},

    {"key": "print_sequence", "label": "Print sequence", "tab": "others", "group": "Special mode", "tier": "essential",
     "type": "enum", "scopes": ["project", "plate"], "aliases": ["by object", "sequential printing"],
     "enum_options": [
         {"value": "by layer", "label": "By layer"},
         {"value": "by object", "label": "By object"},
     ]},
    {"key": "spiral_mode", "label": "Spiral vase mode", "tab": "others", "group": "Special mode", "tier": "standard",
     "type": "bool", "scopes": ["project", "plate"], "aliases": ["vase mode"]},
    {"key": "timelapse_type", "label": "Timelapse mode", "tab": "others", "group": "Special mode", "tier": "standard",
     "type": "enum", "scopes": ["project", "plate"],
     "enum_options": [
         {"value": "0", "label": "Traditional"},
         {"value": "1", "label": "Smooth"},
     ]},
    {"key": "fuzzy_skin", "label": "Fuzzy skin", "tab": "others", "group": "Fuzzy skin", "tier": "standard",
     "type": "enum", "scopes": ["project", "object", "part"], "aliases": ["texture", "matte texture"],
     "enum_options": [
         {"value": "none", "label": "None"},
         {"value": "external", "label": "Contour"},
         {"value": "all", "label": "Contour and hole"},
         {"value": "allwalls", "label": "All walls"},
     ]},
    {"key": "fuzzy_skin_thickness", "label": "Fuzzy skin thickness", "tab": "others", "group": "Fuzzy skin", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0.05, "max": 2.0, "step": 0.05, "scopes": ["project", "object", "part"],
     "depends_on": {"fuzzy_skin": {"ne": "none"}}},
    {"key": "fuzzy_skin_point_distance", "label": "Fuzzy skin point distance", "tab": "others", "group": "Fuzzy skin", "tier": "advanced",
     "type": "float", "unit": "mm", "min": 0.1, "max": 5.0, "step": 0.1, "scopes": ["project", "object", "part"],
     "depends_on": {"fuzzy_skin": {"ne": "none"}}},
    {"key": "reduce_crossing_wall", "label": "Avoid crossing walls", "tab": "others", "group": "Travel", "tier": "standard",
     "type": "bool", "scopes": ["project", "object"]},
    {"key": "reduce_infill_retraction", "label": "Reduce infill retraction", "tab": "others", "group": "Travel", "tier": "advanced",
     "type": "bool", "scopes": ["project"]},
    {"key": "draft_shield", "label": "Draft shield", "tab": "others", "group": "Special mode", "tier": "advanced",
     "type": "enum", "scopes": ["project"],
     "enum_options": [
         {"value": "disabled", "label": "Disabled"},
         {"value": "enabled", "label": "Enabled"},
         {"value": "limited", "label": "Limited"},
     ]},

    # ==================== FILAMENT (PER-FILAMENT ARRAYS) ====================
    {"key": "nozzle_temperature", "label": "Nozzle temperature", "tab": "filament", "group": "Temperature", "tier": "essential",
     "type": "per_filament_array", "elem_type": "int", "unit": "°C", "min": 0, "max": 350, "step": 5, "scopes": ["project"],
     "aliases": ["hotend temp", "print temp"]},
    {"key": "nozzle_temperature_initial_layer", "label": "First layer nozzle temp", "tab": "filament", "group": "Temperature", "tier": "standard",
     "type": "per_filament_array", "elem_type": "int", "unit": "°C", "min": 0, "max": 350, "step": 5, "scopes": ["project"]},
    {"key": "textured_plate_temp", "label": "Textured PEI bed temp", "tab": "filament", "group": "Temperature", "tier": "essential",
     "type": "per_filament_array", "elem_type": "int", "unit": "°C", "min": 0, "max": 120, "step": 5, "scopes": ["project"],
     "aliases": ["bed temp"]},
    {"key": "textured_plate_temp_initial_layer", "label": "Textured PEI first layer", "tab": "filament", "group": "Temperature", "tier": "standard",
     "type": "per_filament_array", "elem_type": "int", "unit": "°C", "min": 0, "max": 120, "step": 5, "scopes": ["project"]},
    {"key": "hot_plate_temp", "label": "Smooth PEI bed temp", "tab": "filament", "group": "Temperature", "tier": "standard",
     "type": "per_filament_array", "elem_type": "int", "unit": "°C", "min": 0, "max": 120, "step": 5, "scopes": ["project"]},
    {"key": "cool_plate_temp", "label": "Cool / SuperTack bed temp", "tab": "filament", "group": "Temperature", "tier": "standard",
     "type": "per_filament_array", "elem_type": "int", "unit": "°C", "min": 0, "max": 100, "step": 5, "scopes": ["project"]},
    {"key": "chamber_temperature", "label": "Chamber temperature", "tab": "filament", "group": "Temperature", "tier": "standard",
     "type": "per_filament_array", "elem_type": "int", "unit": "°C", "min": 0, "max": 65, "step": 5, "scopes": ["project"],
     "printer_requires": {"chamber_heater": True}},
    {"key": "filament_flow_ratio", "label": "Flow ratio", "tab": "filament", "group": "Extrusion", "tier": "standard",
     "type": "per_filament_array", "elem_type": "float", "min": 0.5, "max": 1.5, "step": 0.01, "scopes": ["project"],
     "aliases": ["extrusion multiplier", "flow"]},
    {"key": "filament_max_volumetric_speed", "label": "Max volumetric speed", "tab": "filament", "group": "Extrusion", "tier": "standard",
     "type": "per_filament_array", "elem_type": "float", "unit": "mm³/s", "min": 1, "max": 60, "step": 1, "scopes": ["project"]},
    {"key": "fan_min_speed", "label": "Min fan speed", "tab": "filament", "group": "Cooling", "tier": "standard",
     "type": "per_filament_array", "elem_type": "int", "unit": "%", "min": 0, "max": 100, "step": 10, "scopes": ["project"]},
    {"key": "fan_max_speed", "label": "Max fan speed", "tab": "filament", "group": "Cooling", "tier": "standard",
     "type": "per_filament_array", "elem_type": "int", "unit": "%", "min": 0, "max": 100, "step": 10, "scopes": ["project"]},
    {"key": "additional_cooling_fan_speed", "label": "Aux part cooling fan", "tab": "filament", "group": "Cooling", "tier": "standard",
     "type": "per_filament_array", "elem_type": "int", "unit": "%", "min": 0, "max": 100, "step": 10, "scopes": ["project"]},
    {"key": "close_fan_the_first_x_layers", "label": "No cooling for first layers", "tab": "filament", "group": "Cooling", "tier": "advanced",
     "type": "per_filament_array", "elem_type": "int", "min": 0, "max": 10, "step": 1, "scopes": ["project"]},
    {"key": "slow_down_layer_time", "label": "Min layer time", "tab": "filament", "group": "Cooling", "tier": "advanced",
     "type": "per_filament_array", "elem_type": "int", "unit": "s", "min": 0, "max": 60, "step": 1, "scopes": ["project"]},

    # ==================== PRINTER / MACHINE ====================
    {"key": "nozzle_diameter", "label": "Nozzle diameter", "tab": "printer", "group": "Extruder", "tier": "standard",
     "type": "per_extruder_array", "elem_type": "float", "unit": "mm", "min": 0.2, "max": 0.8, "step": 0.2, "scopes": ["project"]},
    {"key": "retraction_length", "label": "Retraction length", "tab": "printer", "group": "Extruder", "tier": "standard",
     "type": "per_extruder_array", "elem_type": "float", "unit": "mm", "min": 0.0, "max": 10.0, "step": 0.1, "scopes": ["project"]},
    {"key": "z_hop", "label": "Z hop when retracting", "tab": "printer", "group": "Extruder", "tier": "standard",
     "type": "per_extruder_array", "elem_type": "float", "unit": "mm", "min": 0.0, "max": 5.0, "step": 0.1, "scopes": ["project"]},
    {"key": "retraction_speed", "label": "Retraction speed", "tab": "printer", "group": "Extruder", "tier": "advanced",
     "type": "per_extruder_array", "elem_type": "float", "unit": "mm/s", "min": 5, "max": 120, "step": 5, "scopes": ["project"]},
    {"key": "nozzle_type", "label": "Nozzle material", "tab": "printer", "group": "Extruder", "tier": "standard",
     "type": "enum", "scopes": ["project"],
     "enum_options": [
         {"value": "stainless_steel", "label": "Stainless Steel"},
         {"value": "hardened_steel", "label": "Hardened Steel"},
         {"value": "brass", "label": "Brass"},
     ]},
    {"key": "machine_start_gcode", "label": "Machine start G-code", "tab": "printer", "group": "Machine G-code", "tier": "advanced",
     "type": "code", "scopes": ["project"], "aliases": ["start gcode"]},
    {"key": "machine_end_gcode", "label": "Machine end G-code", "tab": "printer", "group": "Machine G-code", "tier": "advanced",
     "type": "code", "scopes": ["project"], "aliases": ["end gcode"]},
    {"key": "layer_change_gcode", "label": "Layer change G-code", "tab": "printer", "group": "Machine G-code", "tier": "advanced",
     "type": "code", "scopes": ["project"]},
    {"key": "change_filament_gcode", "label": "Change filament G-code", "tab": "printer", "group": "Machine G-code", "tier": "advanced",
     "type": "code", "scopes": ["project"]},
    {"key": "filename_format", "label": "G-code filename format", "tab": "printer", "group": "Output", "tier": "advanced",
     "type": "string", "scopes": ["project"]},
]

# Heuristic group/tab routing for additional keys discovered from PrintConfig.cpp or installed profiles
_GROUP_RULES = [
    ("support", "support", "Support"),
    ("tree_support", "support", "Tree support"),
    ("raft", "support", "Raft"),
    ("brim", "others", "Bed adhesion"),
    ("skirt", "others", "Bed adhesion"),
    ("prime_tower", "others", "Prime tower"),
    ("wipe_tower", "others", "Prime tower"),
    ("flush", "others", "Flush options"),
    ("fuzzy_skin", "others", "Fuzzy skin"),
    ("interlocking", "others", "Beam interlocking"),
    ("conformal", "strength", "Conformal infill"),
    ("zaa_", "quality", "Z contouring"),
    ("scarf", "quality", "Seam"),
    ("seam", "quality", "Seam"),
    ("ironing", "quality", "Ironing"),
    ("overhang", "speed", "Overhang speed"),
    ("bridge", "quality", "Bridging"),
    ("wall", "strength", "Walls"),
    ("infill", "strength", "Sparse infill"),
    ("top_surface", "strength", "Top/bottom shells"),
    ("bottom_surface", "strength", "Top/bottom shells"),
    ("top_shell", "strength", "Top/bottom shells"),
    ("bottom_shell", "strength", "Top/bottom shells"),
    ("speed", "speed", "Other layers"),
    ("acceleration", "speed", "Acceleration"),
    ("accel_", "speed", "Acceleration"),
    ("jerk", "speed", "Jerk"),
    ("pressure_advance", "filament", "Pressure advance"),
    ("flow", "quality", "Flow"),
    ("line_width", "quality", "Line width"),
    ("layer_height", "quality", "Layer height"),
    ("gcode", "printer", "Machine G-code"),
    ("retract", "printer", "Extruder"),
    ("nozzle", "printer", "Extruder"),
    ("machine", "printer", "Machine limits"),
    ("filament", "filament", "Filament"),
    ("fan", "filament", "Cooling"),
    ("temp", "filament", "Temperature"),
]

_SKIP_META_KEYS = _SKIP_EXTRA_KEYS

_OBJECT_SCOPED_PREFIXES = (
    "wall_", "top_shell_", "bottom_shell_", "top_surface_", "bottom_surface_",
    "sparse_infill_", "internal_solid_infill_", "infill_", "enable_support",
    "support_", "tree_support_", "raft_", "brim_", "seam_", "ironing_",
    "fuzzy_skin", "xy_", "elefant_foot_", "outer_wall_", "inner_wall_",
    "bridge_", "overhang_", "detect_", "precise_", "flush_into_",
    "reduce_crossing_wall", "adaptive_layer_height", "thick_bridges",
)


def humanize_key(key):
    s = str(key or "").replace("_", " ").strip()
    if not s:
        return ""
    s = s[0].upper() + s[1:]
    for tok in ("Xy", "Gcode", "Z ", "Mm", "Ams"):
        if tok == "Xy":
            s = re.sub(r"\bXy\b", "XY", s)
        elif tok == "Gcode":
            s = re.sub(r"\bGcode\b", "G-code", s)
        elif tok == "Ams":
            s = re.sub(r"\bAms\b", "AMS", s)
    return s


def infer_field_from_samples(key, values, category_hint="process"):
    """Infer type, unit, enum options, tab, group, and scopes from observed profile JSON values."""
    non_empty = [v for v in values if v is not None and v != ""]
    sample = non_empty[0] if non_empty else ""

    is_list = any(isinstance(v, list) for v in non_empty)
    flat_vals = []
    for v in non_empty:
        if isinstance(v, list):
            flat_vals.extend(str(x) for x in v if x is not None and str(x) != "")
        else:
            flat_vals.append(str(v))
    uniq = sorted(set(flat_vals))

    ftype = "string"
    elem_type = None
    unit = ""
    enum_opts = None
    mark_list = False

    _numeric_tokens = (
        "speed", "distance", "length", "height", "width", "offset", "threshold",
        "ratio", "gap", "time", "count", "loops", "temp", "flow", "angle",
        "radius", "density", "diameter", "volume", "weight", "rate", "factor",
        "scale", "acceleration", "jerk", "margin", "spacing", "clearance",
        "overlap", "size", "depth", "thickness", "layers", "hop", "percent",
    )
    key_parts = set(key.split("_"))
    looks_numeric = (key != "bed_temperature_formula") and (
        any(t in key_parts for t in _numeric_tokens)
        or any(key.endswith("_" + t) for t in _numeric_tokens)
    )

    if not unit:
        if "speed" in key:
            unit = "mm/s"
        elif "acceleration" in key:
            unit = "mm/s²"
        elif "temp" in key and key != "bed_temperature_formula":
            unit = "°C"
        elif "angle" in key:
            unit = "°"
        elif any(t in key for t in ("width", "height", "distance", "thickness", "length", "radius", "gap", "offset", "hop")):
            unit = "mm"

    if "gcode" in key:
        ftype = "code"
        if is_list:
            mark_list = True
    elif is_list and category_hint in ("filament", "machine"):
        ftype = "per_filament_array" if category_hint == "filament" else "per_extruder_array"
        looks_bool_key = key.startswith("enable_") or "_enable_" in key or key.endswith("_enabled") or key.startswith("is_")
        if uniq and set(uniq) <= {"0", "1"} and looks_bool_key:
            elem_type = "bool"
        elif uniq and all(re.fullmatch(r"-?\d+", u) for u in uniq):
            elem_type = "int"
        elif uniq and all(re.fullmatch(r"-?\d+(?:\.\d+)?", u) for u in uniq):
            elem_type = "float"
        else:
            elem_type = "string"
    else:
        if is_list:
            mark_list = True
        if uniq and set(uniq) <= {"0", "1"} and not unit and not looks_numeric:
            ftype = "bool"
        elif uniq and all(re.fullmatch(r"-?\d+(?:\.\d+)?%", u) for u in uniq):
            ftype = "percent"
            unit = "%"
        elif uniq and any(u.endswith("%") for u in uniq) and all(re.fullmatch(r"-?\d+(?:\.\d+)?%?", u) for u in uniq):
            ftype = "float_or_percent"
            unit = "mm"
        elif uniq and all(re.fullmatch(r"-?\d+", u) for u in uniq):
            ftype = "float" if (unit in ("mm", "mm/s") or "ratio" in key_parts or "factor" in key_parts) else "int"
        elif uniq and all(re.fullmatch(r"-?\d+(?:\.\d+)?", u) for u in uniq):
            ftype = "float"
        elif 2 <= len(uniq) <= 18 and all(len(u) <= 40 and "\n" not in u and "{" not in u for u in uniq):
            ftype = "enum"
            enum_opts = [{"value": u, "label": humanize_key(u)} for u in uniq]

    tab = {"filament": "filament", "machine": "printer"}.get(category_hint, "others")
    group = "General"
    for pat, t, g in _GROUP_RULES:
        if pat in key:
            tab = t if category_hint == "process" else tab
            group = g
            break

    scopes = ["project"]
    if category_hint == "process" and key.startswith(_OBJECT_SCOPED_PREFIXES):
        scopes.append("object")

    out = {
        "key": key,
        "label": humanize_key(key),
        "tab": tab,
        "group": group,
        "tier": "advanced",
        "type": ftype,
        "scopes": scopes,
    }
    if elem_type:
        out["elem_type"] = elem_type
    if unit:
        out["unit"] = unit
    if enum_opts:
        out["enum_options"] = enum_opts
    if mark_list:
        out["is_list"] = True
    return out


_CPP_CATEGORY_TO_TAB = {
    "quality": "quality",
    "strength": "strength",
    "layers and perimeters": "strength",
    "speed": "speed",
    "support": "support",
    "others": "others",
    "other": "others",
    "flush options": "others",
    "multimaterial": "others",
    "advanced": "others",
    "filament": "filament",
    "cooling": "filament",
    "extruders": "printer",
    "machine limits": "printer",
    "printable space": "printer",
}

_CPP_MODE_TO_TIER = {
    "comSimple": "standard",
    "comAdvanced": "advanced",
    "comDevelop": "developer",
    "comExpert": "developer",
}


def _extract_cpp_str_field(blk, field_name):
    """Extract a possibly multi-line concatenated C++ string literal assigned to def-><field_name>."""
    fm = re.search(r'def->' + field_name + r'\s*=\s*(?:L|_\w*)?\s*\((.*?)\)\s*;', blk, re.S)
    if not fm:
        fm = re.search(r'def->' + field_name + r'\s*=\s*((?:"(?:\\.|[^"\\])*"\s*)+);', blk, re.S)
    if not fm:
        return None
    parts = re.findall(r'"((?:\\.|[^"\\])*)"', fm.group(1))
    if not parts:
        return None
    raw = "".join(parts)
    raw = raw.replace("\\n", "\n").replace('\\"', '"').replace("\\t", " ").replace("\\\\", "\\")
    lines = [re.sub(r'[ \t]+', ' ', ln).strip() for ln in raw.splitlines()]
    text = "\n".join(lines).strip()
    return text or None


def parse_cpp_print_config_file(pc_path):
    """Parse a PrintConfig.cpp file (Bambu Studio or OrcaSlicer) for labels, tooltips, modes, bounds, and enums."""
    if not pc_path or not os.path.isfile(pc_path):
        return {}
    with open(pc_path, "r", encoding="utf-8", errors="replace") as fh:
        src = fh.read()
    parsed = {}
    blocks = re.split(r'(?=def\s*=\s*this->add\s*\(\s*")', src)
    for blk in blocks[1:]:
        m = re.match(r'def\s*=\s*this->add\s*\(\s*"([^"]+)"\s*,\s*(co[A-Za-z0-9_]+)\s*\)', blk)
        if not m:
            continue
        key, co_type = m.group(1), m.group(2)
        rec = {"key": key, "co_type": co_type}
        lbl = _extract_cpp_str_field(blk, "label")
        if lbl:
            rec["label"] = lbl
        tip = _extract_cpp_str_field(blk, "tooltip")
        if tip:
            rec["tooltip"] = tip
        unit = _extract_cpp_str_field(blk, "sidetext")
        if unit:
            rec["unit"] = unit
        cat = _extract_cpp_str_field(blk, "category")
        if cat:
            rec["category"] = cat
            tab = _CPP_CATEGORY_TO_TAB.get(cat.strip().lower())
            if tab:
                rec["tab"] = tab
        mode_m = re.search(r'def->mode\s*=\s*(com[A-Za-z]+)', blk)
        if mode_m:
            rec["mode"] = mode_m.group(1)
            tier = _CPP_MODE_TO_TIER.get(mode_m.group(1))
            if tier:
                rec["tier"] = tier
        min_m = re.search(r'def->min\s*=\s*(-?\d+(?:\.\d+)?)', blk)
        max_m = re.search(r'def->max\s*=\s*(-?\d+(?:\.\d+)?)', blk)
        if min_m:
            rec["min"] = float(min_m.group(1))
        if max_m:
            rec["max"] = float(max_m.group(1))
        enum_vals = re.findall(r'def->enum_values\.(?:emplace_back|push_back)\(\s*"([^"]+)"\s*\)', blk)
        enum_lbls = re.findall(r'def->enum_labels\.(?:emplace_back|push_back)\(\s*(?:L|_\w*)?\(\s*"([^"]+)"\s*\)\s*\)', blk)
        if enum_vals:
            opts = []
            for idx, ev in enumerate(enum_vals):
                el = enum_lbls[idx] if idx < len(enum_lbls) else humanize_key(ev)
                opts.append({"value": ev, "label": el})
            rec["enum_options"] = opts
        parsed[key] = rec
    return parsed


def parse_cpp_print_config(source_dir):
    """Parse BambuStudio/OrcaSlicer PrintConfig.cpp from a source checkout directory."""
    if not source_dir:
        return {}
    if os.path.isfile(source_dir):
        return parse_cpp_print_config_file(source_dir)
    return parse_cpp_print_config_file(os.path.join(source_dir, "src", "libslic3r", "PrintConfig.cpp"))


def scan_app_profiles(app_path):
    """Scan installed BambuStudio.app Resources/profiles/BBL/{process,machine,filament}/*.json."""
    version = None
    plist_p = os.path.join(app_path, "Contents", "Info.plist")
    if os.path.isfile(plist_p):
        try:
            with open(plist_p, "rb") as fh:
                pl = plistlib.load(fh)
            version = pl.get("CFBundleShortVersionString") or pl.get("CFBundleVersion")
        except Exception:
            pass

    bbl_root = os.path.join(app_path, "Contents", "Resources", "profiles", "BBL")
    observed = {}  # key -> {"cat": ..., "values": [...]}
    for cat in ("process", "machine", "filament"):
        cdir = os.path.join(bbl_root, cat)
        if not os.path.isdir(cdir):
            continue
        for root_dir, dirnames, files in os.walk(cdir):
            dirnames.sort()
            for fn in sorted(files):
                if not fn.endswith(".json"):
                    continue
                fp = os.path.join(root_dir, fn)
                try:
                    with open(fp, "r", encoding="utf-8") as fh:
                        data = json.load(fh)
                except Exception:
                    continue
                if not isinstance(data, dict) or not data.get("name"):
                    continue
                if data.get("type") not in (None, "process", "machine", "filament"):
                    continue
                for k, v in data.items():
                    if k in _SKIP_META_KEYS:
                        continue
                    rec = observed.get(k)
                    if rec is None:
                        rec = {"cat": cat, "values": []}
                        observed[k] = rec
                    if len(rec["values"]) < 64:
                        rec["values"].append(v)
    return version, observed


# Concise, helpful descriptions for settings (especially all 39 settings with Bambu Studio diagrams).
_CURATED_TOOLTIPS = {
    "top_shell_layers": "Number of solid top layers covering the infill. Increase if infill shows through (pillowing).",
    "top_shell_thickness": "Minimum total thickness of solid top shells in mm, automatically adding layers if needed.",
    "bottom_shell_layers": "Number of solid bottom layers printed on the build plate.",
    "bottom_shell_thickness": "Minimum total thickness of solid bottom shells in mm.",
    "top_surface_pattern": "Toolpath pattern used on visible flat top surfaces (Monotonic gives the most uniform sheen).",
    "bottom_surface_pattern": "Toolpath pattern printed on the first layer touching the build plate.",
    "internal_solid_infill_pattern": "Pattern for internal solid layers beneath top shells and above overhangs.",
    "alternate_extra_wall": "Adds an extra inner perimeter on every second layer so infill anchors tightly into walls.",
    "embedding_wall_into_infill": "Interlocks perimeter walls into the sparse infill for stronger shear bonding.",
    "top_one_wall_type": "Uses a single outer wall on the topmost surface to avoid tiny narrow gaps on small details.",
    "fill_multiline": "Prints multiple parallel lines when filling narrow gaps between perimeters.",
    "top_color_penetration_layers": "Number of layers a painted top-surface color penetrates downward to prevent color bleed-through.",
    "bottom_color_penetration_layers": "Number of layers a painted bottom-surface color penetrates upward for crisp opacity.",
    "enable_mixed_color_sublayer": "Allows sub-layer color blending on supported multi-material extruders.",
    "detect_thin_wall": "Allows single-extrusion walls when a feature is narrower than two perimeter lines.",
    "wall_sequence": "Inner/Outer handles overhangs better; Outer/Inner prioritizes external dimensional accuracy.",
    "infill_wall_overlap": "Percentage by which sparse infill overlaps into the innermost wall for strong bonding.",
    "infill_combination": "Combines infill across multiple layers to speed up prints while keeping fine outer walls.",
    "initial_layer_speed": "Slower speed on layer 1 maximizes build-plate adhesion.",
    "inner_wall_speed": "Print speed for hidden interior perimeter loops.",
    "sparse_infill_speed": "Print speed for internal sparse infill structures.",
    "top_surface_speed": "Slower top-surface speed yields a smoother, more uniform finish.",
    "bridge_speed": "Speed when extruding across unsupported gaps; moderate speed reduces sagging.",
    "travel_speed": "Non-extruding rapid move speed between print islands.",
    "slow_down_for_curled_perimeters": "Automatically reduces speed on steep overhangs so filament cools before curling.",
    "support_type": "Normal builds vertical columns; Tree grows organic branches that contact less surface area.",
    "support_style": "Variant of support geometry (Snug minimizes footprint; Tree Hybrid adds strong trunks).",
    "support_threshold_angle": "Overhangs shallower than this angle from horizontal receive support structures.",
    "support_on_build_plate_only": "Restricts supports to start only from the build plate, never on top of the model itself.",
    "support_critical_regions_only": "Supports only sharp corners, bridges, and isolated overhangs rather than whole slopes.",
    "support_remove_small_overhang": "Skips tiny overhanging spots that print cleanly without supports.",
    "support_top_z_distance": "Vertical air gap between support top and model underside — larger is easier to remove, smaller is cleaner.",
    "support_bottom_z_distance": "Vertical gap between the model surface and supports resting on top of it.",
    "support_interface_top_layers": "Dense roof layers on top of supports for a smoother supported underside.",
    "support_interface_spacing": "Gap between support interface lines; 0 mm creates a solid raft-like interface (ideal with dedicated support filament).",
    "support_object_xy_distance": "Horizontal clearance between supports and vertical model walls.",
    "tree_support_branch_angle": "Maximum lean angle of tree support branches; higher angles reach farther over the model.",
    "tree_support_branch_diameter": "Minimum diameter of tree support trunks and branches.",
    "raft_layers": "Prints sacrificial base layers beneath the part to improve adhesion on warped or tiny footprints.",
    "curr_bed_type": "Physical build plate installed on the printer — sets bed temperatures and Z-offset compensation.",
    "brim_type": "Flat single-layer flange around the model base to prevent corners from warping or lifting.",
    "brim_width": "Width of the adhesion brim extending outward from the part's first layer.",
    "brim_object_gap": "Tiny gap between the brim and the part; larger gaps peel off cleaner with slightly less hold.",
    "skirt_loops": "Non-touching perimeter loops around the plate to prime nozzle pressure before layer 1.",
    "skirt_height": "Number of layers tall the skirt is printed.",
    "enable_prime_tower": "Sacrificial tower that stabilizes nozzle pressure and purges residual color after every filament swap.",
    "prime_tower_width": "Width of the prime tower footprint on the build plate.",
    "prime_tower_rib_wall": "Adds reinforcing ribs to tall prime towers so they stay rigid and don't tip over.",
    "prime_volume": "Volume of filament extruded onto the prime tower per toolchange.",
    "flush_into_infill": "Hides color-change purge inside sparse infill to reduce filament waste.",
    "flush_into_support": "Uses support structures to absorb color-change purge waste.",
    "flush_into_objects": "Uses this entire object as a sacrificial purge sink (final color varies by layer).",
    "flush_multiplier": "Global multiplier applied to all values in the flushing volumes matrix.",
    "print_sequence": "By layer prints all parts together; By object finishes one part completely before starting the next.",
    "spiral_mode": "Continuous single-wall spiral with no Z-seam for hollow vases and lampshades (1 part, 0% infill, 0 top layers).",
    "timelapse_type": "Traditional captures each layer in-place; Smooth parks the toolhead out of frame per layer (needs prime tower).",
    "fuzzy_skin": "Adds controlled micro-jitter to outer walls for a textured, matte finish that hides layer lines.",
    "fuzzy_skin_mode": "Displacement style used to perturb walls when fuzzy skin is active.",
    "fuzzy_skin_noise_type": "Noise function (Classic, Perlin, Billow, etc.) controlling the texture pattern.",
    "fuzzy_skin_thickness": "Maximum inward/outward amplitude of the fuzzy skin surface texture.",
    "fuzzy_skin_point_distance": "Spacing between jitter points along the wall — smaller creates finer grain.",
    "fuzzy_skin_first_layer": "Applies fuzzy skin texture to the first layer as well (off keeps bed adhesion clean).",
    "reduce_crossing_wall": "Routes travel moves inside the model footprint to reduce stringing and nozzle scars.",
    "draft_shield": "Prints a thin wall around the model to trap heat and block drafts when printing ABS/ASA.",
    "nozzle_temperature": "Target hotend temperature during normal printing for each filament slot.",
    "nozzle_temperature_initial_layer": "Hotend temperature on layer 1 (often 5°C warmer for stronger bed adhesion).",
    "textured_plate_temp": "Heated bed temperature when printing on a Textured PEI Plate.",
    "hot_plate_temp": "Heated bed temperature when printing on a Smooth PEI / High Temp Plate.",
    "cool_plate_temp": "Heated bed temperature when printing on a Cool or SuperTack Plate.",
    "chamber_temperature": "Active chamber heater target temperature for warp-prone engineering filaments.",
    "filament_flow_ratio": "Extrusion multiplier calibrating exact filament flow (1.00 = 100%).",
    "filament_max_volumetric_speed": "Maximum melt flow rate in mm³/s — caps print speed so the hotend never under-extrudes.",
    "fan_min_speed": "Baseline part-cooling fan speed percentage on normal layers.",
    "fan_max_speed": "Maximum part-cooling fan speed on short layers and steep overhangs.",
    "additional_cooling_fan_speed": "Auxiliary side blower fan speed percentage (useful for fast PLA printing).",
    "nozzle_diameter": "Installed nozzle orifice diameter in mm.",
    "retraction_length": "Length of filament pulled back before travel moves to prevent stringing.",
    "z_hop": "Vertical lift of the nozzle during travel moves to avoid dragging across printed surfaces.",
    "retraction_speed": "Speed at which filament retracts before travel moves.",
    "nozzle_type": "Nozzle material (Hardened Steel is required for carbon-fiber, glass-fiber, and glow filaments).",
    "bed_temperature_formula": "How multi-filament prints choose bed temperature (Highest temp vs First filament).",
    "machine_start_gcode": "Custom G-code sequence executed once at the start of every print (homing, priming, leveling).",
    "machine_end_gcode": "Custom G-code sequence executed once when a print finishes (retract, cool down, present bed).",
}


def _apply_cpp_meta(inferred, cm):
    """Overlay authoritative C++ PrintConfig.cpp metadata onto an inferred field spec."""
    if not cm:
        return inferred
    co = cm.get("co_type") or ""
    if cm.get("label"):
        inferred["label"] = cm["label"]
    if cm.get("tooltip"):
        inferred["tooltip"] = cm["tooltip"]
    if cm.get("unit") and not inferred.get("unit"):
        inferred["unit"] = cm["unit"]
    if "min" in cm:
        inferred["min"] = cm["min"]
    if "max" in cm:
        inferred["max"] = cm["max"]
    if cm.get("tab") and inferred.get("tab") == "others":
        inferred["tab"] = cm["tab"]
    if cm.get("tier"):
        inferred["tier"] = cm["tier"]
    is_arr = inferred.get("type") in ("per_filament_array", "per_extruder_array")
    # Authoritative C++ co_type ALWAYS wins over heuristic sample inference (prevents bool/int/float mismatches)
    if cm.get("enum_options") and not is_arr:
        inferred["type"] = "enum"
        inferred["enum_options"] = cm["enum_options"]
    elif co == "coBool":
        inferred["type"] = "bool"
        inferred.pop("elem_type", None)
        inferred.pop("enum_options", None)
    elif co == "coBools":
        if is_arr:
            inferred["elem_type"] = "bool"
            inferred.pop("enum_options", None)
        else:
            inferred["type"] = "bool"
            inferred["is_list"] = True
            inferred.pop("enum_options", None)
    elif co == "coInt":
        inferred["type"] = "int"
        inferred.pop("enum_options", None)
    elif co == "coInts":
        if is_arr:
            inferred["elem_type"] = "int"
            inferred.pop("enum_options", None)
        else:
            inferred["type"] = "int"
            inferred["is_list"] = True
            inferred.pop("enum_options", None)
    elif co == "coFloat":
        inferred["type"] = "float"
        inferred.pop("enum_options", None)
    elif co == "coFloats":
        if is_arr:
            inferred["elem_type"] = "float"
            inferred.pop("enum_options", None)
        else:
            inferred["type"] = "float"
            inferred["is_list"] = True
            inferred.pop("enum_options", None)
    elif co in ("coPercent", "coPercents"):
        if is_arr:
            inferred["elem_type"] = "float"
        else:
            inferred["type"] = "percent"
            if co == "coPercents":
                inferred["is_list"] = True
        inferred.setdefault("unit", "%")
    elif co in ("coFloatOrPercent", "coFloatsOrPercents"):
        if not is_arr:
            inferred["type"] = "float_or_percent"
            if co == "coFloatsOrPercents":
                inferred["is_list"] = True
    return inferred


def build_schema(app_path=None, source_dir=None, cpp_files=None, extra_apps=None, probed_files=None):
    by_key = {f["key"]: dict(f) for f in CURATED_FIELDS}
    source_ver = None

    # Merge PrintConfig.cpp metadata (earlier files take precedence, e.g. Bambu Studio before OrcaSlicer)
    cpp_meta = {}
    cpp_paths = []
    if source_dir:
        cpp_paths.append(source_dir)
    for cp in (cpp_files or ()):
        if cp:
            cpp_paths.append(cp)
    for cp in cpp_paths:
        parsed = parse_cpp_print_config(cp)
        for k, rec in parsed.items():
            if k not in cpp_meta:
                cpp_meta[k] = dict(rec)
            else:
                # Fill any missing fields (e.g. tooltip, enum_options, tab) from secondary C++ source
                dst = cpp_meta[k]
                for fk, fv in rec.items():
                    if fv and not dst.get(fk):
                        dst[fk] = fv

    for k, rec in cpp_meta.items():
        if k in by_key:
            if rec.get("tooltip") and not by_key[k].get("tooltip"):
                by_key[k]["tooltip"] = rec["tooltip"]
            if rec.get("unit") and not by_key[k].get("unit"):
                by_key[k]["unit"] = rec["unit"]

    observed = {}  # key -> {"cat": ..., "values": [...]}
    apps_to_scan = []
    if app_path and os.path.isdir(app_path):
        apps_to_scan.append((app_path, True))
    for ea in (extra_apps or ()):
        if ea and os.path.isdir(ea):
            apps_to_scan.append((ea, False))

    for ap_dir, is_primary in apps_to_scan:
        ver, obs = scan_app_profiles(ap_dir)
        if is_primary and ver:
            source_ver = ver
        for k, info in obs.items():
            if k not in observed:
                observed[k] = {"cat": info["cat"], "values": list(info["values"])}
            else:
                cur_vals = observed[k]["values"]
                if len(cur_vals) < 64:
                    cur_vals.extend(info["values"][: 64 - len(cur_vals)])

    # Merge any probed CONFIG_BLOCK JSON dumps (from live Bambu Studio / OrcaSlicer binary probes)
    for pf in (probed_files or ()):
        if not pf or not os.path.isfile(pf):
            continue
        try:
            with open(pf, "r", encoding="utf-8") as fh:
                pdata = json.load(fh)
        except Exception:
            continue
        if not isinstance(pdata, dict):
            continue
        for k, v in pdata.items():
            if k in _SKIP_META_KEYS:
                continue
            if k not in observed:
                cat_hint = "filament" if k.startswith("filament_") else ("machine" if k.startswith(("machine_", "extruder_")) else "process")
                observed[k] = {"cat": cat_hint, "values": [v]}

    for k, info in sorted(observed.items()):
        if k in by_key:
            f = by_key[k]
            if f.get("type") == "enum" and isinstance(f.get("enum_options"), list):
                have = {o["value"] for o in f["enum_options"]}
                for v in info["values"]:
                    if isinstance(v, str) and v and v not in have and len(v) <= 48:
                        have.add(v)
                        f["enum_options"].append({"value": v, "label": humanize_key(v)})
            if f.get("type") not in ("per_extruder_array", "per_filament_array", "matrix"):
                if any(isinstance(v, list) for v in info["values"]):
                    f["is_list"] = True
            continue
        inferred = infer_field_from_samples(k, info["values"], category_hint=info["cat"])
        if k in cpp_meta:
            inferred = _apply_cpp_meta(inferred, cpp_meta[k])
        else:
            # Uncatalogued key without C++ mode metadata defaults to developer tier
            inferred["tier"] = "developer"
        by_key[k] = inferred

    # Preserve curated order first, then sorted inferred keys
    for k, tip in _CURATED_TOOLTIPS.items():
        if k in by_key and not by_key[k].get("tooltip"):
            by_key[k]["tooltip"] = tip
    curated_order = [f["key"] for f in CURATED_FIELDS]
    extra_keys = sorted(k for k in by_key if k not in set(curated_order))
    ordered_fields = [by_key[k] for k in curated_order] + [by_key[k] for k in extra_keys]

    return {
        "schema_version": 1,
        "generated_from_studio_version": source_ver or "curated",
        "tabs": [
            {"id": "essentials", "label": "Essentials"},
            {"id": "quality", "label": "Quality"},
            {"id": "strength", "label": "Strength"},
            {"id": "speed", "label": "Speed"},
            {"id": "support", "label": "Support"},
            {"id": "others", "label": "Others"},
            {"id": "filament", "label": "Filament"},
            {"id": "printer", "label": "Printer"},
        ],
        "plate_scoped_keys": [
            "curr_bed_type",
            "print_sequence",
            "spiral_mode",
            "timelapse_type",
        ],
        "fields": ordered_fields,
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--app", default=DEFAULT_APP, help="Path to primary BambuStudio.app bundle")
    ap.add_argument("--extra-app", action="append", default=[], help="Additional slicer .app bundle (e.g. OrcaSlicer.app)")
    ap.add_argument("--source-dir", help="Optional path to BambuStudio C++ source checkout")
    ap.add_argument("--cpp", action="append", default=[], help="Optional PrintConfig.cpp file(s) for tooltips, modes, and enums")
    ap.add_argument("--probe-json", action="append", default=[], help="Optional CONFIG_BLOCK probe JSON file(s)")
    ap.add_argument("--out", default=DEFAULT_OUT, help="Output schema JSON path")
    a = ap.parse_args()
    schema = build_schema(
        app_path=a.app if os.path.isdir(a.app) else None,
        source_dir=a.source_dir,
        cpp_files=a.cpp,
        extra_apps=a.extra_app,
        probed_files=a.probe_json,
    )
    os.makedirs(os.path.dirname(os.path.abspath(a.out)) or ".", exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(schema, fh, indent=2)
        fh.write("\n")
    print(json.dumps({
        "ok": True,
        "out": os.path.abspath(a.out),
        "studio_version": schema["generated_from_studio_version"],
        "field_count": len(schema["fields"]),
    }))


if __name__ == "__main__":
    main()
