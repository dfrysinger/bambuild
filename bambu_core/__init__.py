"""Zero-dependency leaf primitives shared across gui/, cloud/, gcode_inspect/, and workspace/.

Architecture invariant (Guard #10):
  `bambu_core/` MUST NEVER import from `workspace`, `gui`, `cloud`, or `gcode_inspect`.
"""
