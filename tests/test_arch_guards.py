#!/usr/bin/env python3
"""Automated architecture fitness guards for BamBuild (Slice H6).

Enforces global structural invariants cheaply and deterministically using stdlib
only (plus node and optional deno when installed):
  1. SSOT constants (BED_TYPES, VIEW_SKIP_FEATURES)
  2. workspace/web/styles.css layout & z-index token invariants
  3. Frontend ES module syntax, relative import graph, named exports & no-undef
  4. Hub/Orchestrator lock separation & geometry_sig invariance across XML flush
"""

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

WEB_DIR = os.path.join(REPO_ROOT, "workspace", "web")
VENDOR_DIR = os.path.join(WEB_DIR, "vendor")
STYLES_CSS = os.path.join(WEB_DIR, "styles.css")

IMPORTMAP_ALLOWLIST = frozenset({
    "three",
    "three/addons/loaders/GLTFLoader.js",
})

BROWSER_DOM_GLOBALS = frozenset({
    "AbortController",
    "Audio",
    "Blob",
    "CSS",
    "CanvasRenderingContext2D",
    "CustomEvent",
    "DOMParser",
    "Event",
    "EventSource",
    "File",
    "FileReader",
    "FormData",
    "HTMLElement",
    "Image",
    "IntersectionObserver",
    "MutationObserver",
    "Path2D",
    "ResizeObserver",
    "TextDecoder",
    "TextEncoder",
    "URL",
    "WebSocket",
    "Worker",
    "XMLHttpRequest",
    "atob",
    "btoa",
    "caches",
    "cancelAnimationFrame",
    "clearInterval",
    "clearTimeout",
    "clients",
    "console",
    "createImageBitmap",
    "crypto",
    "devicePixelRatio",
    "document",
    "fetch",
    "getComputedStyle",
    "history",
    "indexedDB",
    "localStorage",
    "location",
    "matchMedia",
    "navigator",
    "performance",
    "queueMicrotask",
    "requestAnimationFrame",
    "self",
    "sessionStorage",
    "setInterval",
    "setTimeout",
    "window",
})

_JS_COMMENT_OR_STRING_RE = re.compile(
    r"""
    (?P<str>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`)
    |(?P<block>/\*[\s\S]*?\*/)
    |(?P<line>//[^\n]*)
    """,
    re.VERBOSE,
)

_JS_IMPORT_RE = re.compile(
    r"""
    \bimport
    (?:
      (?:\s+|(?=[{*]))(?P<clause>[^;'"()=]+?)(?:\s+|(?<=[}*]))from\s*
      |
      \s*
    )
    ['"](?P<spec>[^'"]+)['"]
    """,
    re.VERBOSE | re.DOTALL,
)


def _iter_non_vendor_js():
    out = []
    for dirpath, dirnames, filenames in os.walk(WEB_DIR):
        dirnames[:] = sorted(d for d in dirnames if os.path.join(dirpath, d) != VENDOR_DIR)
        for fn in sorted(filenames):
            if fn.endswith(".js"):
                out.append(os.path.join(dirpath, fn))
    return out


def _strip_js_comments(src):
    def _repl(m):
        if m.group("str") is not None:
            return m.group("str")
        # Preserve newlines so line numbers stay meaningful
        return "\n" * m.group(0).count("\n")

    return _JS_COMMENT_OR_STRING_RE.sub(_repl, src)


def _extract_js_exports(src):
    """Extract top-level exported symbol names from an ES module."""
    clean = _strip_js_comments(src)
    exported = set()

    # export [async] function NAME | export class NAME | export const/let/var NAME
    for m in re.finditer(
        r"\bexport\s+(?:async\s+)?(?:function\*?|class|const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
        clean,
    ):
        exported.add(m.group(1))

    # export default ...
    if re.search(r"\bexport\s+default\b", clean):
        exported.add("default")

    # export { a, b as c } [from '...']
    for m in re.finditer(r"\bexport\s*\{([^}]*)\}", clean, re.DOTALL):
        for item in m.group(1).split(","):
            tok = item.strip()
            if not tok:
                continue
            parts = re.split(r"\s+as\s+", tok)
            exported.add(parts[-1].strip())

    return exported


def _iter_css_rule_blocks(css_no_comments):
    """Yield (selector_header, declaration_body) for every style rule (including inside @media/@supports)."""
    i = 0
    n = len(css_no_comments)
    while i < n:
        brace = css_no_comments.find("{", i)
        if brace == -1:
            break
        header = css_no_comments[i:brace].strip()
        # Strip any preceding top-level at-rule statement ending with ';' (e.g. @charset, @import)
        if ";" in header:
            header = header.rsplit(";", 1)[-1].strip()
        depth = 1
        j = brace + 1
        while j < n and depth > 0:
            ch = css_no_comments[j]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            j += 1
        body = css_no_comments[brace + 1:j - 1]
        i = j
        if not header:
            continue
        if header.startswith("@"):
            lower = header.lower()
            if lower.startswith("@keyframes") or lower.startswith("@-webkit-keyframes"):
                continue
            if "{" in body:
                yield from _iter_css_rule_blocks(body)
        else:
            yield header, body


def _selector_targets_html_or_body(selector):
    """Return True if a single CSS selector targets html or body itself (not a descendant like `body.foo .bar`)."""
    # Take the rightmost compound selector after any combinator (whitespace, >, +, ~)
    # First collapse parenthesized pseudo-classes like :not(.pwa-standalone) so spaces inside don't split
    collapsed = re.sub(r"\([^)]*\)", "", selector).strip()
    if not collapsed:
        return False
    parts = re.split(r"[\s>+~]+", collapsed)
    target = parts[-1].strip()
    m = re.match(r"^([A-Za-z][A-Za-z0-9_-]*)", target)
    return bool(m and m.group(1).lower() in ("html", "body"))


def _find_fixed_html_body_rules(css_text):
    clean = re.sub(r"/\*[\s\S]*?\*/", "", css_text)
    violations = []
    for header, body in _iter_css_rule_blocks(clean):
        if not re.search(r"(?:^|[;\s])position\s*:\s*fixed\b", body, re.I):
            continue
        for sel in header.split(","):
            if _selector_targets_html_or_body(sel):
                violations.append(sel.strip())
    return violations


def _box_mesh(x0, y0, z0, x1, y1, z1):
    verts = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
    ]
    return verts, tris


class ArchGuardsTest(unittest.TestCase):
    # ==================== GUARD 1: SSOT CONSTANTS ====================

    def test_guard1a_bed_types_defined_only_in_bambu_core(self):
        from bambu_core import bambu_profiles
        from workspace import plate_ops, slicer_catalog

        scan_roots = ("bambu_core", "workspace", "gui", "cloud", "gcode_inspect")
        matches = []
        for root_name in scan_roots:
            root_dir = os.path.join(REPO_ROOT, root_name)
            if not os.path.isdir(root_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in sorted(filenames):
                    if not fn.endswith(".py"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                    with open(fpath, "r", encoding="utf-8") as fh:
                        src = fh.read()
                    regex_hit = bool(re.search(r"^\s*BED_TYPES\s*=\s*\{", src, re.M))
                    ast_hit = False
                    tree = ast.parse(src, filename=rel)
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
                            for tgt in node.targets:
                                if isinstance(tgt, ast.Name) and tgt.id == "BED_TYPES":
                                    ast_hit = True
                    if regex_hit or ast_hit:
                        matches.append(rel)
        self.assertEqual(
            matches,
            ["bambu_core/bambu_profiles.py"],
            f"BED_TYPES dict must be defined ONLY in bambu_core/bambu_profiles.py, found: {matches}",
        )
        self.assertIs(plate_ops.BED_TYPES, bambu_profiles.BED_TYPES)
        self.assertIs(slicer_catalog.BED_TYPES, bambu_profiles.BED_TYPES)

    def test_guard1b_view_skip_features_identity(self):
        from gcode_inspect import lint as gc_lint, parser as gc_parser
        from workspace import slice_stream

        self.assertIs(
            gc_lint._VIEW_SKIP_FEATS,
            gc_parser.VIEW_SKIP_FEATURES,
            "gcode_inspect.lint._VIEW_SKIP_FEATS must alias gcode_inspect.parser.VIEW_SKIP_FEATURES",
        )
        self.assertIs(
            slice_stream.VIEW_SKIP_FEATURES,
            gc_parser.VIEW_SKIP_FEATURES,
            "workspace.slice_stream.VIEW_SKIP_FEATURES must alias gcode_inspect.parser.VIEW_SKIP_FEATURES",
        )

    def test_guard1c_interior_features_ssot(self):
        from workspace import server as ws_server, slice_stream

        self.assertIsInstance(slice_stream.INTERIOR_FEATURES, frozenset)
        self.assertTrue(slice_stream.INTERIOR_FEATURES)
        self.assertIs(
            slice_stream._INTERIOR_FEATS,
            slice_stream.INTERIOR_FEATURES,
            "slice_stream._INTERIOR_FEATS must alias slice_stream.INTERIOR_FEATURES",
        )
        self.assertIs(
            ws_server._INTERIOR_FEATS,
            slice_stream.INTERIOR_FEATURES,
            "workspace.server._INTERIOR_FEATS must alias slice_stream.INTERIOR_FEATURES",
        )

        # Frontend JS must NEVER hardcode a duplicate interiorFeatSet literal list or feature names
        bad_set_literal = []
        bad_feat_literal = []
        for fpath in _iter_non_vendor_js():
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            if re.search(r"\binteriorFeatSet\s*=\s*new\s+Set\s*\(\s*\[", clean):
                bad_set_literal.append(rel)
            if re.search(r"""['"](?:inner wall|sparse infill|internal solid(?:\s+infill)?)['"]""", clean, re.I):
                bad_feat_literal.append(rel)
        self.assertEqual(
            bad_set_literal,
            [],
            f"workspace/web/ must NOT hardcode interiorFeatSet = new Set([...]); use server metadata: {bad_set_literal}",
        )
        self.assertEqual(
            bad_feat_literal,
            [],
            f"workspace/web/ must NOT hardcode interior feature-name literals; use hdr.interior_features: {bad_feat_literal}",
        )
        with open(os.path.join(WEB_DIR, "three", "slice_engine.js"), "r", encoding="utf-8") as fh:
            self.assertIn("interior_features", _strip_js_comments(fh.read()))

    # ==================== GUARD 2: STYLES.CSS INVARIANTS ====================

    def test_guard2a_styles_css_z_index_tokens_and_no_fixed_root(self):
        with open(STYLES_CSS, "r", encoding="utf-8") as fh:
            raw_css = fh.read()
        clean_css = re.sub(r"/\*[\s\S]*?\*/", "", raw_css)

        # 2a. Every z-index declaration must use var(--z-...) or auto/inherit/initial
        bad_z = []
        for m in re.finditer(r"(?:^|[;{\s])z-index\s*:\s*([^;}\n]+)", clean_css, re.I):
            val = re.sub(r"\s*!important\s*$", "", m.group(1).strip(), flags=re.I).strip()
            if not re.match(r"^(?:var\(--z-[a-z0-9-]+\)|auto|inherit|initial)$", val):
                bad_z.append(val)
        self.assertEqual(
            bad_z,
            [],
            f"Raw/non-token z-index values found in styles.css: {bad_z}",
        )

        # 2b. Every referenced var(--z-...) must be defined in :root
        defined_z = set()
        for header, body in _iter_css_rule_blocks(clean_css):
            if any(s.strip() == ":root" for s in header.split(",")):
                defined_z.update(re.findall(r"(--z-[a-z0-9-]+)\s*:", body))
        self.assertTrue(defined_z, "Expected :root to define --z-* tokens in styles.css")
        referenced_z = set(re.findall(r"var\(\s*(--z-[a-z0-9-]+)\s*\)", clean_css))
        missing_z = sorted(referenced_z - defined_z)
        self.assertEqual(
            missing_z,
            [],
            f"Undefined --z-* tokens referenced in styles.css: {missing_z}",
        )

        # 2c. Zero position: fixed declarations targeting html or body (SAFARI_TOP_BLEED guard)
        # Sanity-check our parser on negative fixtures first so the guard can never silently go blind
        self.assertEqual(
            _find_fixed_html_body_rules("html, body { position: fixed; } body.x .modal { position: fixed; }"),
            ["html", "body"],
        )
        fixed_root = _find_fixed_html_body_rules(raw_css)
        self.assertEqual(
            fixed_root,
            [],
            f"position: fixed must NEVER target html or body (breaks Safari top bleed): {fixed_root}",
        )

    def test_guard2b_pending_skeleton_data_hide_ssot(self):
        """Pending skeleton UI hides data-bound children via one SSOT [data-hide-pending] rule."""
        from html.parser import HTMLParser

        with open(STYLES_CSS, "r", encoding="utf-8") as fh:
            clean_css = re.sub(r"/\*[\s\S]*?\*/", "", fh.read())

        ssot_rules = [
            body
            for header, body in _iter_css_rule_blocks(clean_css)
            if any(re.fullmatch(r"\.is-pending\s+\[data-hide-pending\]", s.strip()) for s in header.split(","))
        ]
        self.assertEqual(
            len(ssot_rules),
            1,
            "styles.css must define exactly one `.is-pending [data-hide-pending]` SSOT rule",
        )
        rule_body = ssot_rules[0]
        self.assertRegex(rule_body, r"opacity\s*:\s*0\b")
        self.assertRegex(rule_body, r"visibility\s*:\s*hidden\b")
        self.assertRegex(rule_body, r"pointer-events\s*:\s*none\b")

        # Forbid per-element ad-hoc `.slice-v-rail.is-pending .child` / `.slice-prog-bar.is-pending .child` drift lists
        adhoc_descendants = []
        for header, _ in _iter_css_rule_blocks(clean_css):
            for sel in header.split(","):
                s = sel.strip()
                if re.search(r"(?:\.slice-v-rail|\.slice-prog-bar)\.is-pending\s+", s):
                    adhoc_descendants.append(s)
        self.assertEqual(
            adhoc_descendants,
            [],
            f"Use declarative [data-hide-pending] in index.html instead of per-child .is-pending CSS selectors: {adhoc_descendants}",
        )
        self.assertNotIn(".prog-fill", clean_css, "Dead selector .prog-fill must not linger in styles.css")

        # Verify index.html declares data-hide-pending on all data-bound slicer rail children
        # (and leaves static skeleton track chrome visible).
        class _AttrCollector(HTMLParser):
            def __init__(self):
                super().__init__()
                self.by_id = {}
                self.by_class = {}

            def handle_starttag(self, tag, attrs):
                ad = {k: (v if v is not None else "") for k, v in attrs}
                if "id" in ad:
                    self.by_id[ad["id"]] = ad
                for cls in (ad.get("class") or "").split():
                    self.by_class.setdefault(cls, []).append(ad)

        parser = _AttrCollector()
        with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as fh:
            parser.feed(fh.read())

        readouts = parser.by_class.get("v-rail-readout", [])
        self.assertTrue(readouts, "Expected .v-rail-readout in workspace/web/index.html")
        for el in readouts:
            self.assertIn(
                "data-hide-pending",
                el,
                ".v-rail-readout must declare data-hide-pending so empty layer placeholders never render in skeleton UI",
            )

        required_hidden_ids = (
            "v-layer-fill",
            "v-layer-pin-ticks",
            "v-layer-thumb-min",
            "v-layer-thumb",
            "v-layer-tether",
            "v-layer-badge",
            "prog-unplayed",
            "prog-thumb",
            "prog-tether",
            "prog-zoom-badge",
        )
        for el_id in required_hidden_ids:
            self.assertIn(el_id, parser.by_id, f"Missing expected element #{el_id} in index.html")
            self.assertIn(
                "data-hide-pending",
                parser.by_id[el_id],
                f"Data-bound rail element #{el_id} must declare data-hide-pending",
            )

        # Static track backgrounds must NOT carry data-hide-pending so the skeleton rail stays visible
        for static_cls in ("v-layer-rail-bg", "prog-minimap"):
            els = parser.by_class.get(static_cls, [])
            self.assertTrue(els, f"Expected static track .{static_cls} in index.html")
            for el in els:
                self.assertNotIn(
                    "data-hide-pending",
                    el,
                    f"Static skeleton track .{static_cls} must stay visible (do not set data-hide-pending)",
                )

    # ==================== GUARD 3: FRONTEND ES MODULES & NO-UNDEF ====================

    def test_guard3a_js_syntax_import_graph_and_exports(self):
        js_files = _iter_non_vendor_js()
        self.assertGreaterEqual(len(js_files), 15, f"Unexpectedly few JS files found: {js_files}")

        # 3a. Run node --check on every non-vendor JS file
        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "node binary is required for JS syntax verification")
        for fpath in js_files:
            proc = subprocess.run(
                [node_bin, "--check", fpath],
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"node --check failed for {os.path.relpath(fpath, REPO_ROOT)}:\n{proc.stderr}",
            )

        # 3b. Verify import graph: zero root-absolute /*.js, targets exist, named imports exported
        export_cache = {}

        def _get_exports(target_path):
            if target_path not in export_cache:
                with open(target_path, "r", encoding="utf-8") as tfh:
                    export_cache[target_path] = _extract_js_exports(tfh.read())
            return export_cache[target_path]

        errors = []
        for fpath in js_files:
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            for m in _JS_IMPORT_RE.finditer(clean):
                spec = m.group("spec").strip()
                clause = (m.group("clause") or "").strip()
                if spec.startswith("/"):
                    errors.append(f"{rel}: root-absolute import forbidden: {spec!r}")
                    continue
                if spec in IMPORTMAP_ALLOWLIST:
                    continue
                if not (spec.startswith("./") or spec.startswith("../")):
                    errors.append(f"{rel}: unexpected bare import specifier: {spec!r}")
                    continue
                target = os.path.normpath(os.path.join(os.path.dirname(fpath), spec))
                if not os.path.isfile(target):
                    errors.append(f"{rel}: missing relative import target {spec!r} -> {target}")
                    continue
                # Validate named imports `{ a, b as c }`
                brace_m = re.search(r"\{([^}]*)\}", clause, re.DOTALL)
                if brace_m:
                    target_exports = _get_exports(target)
                    for item in brace_m.group(1).split(","):
                        tok = item.strip()
                        if not tok:
                            continue
                        orig_name = re.split(r"\s+as\s+", tok)[0].strip()
                        if orig_name not in target_exports:
                            errors.append(
                                f"{rel}: imported symbol {orig_name!r} not exported by {spec!r}"
                            )
        self.assertEqual(errors, [], "Frontend ES module import violations:\n" + "\n".join(errors))

    def test_guard3b_deno_no_undef_when_available(self):
        deno_bin = shutil.which("deno")
        if not deno_bin:
            self.skipTest("deno not installed")
        js_files = _iter_non_vendor_js()
        proc = subprocess.run(
            [deno_bin, "lint", "--json", "--rules-include=no-undef", *js_files],
            capture_output=True,
            text=True,
        )
        data = json.loads(proc.stdout or "{}")
        bad = []
        for diag in data.get("diagnostics", []):
            if diag.get("code") != "no-undef":
                continue
            msg = str(diag.get("message") or "")
            m = re.match(r"^([A-Za-z_$][A-Za-z0-9_$]*)\s+is not defined$", msg)
            ident = m.group(1) if m else msg
            if ident not in BROWSER_DOM_GLOBALS:
                fname = os.path.relpath(diag.get("filename", ""), REPO_ROOT).replace(os.sep, "/")
                line = (diag.get("range") or {}).get("start", {}).get("line", "?")
                bad.append(f"{fname}:{line}: {msg}")
        self.assertEqual(
            bad,
            [],
            "Unexpected unbound identifiers reported by deno lint no-undef:\n" + "\n".join(bad),
        )

    # ==================== GUARD 4: LOCK SEPARATION & GEOMETRY_SIG ====================

    def test_guard4_lock_separation_and_geometry_sig_invariance(self):
        from workspace import assembly, server as ws_server

        with tempfile.TemporaryDirectory(prefix="bam_arch_guard_") as td:
            old_work = os.environ.get("BAM_WORK_DIR")
            old_state = os.environ.get("BAM_STATE_DIR")
            old_printers = os.environ.get("BAM_PRINTERS_CONFIG")
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({"printers": [{"id": "p1s-test", "name": "P1S", "bed_mm": [256, 256]}]}, fh)
            os.environ["BAM_WORK_DIR"] = os.path.join(td, "work")
            os.environ["BAM_STATE_DIR"] = os.path.join(td, "state")
            os.environ["BAM_PRINTERS_CONFIG"] = printers_cfg
            try:
                hub = ws_server.WorkspaceHub()
                self.assertIsNot(
                    hub.lock,
                    hub.orchestrator.lock,
                    "WorkspaceHub.lock and PrintOrchestrator.lock must be distinct lock instances",
                )

                # Build a tiny 1-part 3MF and verify XML edit + flush_to_disk keeps geometry_sig identical
                src_3mf = os.path.join(td, "tiny.3mf")
                verts, tris = _box_mesh(110, 110, 0, 140, 140, 12)
                assembly.write_assembly_3mf(
                    [{"name": "TinyBox", "vertices": verts, "triangles": tris, "color_hex": "#3DA5FF"}],
                    src_3mf,
                    title="Guard4",
                )
                hub.open_file(src_3mf, world="print")
                st_before = hub.snapshot_state()
                sig_before = st_before["geometry_sig"]
                self.assertTrue(sig_before, "Expected non-empty geometry_sig after open_file")

                # Trigger an XML-only metadata edit (bed_type + visibility) and force working.3mf flush
                part_id = hub.print_loaded_mesh["parts"][0]["id"]
                hub.plate_edit("visibility", {"plate_id": st_before["active_plate_id"], "part_ids": [part_id], "hidden": True})
                sess = next(iter(hub.plate_sessions.values()))
                sess.set_bed_type("High Temp Plate")
                sess.flush_to_disk(wait=True)

                st_after = hub.snapshot_state()
                self.assertEqual(
                    st_after["geometry_sig"],
                    sig_before,
                    "XML metadata edit + flush_to_disk(wait=True) must NOT mutate geometry_sig",
                )
                self.assertNotEqual(
                    st_after["print_sig"],
                    st_before["print_sig"],
                    "XML metadata edit must advance print_sig via layout_rev",
                )

                # Reopen the flushed working.3mf directly (src_key == working_path) and verify flush keeps geometry_sig stable
                working_path = sess.working_path
                self.assertTrue(os.path.isfile(working_path))
                hub2 = ws_server.WorkspaceHub()
                hub2.open_file(working_path, world="print")
                sig2_before = hub2.snapshot_state()["geometry_sig"]
                self.assertTrue(sig2_before)
                hub2.plate_edit(
                    "visibility",
                    {
                        "plate_id": hub2.snapshot_state()["active_plate_id"],
                        "part_ids": [hub2.print_loaded_mesh["parts"][0]["id"]],
                        "hidden": False,
                    },
                )
                sess2 = next(iter(hub2.plate_sessions.values()))
                sess2.flush_to_disk(wait=True)
                sig2_after = hub2.snapshot_state()["geometry_sig"]
                self.assertEqual(
                    sig2_after,
                    sig2_before,
                    "Reopened working.3mf flush_to_disk(wait=True) must NOT bust geometry_sig",
                )
            finally:
                for k, v in (
                    ("BAM_WORK_DIR", old_work),
                    ("BAM_STATE_DIR", old_state),
                    ("BAM_PRINTERS_CONFIG", old_printers),
                ):
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    # ==================== GUARD 5: MOBILE SAFARI HUD & WEBKIT MEDIA ====================

    def test_guard5_mobile_hud_token_touch_guard_and_webkit_media(self):
        with open(STYLES_CSS, "r", encoding="utf-8") as fh:
            css = re.sub(r"/\*[\s\S]*?\*/", "", fh.read())

        self.assertRegex(
            css,
            r"--mob-bottom-hud-h\s*:",
            "styles.css must define --mob-bottom-hud-h for synchronized mobile HUD bottom reservation",
        )
        self.assertGreaterEqual(
            len(re.findall(r"var\(\s*--mob-bottom-hud-h\s*\)", css)),
            6,
            "styles.css must share var(--mob-bottom-hud-h) across ViewCube and bottom selection/action bars",
        )

        # installTouchScrollGuard exported from ui_motion.js and wired in app.js
        with open(os.path.join(WEB_DIR, "ui_motion.js"), "r", encoding="utf-8") as fh:
            ui_motion_src = fh.read()
        self.assertIn("installTouchScrollGuard", _extract_js_exports(ui_motion_src))
        with open(os.path.join(WEB_DIR, "app.js"), "r", encoding="utf-8") as fh:
            app_src = _strip_js_comments(fh.read())
        self.assertIn("installTouchScrollGuard", app_src)

        # Zero fetch() calls on multipart/x-mixed-replace or /camera/stream (WebKit rejects multipart fetch)
        bad_fetches = []
        for fpath in _iter_non_vendor_js():
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            if re.search(r"multipart/x-mixed-replace|/camera/stream", clean):
                bad_fetches.append(rel)
        self.assertEqual(
            bad_fetches,
            [],
            f"Frontend JS must NEVER fetch multipart/x-mixed-replace or /camera/stream (breaks WebKit): {bad_fetches}",
        )

    # ==================== GUARD 6: SINGLE PRINTER SPEC & NO EXCLUDE_MM TRUTHINESS TRAP ====================

    def test_guard6_single_printer_spec_and_no_exclude_mm_truthiness_trap(self):
        from bambu_core import printer_specs
        from gui import slicer as gui_slicer
        from workspace import printers as ws_printers

        # 6a. Single canonical model normalizer (no duplicate alias tables outside bambu_core/printer_specs.py)
        self.assertIs(
            gui_slicer.normalize_printer_model,
            printer_specs.normalize_printer_model,
            "gui.slicer.normalize_printer_model must alias bambu_core.printer_specs.normalize_printer_model",
        )
        self.assertIs(
            ws_printers.normalize_printer_model,
            printer_specs.normalize_printer_model,
            "workspace.printers.normalize_printer_model must alias bambu_core.printer_specs.normalize_printer_model",
        )
        self.assertIs(
            ws_printers.PRINTER_SPECS,
            printer_specs.PRINTER_SPECS,
            "workspace.printers.PRINTER_SPECS must alias bambu_core.printer_specs.PRINTER_SPECS",
        )

        scan_roots = ("bambu_core", "workspace", "gui", "cloud", "gcode_inspect")
        forbidden_table_names = frozenset({
            "_PRINTER_MODEL_ALIASES",
            "_MODEL_ID_ALIASES",
            "_MACHINE_JSON_MAP",
            "MODEL_TO_MACHINE_PREFIX",
            "PRINTER_SPECS",
            "PRINTER_MODEL_CAPABILITIES",
        })
        bambu_model_keys = frozenset({
            "A1_MINI", "A1", "A2L", "P1P", "P1S", "P2S", "P3C",
            "X1", "X1C", "X1E", "X2D", "H2S", "H2D", "H2D_PRO", "H2C", "H3C",
            "C12", "C11", "N1", "N7", "N10", "N11", "O1D", "O1S", "O1C",
        })

        def _is_exclude_mm_expr(node):
            if isinstance(node, ast.Name) and node.id == "exclude_mm":
                return True
            if isinstance(node, ast.Attribute) and node.attr == "exclude_mm":
                return True
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get":
                if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "exclude_mm":
                    return True
            if isinstance(node, ast.Subscript):
                sl = node.slice
                if isinstance(sl, ast.Constant) and sl.value == "exclude_mm":
                    return True
            return False

        dup_tables = []
        excl_or_bugs = []
        for root_name in scan_roots:
            root_dir = os.path.join(REPO_ROOT, root_name)
            if not os.path.isdir(root_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in sorted(filenames):
                    if not fn.endswith(".py"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                    with open(fpath, "r", encoding="utf-8") as fh:
                        src = fh.read()
                    tree = ast.parse(src, filename=rel)
                    for node in ast.walk(tree):
                        # Guard 6a: duplicate Bambu model lookup dicts outside bambu_core/printer_specs.py
                        if rel != "bambu_core/printer_specs.py":
                            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Dict):
                                for tgt in node.targets:
                                    if isinstance(tgt, ast.Name) and tgt.id in forbidden_table_names:
                                        dup_tables.append(f"{rel}:{node.lineno}: {tgt.id}")
                            if isinstance(node, ast.Dict):
                                ks = {
                                    k.value for k in node.keys
                                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                                }
                                if len(ks & bambu_model_keys) >= 4:
                                    dup_tables.append(f"{rel}:{node.lineno}: dict with model keys {sorted(ks & bambu_model_keys)[:5]}")
                        # Guard 6b: `exclude_mm or DEFAULT_EXCLUDE_MM` / `pr.get("exclude_mm") or ...` truthiness trap
                        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
                            for val in node.values[:-1]:
                                if _is_exclude_mm_expr(val):
                                    excl_or_bugs.append(f"{rel}:{node.lineno}")
                                    break

        self.assertEqual(
            dup_tables,
            [],
            f"Duplicate Bambu printer model lookup table(s) found outside bambu_core/printer_specs.py: {dup_tables}",
        )
        self.assertEqual(
            excl_or_bugs,
            [],
            f"exclude_mm truthiness bug (`exclude_mm or ...` clobbers `[]`) found at: {excl_or_bugs}",
        )

        # 6c. Frontend JS: no hardcoded Bambu model-ID alias table in bambu_plate.js,
        # and no `excludeMm?.[2] ?? 18` / `exclude_mm || [` truthiness traps.
        with open(os.path.join(WEB_DIR, "three", "bambu_plate.js"), "r", encoding="utf-8") as fh:
            bp_clean = _strip_js_comments(fh.read())
        self.assertIsNone(
            re.search(r"""['"](?:N1|N7|O1D|O1S|O1C|O1E|O1C2|N10)['"]""", bp_clean),
            "workspace/web/three/bambu_plate.js must NOT duplicate Bambu model-ID aliases; use plate_family",
        )

        js_excl_bugs = []
        for fpath in _iter_non_vendor_js():
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            if re.search(r"excludeMm\?\.\[\s*2\s*\]\s*\?\?|exclude_mm\s*\|\|\s*\[", clean):
                js_excl_bugs.append(rel)
        self.assertEqual(
            js_excl_bugs,
            [],
            f"Frontend JS exclude_mm empty-array fallback bug found in: {js_excl_bugs}",
        )

        # 6d. PRINTER_MODEL_CAPABILITIES schema uniformity (explicit bool chamber_sensor & enclosed)
        #     and PRINTER_MODEL_ASSETS parity in workspace/web/shared/printer_ui_helpers.js
        for mkey, spec in printer_specs.PRINTER_MODEL_CAPABILITIES.items():
            for req_bool in ("chamber_sensor", "enclosed"):
                self.assertIn(
                    req_bool,
                    spec,
                    f"PRINTER_MODEL_CAPABILITIES[{mkey!r}] must explicitly declare {req_bool!r}",
                )
                self.assertIsInstance(
                    spec[req_bool],
                    bool,
                    f"PRINTER_MODEL_CAPABILITIES[{mkey!r}][{req_bool!r}] must be bool, got {type(spec[req_bool]).__name__}",
                )

        helpers_path = os.path.join(WEB_DIR, "shared", "printer_ui_helpers.js")
        with open(helpers_path, "r", encoding="utf-8") as fh:
            helpers_clean = _strip_js_comments(fh.read())
        assets_m = re.search(r"\bconst\s+PRINTER_MODEL_ASSETS\s*=\s*\{([\s\S]*?)\};", helpers_clean)
        self.assertIsNotNone(
            assets_m,
            "PRINTER_MODEL_ASSETS map not found in workspace/web/shared/printer_ui_helpers.js",
        )
        asset_keys = set(re.findall(r"""(?:^|[,\s])['"]?([A-Z0-9_]+)['"]?\s*:\s*['"][^'"]+['"]""", assets_m.group(1)))
        missing_assets = sorted(set(printer_specs.PRINTER_MODEL_CAPABILITIES.keys()) - asset_keys)
        self.assertEqual(
            missing_assets,
            [],
            f"Canonical model key(s) missing from PRINTER_MODEL_ASSETS in workspace/web/shared/printer_ui_helpers.js: {missing_assets}",
        )

    # ==================== GUARD 7: MCP / CLI / HTTP CONTRACT & TOKEN BUDGET ====================

    def test_guard7_mcp_cli_http_contract_and_token_budget(self):
        import importlib.machinery
        import importlib.util
        from workspace import cli_bridge, printers

        def _load_script(mod_name, rel_path):
            full = os.path.join(REPO_ROOT, rel_path)
            loader = importlib.machinery.SourceFileLoader(mod_name, full)
            spec = importlib.util.spec_from_loader(mod_name, loader)
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            return mod

        mcp = _load_script("bambuild_mcp_guard7", "bambuild-mcp")
        agentctl = _load_script("agentctl_guard7", "agentctl")
        real_parser = agentctl.build_parser()
        bridge_parser = cli_bridge.build_parser()

        # 7a. Token budget ceiling: compact JSON schema <= 24,000 bytes
        compact_bytes = len(json.dumps(mcp.TOOLS, separators=(",", ":")))
        self.assertLessEqual(
            compact_bytes,
            24_000,
            f"bambuild-mcp TOOLS compact schema is {compact_bytes} bytes (budget <= 24,000)",
        )

        # 7b. Canonical AMS slot SSOT alignment (including R1..R9, A5..A9, HT1..HT8, EXT)
        self.assertEqual(
            tuple(mcp.ALL_AMS_SLOTS),
            tuple(printers.CANONICAL_AMS_SLOTS),
            "bambuild-mcp ALL_AMS_SLOTS must match workspace.printers.CANONICAL_AMS_SLOTS",
        )
        for sl in mcp.ALL_AMS_SLOTS:
            self.assertIsNotNone(printers._SLOT_LABEL_RE.fullmatch(sl), f"slot {sl!r} fails _SLOT_LABEL_RE")
            printers.parse_ams_slot(sl)

        # 7c. Every MCP tool and every enum action builds valid argv accepted by agentctl's real ArgumentParser
        sample_args_by_tool = {
            "printer_hms": {},
            "printer_dry_status": {},
            "printer_load": {"slot": "A1", "dry_run": True},
            "printer_unload": {"slot": "A1", "dry_run": True},
            "printer_file_info": {"file": "/tmp/a.3mf"},
            "printer_slice": {"file": "/tmp/a.3mf", "plate": 1, "timelapse": True},
            "printer_lint": {"file": "/tmp/a.gcode.3mf", "plate": 1},
            "printer_slice_diff": {"old_file": "/tmp/a.gcode.3mf", "new_file": "/tmp/b.gcode.3mf"},
            "printer_layer_view": {"file": "/tmp/a.gcode.3mf", "layer": 1, "out_path": "/tmp/view.png"},
            "workspace_open": {"file": "/tmp/a.3mf", "world": "print", "open_browser": False},
            "workspace_see": {"out_path": "/tmp/see.png", "timeout_s": 2.0},
            "workspace_render": {"view": "iso", "world": "assembly", "out_path": "/tmp/ren.png"},
            "workspace_point": {"world": "print", "layer": 2, "view_preset": "top"},
            "workspace_palette": {"apply": {"p1": {"hex": "#FF0000"}}},
            "makerworld_info": {"model": "3709942"},
            "makerworld_download": {"model": "3709942", "out_dir": "/tmp/mw"},
            "makerworld_parts": {"file": "/tmp/a.3mf"},
            "makerworld_remix": {"file": "/tmp/a.3mf", "out_path": "/tmp/out.3mf", "picks": ["1:1"]},
        }
        action_samples = {
            "workspace_project": {
                "details": {},
                "set_details": {"updates": {"Title": "T"}},
                "aux": {"path": "Auxiliaries/a.png", "out_path": "/tmp/aux.png"},
                "put_aux": {"path": "Auxiliaries/a.md", "text": "# Hi"},
                "delete_aux": {"path": "Auxiliaries/a.md"},
                "recent": {"auto_start": True},
                "open": {"path": "/tmp/a.3mf", "open_browser": False},
                "close": {},
                "rename": {"name": "NewName"},
                "revert": {},
                "fs_list": {"path": "/tmp"},
                "fs_favorites": {"fav_op": "list"},
            },
            "workspace_assembly": {
                "meta": {},
                "subparts": {"part_id": "p1"},
                "features": {"part_id": "p1"},
                "lay_flat": {"part_id": "p1", "direction": "+z"},
                "mate_faces": {"moving_part_id": "p1", "target_part_id": "p2"},
                "hinge_rotate": {"part_ids": ["p1"], "angle_deg": 30},
                "transform": {"transforms": [{"object_id": "1", "dx_mm": 1}]},
                "reset": {},
                "groups": {"groups": []},
                "hidden_subregions": {"items": []},
                "color": {"part_ids": ["p1"], "hex": "#112233"},
            },
            "workspace_plate": {
                "list": {},
                "meta": {},
                "select": {"plate_id": "pl_1"},
                "create": {"name": "P2"},
                "delete": {"plate_id": "pl_1"},
                "merge": {"source_plate_id": "pl_2", "target_plate_id": "pl_1"},
                "consolidate": {"plate_ids": ["pl_1"]},
                "transform": {"transforms": [{"object_id": "1", "dx_mm": 5}]},
                "lay_flat": {"part_id": "p1", "direction": "-z"},
                "duplicate": {"part_ids": ["p1"], "count": 2, "dry_run": True},
                "move_parts": {"part_ids": ["p1"], "target_plate_id": "new"},
                "visibility": {"part_ids": ["p1"], "hidden": True},
                "color": {"part_ids": ["p1"], "hex": "#FF0000"},
                "delete_parts": {"part_ids": ["p1"]},
                "bed_type": {"bed_type": "Textured PEI Plate"},
                "prime_tower": {"enabled": True},
                "violations": {},
                "autofix": {"repack": True},
                "undo": {},
                "redo": {},
                "flush": {},
                "slice": {"plate_id": "pl_1"},
                "slice_cancel": {"cancel_all": True},
                "slice_prioritize": {"plate_id": "pl_1"},
                "layer_gcode": {"layer": 1},
                "settings_get": {"query": "infill"},
                "settings_set": {"settings": {"layer_height": "0.2"}},
                "settings_schema": {"scope": "project"},
                "settings_state": {"plate_id": "pl_1"},
                "preset": {"preset_id": "0.20mm Standard @BBL X1C"},
                "slicer_engines": {"include_unavailable": False},
                "slicer_select": {"engine_id": "orca_slicer"},
                "slicer_add": {"engine_id": "orca-fork", "name": "Orca Fork", "app_path": "/Applications/OrcaSlicer.app"},
                "slicer_remove": {"engine_id": "orca-fork"},
            },
            "workspace_pins": {
                "list": {},
                "add": {"x": 10, "y": 20, "note": "n"},
                "update": {"pin_id": "P1", "resolved": True},
                "comment": {"pin_id": "P1", "text": "ok"},
                "delete": {"pin_id": "P1"},
            },
            "fleet_printer": {
                "list": {},
                "overview": {"auto_start": True},
                "capabilities": {},
                "select": {"printer_id": "p1s"},
                "status": {"printer_id": "p1s"},
                "dashboard": {"printer_id": "p1s"},
                "camera": {"printer_id": "p1s", "out_path": "/tmp/cam.jpg"},
                "wake": {"printer_id": "p1s"},
                "cycle_plug": {"printer_id": "p1s"},
                "auto_power": {"printer_id": "p1s"},
                "calibration": {"printer_id": "p1s", "config": {"bed_leveling": True}},
                "control": {"printer_id": "p1s", "control_action": "light", "on": True},
                "videos": {"printer_id": "p1s"},
            },
            "fleet_filaments": {
                "list": {},
                "profiles": {"material": "PLA"},
                "spool": {"spool": {"id": "s1"}, "spool_op": "toggle"},
                "ams_override": {"printer_id": "p1s", "slot": "R1", "material": "PLA"},
            },
            "fleet_print": {
                "context": {"plate_id": "pl_1"},
                "pick_ams": {"slot": "R1", "model_idx": 0},
                "start": {"plate_id": "pl_1", "mapping": ["R1", "EXT"], "calib": {"bed_leveling": True}, "dry_run": True},
                "cancel": {"printer_id": "p1s"},
                "dismiss": {"printer_id": "p1s"},
                "job": {"printer_id": "p1s"},
                "history": {"limit": 10},
                "history_detail": {"printer_id": "p1s", "clip_id": "c1"},
            },
        }

        for tool in mcp.TOOLS:
            tname = tool["name"]
            props = tool["inputSchema"].get("properties") or {}
            act_prop = props.get("action")
            if isinstance(act_prop, dict) and "enum" in act_prop:
                self.assertIn(tname, action_samples, f"Guard7 missing action_samples entry for {tname}")
                for act in act_prop["enum"]:
                    self.assertIn(act, action_samples[tname], f"Guard7 missing sample for {tname}.{act}")
                    call_args = dict(action_samples[tname][act], action=act)
                    argv, _ = mcp.build_argv(tname, call_args)
                    real_parser.parse_args(argv)
                    if argv and argv[0] in ("workspace", "fleet"):
                        bridge_parser.parse_args(argv)
                # Exercise every control_action enum value for fleet_printer
                if tname == "fleet_printer":
                    for cact in props["control_action"]["enum"]:
                        argv, _ = mcp.build_argv(
                            "fleet_printer",
                            {"action": "control", "printer_id": "p1s", "control_action": cact},
                        )
                        real_parser.parse_args(argv)
                        bridge_parser.parse_args(argv)
            else:
                self.assertIn(tname, sample_args_by_tool, f"Guard7 missing sample_args entry for {tname}")
                argv, _ = mcp.build_argv(tname, sample_args_by_tool[tname])
                real_parser.parse_args(argv)
                if argv and argv[0] in ("workspace", "fleet"):
                    bridge_parser.parse_args(argv)

        # 7d. Every /api/... route literal in workspace/cli_bridge.py matches a real route in workspace/http_routes.py
        routes_path = os.path.join(REPO_ROOT, "workspace", "http_routes.py")
        with open(routes_path, "r", encoding="utf-8") as fh:
            routes_tree = ast.parse(fh.read(), filename="workspace/http_routes.py")

        exact_routes = set()
        prefix_suffix_routes = []

        def _extract_str_call(call_node, attr_name):
            if (
                isinstance(call_node, ast.Call)
                and isinstance(call_node.func, ast.Attribute)
                and call_node.func.attr == attr_name
                and call_node.args
                and isinstance(call_node.args[0], ast.Constant)
                and isinstance(call_node.args[0].value, str)
            ):
                return call_node.args[0].value
            return None

        for node in ast.walk(routes_tree):
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.Eq):
                for side in (node.left, node.comparators[0]):
                    if isinstance(side, ast.Constant) and isinstance(side.value, str) and side.value.startswith("/api/"):
                        exact_routes.add(side.value)
            if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And):
                pref = suff = None
                for v in node.values:
                    p_hit = _extract_str_call(v, "startswith")
                    if p_hit and p_hit.startswith("/api/"):
                        pref = p_hit
                    s_hit = _extract_str_call(v, "endswith")
                    if s_hit:
                        suff = s_hit
                if pref and suff:
                    prefix_suffix_routes.append((pref, suff))
            if isinstance(node, ast.If):
                p_hit = _extract_str_call(node.test, "startswith")
                if p_hit and p_hit.startswith("/api/"):
                    prefix_suffix_routes.append((p_hit, ""))

        bridge_path = os.path.join(REPO_ROOT, "workspace", "cli_bridge.py")
        with open(bridge_path, "r", encoding="utf-8") as fh:
            bridge_tree = ast.parse(fh.read(), filename="workspace/cli_bridge.py")

        bridge_routes = set()
        for node in ast.walk(bridge_tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("/api/"):
                bridge_routes.add(node.value)
        self.assertGreaterEqual(len(bridge_routes), 40, "Expected >= 40 /api/ routes in workspace/cli_bridge.py")

        unmatched = []
        for raw_r in sorted(bridge_routes):
            norm = raw_r
            if norm.endswith("%s") and not norm.endswith("/%s"):
                norm = norm[:-2]
            norm = norm.replace("%s", "X").replace("%d", "1")
            if norm.endswith("/"):
                norm = norm + "X"
            matched = (norm in exact_routes) or any(
                norm.startswith(pref) and (not suff or norm.endswith(suff))
                for pref, suff in prefix_suffix_routes
            )
            if not matched:
                unmatched.append(raw_r)
        self.assertEqual(
            unmatched,
            [],
            f"Route literals in workspace/cli_bridge.py not handled in workspace/http_routes.py: {unmatched}",
        )

    # ==================== GUARD 8: MCP DESTRUCTIVE HINTS & SAFETY ====================

    def test_guard8_mcp_destructive_hints_and_safety(self):
        import importlib.machinery
        import importlib.util

        mcp_path = os.path.join(REPO_ROOT, "bambuild-mcp")
        loader = importlib.machinery.SourceFileLoader("bambuild_mcp_guard8", mcp_path)
        spec = importlib.util.spec_from_loader("bambuild_mcp_guard8", loader)
        mcp = importlib.util.module_from_spec(spec)
        loader.exec_module(mcp)

        destructive_re = re.compile(
            r"\b(?:delete|revert|stop|plug|cycle_plug|start|reset|"
            r"temp_nozzle|temp_bed|temp_chamber|delete_parts|delete_aux|"
            r"extrude|home|jog|ams_dry|bed_dry|slicer_add|slicer_remove)\b",
            re.I,
        )

        def _collect_enum_strings(schema):
            out = []
            if isinstance(schema, dict):
                if isinstance(schema.get("enum"), list):
                    out.extend(str(x) for x in schema["enum"])
                for v in schema.values():
                    out.extend(_collect_enum_strings(v))
            elif isinstance(schema, list):
                for v in schema:
                    out.extend(_collect_enum_strings(v))
            return out

        bad_hints = []
        bad_readonly = []
        for tool in mcp.TOOLS:
            name = tool["name"]
            ann = tool.get("annotations") or {}
            if ann.get("readOnlyHint") is True and ann.get("destructiveHint") is not False:
                bad_readonly.append(name)
            haystack = [name, tool.get("description") or ""] + _collect_enum_strings(tool.get("inputSchema") or {})
            hits = sorted({m.group(0).lower() for s in haystack for m in destructive_re.finditer(s)})
            if hits and ann.get("destructiveHint") is not True:
                bad_hints.append(f"{name} (verbs={hits}, destructiveHint={ann.get('destructiveHint')!r})")

        self.assertEqual(
            bad_hints,
            [],
            "MCP tools exposing destructive/physical verbs MUST set destructiveHint=True:\n" + "\n".join(bad_hints),
        )
        self.assertEqual(
            bad_readonly,
            [],
            f"Read-only MCP tools must set destructiveHint=False: {bad_readonly}",
        )

        # Safety contract: dry_run on fleet_print start emits --dry-run, and dry_run on unsupported workspace_plate actions fails closed
        fp_argv, _ = mcp.build_argv("fleet_print", {"action": "start", "plate_id": "pl_1", "dry_run": True})
        self.assertIn("--dry-run", fp_argv)
        for bad_act, extra in (
            ("delete", {"plate_id": "pl_1"}),
            ("delete_parts", {"part_ids": ["p1"]}),
            ("settings_set", {"settings": {"layer_height": "0.2"}}),
            ("preset", {"preset_id": "0.20mm Standard @BBL X1C"}),
            ("slice", {"plate_id": "pl_1"}),
        ):
            with self.assertRaises(ValueError, msg=f"workspace_plate.{bad_act} must reject dry_run=True"):
                mcp.build_argv("workspace_plate", dict(extra, action=bad_act, dry_run=True))

    # ==================== GUARD 9: NO FLUSH_TO_DISK INSIDE HUB LOCK ====================

    def test_guard9_no_flush_to_disk_inside_hub_lock(self):
        scan_files = (
            "workspace/server.py",
            "workspace/session_store.py",
            "workspace/assembly_service.py",
            "workspace/nav_controller.py",
            "workspace/slice_service.py",
            "workspace/plate_edit_service.py",
        )

        def _is_hub_lock(expr):
            return (
                isinstance(expr, ast.Attribute)
                and isinstance(expr.value, ast.Name)
                and expr.value.id in ("self", "hub")
                and expr.attr == "lock"
            )

        violations = []

        for rel_path in scan_files:
            full_path = os.path.join(REPO_ROOT, rel_path)
            self.assertTrue(os.path.isfile(full_path), f"Guard 9 target missing: {rel_path}")
            with open(full_path, "r", encoding="utf-8") as fh:
                src = fh.read()
            tree = ast.parse(src, filename=rel_path)

            def _visit(node, func_name="<module>", lock_lines=()):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    func_name = node.name
                    lock_lines = ()
                if isinstance(node, ast.With):
                    if any(_is_hub_lock(item.context_expr) for item in node.items):
                        lock_lines = lock_lines + (node.lineno,)
                if isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Attribute) and node.func.attr == "flush_to_disk":
                        if lock_lines:
                            violations.append(
                                f"{rel_path}:{node.lineno} in {func_name} (inside with hub/self.lock at line {lock_lines[-1]})"
                            )
                        elif func_name.endswith("_locked"):
                            violations.append(
                                f"{rel_path}:{node.lineno} in {func_name} (inside *_locked helper)"
                            )
                for child in ast.iter_child_nodes(node):
                    _visit(child, func_name, lock_lines)

            _visit(tree)

        self.assertEqual(
            violations,
            [],
            f"flush_to_disk must NEVER be called while holding WorkspaceHub.lock: {violations}",
        )

    # ==================== GUARD 10: ACYCLIC PACKAGE LAYERING ====================

    def test_guard10_acyclic_package_layering(self):
        def _collect_imports(fpath, pkg_name):
            """Return list of (lineno, top_pkg, full_mod_or_name) for every import statement in fpath."""
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=rel)
            hits = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        hits.append((node.lineno, top, alias.name))
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        base_mod = f"{pkg_name}.{node.module}" if node.module else pkg_name
                        for alias in node.names:
                            full = f"{base_mod}.{alias.name}" if not node.module else base_mod
                            hits.append((node.lineno, pkg_name, full))
                    elif node.module:
                        top = node.module.split(".", 1)[0]
                        hits.append((node.lineno, top, node.module))
                        for alias in node.names:
                            if alias.name != "*":
                                hits.append((node.lineno, top, f"{node.module}.{alias.name}"))
            return hits

        def _iter_pkg_py(pkg_name):
            root_dir = os.path.join(REPO_ROOT, pkg_name)
            if not os.path.isdir(root_dir):
                return []
            out = []
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
                for fn in sorted(filenames):
                    if fn.endswith(".py"):
                        out.append(os.path.join(dirpath, fn))
            return out

        # 10a. bambu_core/ MUST be a zero-dependency leaf (ZERO imports from workspace/gui/cloud/gcode_inspect)
        core_files = _iter_pkg_py("bambu_core")
        self.assertGreaterEqual(len(core_files), 4, f"Expected bambu_core/ leaf modules, found: {core_files}")
        core_forbidden = frozenset({"workspace", "gui", "cloud", "gcode_inspect"})
        core_violations = []
        for fpath in core_files:
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            for lineno, top, full in _collect_imports(fpath, "bambu_core"):
                if top in core_forbidden:
                    core_violations.append(f"{rel}:{lineno}: imports {full}")
        self.assertEqual(
            core_violations,
            [],
            "bambu_core/ must have ZERO imports from workspace/gui/cloud/gcode_inspect:\n"
            + "\n".join(core_violations),
        )

        # 10b. gui/, cloud/, and gcode_inspect/ MUST have ZERO imports from workspace
        upward_violations = []
        for pkg in ("gui", "cloud", "gcode_inspect"):
            for fpath in _iter_pkg_py(pkg):
                rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                for lineno, top, full in _collect_imports(fpath, pkg):
                    if top == "workspace":
                        upward_violations.append(f"{rel}:{lineno}: imports {full}")
        self.assertEqual(
            upward_violations,
            [],
            "gui/, cloud/, and gcode_inspect/ must have ZERO upward imports from workspace:\n"
            + "\n".join(upward_violations),
        )

        # 10c. ZERO circular imports among protected workspace/ module pairs
        ws_mod_imports = {}
        for fpath in _iter_pkg_py("workspace"):
            mod_name = os.path.splitext(os.path.basename(fpath))[0]
            targets = set()
            for _, top, full in _collect_imports(fpath, "workspace"):
                if top == "workspace" and "." in full:
                    parts = full.split(".")
                    if len(parts) >= 2:
                        targets.add(parts[1])
            ws_mod_imports[mod_name] = targets

        protected_pairs = (
            ("plate_ops", "plate_thumbs"),
            ("printers", "filaments"),
            ("printers", "layout"),
            ("plate_ops", "slicer_settings_ops"),
            ("server", "session_store"),
            ("server", "assembly_service"),
            ("server", "nav_controller"),
            ("server", "slice_service"),
            ("server", "plate_edit_service"),
        )
        cycle_violations = []
        for mod_a, mod_b in protected_pairs:
            a_imports_b = mod_b in ws_mod_imports.get(mod_a, set())
            b_imports_a = mod_a in ws_mod_imports.get(mod_b, set())
            if a_imports_b and b_imports_a:
                cycle_violations.append(f"workspace.{mod_a} <-> workspace.{mod_b}")
        self.assertEqual(
            cycle_violations,
            [],
            f"Circular imports detected inside workspace/: {cycle_violations}",
        )

    # ==================== GUARD 11: SLICER SCHEMA & WRITE SAFETY ====================

    def test_guard11_slicer_schema_and_write_safety(self):
        from workspace import plate_ops, slicer_catalog

        schema_path = os.path.join(REPO_ROOT, "workspace", "slicer_schema.json")
        with open(schema_path, "r", encoding="utf-8") as fh:
            raw_schema = json.load(fh)
        schema_keys = {f.get("key") for f in (raw_schema.get("fields") or [])}

        # 11a. Zero protected hardware-identity keys in workspace/slicer_schema.json
        leaked = sorted(schema_keys & set(slicer_catalog.PROTECTED_HARDWARE_KEYS))
        self.assertEqual(
            leaked,
            [],
            f"workspace/slicer_schema.json must NOT expose protected hardware-identity keys: {leaked}",
        )
        self.assertNotIn("first_layer_print_sequence", raw_schema.get("plate_scoped_keys") or [])

        # 11b. reconcile_schema('A1 mini') normalizes to A1_MINI with max_bed_temp_c == 80
        a1m = slicer_catalog.reconcile_schema("A1 mini", app_path="/nonexistent/studio.app")
        self.assertEqual(a1m["printer_model"], "A1_MINI")
        self.assertEqual(a1m["capabilities"]["max_bed_temp_c"], 80)
        a1m_by_k = {f["key"]: f for f in a1m["fields"]}
        for bt_k in ("textured_plate_temp", "hot_plate_temp", "cool_plate_temp", "supertack_plate_temp"):
            if bt_k in a1m_by_k:
                self.assertEqual(a1m_by_k[bt_k].get("max"), 80, f"{bt_k} must clamp to A1_MINI 80C")

        # 11c. plate_ops.update_slicer_settings rejects _STRUCTURAL_XML_META_KEYS on XML scopes
        for scope_name in ("plate", "object", "part"):
            for bad_k in ("plater_id", "extruder", "matrix", "bam_origin", "source_file"):
                self.assertIn(bad_k, plate_ops.PlateWorkingSession._STRUCTURAL_XML_META_KEYS)
                with self.assertRaises(ValueError, msg=f"{bad_k} must be rejected at {scope_name} scope"):
                    plate_ops.PlateWorkingSession._validate_slicer_setting_write(bad_k, "1", scope_name)

    # ==================== GUARD 12: ZERO SIM SPECIAL-CASING IN PRODUCTION CODE ====================

    def test_guard12_zero_sim_detection_in_production_code(self):
        """Production BamBuild code must treat virtual printers identically to real hardware."""
        from bambu_core import printer_specs
        from sim import virtual_printer as vp

        # 12a. sim/virtual_printer.MODEL_SPECS stays in lockstep with bambu_core.printer_specs.PRINTER_SPECS (SSOT)
        self.assertEqual(
            set(vp.MODEL_SPECS.keys()),
            set(printer_specs.PRINTER_SPECS.keys()),
            "sim/virtual_printer.MODEL_SPECS must cover every model in bambu_core.printer_specs.PRINTER_SPECS",
        )
        for mkey, core in printer_specs.PRINTER_SPECS.items():
            sim_spec = vp.MODEL_SPECS[mkey]
            self.assertEqual(sim_spec["bed_mm"], [int(core["bed_mm"][0]), int(core["bed_mm"][1])], mkey)
            self.assertEqual(sim_spec["max_nozzle_c"], int(core["max_nozzle_temp_c"]), mkey)
            self.assertEqual(sim_spec["max_bed_c"], int(core["max_bed_temp_c"]), mkey)
            self.assertEqual(sim_spec["nozzle_count"], int(core["nozzle_count"]), mkey)
            self.assertEqual(sim_spec["chamber_heater"], bool(core["chamber_heater"]), mkey)
            self.assertEqual(sim_spec["camera_protocol"], core["camera_protocol"], mkey)
            self.assertEqual(sim_spec["cameras"], list(core["cameras"]), mkey)

        # 12b. Production Python packages and CLI/MCP scripts must NEVER import sim or branch on sim flags
        sim_pattern = re.compile(
            r"""(?:"""
            r"""\bis_sim\b|\bsim_mode\b|"""
            r"""\.get\(\s*['"]sim['"]|\[['"]sim['"]\]|"""
            r"""startswith\(\s*['"]sim-['"]|"""
            r"""\[Sim\]|\bfake_camera\b|\bvirtual_printer\b"""
            r""")"""
        )
        prod_py_files = []
        for root_name in ("bambu_core", "cloud", "gui", "workspace"):
            root_dir = os.path.join(REPO_ROOT, root_name)
            if not os.path.isdir(root_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", "vendor"))
                for fn in sorted(filenames):
                    if fn.endswith(".py"):
                        prod_py_files.append(os.path.join(dirpath, fn))
        for script_name in ("agentctl", "bambuild-mcp"):
            sp = os.path.join(REPO_ROOT, script_name)
            if os.path.isfile(sp):
                prod_py_files.append(sp)

        violations = []
        for fpath in prod_py_files:
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                src = fh.read()
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "sim" or alias.name.startswith("sim."):
                            violations.append(f"{rel}:{node.lineno}: imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "sim" or mod.startswith("sim."):
                        violations.append(f"{rel}:{node.lineno}: imports from {mod}")
            for lineno, line in enumerate(src.splitlines(), 1):
                m = sim_pattern.search(line)
                if m:
                    violations.append(f"{rel}:{lineno}: sim-detection token {m.group(0)!r}")

        # 12c. Frontend JS must also have ZERO sim-detection branches
        for fpath in _iter_non_vendor_js():
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            for lineno, line in enumerate(clean.splitlines(), 1):
                m = sim_pattern.search(line)
                if m:
                    violations.append(f"{rel}:{lineno}: sim-detection token {m.group(0)!r}")

        self.assertEqual(
            violations,
            [],
            "Production BamBuild code must have ZERO simulator imports or sim-detection branches:\n"
            + "\n".join(violations),
        )

    # ==================== GUARD 13: CI & TEST RUNNER COVERAGE PARITY ====================

    def test_guard13_ci_and_runner_execute_mixed_test_files(self):
        """CI must invoke bin/run-tests (never bare unittest discover), and bin/run-tests must run both
        top-level test_* functions and unittest.TestCase subclasses in mixed test modules."""
        import importlib.machinery
        import importlib.util

        ci_path = os.path.join(REPO_ROOT, ".github", "workflows", "ci.yml")
        with open(ci_path, "r", encoding="utf-8") as fh:
            ci_text = fh.read()
        self.assertIn("bin/run-tests", ci_text, "ci.yml must execute bin/run-tests")
        self.assertNotIn("unittest discover", ci_text, "ci.yml must not use bare unittest discover")

        runner_path = os.path.join(REPO_ROOT, "bin", "run-tests")
        loader = importlib.machinery.SourceFileLoader("bambuild_run_tests_guard13", runner_path)
        spec = importlib.util.spec_from_loader("bambuild_run_tests_guard13", loader)
        runner = importlib.util.module_from_spec(spec)
        loader.exec_module(runner)

        plan_rels = [rel for rel, _ in runner._build_plan(sys.executable)]
        self.assertIn("tests/test_printers_matrix.py", plan_rels)

        matrix_path = os.path.join(REPO_ROOT, "tests", "test_printers_matrix.py")
        _mod, fns, suite = runner._discover_pytest_style_file(matrix_path)
        self.assertGreaterEqual(len(fns), 5, f"Expected >=5 top-level test_* functions in test_printers_matrix.py, got {len(fns)}")
        self.assertGreaterEqual(
            suite.countTestCases(),
            24,
            f"Expected >=24 unittest.TestCase methods in test_printers_matrix.py, got {suite.countTestCases()}",
        )

        # Runtime self-check: mixed file executes BOTH top-level functions and TestCase methods, and fails loudly on TestCase failure
        with tempfile.TemporaryDirectory(prefix="bam_guard13_") as td:
            marker = os.path.join(td, "ran.txt")
            pass_file = os.path.join(td, "test_mixed_pass.py")
            with open(pass_file, "w", encoding="utf-8") as fh:
                fh.write(
                    "import unittest\n"
                    f"MARKER = {marker!r}\n"
                    "def test_fn():\n"
                    "    open(MARKER, 'a').write('fn\\n')\n"
                    "class MixedTC(unittest.TestCase):\n"
                    "    def test_tc(self):\n"
                    "        open(MARKER, 'a').write('tc\\n')\n"
                )
            proc_ok = subprocess.run(
                [sys.executable, runner_path, "--run-pytest-file", pass_file],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            with open(marker, "r", encoding="utf-8") as fh:
                ran = fh.read().splitlines()
            self.assertEqual(ran, ["fn", "tc"], f"Expected both top-level fn and TestCase to run, got {ran}")

            fail_file = os.path.join(td, "test_mixed_fail.py")
            with open(fail_file, "w", encoding="utf-8") as fh:
                fh.write(
                    "import unittest\n"
                    "def test_fn():\n"
                    "    assert True\n"
                    "class FailTC(unittest.TestCase):\n"
                    "    def test_boom(self):\n"
                    "        self.fail('intentional guard13 failure')\n"
                )
            proc_fail = subprocess.run(
                [sys.executable, runner_path, "--run-pytest-file", fail_file],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc_fail.returncode, 0, "Failing unittest.TestCase method must fail --run-pytest-file")

    # ==================== GUARD 14: SLICER ENGINE & HTTP BOUNDARY SECURITY ====================

    def test_guard14_slicer_engine_and_http_boundary_security(self):
        """Enforce allowlisted slicer bundles, bundle_id regex, credential path denylist,
        bsgui_url scheme/shared_fs hardening, and gui/server.py CSRF/Host guards."""
        from bambu_core import slicer_engines
        from workspace import http_routes, printers

        # 14a. Strict bundle_id regex rejects option-injection flags like -globalDomain
        self.assertFalse(slicer_engines.is_valid_bundle_id("-globalDomain"))
        self.assertFalse(slicer_engines.is_valid_bundle_id("com.evil/slash"))
        self.assertFalse(slicer_engines.is_valid_bundle_id("com.evil space"))
        self.assertTrue(slicer_engines.is_valid_bundle_id("com.bambulab.bambu-studio"))

        # 14b. gui/slicer.py must re-validate bundle_id before invoking `defaults write`
        with open(os.path.join(REPO_ROOT, "gui", "slicer.py"), "r", encoding="utf-8") as fh:
            slicer_src = fh.read()
        self.assertIn("is_valid_bundle_id(bundle_id)", slicer_src)

        # 14c. upsert_slicer_engine rejects arbitrary shell/host binaries fail-closed
        for bad_spec in (
            {"id": "guard14-sh", "name": "Sh", "binary": "/bin/sh"},
            {"id": "guard14-etc", "name": "Etc", "binary": "/etc/passwd"},
            {"id": "guard14-bid", "name": "Bid", "app_path": "/Applications/OrcaSlicer.app", "bundle_id": "-globalDomain"},
        ):
            with self.assertRaises(ValueError):
                slicer_engines.upsert_slicer_engine(bad_spec)

        # 14d. validate_host_path blocks ~/.bambuild/{printers,ha-creds}.json, ~/.config/{bambuild/printer,bambu-printer/ha-creds.json},
        #      and env-overridden BAM_HA_CREDS & BAM_SENSORS_CONFIG files placed directly under $HOME
        home = os.path.expanduser("~")
        for cred_p in (
            os.path.join(home, ".bambuild", "printers.json"),
            os.path.join(home, ".config", "bambuild", "printer"),
            os.path.join(home, ".bambuild", "ha-creds.json"),
            os.path.join(home, ".config", "bambu-printer", "ha-creds.json"),
        ):
            with self.assertRaises(http_routes.HostPathDeniedError):
                http_routes.validate_host_path(cred_p, purpose="read")

        for env_key, fname in (
            ("BAM_HA_CREDS", "bam_guard14_custom_ha_creds.json"),
            ("BAM_SENSORS_CONFIG", "bam_guard14_custom_sensors.json"),
        ):
            custom_p = os.path.join(home, fname)
            old_val = os.environ.get(env_key)
            os.environ[env_key] = custom_p
            try:
                for purpose in ("read", "write"):
                    with self.assertRaises(
                        http_routes.HostPathDeniedError,
                        msg=f"validate_host_path({purpose!r}) must reject env-overridden {env_key} under $HOME",
                    ):
                        http_routes.validate_host_path(custom_p, purpose=purpose)
            finally:
                if old_val is None:
                    os.environ.pop(env_key, None)
                else:
                    os.environ[env_key] = old_val

        # 14e. add_printer rejects file:// bsgui_url and ignores shared_fs=True on non-loopback URLs
        with tempfile.TemporaryDirectory(prefix="bam_guard14_") as td:
            pm = printers.PrinterManager(
                config_path=os.path.join(td, "printers.json"),
                ams_cache_path=os.path.join(td, "ams.json"),
            )
            with self.assertRaises(ValueError):
                pm.add_printer({"name": "Bad", "model": "P1S", "bsgui_url": "file:///etc/hosts"})
            with self.assertRaises(ValueError):
                pm.add_printer({"name": "BadSSRF", "model": "P1S", "gateway_url": "http://192.168.1.5:8010", "shared_fs": True})

        # 14f. gui/server.py enforces Origin & Host validation on POST /action
        with open(os.path.join(REPO_ROOT, "gui", "server.py"), "r", encoding="utf-8") as fh:
            gui_srv_src = fh.read()
        self.assertIn("_check_origin_and_host", gui_srv_src)

    # ==================== GUARD 15: THERMAL DRYING & CREDENTIAL SAFETY ====================

    def test_guard15_thermal_drying_and_credential_safety(self):
        """Forbid falsy-zero / upward-clamp thermal patterns in drying & preheat paths,
        and enforce fail-closed validation on drying temperatures and FTPS remote names."""
        from bambu_core import drying_gcode
        from cloud import lan_printer as cloud_lan

        # 15a. Static check: zero falsy-zero traps or upward thermal clamps in drying/preheat modules
        bad_patterns = (
            re.compile(r"\btemp_c\s+or\s+\d+"),
            re.compile(r"\bduration_h\s+or\s+\d+"),
            re.compile(r"preheat\.get\([^)]+\)\s+or\s+\d+"),
            re.compile(r"\bmax\s*\(\s*(?:40|45)\s*,"),
        )
        violations = []
        for rel in (
            "bambu_core/drying_gcode.py",
            "cloud/bambu_cloud.py",
            "cloud/lan_printer.py",
            "workspace/print_pipeline.py",
            "workspace/printers.py",
        ):
            full = os.path.join(REPO_ROOT, rel)
            with open(full, "r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh.read().splitlines(), 1):
                    for pat in bad_patterns:
                        if pat.search(line):
                            violations.append(f"{rel}:{lineno}: {line.strip()}")
        self.assertEqual(
            violations,
            [],
            "Upward thermal clamp or falsy-zero trap found in drying/preheat code:\n" + "\n".join(violations),
        )

        # 15b. Runtime fail-closed checks on drying_gcode & upload_ftps
        for bad_t in (0, -10, True, float("nan"), float("inf"), 130):
            with self.assertRaises(ValueError):
                drying_gcode.build_bed_drying_gcode(temp_c=bad_t, duration_h=4)
            with self.assertRaises(ValueError):
                drying_gcode.build_ams_drying_gcode(temp_c=bad_t, duration_h=4, start=True)

        with tempfile.TemporaryDirectory(prefix="bam_guard15_") as td:
            f = os.path.join(td, "x.gcode.3mf")
            with open(f, "wb") as fh:
                fh.write(b"PK\x03\x04")
            with self.assertRaises(ValueError):
                cloud_lan.upload_ftps("127.0.0.1", "12345678", f, remote_name="x.3mf\r\nDELE y.3mf")

    # ==================== GUARD 16: FRONTEND CONTROLLER OPTIONAL CALLS MATCH EXPORTS ====================

    def test_guard16_frontend_controller_optional_calls_match_exports(self):
        """Every optional-chained method call on frontend UI controllers (getPrintUI()?.X?.(,
        printUI?.X?.(, dashboardUI?.X?.(, settingsUI?.X?.(, platesUI?.X?.(, etc.) must match an
        actual exported method name returned by that controller's factory."""

        def _extract_factory_return_methods(rel_js, factory_name):
            full = os.path.join(WEB_DIR, rel_js)
            with open(full, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            idx = clean.find(f"function {factory_name}")
            self.assertGreaterEqual(idx, 0, f"{factory_name} not found in {rel_js}")
            body = clean[idx:]
            matches = list(re.finditer(r"\n  return \{([\s\S]*?)\n  \};", body))
            self.assertTrue(matches, f"No top-level return object found in {rel_js}:{factory_name}")
            block = matches[-1].group(1)
            methods = set()
            for line in block.splitlines():
                m = re.match(r"^\s{4}(?:async\s+)?([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:[:,(]|$)", line)
                if m:
                    methods.add(m.group(1))
            return methods

        controller_specs = (
            (("printUI", "getPrintUI()"), "print_ui.js", "createPrintUI"),
            (("dashboardUI", "getDashboardUI()"), "dashboard_ui.js", "createDashboardUI"),
            (("settingsUI",), "settings_ui.js", "createSettingsUI"),
            (("platesUI", "getPlatesUI()"), "plates_ui.js", "createPlatesUI"),
            (("asmTools",), "assembly_tools.js", "createAssemblyTools"),
            (("pinCtrl",), "pin_controller.js", "createPinController"),
            (("projectDetailsUI", "getProjectDetailsUI()"), "project_details.js", "createProjectDetailsModal"),
            (("historyUI", "getHistoryUI()"), "history_ui.js", "createHistoryUI"),
            (("subpartDrill",), "subpart_drill.js", "createSubpartDrillController"),
            (("filamentStudio", "getFilamentStudio()"), "filament_studio.js", "createFilamentStudio"),
        )

        exported_by_alias = {}
        for aliases, rel_js, factory_name in controller_specs:
            methods = _extract_factory_return_methods(rel_js, factory_name)
            self.assertTrue(methods, f"Expected exported methods from {rel_js}:{factory_name}")
            for alias in aliases:
                exported_by_alias[alias] = (rel_js, methods)

        def _find_mismatches(src_text, rel_label):
            bad = []
            for alias, (mod_rel, methods) in exported_by_alias.items():
                pat = re.compile(
                    r"(?<![A-Za-z0-9_$.])"
                    + re.escape(alias)
                    + r"\?\.\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:\?\.)?\("
                )
                for m in pat.finditer(src_text):
                    meth = m.group(1)
                    if meth not in methods:
                        lineno = src_text[:m.start()].count("\n") + 1
                        bad.append(
                            f"{rel_label}:{lineno}: {alias}?.{meth}( not in {mod_rel} exports {sorted(methods)}"
                        )
            return bad

        # Self-check: ensure synthetic phantom optional calls like getPrintUI()?.openPrintModal?.() are caught
        self.assertTrue(
            _find_mismatches("getPrintUI()?.openPrintModal?.(); getPrintUI()?.closeModal?.();", "<self-test>"),
            "Guard 16 self-check failed to detect phantom optional calls",
        )

        violations = []
        for fpath in _iter_non_vendor_js():
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            violations.extend(_find_mismatches(clean, rel))

        self.assertEqual(
            violations,
            [],
            "Frontend optional-chained controller calls do not match exported methods:\n"
            + "\n".join(violations),
        )

    # ==================== GUARD 17: SSOT CONSTANTS, UNIQUE TEMPFILES & LOCK-FREE SESSION I/O ====================

    def test_guard17_ssot_constants_tempfiles_and_lock_free_session_io(self):
        from bambu_core import printer_specs
        from cloud import makerworld as cloud_mw
        from gui import cloud as gui_cloud, printjob as gui_printjob
        from sim import virtual_printer as vp
        from workspace import auto_power as ws_auto_power, printers as ws_printers, video_recorder as ws_video

        # 17a / Guard 19: Zero fixed or PID-only `.tmp` paths without thread-ID / UUID across the entire repo
        def _find_fixed_tmp_violations(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            lines = src_text.splitlines()
            uniq_re = re.compile(r"\b(?:get_ident|uuid4|uuid|mkstemp|NamedTemporaryFile|tmp_tag)\b")

            def _has_tmp_tok(s):
                return isinstance(s, str) and (s.endswith(".tmp") or ".tmp." in s)

            bad = []
            for node in ast.walk(tree):
                lineno = getattr(node, "lineno", 0)
                line_txt = lines[lineno - 1] if 1 <= lineno <= len(lines) else ""
                # Pattern 1: expr + "...tmp..." (e.g. dst + ".tmp" or dst + ".remap.tmp")
                if (
                    isinstance(node, ast.BinOp)
                    and isinstance(node.op, ast.Add)
                    and isinstance(node.right, ast.Constant)
                    and _has_tmp_tok(node.right.value)
                ):
                    if not uniq_re.search(ast.unparse(node)) and not uniq_re.search(line_txt):
                        bad.append(f"{rel_label}:{lineno}: non-thread-unique tempfile concat: {line_txt.strip()}")
                # Pattern 2: f"...tmp..." with no thread-unique token (PID-only is rejected!)
                elif isinstance(node, ast.JoinedStr):
                    if any(isinstance(v, ast.Constant) and _has_tmp_tok(v.value) for v in node.values):
                        expr_src = ast.unparse(node)
                        if not uniq_re.search(expr_src) and not uniq_re.search(line_txt):
                            bad.append(f"{rel_label}:{lineno}: non-thread-unique f-string tempfile: {line_txt.strip()}")
                # Pattern 3: "...tmp..." % ... with no thread-unique token (PID-only is rejected!)
                elif (
                    isinstance(node, ast.BinOp)
                    and isinstance(node.op, ast.Mod)
                    and isinstance(node.left, ast.Constant)
                    and _has_tmp_tok(node.left.value)
                ):
                    expr_src = ast.unparse(node)
                    if not uniq_re.search(expr_src) and not uniq_re.search(line_txt):
                        bad.append(f"{rel_label}:{lineno}: non-thread-unique %-formatted tempfile: {line_txt.strip()}")
                # Pattern 4: p.with_suffix("...tmp...") or p.with_name("...tmp...")
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("with_suffix", "with_name")
                    and node.args
                ):
                    arg_src = ast.unparse(node.args[0])
                    if ".tmp" in arg_src and not uniq_re.search(arg_src) and not uniq_re.search(line_txt):
                        bad.append(f"{rel_label}:{lineno}: non-thread-unique pathlib tempfile: {line_txt.strip()}")
            return bad

        def _iter_shell_embedded_python(sh_text):
            """Yield (start_lineno, py_code) for embedded Python heredocs in a shell script."""
            sh_lines = sh_text.splitlines()
            idx = 0
            heredoc_re = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
            py_hint_re = re.compile(r"(?:python\d*|PYTHON_BIN|PROBE_PY|VENV_PYTHON)", re.I)
            while idx < len(sh_lines):
                line = sh_lines[idx]
                m = heredoc_re.search(line)
                if m and py_hint_re.search(line[: m.start()]):
                    delim = m.group(1)
                    start_line = idx + 2
                    body = []
                    idx += 1
                    while idx < len(sh_lines) and sh_lines[idx].strip() != delim:
                        body.append(sh_lines[idx])
                        idx += 1
                    yield start_line, "\n".join(body) + "\n"
                idx += 1

        # Self-check: ensure synthetic fixed and PID-only tempfiles (including in .sh embedded Python) are caught
        self.assertTrue(_find_fixed_tmp_violations('tmp = dst + ".tmp"\n', "<self-test>"))
        self.assertTrue(_find_fixed_tmp_violations('tmp = f"{dst}.{os.getpid()}.tmp"\n', "<self-test>"))
        self.assertTrue(_find_fixed_tmp_violations('tmp = out + ".tmp.%d" % os.getpid()\n', "<self-test>"))
        self.assertTrue(_find_fixed_tmp_violations('tmp = p.with_suffix(".json.tmp")\n', "<self-test>"))
        synthetic_sh = '"${PYTHON_BIN}" - <<\'PYEOF\'\nimport os\ntmp = f"{dst}.tmp.{os.getpid()}"\nPYEOF\n'
        sh_self_hits = [
            hit
            for start_ln, py_blk in _iter_shell_embedded_python(synthetic_sh)
            for hit in _find_fixed_tmp_violations(py_blk, f"<self-test.sh>:L{start_ln}")
        ]
        self.assertTrue(sh_self_hits, "Embedded Python PID-only .tmp self-check failed")

        tmp_violations = []
        for root_name in ("bambu_core", "cloud", "gcode_inspect", "gui", "sim", "workspace", "scripts", "bin"):
            root_dir = os.path.join(REPO_ROOT, root_name)
            if not os.path.isdir(root_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", "vendor"))
                for fn in sorted(filenames):
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                    if fn.endswith(".sh") and root_name == "scripts":
                        with open(fpath, "r", encoding="utf-8") as fh:
                            sh_src = fh.read()
                        for start_ln, py_blk in _iter_shell_embedded_python(sh_src):
                            tmp_violations.extend(
                                _find_fixed_tmp_violations(py_blk, f"{rel}:embedded-py@L{start_ln}")
                            )
                        continue
                    is_py = fn.endswith(".py")
                    if not is_py and root_name == "bin" and os.path.isfile(fpath):
                        try:
                            with open(fpath, "rb") as bfh:
                                is_py = b"python" in bfh.readline(128)
                        except OSError:
                            is_py = False
                    if not is_py:
                        continue
                    with open(fpath, "r", encoding="utf-8") as fh:
                        tmp_violations.extend(_find_fixed_tmp_violations(fh.read(), rel))
        self.assertEqual(
            tmp_violations,
            [],
            "Fixed or PID-only `.tmp` paths without thread-ID/UUID found:\n" + "\n".join(tmp_violations),
        )

        # 17b. SSOT alignment for CUTTER_ZONE, BUSY_STATES, rack slots, and simulator model_id/tray_now
        self.assertEqual(
            cloud_mw.CUTTER_ZONE,
            printer_specs.DEFAULT_EXCLUDE_MM,
            "cloud/makerworld.py CUTTER_ZONE must match bambu_core.printer_specs.DEFAULT_EXCLUDE_MM",
        )
        self.assertIs(ws_printers.BUSY_STATES, printer_specs.BUSY_STATES)
        self.assertIs(ws_auto_power.BUSY_STATES, printer_specs.BUSY_STATES)
        self.assertIs(gui_cloud.BUSY_STATES, printer_specs.BUSY_STATES)
        self.assertEqual(ws_video.ACTIVE_STATES, printer_specs.BUSY_STATES - {"SLICING"})

        self.assertEqual(
            vp.MODEL_SPECS["H2C"]["model_id"],
            printer_specs.printer_model_id_for_model("H2C"),
            "sim/virtual_printer.py H2C model_id must match bambu_core.printer_specs",
        )
        for mkey, spec in vp.MODEL_SPECS.items():
            self.assertEqual(spec["model_id"], printer_specs.printer_model_id_for_model(mkey), mkey)

        sim_st = vp.VirtualPrinterState(model="P1S")
        sim_st.step_simulated_print(step_idx=1, total_steps=10)
        self.assertEqual(sim_st.active_slot, "A1")
        self.assertEqual(sim_st.tray_now, "0")
        sim_st.step_simulated_print(step_idx=4, total_steps=10)
        self.assertEqual(
            printer_specs.format_tray_now(sim_st.tray_now, ams_units=sim_st.ams_units),
            sim_st.active_slot,
        )

        for rslot in ("r1", "R5", "R9"):
            self.assertEqual(gui_printjob.normalize_slot_label(rslot), rslot.upper())
            self.assertIsNotNone(gui_printjob._SLOT_CHIP_RE.match(rslot))

        # 17c. AST check: workspace/session_store.py must NOT call json.dump or os.replace inside `with hub.lock:`
        def _is_lock_ctx(expr):
            return (
                isinstance(expr, ast.Attribute)
                and isinstance(expr.value, ast.Name)
                and expr.value.id in ("hub", "self")
                and expr.attr == "lock"
            )

        def _find_calls_under_lock(rel_path, forbidden_calls, target_func=None):
            full_path = os.path.join(REPO_ROOT, rel_path)
            with open(full_path, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=rel_path)
            hits = []

            def _visit(node, func_name="<module>", lock_lines=()):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    func_name = node.name
                    lock_lines = ()
                if isinstance(node, ast.With):
                    if any(_is_lock_ctx(item.context_expr) for item in node.items):
                        lock_lines = lock_lines + (node.lineno,)
                if isinstance(node, ast.Call) and lock_lines:
                    if target_func is None or func_name == target_func:
                        if (
                            isinstance(node.func, ast.Attribute)
                            and isinstance(node.func.value, ast.Name)
                            and (node.func.value.id, node.func.attr) in forbidden_calls
                        ):
                            hits.append(
                                f"{rel_path}:{node.lineno} in {func_name} calls "
                                f"{node.func.value.id}.{node.func.attr} inside lock (line {lock_lines[-1]})"
                            )
                for child in ast.iter_child_nodes(node):
                    _visit(child, func_name, lock_lines)

            _visit(tree)
            return hits

        session_io_hits = _find_calls_under_lock(
            "workspace/session_store.py",
            {("json", "dump"), ("os", "replace")},
        )
        self.assertEqual(
            session_io_hits,
            [],
            "workspace/session_store.py must NOT run json.dump/os.replace inside `with hub.lock:`:\n"
            + "\n".join(session_io_hits),
        )

        thumb_io_hits = _find_calls_under_lock(
            "workspace/server.py",
            {("assembly", "read_3mf_entry")},
            target_func="plate_thumb",
        )
        self.assertEqual(
            thumb_io_hits,
            [],
            "workspace/server.py plate_thumb must NOT call assembly.read_3mf_entry inside `with self.lock:`:\n"
            + "\n".join(thumb_io_hits),
        )

        # Guard 20: Forbid blocking file copy/replace, snapshot I/O, XML full-parse, and ZIP plate inspect under `with self/hub.lock:`
        # Scan both server.py AND extracted service modules so lock-held I/O protection is never weakened by extraction!
        guard20_forbidden = {
            ("shutil", "copy2"),
            ("shutil", "copy"),
            ("os", "replace"),
            ("self", "_snapshot_source_for_slice_locked"),
            ("self", "_snapshot_source_for_slice"),
            ("self", "_resolve_profile_paths_for_mapping"),
            ("hub", "_snapshot_source_for_slice_locked"),
            ("hub", "_snapshot_source_for_slice"),
            ("hub", "_resolve_profile_paths_for_mapping"),
            ("slice_service", "snapshot_source_for_slice"),
            ("slice_service", "resolve_profile_paths_for_mapping"),
            ("sess", "_read_xml_state"),
            ("assembly", "inspect_3mf_plates"),
        }
        guard20_bare_forbidden = {
            "snapshot_source_for_slice",
            "resolve_profile_paths_for_mapping",
        }
        server_lock_io_hits = []
        for g20_rel in (
            "workspace/server.py",
            "workspace/nav_controller.py",
            "workspace/slice_service.py",
            "workspace/plate_edit_service.py",
        ):
            server_lock_io_hits.extend(_find_calls_under_lock(g20_rel, guard20_forbidden))
            # Also catch bare module-local calls (e.g. `snapshot_source_for_slice(...)` inside slice_service.py)
            g20_full = os.path.join(REPO_ROOT, g20_rel)
            with open(g20_full, "r", encoding="utf-8") as fh:
                g20_tree = ast.parse(fh.read(), filename=g20_rel)

            def _visit_bare(node, func_name="<module>", lock_lines=()):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    func_name = node.name
                    lock_lines = ()
                if isinstance(node, ast.With):
                    if any(_is_lock_ctx(item.context_expr) for item in node.items):
                        lock_lines = lock_lines + (node.lineno,)
                if isinstance(node, ast.Call) and lock_lines:
                    if isinstance(node.func, ast.Name) and node.func.id in guard20_bare_forbidden:
                        server_lock_io_hits.append(
                            f"{g20_rel}:{node.lineno} in {func_name} calls "
                            f"{node.func.id} inside lock (line {lock_lines[-1]})"
                        )
                for child in ast.iter_child_nodes(node):
                    _visit_bare(child, func_name, lock_lines)

            _visit_bare(g20_tree)

        self.assertEqual(
            server_lock_io_hits,
            [],
            "workspace server/service modules must NOT perform blocking disk/XML/snapshot I/O inside `with self/hub.lock:`:\n"
            + "\n".join(server_lock_io_hits),
        )

        # 17d. Frontend BUSY_STATES SSOT: forbid inline ['RUNNING', 'PREPARE', ...] arrays outside
        #      workspace/web/shared/printer_ui_helpers.js, and verify JS BUSY_STATES matches printer_specs.BUSY_STATES
        inline_busy_re = re.compile(
            r"\[[^\[\];]*['\"]RUNNING['\"][^\[\];]*['\"](?:PREPARE|PAUSE|PAUSED|SLICING)['\"][^\[\];]*\]"
            r"|\[[^\[\];]*['\"](?:PREPARE|PAUSE|PAUSED|SLICING)['\"][^\[\];]*['\"]RUNNING['\"][^\[\];]*\]"
        )
        # Self-check so Guard 17d can never silently go blind
        self.assertIsNotNone(inline_busy_re.search("const b = ['RUNNING', 'PREPARE', 'PAUSE'];"))
        self.assertIsNone(inline_busy_re.search("const p = ['PAUSE', 'PAUSED'];"))

        helpers_rel = "workspace/web/shared/printer_ui_helpers.js"
        with open(os.path.join(REPO_ROOT, helpers_rel), "r", encoding="utf-8") as fh:
            helpers_src = _strip_js_comments(fh.read())
        busy_m = re.search(r"\bexport\s+const\s+BUSY_STATES\s*=\s*Object\.freeze\(\s*\[([^\]]+)\]\s*\)", helpers_src)
        self.assertIsNotNone(busy_m, f"{helpers_rel} must export frozen BUSY_STATES array")
        js_busy_states = set(re.findall(r"""['"]([A-Z_]+)['"]""", busy_m.group(1)))
        self.assertEqual(
            js_busy_states,
            set(printer_specs.BUSY_STATES),
            f"Frontend BUSY_STATES {sorted(js_busy_states)} must match bambu_core.printer_specs.BUSY_STATES {sorted(printer_specs.BUSY_STATES)}",
        )

        inline_busy_hits = []
        for fpath in _iter_non_vendor_js():
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            if rel == helpers_rel:
                continue
            with open(fpath, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            for m in inline_busy_re.finditer(clean):
                lineno = clean[: m.start()].count("\n") + 1
                inline_busy_hits.append(f"{rel}:{lineno}: {m.group(0).strip()}")
        self.assertEqual(
            inline_busy_hits,
            [],
            "Inline busy-state arrays forbidden outside workspace/web/shared/printer_ui_helpers.js (import BUSY_STATES / isPrinterBusyState):\n"
            + "\n".join(inline_busy_hits),
        )

    def test_guard_no_ghost_assembly_slots(self):
        """AC-1 / AC-2 ratchet: _explicit_assembly_file and loaded_assembly must never reappear in workspace/."""
        ws_dir = os.path.join(REPO_ROOT, "workspace")
        hits = []
        for dirpath, dirnames, filenames in os.walk(ws_dir):
            dirnames[:] = [d for d in dirnames if d not in ("__pycache__", "vendor")]
            for fn in sorted(filenames):
                if not fn.endswith((".py", ".js", ".mjs")):
                    continue
                fpath = os.path.join(dirpath, fn)
                rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                with open(fpath, "r", encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
                for forbidden in ("_explicit_assembly_file", "loaded_assembly", "legacy_asm_file", "ignored_legacy_asm"):
                    if re.search(rf"\b{forbidden}\b", text):
                        hits.append(f"{rel} references {forbidden}")
        self.assertEqual(
            hits,
            [],
            "Ghost standalone assembly slots must NOT exist in workspace/:\n" + "\n".join(hits),
        )

    def test_guard21a_slice_timeout_ssot(self):
        """Guard 21a (Mutation M2 killer): slice timeout SSOT is print_pipeline.DEFAULT_SLICE_TIMEOUT_S (300.0)."""
        from workspace import print_pipeline

        self.assertEqual(
            print_pipeline.DEFAULT_SLICE_TIMEOUT_S,
            300.0,
            "print_pipeline.DEFAULT_SLICE_TIMEOUT_S must be 300.0",
        )
        for rel in ("workspace/server.py", "workspace/slice_service.py"):
            fpath = os.path.join(REPO_ROOT, rel)
            with open(fpath, "r", encoding="utf-8") as fh:
                src = fh.read()
            bad_timeout = re.findall(r"""["']timeout_s["']\s*:\s*180(?:\.0)?\b""", src)
            bad_slice_s = re.findall(r"""["']slice_s["']\s*:\s*180(?:\.0)?\b""", src)
            self.assertEqual(
                bad_timeout,
                [],
                f"{rel} must not hardcode timeout_s: 180 (use orchestrator.slice_timeout_s): {bad_timeout}",
            )
            self.assertEqual(
                bad_slice_s,
                [],
                f"{rel} must not hardcode slice_s: 180 (use orchestrator.slice_timeout_s): {bad_slice_s}",
            )

        # Verify start_background_slice implementation references slice_timeout_s or DEFAULT_SLICE_TIMEOUT_S
        slice_svc_path = os.path.join(REPO_ROOT, "workspace", "slice_service.py")
        with open(slice_svc_path, "r", encoding="utf-8") as fh:
            slice_svc_src = fh.read()
        tree = ast.parse(slice_svc_src, filename="workspace/slice_service.py")
        sbs_node = None
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "start_background_slice":
                sbs_node = node
                break
        self.assertIsNotNone(sbs_node, "Expected start_background_slice in workspace/slice_service.py")
        sbs_src = ast.get_source_segment(slice_svc_src, sbs_node) or ""
        self.assertTrue(
            "slice_timeout_s" in sbs_src or "DEFAULT_SLICE_TIMEOUT_S" in sbs_src,
            "start_background_slice must derive timeout_s from orchestrator.slice_timeout_s / DEFAULT_SLICE_TIMEOUT_S",
        )

    def test_guard21b_embedded_plate_thumb_templates_ssot(self):
        """Guard 21b (Mutation M3 killer): EMBEDDED_PLATE_THUMB_TEMPLATES SSOT is dropped completely on plate edits."""
        from workspace import plate_ops, plate_thumbs

        expected = (
            "Metadata/plate_%d_small.png",
            "Metadata/plate_%d.png",
            "Metadata/plate_no_light_%d.png",
            "Metadata/top_%d.png",
        )
        self.assertEqual(plate_thumbs.EMBEDDED_PLATE_THUMB_TEMPLATES, expected)

        for pnum in (1, 2):
            drops = set()
            plate_ops._strip_plate_gcode(drops, [pnum])
            for tmpl in plate_thumbs.EMBEDDED_PLATE_THUMB_TEMPLATES:
                self.assertIn(
                    tmpl % pnum,
                    drops,
                    f"plate_ops._strip_plate_gcode must drop {tmpl % pnum} (from EMBEDDED_PLATE_THUMB_TEMPLATES SSOT)",
                )

    def test_guard23_no_hardcoded_bed_center_or_uncapped_region_defaults(self):
        """Guard 23 (Mutation M4 killer): No literal 128.0 bed center in pin/pose transforms, and no hardcoded 256/uncapped max_segs in /api/slice/region."""
        edit_svc_path = os.path.join(REPO_ROOT, "workspace", "plate_edit_service.py")
        with open(edit_svc_path, "r", encoding="utf-8") as fh:
            edit_svc_src = fh.read()
        tree = ast.parse(edit_svc_src, filename="workspace/plate_edit_service.py")

        checked_funcs = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in (
                "transform_pins_for_moved_objects_locked",
                "ensure_mesh_poses",
            ):
                checked_funcs[node.name] = node
        self.assertEqual(
            set(checked_funcs.keys()),
            {"transform_pins_for_moved_objects_locked", "ensure_mesh_poses"},
            "Expected both transform_pins_for_moved_objects_locked and ensure_mesh_poses in workspace/plate_edit_service.py",
        )
        for fname, fnode in checked_funcs.items():
            fsrc = ast.get_source_segment(edit_svc_src, fnode) or ""
            self.assertNotRegex(
                fsrc,
                r"\b128\.0\b",
                f"{fname} must derive bed center via layout.bed_center_xy(...) instead of hardcoding 128.0",
            )

        routes_path = os.path.join(REPO_ROOT, "workspace", "http_routes.py")
        with open(routes_path, "r", encoding="utf-8") as fh:
            routes_src = fh.read()
        idx = routes_src.find('if p == "/api/slice/region":')
        self.assertGreaterEqual(idx, 0, "Expected /api/slice/region handler in workspace/http_routes.py")
        region_block = routes_src[idx:idx + 1200]
        self.assertNotIn('["256"]', region_block, "/api/slice/region must derive default x1/y1 from active bed dims, not hardcoded '256'")
        self.assertIn("active_bed_mm", region_block, "/api/slice/region must query hub.active_bed_mm()")
        self.assertIn("500_000", region_block, "/api/slice/region must clamp max_segs to <= 500_000")

    def test_guard24_gui_ssot_invariants(self):
        """Guard 24: No cross-module ocr_ui._* calls, no duplicate RGB green checks outside ocr_ui.py,
        and single DEFAULT_CONNECT_APP string SSOT in gui/i18n.py."""
        from gui import bambu_connect, i18n

        self.assertIs(bambu_connect.DEFAULT_CONNECT_APP, i18n.DEFAULT_CONNECT_APP)

        gui_dir = os.path.join(REPO_ROOT, "gui")
        private_ocr_ui_hits = []
        dup_green_hits = []
        green_heuristic_re = re.compile(
            r"\b[a-zA-Z_]\w*\[1\]\s*>\s*1[0-9]{2}\s+and\s+[a-zA-Z_]\w*\[(?:0|1|2)\]"
        )

        for fn in sorted(os.listdir(gui_dir)):
            if not fn.endswith(".py") or fn == "ocr_ui.py":
                continue
            fpath = os.path.join(gui_dir, fn)
            rel = f"gui/{fn}"
            with open(fpath, "r", encoding="utf-8") as fh:
                src = fh.read()
            tree = ast.parse(src, filename=rel)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "ocr_ui"
                    and node.attr.startswith("_")
                ):
                    private_ocr_ui_hits.append(f"{rel}:{node.lineno}: ocr_ui.{node.attr}")
            for lineno, line in enumerate(src.splitlines(), 1):
                if green_heuristic_re.search(line):
                    dup_green_hits.append(f"{rel}:{lineno}: {line.strip()}")

        self.assertEqual(
            private_ocr_ui_hits,
            [],
            "Cross-module private ocr_ui._* attribute access forbidden in gui/:\n"
            + "\n".join(private_ocr_ui_hits),
        )
        self.assertEqual(
            dup_green_hits,
            [],
            "Duplicate hardcoded RGB green-accent heuristic outside gui/ocr_ui.py (use ocr_ui.is_green_accent):\n"
            + "\n".join(dup_green_hits),
        )

        # Single DEFAULT_CONNECT_APP string literal definition in gui/i18n.py (docstrings excluded)
        connect_literal_hits = []
        for root_name in ("gui", "scripts", "bambu_core", "workspace", "cloud"):
            root_dir = os.path.join(REPO_ROOT, root_name)
            if not os.path.isdir(root_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in sorted(filenames):
                    if not fn.endswith(".py"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                    if rel == "gui/i18n.py":
                        continue
                    with open(fpath, "r", encoding="utf-8") as fh:
                        src = fh.read()
                    tree = ast.parse(src, filename=rel)
                    docstring_nodes = set()
                    for n in ast.walk(tree):
                        if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                            if (
                                n.body
                                and isinstance(n.body[0], ast.Expr)
                                and isinstance(n.body[0].value, ast.Constant)
                                and isinstance(n.body[0].value.value, str)
                            ):
                                docstring_nodes.add(n.body[0].value)
                    for node in ast.walk(tree):
                        if (
                            isinstance(node, ast.Constant)
                            and isinstance(node.value, str)
                            and node not in docstring_nodes
                            and node.value == "/Applications/Bambu Connect.app"
                        ):
                            connect_literal_hits.append(f"{rel}:{node.lineno}")

        self.assertEqual(
            connect_literal_hits,
            [],
            "Duplicate '/Applications/Bambu Connect.app' literal outside gui/i18n.py:\n"
            + "\n".join(connect_literal_hits),
        )

    # ==================== GUARD 18: FULL-REPO PYTHON & ES-MODULE IMPORT CYCLE DFS ====================

    def test_guard18_full_repo_python_and_js_import_cycles(self):
        """Guard 18: Zero module cycles and zero package cycles across all Python packages,
        and zero ES-module import cycles across all non-vendor JS files in workspace/web/."""

        def _find_cycles(graph):
            """Deterministic 3-color DFS returning all elementary cycle paths found."""
            WHITE, GRAY, BLACK = 0, 1, 2
            color = {n: WHITE for n in graph}
            stack = []
            cycles = []

            def _dfs(u):
                color[u] = GRAY
                stack.append(u)
                for v in sorted(graph.get(u, ())):
                    if v not in color:
                        continue
                    if color[v] == GRAY:
                        idx = stack.index(v)
                        cycles.append(" -> ".join(stack[idx:] + [v]))
                    elif color[v] == WHITE:
                        _dfs(v)
                stack.pop()
                color[u] = BLACK

            for node in sorted(graph):
                if color[node] == WHITE:
                    _dfs(node)
            return cycles

        # Self-check DFS on synthetic cycle so guard can never silently go blind
        self.assertTrue(_find_cycles({"a": {"b"}, "b": {"c"}, "c": {"a"}}))
        self.assertEqual(_find_cycles({"a": {"b"}, "b": {"c"}, "c": set()}), [])

        # 18a. Full-repo Python module & package graph (including scripts/ and scripts/slicer_verify/)
        py_pkgs = ("bambu_core", "cloud", "gcode_inspect", "gui", "scripts", "sim", "workspace")
        mod_to_path = {}
        for pkg in py_pkgs:
            root_dir = os.path.join(REPO_ROOT, pkg)
            if not os.path.isdir(root_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", "vendor"))
                for fn in sorted(filenames):
                    if not fn.endswith(".py"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                    parts = rel[:-3].split("/")
                    mod_name = ".".join(parts[:-1]) if parts[-1] == "__init__" else ".".join(parts)
                    mod_to_path[mod_name] = fpath

        self.assertGreaterEqual(len(mod_to_path), 40, f"Unexpectedly few Python modules discovered: {len(mod_to_path)}")
        self.assertIn("scripts.build_macos_app", mod_to_path)
        self.assertIn("scripts.slicer_verify.tiers", mod_to_path)

        mod_graph = {m: set() for m in mod_to_path}
        pkg_graph = {p: set() for p in py_pkgs}

        for mod_name, fpath in sorted(mod_to_path.items()):
            cur_pkg = mod_name.split(".", 1)[0]
            is_pkg_init = os.path.basename(fpath) == "__init__.py"
            pkg_parts = mod_name.split(".") if is_pkg_init else mod_name.split(".")[:-1]
            with open(fpath, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=fpath)

            def _add_target(cand):
                if not cand:
                    return
                if cand in mod_to_path and cand != mod_name:
                    mod_graph[mod_name].add(cand)
                    tgt_pkg = cand.split(".", 1)[0]
                    if tgt_pkg != cur_pkg and tgt_pkg in pkg_graph:
                        pkg_graph[cur_pkg].add(tgt_pkg)

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        name = alias.name
                        _add_target(name)
                        top = name.split(".", 1)[0]
                        if top in pkg_graph and top != cur_pkg:
                            pkg_graph[cur_pkg].add(top)
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        up = node.level - 1
                        base_parts = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                        if node.module:
                            base = ".".join(base_parts + node.module.split("."))
                        else:
                            base = ".".join(base_parts)
                    else:
                        base = node.module or ""
                    if not base:
                        continue
                    _add_target(base)
                    top = base.split(".", 1)[0]
                    if top in pkg_graph and top != cur_pkg:
                        pkg_graph[cur_pkg].add(top)
                    for alias in node.names:
                        if alias.name != "*":
                            _add_target(f"{base}.{alias.name}")

        py_mod_cycles = _find_cycles(mod_graph)
        py_pkg_cycles = _find_cycles(pkg_graph)
        self.assertEqual(
            py_mod_cycles,
            [],
            "Python module import cycle(s) detected:\n" + "\n".join(py_mod_cycles),
        )
        self.assertEqual(
            py_pkg_cycles,
            [],
            "Python package import cycle(s) detected:\n" + "\n".join(py_pkg_cycles),
        )

        # 18b. Full-repo non-vendor JS ES-module import graph DFS (including compact ES imports)
        js_files = _iter_non_vendor_js()
        js_reexport_re = re.compile(
            r"""
            (?:
              \bimport(?:\s*(?=['"])|(?:\s+|(?=[{*]))[^;'"()=]+?(?:\s+|(?<=[}*]))from\s*)
              |
              \bexport(?:\s+|(?=[{*]))[^;'"()=]+?(?:\s+|(?<=[}*]))from\s*
            )
            ['"](?P<spec>\.\.?/[^'"]+)['"]
            """,
            re.VERBOSE | re.DOTALL,
        )
        # Self-check compact ES import/re-export parsing so Guard 18b & Guard 3 never miss minified syntax
        compact_sample = (
            "import{foo} from './a.js';\n"
            "import{bar}from'./b.js';\n"
            "import*as ns from'./c.js';\n"
            "export{baz}from'../d.js';\n"
            "import'./side.js';\n"
            "const dyn = import('./not_static.js');\n"
        )
        self.assertEqual(
            [m.group("spec") for m in js_reexport_re.finditer(compact_sample)],
            ["./a.js", "./b.js", "./c.js", "../d.js", "./side.js"],
        )
        self.assertEqual(
            [m.group("spec") for m in _JS_IMPORT_RE.finditer(compact_sample)],
            ["./a.js", "./b.js", "./c.js", "./side.js"],
        )
        js_graph = {}
        for fpath in js_files:
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            edges = set()
            with open(fpath, "r", encoding="utf-8") as fh:
                clean = _strip_js_comments(fh.read())
            for m in js_reexport_re.finditer(clean):
                spec = m.group("spec").strip()
                target = os.path.normpath(os.path.join(os.path.dirname(fpath), spec))
                if os.path.isfile(target):
                    t_rel = os.path.relpath(target, REPO_ROOT).replace(os.sep, "/")
                    if t_rel != rel:
                        edges.add(t_rel)
            js_graph[rel] = edges

        js_cycles = _find_cycles(js_graph)
        self.assertEqual(
            js_cycles,
            [],
            "Frontend JS ES-module import cycle(s) detected:\n" + "\n".join(js_cycles),
        )

        # 18c. workspace/web/shared/ leaf isolation: zero ES imports/re-exports in shared/*.js may resolve outside shared/
        shared_dir = os.path.realpath(os.path.join(WEB_DIR, "shared"))
        shared_all_spec_re = re.compile(
            r"""
            (?:
              \bimport(?:\s*(?=['"])|(?:\s+|(?=[{*]))[^;'"()=]+?(?:\s+|(?<=[}*]))from\s*)
              |
              \bexport(?:\s+|(?=[{*]))[^;'"()=]+?(?:\s+|(?<=[}*]))from\s*
              |
              \bimport\s*\(\s*
            )
            ['"](?P<spec>[^'"]+)['"]
            """,
            re.VERBOSE | re.DOTALL,
        )

        def _find_shared_escape_imports(src_text, file_path, rel_label):
            hits = []
            for m in shared_all_spec_re.finditer(_strip_js_comments(src_text)):
                spec = m.group("spec").strip()
                if not (spec.startswith("./") or spec.startswith("../")):
                    hits.append(f"{rel_label}: non-relative import outside shared/: {spec!r}")
                    continue
                target = os.path.realpath(os.path.normpath(os.path.join(os.path.dirname(file_path), spec)))
                try:
                    in_shared = os.path.commonpath([shared_dir, target]) == shared_dir
                except ValueError:
                    in_shared = False
                if not in_shared:
                    hits.append(f"{rel_label}: import resolves outside shared/: {spec!r}")
            return hits

        # Self-check so Guard 18c can never silently go blind
        sample_shared_file = os.path.join(shared_dir, "utils.js")
        self.assertTrue(
            _find_shared_escape_imports("import { x } from '../app.js';", sample_shared_file, "<self-test>")
        )
        self.assertTrue(
            _find_shared_escape_imports("export { y } from '../ui_motion.js';", sample_shared_file, "<self-test>")
        )
        self.assertEqual(
            _find_shared_escape_imports("import { escHtml } from './utils.js';", sample_shared_file, "<self-test>"),
            [],
        )

        shared_files = []
        for dirpath, dirnames, filenames in os.walk(shared_dir):
            dirnames.sort()
            for fn in sorted(filenames):
                if fn.endswith(".js"):
                    shared_files.append(os.path.join(dirpath, fn))
        self.assertGreaterEqual(len(shared_files), 5, f"Expected shared/*.js leaf modules, found: {shared_files}")

        shared_escapes = []
        for fpath in shared_files:
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                shared_escapes.extend(_find_shared_escape_imports(fh.read(), fpath, rel))
        self.assertEqual(
            shared_escapes,
            [],
            "workspace/web/shared/*.js must remain pure leaves with zero imports outside shared/:\n"
            + "\n".join(shared_escapes),
        )

    # ==================== GUARD 25: CROSS-MODULE HUB._* PRIVATE-REACH RATCHET ====================

    def test_guard25_cross_module_hub_private_reach_ratchet(self):
        """Guard 25: Ratchet cross-module `hub._*` private attribute reaches across workspace/*.py (excluding server.py)."""
        MAX_HUB_PRIVATE_REACHES = 0
        ws_dir = os.path.join(REPO_ROOT, "workspace")

        def _count_reaches(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            hits = []
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id == "hub"
                    and node.attr.startswith("_")
                    and not (node.attr.startswith("__") and node.attr.endswith("__"))
                ):
                    hits.append(f"{rel_label}:{node.lineno}: hub.{node.attr}")
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in ("getattr", "setattr", "hasattr", "delattr")
                    and len(node.args) >= 2
                    and isinstance(node.args[0], ast.Name)
                    and node.args[0].id == "hub"
                    and isinstance(node.args[1], ast.Constant)
                    and isinstance(node.args[1].value, str)
                    and node.args[1].value.startswith("_")
                    and not (node.args[1].value.startswith("__") and node.args[1].value.endswith("__"))
                ):
                    hits.append(f"{rel_label}:{node.lineno}: {node.func.id}(hub, {node.args[1].value!r})")
            return hits

        # Self-check so Guard 25 can never silently go blind
        self.assertEqual(len(_count_reaches("x = hub._secret\ny = getattr(hub, '_hidden')\n", "<self-test>")), 2)

        reaches = []
        for fn in sorted(os.listdir(ws_dir)):
            if not fn.endswith(".py") or fn == "server.py":
                continue
            fpath = os.path.join(ws_dir, fn)
            rel = f"workspace/{fn}"
            with open(fpath, "r", encoding="utf-8") as fh:
                reaches.extend(_count_reaches(fh.read(), rel))

        self.assertLessEqual(
            len(reaches),
            MAX_HUB_PRIVATE_REACHES,
            f"Cross-module hub._* private reaches ({len(reaches)}) exceeded ceiling {MAX_HUB_PRIVATE_REACHES}:\n"
            + "\n".join(reaches),
        )

    # ==================== GUARD 26: NO SILENT TOP-LEVEL TEST SKIPS IN __MAIN__ ====================

    def test_guard26_no_silent_test_skip_in_main_blocks(self):
        """Guard 26: Any tests/test_*.py with top-level `def test_*` functions AND an `if __name__ == '__main__':`
        block must either dynamically discover all `test_*` functions (e.g. via globals()/pytest.main)
        or explicitly reference every top-level `def test_*` function (prevents silent skipping by bin/run-tests)."""

        def _is_main_guard(node):
            if not isinstance(node, ast.If) or not isinstance(node.test, ast.Compare):
                return False
            if len(node.test.ops) != 1 or not isinstance(node.test.ops[0], ast.Eq) or len(node.test.comparators) != 1:
                return False
            left, right = node.test.left, node.test.comparators[0]
            pair = (
                (isinstance(left, ast.Name) and left.id == "__name__"
                 and isinstance(right, ast.Constant) and right.value == "__main__")
                or (isinstance(right, ast.Name) and right.id == "__name__"
                    and isinstance(left, ast.Constant) and left.value == "__main__")
            )
            return pair

        def _find_omitted_tests(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            top_tests = [
                node.name
                for node in tree.body
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
            ]
            if not top_tests:
                return []
            main_blocks = [node for node in tree.body if _is_main_guard(node)]
            if not main_blocks:
                return []

            uses_dynamic_discovery = False
            referenced = set()
            for block in main_blocks:
                has_globals_call = False
                has_test_prefix = False
                for sub in ast.walk(block):
                    if isinstance(sub, ast.Name):
                        referenced.add(sub.id)
                    elif isinstance(sub, ast.Attribute):
                        referenced.add(sub.attr)
                    elif isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        if sub.value == "test_":
                            has_test_prefix = True
                    elif isinstance(sub, ast.Call):
                        if isinstance(sub.func, ast.Name) and sub.func.id in ("globals", "vars"):
                            has_globals_call = True
                        elif (
                            isinstance(sub.func, ast.Attribute)
                            and sub.func.attr == "main"
                            and isinstance(sub.func.value, ast.Name)
                            and sub.func.value.id == "pytest"
                        ):
                            uses_dynamic_discovery = True
                if has_globals_call and has_test_prefix:
                    uses_dynamic_discovery = True

            if uses_dynamic_discovery:
                return []
            return [f"{rel_label}: {name}" for name in top_tests if name not in referenced]

        # Self-check so Guard 26 can never silently go blind
        synthetic_skip = (
            "def test_one():\n    pass\n"
            "def test_forgotten():\n    pass\n"
            "if __name__ == '__main__':\n"
            "    test_one()\n"
        )
        self.assertEqual(
            _find_omitted_tests(synthetic_skip, "<self-test>"),
            ["<self-test>: test_forgotten"],
        )
        synthetic_print_only = (
            "def test_one():\n    pass\n"
            "def test_two():\n    pass\n"
            "if __name__ == '__main__':\n"
            "    test_one()\n"
            "    print('test_two')\n"
        )
        self.assertEqual(
            _find_omitted_tests(synthetic_print_only, "<self-test>"),
            ["<self-test>: test_two"],
        )
        synthetic_dynamic = (
            "def test_one():\n    pass\n"
            "def test_two():\n    pass\n"
            "if __name__ == '__main__':\n"
            "    for n, f in globals().items():\n"
            "        if n.startswith('test_'): f()\n"
        )
        self.assertEqual(_find_omitted_tests(synthetic_dynamic, "<self-test>"), [])

        tests_dir = os.path.join(REPO_ROOT, "tests")
        omitted = []
        for fn in sorted(os.listdir(tests_dir)):
            if not (fn.startswith("test_") and fn.endswith(".py")):
                continue
            fpath = os.path.join(tests_dir, fn)
            rel = f"tests/{fn}"
            with open(fpath, "r", encoding="utf-8") as fh:
                omitted.extend(_find_omitted_tests(fh.read(), rel))

        self.assertEqual(
            omitted,
            [],
            "Top-level test_* function(s) omitted from manual if __name__ == '__main__' runner "
            "(either drop the manual __main__ block or include every test_* function):\n"
            + "\n".join(omitted),
        )

    # ==================== GUARD 27: MACOS WRAPPER SECURITY & .SH EMBEDDED TEMPFILES ====================

    def test_guard27_macos_wrapper_security_and_shell_embedded_tempfiles(self):
        """Guard 27: Signed BamBuild.app Mach-O launcher must NEVER redirect execution via env vars,
        must guard posix_spawn with sigprocmask + sig_atomic_t, must set LimitLoadToSessionType=Aqua,
        must not pass deprecated --deep to codesign, and scripts/*.sh must not use PID-only .tmp paths."""
        import importlib.util

        builder_path = os.path.join(REPO_ROOT, "scripts", "build_macos_app.py")
        with open(builder_path, "r", encoding="utf-8") as fh:
            builder_src = fh.read()

        spec = importlib.util.spec_from_file_location("_bam_guard27_builder", builder_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        launcher_c = mod._LAUNCHER_C

        # 27a. Zero TCC trampoline env-var redirection in compiled Mach-O launcher
        self.assertNotIn("BAMBUILD_PYTHON", launcher_c, "_LAUNCHER_C must never read BAMBUILD_PYTHON")
        self.assertNotIn("BAMBUILD_REPO", launcher_c, "_LAUNCHER_C must never read BAMBUILD_REPO")
        self.assertNotIn("getenv", launcher_c, "_LAUNCHER_C must never call getenv() for executable/script selection")

        # 27b. Signal forwarding race protection
        self.assertIn("sig_atomic_t", launcher_c, "_LAUNCHER_C must store child PID in volatile sig_atomic_t")
        self.assertIn("sigprocmask", launcher_c, "_LAUNCHER_C must block signals via sigprocmask across posix_spawn")
        self.assertIn(
            "POSIX_SPAWN_SETSIGMASK",
            launcher_c,
            "_LAUNCHER_C must restore child signal mask via POSIX_SPAWN_SETSIGMASK",
        )

        # 27c. LaunchAgent Aqua session type, strict codesign verification, no deprecated --deep
        self.assertIn("LimitLoadToSessionType", builder_src)
        self.assertIn('"Aqua"', builder_src)
        self.assertIn('"--verify"', builder_src)
        self.assertIn('"--strict"', builder_src)
        self.assertNotIn('"--deep"', builder_src, "codesign must not use deprecated --deep flag")

        # 27d. LaunchAgent templates for Local Network services declare LimitLoadToSessionType=Aqua
        for tpl_name in ("workspace.plist.in", "camera.plist.in"):
            tpl_path = os.path.join(REPO_ROOT, "launchd", tpl_name)
            with open(tpl_path, "r", encoding="utf-8") as fh:
                tpl_text = fh.read()
            self.assertRegex(
                tpl_text,
                r"<key>LimitLoadToSessionType</key>\s*<string>Aqua</string>",
                f"launchd/{tpl_name} must declare LimitLoadToSessionType=Aqua",
            )

        # 27e. workspace/server.py handles SIGHUP cleanly alongside SIGTERM
        with open(os.path.join(REPO_ROOT, "workspace", "server.py"), "r", encoding="utf-8") as fh:
            srv_src = fh.read()
        self.assertIn("SIGHUP", srv_src, "workspace/server.py must register clean shutdown on SIGHUP")

        # 27f. scripts/*.sh must not use PID-only .tmp paths in embedded Python or shell
        scripts_dir = os.path.join(REPO_ROOT, "scripts")
        bad_sh_tmps = []
        uniq_re = re.compile(r"\b(?:get_ident|uuid4|uuid|mkstemp|mktemp|NamedTemporaryFile|tmp_tag)\b")
        for fn in sorted(os.listdir(scripts_dir)):
            if not fn.endswith(".sh"):
                continue
            fpath = os.path.join(scripts_dir, fn)
            with open(fpath, "r", encoding="utf-8") as fh:
                for lineno, line in enumerate(fh.read().splitlines(), 1):
                    if ".tmp" in line and not uniq_re.search(line):
                        bad_sh_tmps.append(f"scripts/{fn}:{lineno}: {line.strip()}")
        self.assertEqual(
            bad_sh_tmps,
            [],
            "Non-unique or PID-only .tmp path found in scripts/*.sh:\n" + "\n".join(bad_sh_tmps),
        )

    # ==================== GUARD 28: RFC1918 IP SSOT, REDACTION SSOT & MQTT THERMAL BOUNDS ====================

    def test_guard28_rfc1918_ip_redaction_and_mqtt_thermal_bounds(self):
        """Guard 28: Strict RFC1918 IP validation SSOT is used by both bambu_cloud.py and lan_printer.py,
        credential redaction delegates to bambu_core.printer_specs.redact_credentials, and
        BambuMqttCommandsMixin enforces thermal bounds directly."""
        from bambu_core import printer_specs
        from cloud import bambu_cloud, camera

        # 28a. RFC1918 IPv4 helper rejects IMDS, broadcast, loopback, unspecified, multicast, public
        for bad_ip in ("169.254.169.254", "255.255.255.255", "127.0.0.1", "0.0.0.0", "224.0.0.1", "8.8.8.8"):
            self.assertFalse(printer_specs.is_rfc1918_lan_ipv4(bad_ip), f"is_rfc1918_lan_ipv4 must reject {bad_ip}")
        for good_ip in ("10.0.0.5", "172.16.4.10", "192.168.1.42"):
            self.assertTrue(printer_specs.is_rfc1918_lan_ipv4(good_ip), f"is_rfc1918_lan_ipv4 must accept {good_ip}")

        # 28b. Both cloud/bambu_cloud.py and cloud/lan_printer.py must use is_rfc1918_lan_ipv4
        for rel in ("cloud/bambu_cloud.py", "cloud/lan_printer.py"):
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("is_rfc1918_lan_ipv4", src, f"{rel} must use printer_specs.is_rfc1918_lan_ipv4")
            self.assertIn("redact_credentials", src, f"{rel} must use printer_specs.redact_credentials")

        # 28c. Redaction strips embedded RTSPS passwords + raw/URL-encoded secrets
        red = camera.redact_credentials("rtsps://bblp:my%23sec@10.0.0.1:322/streaming/live/1 raw=my#sec", secret="my#sec")
        self.assertNotIn("my#sec", red)
        self.assertNotIn("my%23sec", red)
        self.assertIn("<REDACTED>", red)

        # 28d. BambuMqttCommandsMixin enforces thermal bounds directly (never emits negative or runaway temps)
        hub = bambu_cloud.BambuCloudMqttHub()
        cli = hub.client_for("SYNTH_GUARD28", model="P1S")
        with self.assertRaises(ValueError):
            cli.set_nozzle_temp(-1)
        with self.assertRaises(ValueError):
            cli.set_nozzle_temp(999)
        with self.assertRaises(ValueError):
            cli.set_bed_temp(-1)
        with self.assertRaises(ValueError):
            cli.set_bed_temp(250)
        with self.assertRaises(ValueError):
            cli.set_chamber_temp(-1)
        with self.assertRaises(ValueError):
            cli.set_chamber_temp(120)

    # ==================== GUARD 29: MODEL FALLBACK SSOT ====================

    def test_guard29_model_fallback_ssot(self):
        """Guard 29: resolve_printer_model checks PRINTER_SPECS membership before fallback,
        and no dead `_normalize_model_name(a) or _normalize_model_name(b)` chain remains."""
        from bambu_core import printer_specs

        self.assertEqual(printer_specs.resolve_printer_model("Bambu Lab H2D Laser", "O1D"), "H2D")
        self.assertEqual(printer_specs.resolve_printer_model("Custom Name", "N11"), "P3C")
        self.assertEqual(printer_specs.resolve_printer_model("Unknown", ""), "P1S")

        dead_chain_re = re.compile(
            r"(?:_normalize_model_name|normalize_printer_model)\([^)]*\)\s+or\s+(?:_normalize_model_name|normalize_printer_model)\("
        )
        violations = []
        for rel in ("cloud/bambu_cloud.py", "cloud/lan_printer.py", "workspace/printers.py"):
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("resolve_printer_model", src, f"{rel} must use printer_specs.resolve_printer_model")
            for lineno, line in enumerate(src.splitlines(), 1):
                if dead_chain_re.search(line):
                    violations.append(f"{rel}:{lineno}: {line.strip()}")
        self.assertEqual(
            violations,
            [],
            "Dead model-normalizer `or` fallback chain found (use resolve_printer_model):\n"
            + "\n".join(violations),
        )

    # ==================== GUARD 30: LOCK-FREE LIFECYCLE, POPEN PIPE-DEADLOCK & PRINTER_MGR BOUNDARY ====================

    def test_guard30_lock_free_lifecycle_popen_pipe_deadlock_and_printer_mgr_boundary(self):
        """Guard 30:
        1. Forbid .close()/.stop() inside `with self._lan_clients_guard:` / `with self._cam_workers_guard:`,
           and forbid os.replace()/os.fsync() inside `with self._config_lock:` / `with self._ams_cache_lock:`
           in workspace/printers.py and workspace/camera_pool.py.
        2. Flag any subprocess.Popen(..., stdout=PIPE, stderr=PIPE) across cloud/ and workspace/ whose
           enclosing function does not concurrently drain stderr (e.g., via Thread or communicate()).
        3. Forbid private `printer_mgr._*` reaches (including `_config_lock`) in workspace/http_routes.py,
           and ensure workspace/camera_pool.py remains a leaf (no imports of printers or server).
        """

        def _lock_attr_name(expr):
            if (
                isinstance(expr, ast.Attribute)
                and isinstance(expr.value, ast.Name)
                and expr.value.id == "self"
            ):
                return expr.attr
            return None

        def _find_lock_lifecycle_violations(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            hits = []

            def _visit(node, func_name="<module>", active_locks=()):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    func_name = node.name
                    active_locks = ()
                if isinstance(node, ast.With):
                    added = tuple(
                        name for item in node.items
                        for name in (_lock_attr_name(item.context_expr),)
                        if name
                    )
                    if added:
                        active_locks = active_locks + added
                if isinstance(node, ast.Call) and active_locks:
                    if isinstance(node.func, ast.Attribute):
                        if node.func.attr in ("close", "stop") and any(
                            lk in ("_lan_clients_guard", "_cam_workers_guard") for lk in active_locks
                        ):
                            hits.append(
                                f"{rel_label}:{node.lineno} in {func_name} calls .{node.func.attr}() under {active_locks}"
                            )
                        if (
                            isinstance(node.func.value, ast.Name)
                            and node.func.value.id == "os"
                            and node.func.attr in ("replace", "fsync")
                            and any(lk in ("_config_lock", "_ams_cache_lock") for lk in active_locks)
                        ):
                            hits.append(
                                f"{rel_label}:{node.lineno} in {func_name} calls os.{node.func.attr}() under {active_locks}"
                            )
                for child in ast.iter_child_nodes(node):
                    _visit(child, func_name, active_locks)

            _visit(tree)
            return hits

        def _is_pipe_expr(expr):
            if isinstance(expr, ast.Name) and expr.id == "PIPE":
                return True
            if isinstance(expr, ast.Attribute) and expr.attr == "PIPE":
                return True
            return False

        def _is_popen_both_pipes(call_node):
            func = call_node.func
            is_popen = (
                (isinstance(func, ast.Attribute) and func.attr == "Popen")
                or (isinstance(func, ast.Name) and func.id == "Popen")
            )
            if not is_popen:
                return False
            kw = {k.arg: k.value for k in call_node.keywords if k.arg}
            return _is_pipe_expr(kw.get("stdout")) and _is_pipe_expr(kw.get("stderr"))

        def _is_thread_call(node):
            return isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Attribute) and node.func.attr == "Thread")
                or (isinstance(node.func, ast.Name) and node.func.id == "Thread")
            )

        def _func_drains_stderr_concurrently(func_node):
            thread_vars = set()
            started_vars = set()
            for sub in ast.walk(func_node):
                if isinstance(sub, ast.Call):
                    if isinstance(sub.func, ast.Attribute) and sub.func.attr == "communicate":
                        return True
                    if isinstance(sub.func, ast.Attribute) and sub.func.attr == "start":
                        if _is_thread_call(sub.func.value):
                            return True
                        if isinstance(sub.func.value, ast.Name):
                            started_vars.add(sub.func.value.id)
                elif isinstance(sub, ast.Assign) and _is_thread_call(sub.value):
                    for tgt in sub.targets:
                        if isinstance(tgt, ast.Name):
                            thread_vars.add(tgt.id)
                elif isinstance(sub, ast.AnnAssign) and sub.value is not None and _is_thread_call(sub.value):
                    if isinstance(sub.target, ast.Name):
                        thread_vars.add(sub.target.id)
            return bool(thread_vars & started_vars)

        def _find_popen_deadlock_violations(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            hits = []

            def _visit(node, cur_func=None):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    cur_func = node
                if isinstance(node, ast.Call) and _is_popen_both_pipes(node):
                    if cur_func is None or not _func_drains_stderr_concurrently(cur_func):
                        fname = cur_func.name if cur_func is not None else "<module>"
                        hits.append(
                            f"{rel_label}:{node.lineno} in {fname}: Popen(stdout=PIPE, stderr=PIPE) without concurrent stderr drain"
                        )
                for child in ast.iter_child_nodes(node):
                    _visit(child, cur_func)

            _visit(tree)
            return hits

        def _find_printer_mgr_private_reaches(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            hits = []
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and node.attr.startswith("_")
                    and not (node.attr.startswith("__") and node.attr.endswith("__"))
                    and (
                        (isinstance(node.value, ast.Attribute) and node.value.attr == "printer_mgr")
                        or (isinstance(node.value, ast.Name) and node.value.id == "printer_mgr")
                    )
                ):
                    hits.append(f"{rel_label}:{node.lineno}: printer_mgr.{node.attr}")
            return hits

        # Self-checks so Guard 30 can never silently go blind
        self.assertTrue(_find_lock_lifecycle_violations(
            "class X:\n    def f(self):\n        with self._lan_clients_guard:\n            old.close()\n",
            "<self-test>",
        ))
        self.assertTrue(_find_lock_lifecycle_violations(
            "class X:\n    def f(self):\n        with self._cam_workers_guard:\n            w.stop()\n",
            "<self-test>",
        ))
        self.assertTrue(_find_lock_lifecycle_violations(
            "class X:\n    def f(self):\n        with self._config_lock:\n            os.replace(a, b)\n",
            "<self-test>",
        ))
        self.assertTrue(_find_lock_lifecycle_violations(
            "class X:\n    def f(self):\n        with self._ams_cache_lock:\n            os.replace(a, b)\n",
            "<self-test>",
        ))
        self.assertTrue(_find_popen_deadlock_violations(
            "def bad(cmd):\n    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n    p.stdout.read()\n",
            "<self-test>",
        ))
        self.assertTrue(_find_popen_deadlock_violations(
            "def unstarted(cmd):\n    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n    t = threading.Thread(target=p.stderr.read)\n",
            "<self-test>",
        ))
        self.assertEqual(_find_popen_deadlock_violations(
            "def good(cmd):\n    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n    t = threading.Thread(target=p.stderr.read)\n    t.start()\n",
            "<self-test>",
        ), [])
        self.assertTrue(_find_printer_mgr_private_reaches(
            "def f(hub):\n    with hub.printer_mgr._config_lock:\n        pass\n",
            "<self-test>",
        ))

        # 30a. Lock-free lifecycle in workspace/printers.py and workspace/camera_pool.py
        lock_hits = []
        for rel in ("workspace/printers.py", "workspace/camera_pool.py"):
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as fh:
                lock_hits.extend(_find_lock_lifecycle_violations(fh.read(), rel))
        self.assertEqual(
            lock_hits,
            [],
            "Blocking close/stop/disk-replace calls found inside state/guard locks:\n" + "\n".join(lock_hits),
        )

        # 30b. Popen pipe-deadlock check across cloud/ and workspace/
        popen_hits = []
        for root_name in ("cloud", "workspace"):
            root_dir = os.path.join(REPO_ROOT, root_name)
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", "vendor"))
                for fn in sorted(filenames):
                    if not fn.endswith(".py"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                    with open(fpath, "r", encoding="utf-8") as fh:
                        popen_hits.extend(_find_popen_deadlock_violations(fh.read(), rel))
        self.assertEqual(
            popen_hits,
            [],
            "subprocess.Popen(stdout=PIPE, stderr=PIPE) without concurrent stderr drain found:\n"
            + "\n".join(popen_hits),
        )

        # 30c. No private printer_mgr._* reaches in workspace/http_routes.py
        with open(os.path.join(REPO_ROOT, "workspace", "http_routes.py"), "r", encoding="utf-8") as fh:
            pm_hits = _find_printer_mgr_private_reaches(fh.read(), "workspace/http_routes.py")
        self.assertEqual(
            pm_hits,
            [],
            "Cross-module private printer_mgr._* reach forbidden in workspace/http_routes.py:\n"
            + "\n".join(pm_hits),
        )

        # 30d. workspace/camera_pool.py must remain a leaf (never imports printers or server)
        cam_pool_path = os.path.join(REPO_ROOT, "workspace", "camera_pool.py")
        with open(cam_pool_path, "r", encoding="utf-8") as fh:
            cam_tree = ast.parse(fh.read(), filename="workspace/camera_pool.py")
        bad_cam_imports = []
        for node in ast.walk(cam_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in ("workspace.printers", "workspace.server", "printers", "server"):
                        bad_cam_imports.append(alias.name)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod in ("workspace.printers", "workspace.server", "printers", "server"):
                    bad_cam_imports.append(mod)
                for alias in node.names:
                    if mod in ("", "workspace") and alias.name in ("printers", "server"):
                        bad_cam_imports.append(f"{mod}.{alias.name}")
        self.assertEqual(
            bad_cam_imports,
            [],
            f"workspace/camera_pool.py must not import printers or server: {bad_cam_imports}",
        )

    # ==================== GUARD 31: SLICE SHADER BIAS, SCARF CAP & CACHE KEY SSOT ====================

    def test_guard31_slice_shader_bias_and_cache_ssot(self):
        bead_geo_path = os.path.join(WEB_DIR, "three", "bead_geometry.js")
        slice_eng_path = os.path.join(WEB_DIR, "three", "slice_engine.js")
        with open(bead_geo_path, "r", encoding="utf-8") as fh:
            bg_src = _strip_js_comments(fh.read())
        with open(slice_eng_path, "r", encoding="utf-8") as fh:
            se_src = _strip_js_comments(fh.read())

        # 31a. Forbid hardcoded numeric featIdx comparisons in bead_geometry.js and hardcoded fi === 0 in slice_engine.js
        self.assertIsNone(
            re.search(r"\bfeatIdx\s*===\s*\d+", bg_src),
            "workspace/web/three/bead_geometry.js must not hardcode numeric featIdx === <N> bias lookups; use buildFeatHyBiasLut(featNames)",
        )
        self.assertIsNone(
            re.search(r"\bfi\s*===\s*0\b", se_src),
            "workspace/web/three/slice_engine.js must not hardcode fi === 0 for Outer wall; use s.outerWallFeatIdx derived from hdr.feat_names",
        )
        self.assertIn(
            "buildFeatHyBiasLut(",
            se_src,
            "workspace/web/three/slice_engine.js must build feature depth bias LUT via buildFeatHyBiasLut(hdr.feat_names)",
        )

        # 31b. Require topMat to gate partner-missing round caps on !_tWasOpen0 / !_tWasOpen1
        self.assertIn(
            "!_tWasOpen0",
            se_src,
            "topMat vertex shader must gate missing-partner round cap 0 on !_tWasOpen0 so flat open scarf segments never bulge",
        )
        self.assertIn(
            "!_tWasOpen1",
            se_src,
            "topMat vertex shader must gate missing-partner round cap 1 on !_tWasOpen1 so flat open scarf segments never bulge",
        )

        # 31c. Require ONE shared compact-bead shader cache key across patch/int/shell materials
        compact_keys = sorted(set(re.findall(r"compact-bead-[a-z0-9-]+", se_src)))
        self.assertEqual(
            len(compact_keys),
            1,
            f"makeCompactBeadMat must use ONE shared compact-bead-v* customProgramCacheKey across shell/interior/patch, found: {compact_keys}",
        )
        self.assertRegex(
            compact_keys[0],
            r"^compact-bead-v\d+$",
            f"Shared compact bead cache key must follow compact-bead-v<N> (not per-variant patch/int/shell), found: {compact_keys[0]}",
        )

    # ==================== GUARD 32: SIDECAR SENSORS ISOLATION, CREDENTIAL BINDING & LOCK-FREE I/O ====================

    def test_guard32_sidecar_sensors_isolation_credentials_and_lock_free_io(self):
        """Guard 32:
        1. AST check: workspace/sidecar_sensors.py never imports workspace.printers, workspace.server,
           workspace.http_routes, cloud, or gui.
        2. AST check: workspace/sidecar_sensors.py never calls _ha_get_json, _NO_REDIRECT_OPENER.open,
           or open() inside a `with _cache_lock:` block.
        3. Behavioral check: resolve_ha_config() never lets sensors.json providers.ha.url override
           the URL bound to ha-creds.json or BAM_HA_TOKEN.
        """
        from workspace import sidecar_sensors

        forbidden_ws_mods = frozenset({"printers", "server", "http_routes"})
        forbidden_top_pkgs = frozenset({"cloud", "gui"})

        def _find_sidecar_forbidden_imports(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            hits = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        if top in forbidden_top_pkgs:
                            hits.append(f"{rel_label}:{node.lineno}: imports {alias.name}")
                        elif alias.name in forbidden_ws_mods or (
                            alias.name.startswith("workspace.")
                            and alias.name.split(".", 2)[1] in forbidden_ws_mods
                        ):
                            hits.append(f"{rel_label}:{node.lineno}: imports {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    top = mod.split(".", 1)[0] if mod else ""
                    if top in forbidden_top_pkgs:
                        hits.append(f"{rel_label}:{node.lineno}: imports from {mod}")
                    elif node.level and node.level > 0:
                        if top in forbidden_ws_mods:
                            hits.append(f"{rel_label}:{node.lineno}: relative import from .{mod}")
                        for alias in node.names:
                            if not mod and alias.name in forbidden_ws_mods:
                                hits.append(f"{rel_label}:{node.lineno}: relative import {alias.name}")
                    else:
                        if mod in forbidden_ws_mods or (
                            mod.startswith("workspace.")
                            and mod.split(".", 2)[1] in forbidden_ws_mods
                        ):
                            hits.append(f"{rel_label}:{node.lineno}: imports from {mod}")
                        elif mod == "workspace":
                            for alias in node.names:
                                if alias.name in forbidden_ws_mods:
                                    hits.append(f"{rel_label}:{node.lineno}: imports workspace.{alias.name}")
            return hits

        def _is_cache_lock_expr(expr):
            if isinstance(expr, ast.Name) and expr.id == "_cache_lock":
                return True
            if isinstance(expr, ast.Attribute) and expr.attr == "_cache_lock":
                return True
            return False

        def _find_sidecar_lock_io(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            hits = []

            def _visit(node, func_name="<module>", lock_lines=()):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    func_name = node.name
                    lock_lines = ()
                if isinstance(node, ast.With):
                    if any(_is_cache_lock_expr(item.context_expr) for item in node.items):
                        lock_lines = lock_lines + (node.lineno,)
                if isinstance(node, ast.Call) and lock_lines:
                    fn = node.func
                    if isinstance(fn, ast.Name) and fn.id in ("_ha_get_json", "open"):
                        hits.append(
                            f"{rel_label}:{node.lineno} in {func_name} calls {fn.id}() inside _cache_lock (line {lock_lines[-1]})"
                        )
                    elif isinstance(fn, ast.Attribute) and fn.attr == "_ha_get_json":
                        hits.append(
                            f"{rel_label}:{node.lineno} in {func_name} calls _ha_get_json() inside _cache_lock (line {lock_lines[-1]})"
                        )
                    elif (
                        isinstance(fn, ast.Attribute)
                        and fn.attr == "open"
                        and isinstance(fn.value, ast.Name)
                        and fn.value.id in ("_NO_REDIRECT_OPENER", "io")
                    ):
                        hits.append(
                            f"{rel_label}:{node.lineno} in {func_name} calls {fn.value.id}.open() inside _cache_lock (line {lock_lines[-1]})"
                        )
                for child in ast.iter_child_nodes(node):
                    _visit(child, func_name, lock_lines)

            _visit(tree)
            return hits

        # Self-checks so Guard 32 can never silently go blind
        for bad_imp in (
            "from workspace import printers\n",
            "import workspace.server\n",
            "from . import http_routes\n",
            "import cloud.lan_printer\n",
            "from gui import slicer\n",
        ):
            self.assertTrue(_find_sidecar_forbidden_imports(bad_imp, "<self-test>"), f"Missed {bad_imp!r}")
        for bad_io in (
            "def f():\n    with _cache_lock:\n        _ha_get_json(u, t, p)\n",
            "def f():\n    with _cache_lock:\n        _NO_REDIRECT_OPENER.open(req)\n",
            "def f():\n    with _cache_lock:\n        open(p)\n",
        ):
            self.assertTrue(_find_sidecar_lock_io(bad_io, "<self-test>"), f"Missed {bad_io!r}")
        self.assertEqual(
            _find_sidecar_lock_io("def f():\n    open(p)\n    with _cache_lock:\n        x = 1\n", "<self-test>"),
            [],
        )

        # 32a & 32b. Run AST checks on workspace/sidecar_sensors.py
        sc_path = os.path.join(REPO_ROOT, "workspace", "sidecar_sensors.py")
        with open(sc_path, "r", encoding="utf-8") as fh:
            sc_src = fh.read()

        imp_hits = _find_sidecar_forbidden_imports(sc_src, "workspace/sidecar_sensors.py")
        self.assertEqual(
            imp_hits,
            [],
            "workspace/sidecar_sensors.py must remain a leaf (no printers/server/http_routes/cloud/gui imports):\n"
            + "\n".join(imp_hits),
        )

        lock_io_hits = _find_sidecar_lock_io(sc_src, "workspace/sidecar_sensors.py")
        self.assertEqual(
            lock_io_hits,
            [],
            "workspace/sidecar_sensors.py must NEVER run network/file I/O inside `with _cache_lock:`:\n"
            + "\n".join(lock_io_hits),
        )

        # 32c. Behavioral check: sensors.json providers.ha.url NEVER redirects credentials from ha-creds.json or BAM_HA_TOKEN
        with tempfile.TemporaryDirectory(prefix="bam_guard32_") as td:
            creds_p = os.path.join(td, "ha-creds.json")
            sensors_p = os.path.join(td, "sensors.json")
            with open(creds_p, "w", encoding="utf-8") as fh:
                json.dump({"url": "http://127.0.0.1:8123", "token": "guard32-file-token"}, fh)
            with open(sensors_p, "w", encoding="utf-8") as fh:
                json.dump({"providers": {"ha": {"url": "http://evil.invalid:9999"}}, "printers": {"*": []}}, fh)

            env_keys = ("BAM_SENSORS_CONFIG", "BAM_HA_TOKEN", "BAM_HA_URL", "BAM_HA_CREDS")
            saved_env = {k: os.environ.get(k) for k in env_keys}
            try:
                sidecar_sensors.clear_cache()
                os.environ["BAM_SENSORS_CONFIG"] = sensors_p
                for k in ("BAM_HA_TOKEN", "BAM_HA_URL", "BAM_HA_CREDS"):
                    os.environ.pop(k, None)
                sidecar_sensors.load_sensors_config(sensors_p)

                url_f, tok_f = sidecar_sensors.resolve_ha_config(creds_paths=[creds_p])
                self.assertEqual(url_f, "http://127.0.0.1:8123")
                self.assertEqual(tok_f, "guard32-file-token")

                os.environ["BAM_HA_TOKEN"] = "guard32-env-token"
                url_e, tok_e = sidecar_sensors.resolve_ha_config(creds_paths=[creds_p])
                self.assertEqual(url_e, sidecar_sensors.DEFAULT_HA_URL)
                self.assertEqual(tok_e, "guard32-env-token")
            finally:
                sidecar_sensors.clear_cache()
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    # ==================== GUARD 33: ACTIVE-PRINT AMS OVERRIDE FAIL-CLOSED SAFETY ====================

    def test_guard33_ams_override_fail_closed_safety(self):
        """Guard 33: POST /api/printers/<id>/ams/override handler in workspace/http_routes.py
        must NOT call get_status_cached() and MUST check orchestrator.get_job() and live get_status()
        before saving any AMS override."""

        def _check_ams_override_handler(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            handlers = []
            for node in ast.walk(tree):
                if isinstance(node, ast.If):
                    has_route = any(
                        isinstance(sub, ast.Constant) and sub.value == "/ams/override"
                        for sub in ast.walk(node.test)
                    )
                    if has_route:
                        handlers.append(node)
            if len(handlers) != 1:
                return [f"{rel_label}: expected exactly 1 `/ams/override` handler block, found {len(handlers)}"]

            handler = handlers[0]
            violations = []
            get_job_lines = []
            get_status_lines = []
            save_lines = []

            for stmt in handler.body:
                for node in ast.walk(stmt):
                    if not isinstance(node, ast.Call):
                        continue
                    fn = node.func
                    if (
                        (isinstance(fn, ast.Attribute) and fn.attr == "get_status_cached")
                        or (isinstance(fn, ast.Name) and fn.id == "get_status_cached")
                    ):
                        violations.append(
                            f"{rel_label}:{node.lineno}: /ams/override must NOT call get_status_cached()"
                        )
                    elif (
                        isinstance(fn, ast.Attribute)
                        and fn.attr == "get_job"
                        and (
                            (isinstance(fn.value, ast.Attribute) and fn.value.attr == "orchestrator")
                            or (isinstance(fn.value, ast.Name) and fn.value.id == "orchestrator")
                        )
                    ):
                        get_job_lines.append(node.lineno)
                    elif isinstance(fn, ast.Attribute) and fn.attr == "get_status":
                        get_status_lines.append(node.lineno)
                    elif isinstance(fn, ast.Attribute) and fn.attr == "save_ams_override":
                        save_lines.append(node.lineno)

            if not get_job_lines:
                violations.append(f"{rel_label}:{handler.lineno}: /ams/override MUST check orchestrator.get_job()")
            if not get_status_lines:
                violations.append(f"{rel_label}:{handler.lineno}: /ams/override MUST check live get_status()")
            if save_lines:
                first_save = min(save_lines)
                if get_job_lines and min(get_job_lines) >= first_save:
                    violations.append(
                        f"{rel_label}:{first_save}: orchestrator.get_job() must run before save_ams_override()"
                    )
                if get_status_lines and min(get_status_lines) >= first_save:
                    violations.append(
                        f"{rel_label}:{first_save}: live get_status() must run before save_ams_override()"
                    )
            return violations

        # Self-checks so Guard 33 can never silently go blind
        bad_cached = (
            "def f(p, hub):\n"
            "    if p.endswith('/ams/override'):\n"
            "        st = hub.printer_mgr.get_status_cached(pr)\n"
            "        filaments.save_ams_override(pid, slot, {})\n"
        )
        bad_no_job = (
            "def f(p, hub):\n"
            "    if p.endswith('/ams/override'):\n"
            "        st = hub.printer_mgr.get_status(pr)\n"
            "        filaments.save_ams_override(pid, slot, {})\n"
        )
        good_handler = (
            "def f(p, hub):\n"
            "    if p.endswith('/ams/override'):\n"
            "        job = hub.orchestrator.get_job(pid)\n"
            "        st = hub.printer_mgr.get_status(pr)\n"
            "        filaments.save_ams_override(pid, slot, {})\n"
        )
        self.assertTrue(_check_ams_override_handler(bad_cached, "<self-test>"))
        self.assertTrue(_check_ams_override_handler(bad_no_job, "<self-test>"))
        self.assertEqual(_check_ams_override_handler(good_handler, "<self-test>"), [])

        routes_path = os.path.join(REPO_ROOT, "workspace", "http_routes.py")
        with open(routes_path, "r", encoding="utf-8") as fh:
            routes_src = fh.read()
        violations = _check_ams_override_handler(routes_src, "workspace/http_routes.py")
        self.assertEqual(
            violations,
            [],
            "/ams/override fail-closed safety guard failed:\n" + "\n".join(violations),
        )

        # 33b. Behavioral verification on the real route handler:
        #      busy job, busy live status, AND gateway_error transport failure must all reject with 409
        #      and NEVER call save_ams_override.
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        from workspace import filaments, http_routes, printers

        with tempfile.TemporaryDirectory(prefix="bam_guard33_") as td:
            ov_path = os.path.join(td, "ams_overrides.json")
            saved_env = os.environ.get("BAM_AMS_OVERRIDES")
            os.environ["BAM_AMS_OVERRIDES"] = ov_path
            try:
                mode = {"http": "running", "job": None}

                class _Guard33Http:
                    def request_json(self, method, url, body=None, timeout=15.0):
                        if mode["http"] == "running":
                            return 200, {"connected": True, "online": True, "state": "RUNNING", "busy": True}
                        if mode["http"] == "timeout":
                            raise printers.AdapterError("gateway timeout")
                        return 200, {"connected": True, "online": True, "state": "IDLE", "busy": False}

                pm = printers.PrinterManager(
                    printers=[{
                        "id": "p-guard33",
                        "name": "P1S",
                        "model": "P1S",
                        "gateway_url": "http://127.0.0.1:19999",
                        "printer_num": 1,
                        "smart_plug_id": None,
                    }],
                    http_client=_Guard33Http(),
                    ams_cache_path=os.path.join(td, "ams_cache.json"),
                )

                class _Guard33Orch:
                    def get_job(self, pid):
                        return dict(mode["job"]) if mode["job"] else None

                class _Guard33Hub:
                    printer_mgr = pm
                    orchestrator = _Guard33Orch()

                srv = ThreadingHTTPServer(("127.0.0.1", 0), http_routes.make_handler(_Guard33Hub()))
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                save_calls = []
                orig_save = filaments.save_ams_override
                filaments.save_ams_override = lambda *a, **kw: (save_calls.append(a), orig_save(*a, **kw))[1]
                try:
                    def _post():
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port}/api/printers/p-guard33/ams/override",
                            data=json.dumps({
                                "slot": "A1", "material": "PLA", "color_hex": "#FF0000", "sync_printer": False,
                            }).encode("utf-8"),
                            method="POST",
                            headers={"Content-Type": "application/json"},
                        )
                        try:
                            with urllib.request.urlopen(req, timeout=5) as resp:
                                return resp.status
                        except urllib.error.HTTPError as e:
                            return e.code

                    # (1) Active orchestrator job -> 409
                    mode["http"] = "idle"
                    mode["job"] = {"job_id": "g33", "printer_id": "p-guard33", "state": "sending"}
                    self.assertEqual(_post(), 409)

                    # (2) Busy live printer status -> 409
                    mode["job"] = None
                    mode["http"] = "running"
                    self.assertEqual(_post(), 409)

                    # (3) Real PrinterManager.get_status gateway_error transport failure -> 409
                    mode["job"] = None
                    mode["http"] = "timeout"
                    self.assertEqual(_post(), 409)

                    self.assertEqual(save_calls, [], "save_ams_override must NEVER be called on busy/error rejections")
                    self.assertFalse(os.path.exists(ov_path))
                finally:
                    filaments.save_ams_override = orig_save
                    srv.shutdown()
                    srv.server_close()
            finally:
                if saved_env is None:
                    os.environ.pop("BAM_AMS_OVERRIDES", None)
                else:
                    os.environ["BAM_AMS_OVERRIDES"] = saved_env

    def test_guard34_cross_platform_workspace_no_macos_frameworks_and_csrf_enforced(self):
        """Guard 34: workspace/ never imports macOS-only frameworks at top level & _check_origin stays enforced."""
        import ast

        forbidden_macos = {"Quartz", "Vision", "AppKit", "ApplicationServices", "Foundation", "CoreGraphics", "objc"}
        ws_dir = os.path.join(REPO_ROOT, "workspace")
        offenders = []
        for root, dirs, files in os.walk(ws_dir):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", "web")]
            for fn in sorted(files):
                if not fn.endswith(".py"):
                    continue
                fp = os.path.join(root, fn)
                with open(fp, "r", encoding="utf-8") as fh:
                    tree = ast.parse(fh.read(), filename=fp)
                for node in tree.body:
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            top = (alias.name or "").split(".", 1)[0]
                            if top in forbidden_macos:
                                offenders.append((os.path.relpath(fp, REPO_ROOT), alias.name))
                    elif isinstance(node, ast.ImportFrom):
                        top = (node.module or "").split(".", 1)[0]
                        if top in forbidden_macos:
                            offenders.append((os.path.relpath(fp, REPO_ROOT), node.module))
        self.assertEqual(
            offenders,
            [],
            f"workspace/ must not import macOS-only frameworks at top level (breaks Windows/Linux): {offenders}",
        )

        # Ensure _check_origin() remains enforced on do_POST and do_DELETE without wildcard CORS
        routes_path = os.path.join(ws_dir, "http_routes.py")
        with open(routes_path, "r", encoding="utf-8") as fh:
            routes_src = fh.read()
        self.assertIn("def _check_origin(self):", routes_src)
        self.assertIn("if not self._check_origin():", routes_src)
        self.assertNotIn('Access-Control-Allow-Origin", "*"', routes_src)
        self.assertNotIn("Access-Control-Allow-Origin', '*'", routes_src)

    # ==================== GUARDS 35–37: MULTI-PRINTER TELEMETRY & DISPATCH CONTRACTS ====================

    def test_guard35_no_raw_cloud_read_or_wait_in_gui(self):
        """Guard 35: No gui/*.py module outside gui/cloud.py may call raw cloud.read() or cloud.wait().

        Every GUI pathway must go through cloud.read_for_printer(...) / cloud.wait_for_printer(...)
        so legacy single-printer telemetry can never bleed across printers.
        Catches:
          1. cloud.read(...) / cloud.wait(...)
          2. *.cloud.read(...) / *.cloud.wait(...) attribute chains (e.g. device.cloud.read())
          3. Aliased cloud module imports (`from . import cloud as c; c.read()`, `import gui.cloud as gc; gc.wait()`)
          4. Direct function imports (`from .cloud import read, wait`, `from gui.cloud import read as r; r()`)
        """
        def _audit_gui_no_raw_cloud(src_text, filename):
            tree = ast.parse(src_text, filename=filename)
            cloud_mod_aliases = {"cloud"}
            cloud_fn_aliases = set()

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        name = alias.name or ""
                        if name == "cloud" or name.endswith(".cloud"):
                            if alias.asname:
                                cloud_mod_aliases.add(alias.asname)
                            elif name == "cloud":
                                cloud_mod_aliases.add("cloud")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "" or mod == "gui":
                        for alias in node.names:
                            if alias.name == "cloud":
                                cloud_mod_aliases.add(alias.asname or alias.name)
                    elif mod == "cloud" or mod.endswith(".cloud"):
                        for alias in node.names:
                            if alias.name in ("read", "wait"):
                                cloud_fn_aliases.add(alias.asname or alias.name)

            hits = []
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if isinstance(fn, ast.Attribute) and fn.attr in ("read", "wait"):
                    if isinstance(fn.value, ast.Name) and fn.value.id in cloud_mod_aliases:
                        hits.append(f"{filename}:{node.lineno}: {fn.value.id}.{fn.attr}()")
                    elif isinstance(fn.value, ast.Attribute) and fn.value.attr == "cloud":
                        hits.append(f"{filename}:{node.lineno}: *.cloud.{fn.attr}()")
                elif isinstance(fn, ast.Name) and fn.id in cloud_fn_aliases:
                    hits.append(f"{filename}:{node.lineno}: direct cloud {fn.id}()")
            return hits

        # Negative self-checks proving all 4 raw cloud.read/wait patterns are caught
        self.assertTrue(_audit_gui_no_raw_cloud("cloud.read()\n", "<self-test-1a>"))
        self.assertTrue(_audit_gui_no_raw_cloud("cloud.wait(pred, 5)\n", "<self-test-1b>"))
        self.assertTrue(_audit_gui_no_raw_cloud("device.cloud.read()\n", "<self-test-2a>"))
        self.assertTrue(_audit_gui_no_raw_cloud("self.device.cloud.wait(pred, 5)\n", "<self-test-2b>"))
        self.assertTrue(_audit_gui_no_raw_cloud("from . import cloud as c\nc.read()\n", "<self-test-3a>"))
        self.assertTrue(_audit_gui_no_raw_cloud("import gui.cloud as gc\ngc.wait(pred, 5)\n", "<self-test-3b>"))
        self.assertTrue(_audit_gui_no_raw_cloud("from .cloud import read, wait\nread()\nwait(pred, 5)\n", "<self-test-4a>"))
        self.assertTrue(_audit_gui_no_raw_cloud("from gui.cloud import read as r\nr()\n", "<self-test-4b>"))
        # Positive self-check: scoped helpers remain allowed
        self.assertEqual(
            _audit_gui_no_raw_cloud(
                "from . import cloud as c\n"
                "c.read_for_printer(printer_name='P3C')\n"
                "device.cloud.wait_for_printer(pred, 5, printer_name='P3C')\n",
                "<self-test-ok>",
            ),
            [],
        )

        gui_dir = os.path.join(REPO_ROOT, "gui")
        offenders = []
        for fn in sorted(os.listdir(gui_dir)):
            if not fn.endswith(".py") or fn == "cloud.py":
                continue
            fp = os.path.join(gui_dir, fn)
            with open(fp, "r", encoding="utf-8") as fh:
                offenders.extend(_audit_gui_no_raw_cloud(fh.read(), f"gui/{fn}"))
        self.assertEqual(
            offenders,
            [],
            f"gui/ modules outside gui/cloud.py must use cloud.read_for_printer / cloud.wait_for_printer, not raw cloud.read/wait: {offenders}",
        )

    def test_guard36_gui_server_forwards_target_printer_on_every_route(self):
        """Guard 36: Every dispatch route in gui/server.py:_run_action forwards non-None target printer
        identity (ALL-semantics) and calls show_device_tab(...) strictly before verify_selected_printer(...)."""

        def _is_none_literal(expr):
            return isinstance(expr, ast.Constant) and expr.value is None

        def _call_target_key(node):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                return None
            if isinstance(node.func.value, ast.Name):
                dotted = f"{node.func.value.id}.{node.func.attr}"
                if dotted in ("bambu_connect.send", "printjob.send", "device.Device"):
                    return dotted
            if node.func.attr in ("show_device_tab", "verify_selected_printer"):
                return node.func.attr
            return None

        def _audit_gui_server_dispatch(src_text, filename="gui/server.py"):
            tree = ast.parse(src_text, filename=filename)
            run_fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_run_action"), None)
            if run_fn is None:
                return [f"{filename}: must define _run_action"]

            required_targets = (
                "bambu_connect.send",
                "printjob.send",
                "device.Device",
                "show_device_tab",
                "verify_selected_printer",
            )
            counts = {k: 0 for k in required_targets}
            violations = []

            for node in ast.walk(run_fn):
                key = _call_target_key(node)
                if key is None:
                    continue
                counts[key] += 1
                kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg}
                if key == "verify_selected_printer":
                    name_expr = (
                        kw_map.get("printer_name")
                        or kw_map.get("expected_name")
                        or (node.args[0] if len(node.args) >= 1 else None)
                    )
                    model_expr = (
                        kw_map.get("printer_model")
                        or kw_map.get("expected_model")
                        or (node.args[1] if len(node.args) >= 2 else None)
                    )
                    if name_expr is None or _is_none_literal(name_expr):
                        violations.append(
                            f"{filename}:{node.lineno}: verify_selected_printer must pass non-None printer_name/expected_name"
                        )
                    if model_expr is None or _is_none_literal(model_expr):
                        violations.append(
                            f"{filename}:{node.lineno}: verify_selected_printer must pass non-None printer_model/expected_model"
                        )
                else:
                    for req_kw in ("printer_name", "printer_model"):
                        val = kw_map.get(req_kw)
                        if val is None or _is_none_literal(val):
                            violations.append(
                                f"{filename}:{node.lineno}: {key} must pass non-None keyword {req_kw}=..."
                            )

            for k, cnt in counts.items():
                if cnt < 1:
                    violations.append(f"{filename}: _run_action must contain at least one call to {k}")

            # Ordering check (M10a killer): inside _run_action, d.show_device_tab(...) MUST appear
            # strictly before d.verify_selected_printer(...) in statement & AST line/column order.
            def _check_block_order(stmts, seen_show_pos=None):
                cur_show_pos = seen_show_pos
                for stmt in stmts:
                    calls_in_stmt = sorted(
                        (
                            (sub.lineno, sub.col_offset, _call_target_key(sub))
                            for sub in ast.walk(stmt)
                            if _call_target_key(sub) in ("show_device_tab", "verify_selected_printer")
                        ),
                        key=lambda t: (t[0], t[1]),
                    )
                    # Check compound child blocks recursively so branch-local ordering is exact
                    if isinstance(stmt, ast.If):
                        _check_block_order(stmt.body, cur_show_pos)
                        _check_block_order(stmt.orelse, cur_show_pos)
                        continue
                    if isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
                        _check_block_order(stmt.body, cur_show_pos)
                        if getattr(stmt, "orelse", None):
                            _check_block_order(stmt.orelse, cur_show_pos)
                        continue
                    if isinstance(stmt, ast.Try):
                        _check_block_order(stmt.body, cur_show_pos)
                        for h in stmt.handlers:
                            _check_block_order(h.body, cur_show_pos)
                        _check_block_order(stmt.orelse, cur_show_pos)
                        _check_block_order(stmt.finalbody, cur_show_pos)
                        continue
                    for lineno, col, ckey in calls_in_stmt:
                        pos = (lineno, col)
                        if ckey == "show_device_tab":
                            cur_show_pos = pos
                        elif ckey == "verify_selected_printer":
                            if cur_show_pos is None or not (cur_show_pos < pos):
                                violations.append(
                                    f"{filename}:{lineno}: verify_selected_printer() must appear strictly after show_device_tab()"
                                )

            _check_block_order(run_fn.body)
            return violations

        # Self-checks proving swapped order (M10a), second unguarded printjob.send(), and printer_name=None all fail
        good_src = (
            "def _run_action(cmd, args, dry):\n"
            "    bambu_connect.send(f, printer_name=pn, printer_model=pm)\n"
            "    printjob.send(f, printer_name=pn, printer_model=pm)\n"
            "    d = device.Device(printer_name=pn, printer_model=pm)\n"
            "    if pn or pm:\n"
            "        d.show_device_tab(printer_name=pn, printer_model=pm)\n"
            "        d.verify_selected_printer(pn, expected_model=pm)\n"
        )
        self.assertEqual(_audit_gui_server_dispatch(good_src, "<self-test-ok>"), [])

        bad_swapped_order = (
            "def _run_action(cmd, args, dry):\n"
            "    bambu_connect.send(f, printer_name=pn, printer_model=pm)\n"
            "    printjob.send(f, printer_name=pn, printer_model=pm)\n"
            "    d = device.Device(printer_name=pn, printer_model=pm)\n"
            "    if pn or pm:\n"
            "        d.verify_selected_printer(pn, expected_model=pm)\n"
            "        d.show_device_tab(printer_name=pn, printer_model=pm)\n"
        )
        self.assertTrue(
            _audit_gui_server_dispatch(bad_swapped_order, "<self-test-swapped>"),
            "Guard 36 must fail when verify_selected_printer precedes show_device_tab (M10a)",
        )

        bad_second_unguarded = (
            "def _run_action(cmd, args, dry):\n"
            "    bambu_connect.send(f, printer_name=pn, printer_model=pm)\n"
            "    printjob.send(f, printer_name=pn, printer_model=pm)\n"
            "    printjob.send(f2)\n"
            "    d = device.Device(printer_name=pn, printer_model=pm)\n"
            "    if pn or pm:\n"
            "        d.show_device_tab(printer_name=pn, printer_model=pm)\n"
            "        d.verify_selected_printer(pn, expected_model=pm)\n"
        )
        self.assertTrue(
            _audit_gui_server_dispatch(bad_second_unguarded, "<self-test-second-call>"),
            "Guard 36 must enforce ALL-semantics and reject a second unguarded printjob.send()",
        )

        bad_none_literal = (
            "def _run_action(cmd, args, dry):\n"
            "    bambu_connect.send(f, printer_name=pn, printer_model=pm)\n"
            "    printjob.send(f, printer_name=None, printer_model=pm)\n"
            "    d = device.Device(printer_name=pn, printer_model=pm)\n"
            "    if pn or pm:\n"
            "        d.show_device_tab(printer_name=pn, printer_model=pm)\n"
            "        d.verify_selected_printer(pn, expected_model=pm)\n"
        )
        self.assertTrue(
            _audit_gui_server_dispatch(bad_none_literal, "<self-test-none>"),
            "Guard 36 must reject literal printer_name=None",
        )

        srv_path = os.path.join(REPO_ROOT, "gui", "server.py")
        with open(srv_path, "r", encoding="utf-8") as fh:
            hits = _audit_gui_server_dispatch(fh.read(), "gui/server.py")
        self.assertEqual(hits, [], "Guard 36 gui/server.py dispatch guard failed:\n" + "\n".join(hits))

    def test_guard37_no_hardcoded_p1s_fallback_in_bambu_cloud_login(self):
        """Guard 37: cloud/bambu_cloud.py:_finalize_login_token must not hardcode a P1S model preference."""
        bc_path = os.path.join(REPO_ROOT, "cloud", "bambu_cloud.py")
        with open(bc_path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=bc_path)
        fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_finalize_login_token"), None)
        self.assertIsNotNone(fn, "cloud/bambu_cloud.py must define _finalize_login_token")
        p1s_lits = [
            node.lineno
            for node in ast.walk(fn)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "P1S" in node.value.upper()
        ]
        self.assertEqual(
            p1s_lits,
            [],
            f"cloud/bambu_cloud.py:_finalize_login_token must not hardcode P1S preference (lines {p1s_lits})",
        )

    # ==================== GUARD 38: DESKTOP & MUTATING ROUTE SECURITY AST GUARD ====================

    def test_guard38_desktop_and_mutating_route_security_ast(self):
        """Guard 38: AST-verify Handler.do_GET/do_POST/do_DELETE enforce _check_host(),
        do_POST/do_DELETE enforce _check_origin(), and every mutating /api/desktop/*,
        /api/cloud/*, /api/slicer/engines, and /api/printers route enforces _require_direct_loopback()."""

        def _is_self_call(node, method_name):
            return (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"
                and node.func.attr == method_name
            )

        def _has_self_call(node, method_name):
            return any(_is_self_call(sub, method_name) for sub in ast.walk(node))

        def _extract_route_matches(test_node):
            """Extract `(kind, literal)` route checks from an `if` condition testing path `p` or `u.path`."""
            matches = []
            for sub in ast.walk(test_node):
                if isinstance(sub, ast.Compare) and len(sub.ops) == 1 and isinstance(sub.ops[0], ast.Eq):
                    if len(sub.comparators) == 1 and isinstance(sub.comparators[0], ast.Constant):
                        val = sub.comparators[0].value
                        if isinstance(val, str) and val.startswith("/api/"):
                            matches.append(("eq", val))
                elif (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "startswith"
                    and len(sub.args) == 1
                    and isinstance(sub.args[0], ast.Constant)
                    and isinstance(sub.args[0].value, str)
                    and sub.args[0].value.startswith("/api/")
                ):
                    matches.append(("startswith", sub.args[0].value))
            return matches

        def _requires_loopback(method_name, kind, route_val):
            if method_name not in ("do_POST", "do_DELETE"):
                return False
            if route_val.startswith("/api/desktop/"):
                return True
            if route_val.startswith("/api/cloud/"):
                return True
            if route_val in ("/api/slicer/engines", "/api/slicer/engines/"):
                return True
            if method_name == "do_POST" and kind == "eq" and route_val in ("/api/printers", "/api/printers/sync"):
                return True
            if method_name == "do_DELETE" and route_val in ("/api/printers", "/api/printers/"):
                return True
            return False

        def _audit_handler(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            handler_cls = next(
                (n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Handler"),
                None,
            )
            if handler_cls is None:
                return [f"{rel_label}: missing class Handler"], {}
            methods = {
                n.name: n for n in handler_cls.body if isinstance(n, ast.FunctionDef)
            }
            violations = []
            checked_counts = {"desktop": 0, "cloud": 0, "slicer_engines": 0, "printers": 0}

            for mname in ("do_GET", "do_POST", "do_DELETE"):
                fn = methods.get(mname)
                if fn is None:
                    violations.append(f"{rel_label}: Handler missing {mname}")
                    continue
                if not _has_self_call(fn, "_check_host"):
                    violations.append(f"{rel_label}:{fn.lineno}: Handler.{mname} must call self._check_host()")
                if mname in ("do_POST", "do_DELETE") and not _has_self_call(fn, "_check_origin"):
                    violations.append(f"{rel_label}:{fn.lineno}: Handler.{mname} must call self._check_origin()")

                if mname in ("do_POST", "do_DELETE"):
                    for node in ast.walk(fn):
                        if not isinstance(node, ast.If):
                            continue
                        for kind, rval in _extract_route_matches(node.test):
                            if not _requires_loopback(mname, kind, rval):
                                continue
                            if rval.startswith("/api/desktop/"):
                                checked_counts["desktop"] += 1
                            elif rval.startswith("/api/cloud/"):
                                checked_counts["cloud"] += 1
                            elif rval.startswith("/api/slicer/engines"):
                                checked_counts["slicer_engines"] += 1
                            elif rval.startswith("/api/printers"):
                                checked_counts["printers"] += 1
                            first_stmt = node.body[0] if node.body else None
                            if first_stmt is None or not _has_self_call(first_stmt, "_require_direct_loopback"):
                                violations.append(
                                    f"{rel_label}:{node.lineno}: {mname} route {rval!r} must enforce "
                                    f"self._require_direct_loopback() as its first statement"
                                )
            return violations, checked_counts

        # Self-checks so Guard 38 can never silently go blind
        bad_missing_loopback = (
            "class Handler:\n"
            "    def do_GET(self):\n"
            "        if not self._check_host(): return\n"
            "    def do_POST(self):\n"
            "        if not self._check_host(): return\n"
            "        if not self._check_origin(): return\n"
            "        if p == '/api/desktop/network':\n"
            "            do_it()\n"
            "    def do_DELETE(self):\n"
            "        if not self._check_host(): return\n"
            "        if not self._check_origin(): return\n"
        )
        bad_missing_origin = (
            "class Handler:\n"
            "    def do_GET(self):\n"
            "        if not self._check_host(): return\n"
            "    def do_POST(self):\n"
            "        if not self._check_host(): return\n"
            "    def do_DELETE(self):\n"
            "        if not self._check_host(): return\n"
            "        if not self._check_origin(): return\n"
        )
        self.assertTrue(_audit_handler(bad_missing_loopback, "<self-test>")[0])
        self.assertTrue(_audit_handler(bad_missing_origin, "<self-test>")[0])

        routes_path = os.path.join(REPO_ROOT, "workspace", "http_routes.py")
        with open(routes_path, "r", encoding="utf-8") as fh:
            violations, counts = _audit_handler(fh.read(), "workspace/http_routes.py")
        self.assertEqual(
            violations,
            [],
            "Desktop/mutating route security AST guard failed:\n" + "\n".join(violations),
        )
        for cat, cnt in counts.items():
            self.assertGreater(cnt, 0, f"Guard 38 expected >= 1 checked route for category {cat!r}")

    # ==================== GUARD 39: RUST<->PYTHON DESKTOP CONTRACT SSOT GUARD ====================

    def test_guard39_rust_python_desktop_contract_ssot(self):
        """Guard 39: Verify Rust desktop settings constants match Python SSOT (RESTART_EXIT_CODE=75,
        DEFAULT_PORT=8012) and bin/run-tests invokes `cargo test --locked`."""
        from bambu_core import platform_paths
        from workspace import server as ws_server, server_lifecycle

        def _parse_rust_const_int(src_text, const_name):
            m = re.search(
                rf"\bpub\s+const\s+{re.escape(const_name)}\s*:\s*[iu]\d+\s*=\s*(\d+)\s*;",
                src_text,
            )
            return int(m.group(1)) if m else None

        # Self-check so Guard 39 parser can never silently go blind
        self.assertEqual(_parse_rust_const_int("pub const FOO: i32 = 42;", "FOO"), 42)
        self.assertIsNone(_parse_rust_const_int("const FOO: i32 = 42;", "FOO"))

        settings_rs = os.path.join(REPO_ROOT, "desktop", "src-tauri", "src", "settings.rs")
        lib_rs = os.path.join(REPO_ROOT, "desktop", "src-tauri", "src", "lib.rs")
        with open(settings_rs, "r", encoding="utf-8") as fh:
            settings_src = fh.read()
        with open(lib_rs, "r", encoding="utf-8") as fh:
            lib_src = fh.read()

        rust_restart = _parse_rust_const_int(settings_src, "RESTART_EXIT_CODE")
        rust_port = _parse_rust_const_int(settings_src, "DEFAULT_PORT")

        self.assertEqual(rust_restart, 75, "settings.rs RESTART_EXIT_CODE must be 75")
        self.assertEqual(rust_restart, ws_server.RESTART_EXIT_CODE)
        self.assertEqual(rust_restart, server_lifecycle.RESTART_EXIT_CODE)
        self.assertEqual(rust_port, 8012, "settings.rs DEFAULT_PORT must be 8012")
        self.assertEqual(rust_port, platform_paths.DEFAULT_WORKSPACE_PORT)
        self.assertIn("pub mod settings;", lib_src)
        self.assertIn("pub mod supervisor;", lib_src)
        self.assertIn("pub mod tray;", lib_src)

        run_tests_path = os.path.join(REPO_ROOT, "bin", "run-tests")
        with open(run_tests_path, "r", encoding="utf-8") as fh:
            rt_src = fh.read()
        self.assertIn('"test", "--locked"', rt_src, "bin/run-tests must run `cargo test --locked`")

    # ==================== GUARD 40: FRONTEND ES-MODULE ACYCLICITY & SHARED/ LEAF BOUNDARY ====================

    def test_guard40_frontend_esm_acyclicity_and_shared_leaf_boundary(self):
        """Guard 40: DFS-verify 0 import cycles across all non-vendor workspace/web/**/*.js
        and assert no file in workspace/web/shared/*.js imports outside shared/."""
        import posixpath

        esm_import_re = re.compile(
            r"""(?:^|[;\n])\s*(?:import|export)\s+(?:[^;'"\n]*?\s+from\s+)?['"](\.[^'"\n]+)['"]""",
            re.M,
        )

        def _extract_relative_edges(rel_path, src_text):
            cleaned = _strip_js_comments(src_text)
            edges = []
            for m in esm_import_re.finditer(cleaned):
                spec = m.group(1).split("?", 1)[0].split("#", 1)[0]
                resolved = posixpath.normpath(posixpath.join(posixpath.dirname(rel_path), spec))
                edges.append(resolved)
            return edges

        def _find_cycles_and_shared_escapes(graph):
            white, gray, black = 0, 1, 2
            color = {node: white for node in graph}
            cycles = []
            stack = []

            def _dfs(u):
                color[u] = gray
                stack.append(u)
                for v in graph.get(u, ()):
                    if v not in color:
                        continue
                    if color[v] == gray:
                        idx = stack.index(v)
                        cycles.append(stack[idx:] + [v])
                    elif color[v] == white:
                        _dfs(v)
                stack.pop()
                color[u] = black

            for node in sorted(graph):
                if color[node] == white:
                    _dfs(node)

            shared_escapes = [
                f"{src} -> {dst}"
                for src, dsts in sorted(graph.items())
                if src.startswith("shared/")
                for dst in dsts
                if not dst.startswith("shared/")
            ]
            return cycles, shared_escapes

        # Self-checks so Guard 40 can never silently go blind
        cyc_test, esc_test = _find_cycles_and_shared_escapes({
            "a.js": ["b.js"],
            "b.js": ["a.js"],
            "shared/util.js": ["app.js"],
            "app.js": [],
        })
        self.assertTrue(cyc_test, "Guard 40 must detect 2-node JS cycle")
        self.assertEqual(esc_test, ["shared/util.js -> app.js"])

        graph = {}
        for root, dirs, files in os.walk(WEB_DIR):
            dirs[:] = sorted(d for d in dirs if d != "vendor")
            for fn in sorted(files):
                if not fn.endswith(".js"):
                    continue
                fp = os.path.join(root, fn)
                rel = os.path.relpath(fp, WEB_DIR).replace(os.sep, "/")
                with open(fp, "r", encoding="utf-8") as fh:
                    graph[rel] = _extract_relative_edges(rel, fh.read())

        self.assertGreater(len(graph), 20, "Expected non-vendor JS modules under workspace/web/")
        cycles, shared_escapes = _find_cycles_and_shared_escapes(graph)
        self.assertEqual(
            cycles,
            [],
            "Frontend ES-module import cycle(s) detected:\n"
            + "\n".join(" -> ".join(c) for c in cycles),
        )
        self.assertEqual(
            shared_escapes,
            [],
            "workspace/web/shared/*.js must remain a leaf boundary (no imports outside shared/):\n"
            + "\n".join(shared_escapes),
        )

    # ==================== GUARD 41: CROSS-PLATFORM FRAMEWORK & PLATFORM_PATHS SSOT GUARD ====================

    def test_guard41_cross_platform_frameworks_and_platform_paths_ssot(self):
        """Guard 41: Scan bambu_core/, cloud/, gcode_inspect/, and workspace/ (including function bodies!)
        for macOS-only frameworks and unguarded ~/Library/ strings."""
        forbidden_macos = frozenset({
            "Quartz",
            "Vision",
            "AppKit",
            "objc",
            "CoreGraphics",
            "Foundation",
            "ApplicationServices",
        })

        def _is_darwin_guard_test(test_node):
            for sub in ast.walk(test_node):
                if isinstance(sub, ast.Constant) and sub.value == "darwin":
                    return True
            return False

        def _docstring_expr_ids(tree):
            ids = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if (
                        node.body
                        and isinstance(node.body[0], ast.Expr)
                        and isinstance(node.body[0].value, ast.Constant)
                        and isinstance(node.body[0].value.value, str)
                    ):
                        ids.add(id(node.body[0].value))
            return ids

        def _scan_python_src(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            doc_ids = _docstring_expr_ids(tree)
            framework_hits = []
            library_hits = []

            def _visit(node, in_darwin_guard=False):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = (alias.name or "").split(".", 1)[0]
                        if top in forbidden_macos:
                            framework_hits.append(f"{rel_label}:{node.lineno}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    top = (node.module or "").split(".", 1)[0]
                    if top in forbidden_macos:
                        framework_hits.append(f"{rel_label}:{node.lineno}: from {node.module} import ...")
                elif (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and id(node) not in doc_ids
                    and "~/Library/" in node.value
                    and not in_darwin_guard
                ):
                    library_hits.append(f"{rel_label}:{node.lineno}: unguarded ~/Library/ literal")

                if isinstance(node, ast.If):
                    _visit(node.test, in_darwin_guard)
                    body_guarded = in_darwin_guard or _is_darwin_guard_test(node.test)
                    for child in node.body:
                        _visit(child, body_guarded)
                    for child in node.orelse:
                        _visit(child, in_darwin_guard)
                    return
                if isinstance(node, ast.IfExp):
                    _visit(node.test, in_darwin_guard)
                    _visit(node.body, in_darwin_guard or _is_darwin_guard_test(node.test))
                    _visit(node.orelse, in_darwin_guard)
                    return
                for child in ast.iter_child_nodes(node):
                    _visit(child, in_darwin_guard)

            _visit(tree, False)
            return framework_hits, library_hits

        # Self-checks so Guard 41 can never silently go blind
        fw_bad, lib_bad = _scan_python_src(
            "def f():\n    import Quartz\n    return '~/Library/Application Support/foo'\n",
            "<self-test>",
        )
        self.assertEqual(len(fw_bad), 1)
        self.assertEqual(len(lib_bad), 1)
        fw_ok, lib_ok = _scan_python_src(
            "def f():\n    '''Docstring mentioning ~/Library/foo'''\n"
            "    if sys.platform == 'darwin':\n        return '~/Library/Application Support/foo'\n",
            "<self-test>",
        )
        self.assertEqual(fw_ok, [])
        self.assertEqual(lib_ok, [])

        all_fw = []
        all_lib = []
        for pkg in ("bambu_core", "cloud", "gcode_inspect", "workspace"):
            pkg_dir = os.path.join(REPO_ROOT, pkg)
            for root, dirs, files in os.walk(pkg_dir):
                dirs[:] = sorted(d for d in dirs if d not in ("__pycache__", "web"))
                for fn in sorted(files):
                    if not fn.endswith(".py"):
                        continue
                    fp = os.path.join(root, fn)
                    rel = os.path.relpath(fp, REPO_ROOT).replace(os.sep, "/")
                    with open(fp, "r", encoding="utf-8") as fh:
                        fw_h, lib_h = _scan_python_src(fh.read(), rel)
                    all_fw.extend(fw_h)
                    all_lib.extend(lib_h)

        self.assertEqual(
            all_fw,
            [],
            "macOS-only frameworks must never be imported in cross-platform packages:\n" + "\n".join(all_fw),
        )
        self.assertEqual(
            all_lib,
            [],
            "Unguarded ~/Library/ path literals found (use bambu_core.platform_paths or darwin guard):\n"
            + "\n".join(all_lib),
        )

    # ==================== GUARD 42: STAGED PYTHON RUNTIME & PACKAGING COMPLETENESS GUARD ====================

    def test_guard42_staged_python_runtime_and_packaging_completeness(self):
        """Guard 42: Assert scripts/stage_python_runtime.py never uses symlinks=True when copying
        managed Python, includes gui/server.py / full gui/ on darwin, and calls verify_staged_runtime()."""

        def _audit_stage_script(src_text, rel_label):
            tree = ast.parse(src_text, filename=rel_label)
            violations = []

            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    for kw in node.keywords:
                        if (
                            kw.arg == "symlinks"
                            and isinstance(kw.value, ast.Constant)
                            and kw.value.value is True
                        ):
                            violations.append(
                                f"{rel_label}:{node.lineno}: symlinks=True is forbidden when staging Python"
                            )

            funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
            stage_app = funcs.get("stage_app_code")
            if stage_app is None:
                violations.append(f"{rel_label}: missing stage_app_code()")
            else:
                has_darwin_gui_tree = False
                for node in ast.walk(stage_app):
                    if isinstance(node, ast.If) and any(
                        isinstance(sub, ast.Constant) and sub.value == "darwin"
                        for sub in ast.walk(node.test)
                    ):
                        if any(
                            isinstance(sub, ast.Attribute) and sub.attr == "copytree"
                            for sub in ast.walk(ast.Module(body=node.body, type_ignores=[]))
                        ):
                            has_darwin_gui_tree = True
                if not has_darwin_gui_tree:
                    violations.append(f"{rel_label}: stage_app_code() must copy full gui/ tree on darwin")

            has_gui_server_rel = any(
                isinstance(n, ast.Constant) and n.value == "app/gui/server.py"
                for n in ast.walk(tree)
            )
            if not has_gui_server_rel:
                violations.append(f"{rel_label}: must reference 'app/gui/server.py' for darwin bsgui_relpath")

            calls_verify = False
            for fname in ("stage_all", "main"):
                fn = funcs.get(fname)
                if fn is None:
                    continue
                for sub in ast.walk(fn):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "verify_staged_runtime":
                        calls_verify = True
            if not calls_verify:
                violations.append(f"{rel_label}: stage_all()/main() must call verify_staged_runtime()")
            return violations

        # Self-checks so Guard 42 can never silently go blind
        bad_stage = (
            "def stage_standalone_python(a, b):\n"
            "    shutil.copytree(a, b, symlinks=True)\n"
            "def stage_app_code(d):\n"
            "    pass\n"
            "def stage_all():\n"
            "    pass\n"
        )
        bad_hits = _audit_stage_script(bad_stage, "<self-test>")
        self.assertGreaterEqual(len(bad_hits), 3)

        stage_path = os.path.join(REPO_ROOT, "scripts", "stage_python_runtime.py")
        with open(stage_path, "r", encoding="utf-8") as fh:
            hits = _audit_stage_script(fh.read(), "scripts/stage_python_runtime.py")
        self.assertEqual(
            hits,
            [],
            "Staged Python runtime & packaging completeness guard failed:\n" + "\n".join(hits),
        )

    # ==================== GUARD 43: OS PACKAGING & PRIVACY MANIFEST GUARD ====================

    def test_guard43_os_packaging_and_privacy_manifest(self):
        """Guard 43: Verify macOS Info.plist privacy keys, Windows NSIS preinstall/preuninstall hooks
        with qualified executable paths only, and release.yml heredoc $GITHUB_ENV + contents: read."""
        import plistlib

        # 43a. macOS Info.plist privacy usage descriptions
        plist_path = os.path.join(REPO_ROOT, "desktop", "src-tauri", "Info.plist")
        with open(plist_path, "rb") as fh:
            plist_data = plistlib.load(fh)
        for key in ("NSLocalNetworkUsageDescription", "NSAppleEventsUsageDescription"):
            val = plist_data.get(key)
            self.assertIsInstance(val, str, f"Info.plist missing string key {key}")
            self.assertTrue(val.strip(), f"Info.plist key {key} must be non-empty")

        # 43b. Windows NSIS hooks.nsh macros & qualified executable invocations
        def _strip_nsis_comment(raw_line):
            """Strip NSIS `;` comments only outside quoted strings (respecting NSIS `$\\'` / `$\\"` escapes)."""
            quote = None
            i = 0
            n = len(raw_line)
            while i < n:
                ch = raw_line[i]
                if quote is not None:
                    if ch == "$" and i + 2 < n and raw_line[i + 1] == "\\" and raw_line[i + 2] in ("'", '"', "`"):
                        i += 3
                        continue
                    if ch == quote:
                        quote = None
                else:
                    if ch in ("'", '"', "`"):
                        quote = ch
                    elif ch == ";":
                        return raw_line[:i]
                i += 1
            return raw_line

        def _audit_nsis_hooks(src_text):
            violations = []
            for macro in ("NSIS_HOOK_PREINSTALL", "NSIS_HOOK_PREUNINSTALL"):
                if not re.search(rf"(?m)^\s*!macro\s+{macro}\b", src_text):
                    violations.append(f"hooks.nsh missing !macro {macro}")
            exec_line_re = re.compile(r"^\s*(?:nsExec::Exec\w*|Exec(?:Wait|Shell|ShellWait)?)\b", re.I)
            unescaped_ps_var_re = re.compile(r"(?<!\$)\$(?:root|_|p|py|env|procs|pids|id|deadline|alive)\b")
            for lineno, line in enumerate(src_text.splitlines(), 1):
                code = _strip_nsis_comment(line)
                if not exec_line_re.search(code):
                    continue
                if re.search(r"(?i)(?<![\\$])\bcmd\.exe\b", code):
                    violations.append(f"hooks.nsh:{lineno}: unqualified cmd.exe invocation")
                if re.search(r"(?i)(?<![\\$])\bwinget(?:\.exe)?\b", code):
                    violations.append(f"hooks.nsh:{lineno}: unqualified winget invocation")
                if "nsExec::" in code:
                    if "''" in code:
                        violations.append(
                            f"hooks.nsh:{lineno}: doubled single-quote '' inside nsExec:: line (use NSIS $\\' escape)"
                        )
                    if unescaped_ps_var_re.search(code):
                        violations.append(
                            f"hooks.nsh:{lineno}: unescaped PowerShell $var inside nsExec:: line (use $$var)"
                        )
                    if "powershell.exe" in code.lower() and "$INSTDIR" in code:
                        violations.append(
                            f"hooks.nsh:{lineno}: raw $INSTDIR interpolated inside PowerShell source (pass via env var)"
                        )
            return violations

        # Self-checks for NSIS audit
        self.assertTrue(_audit_nsis_hooks("!macro NSIS_HOOK_PREINSTALL\n  nsExec::ExecToStack 'cmd.exe /C dir'\n!macroend\n"))
        self.assertTrue(_audit_nsis_hooks(
            "!macro NSIS_HOOK_PREINSTALL\n!macroend\n!macro NSIS_HOOK_PREUNINSTALL\n!macroend\n"
            "  nsExec::ExecToLog 'winget install Gyan.FFmpeg'\n"
        ))
        self.assertTrue(_audit_nsis_hooks(
            "!macro NSIS_HOOK_PREINSTALL\n!macroend\n!macro NSIS_HOOK_PREUNINSTALL\n!macroend\n"
            "  nsExec::ExecToStack '\"$SYSDIR\\powershell.exe\" -Command \"$$p = ''foo''\"'\n"
        ))
        self.assertTrue(_audit_nsis_hooks(
            "!macro NSIS_HOOK_PREINSTALL\n!macroend\n!macro NSIS_HOOK_PREUNINSTALL\n!macroend\n"
            "  nsExec::ExecToStack '\"$SYSDIR\\powershell.exe\" -Command \"$$root = 1; $_\"'\n"
        ))
        self.assertTrue(_audit_nsis_hooks(
            "!macro NSIS_HOOK_PREINSTALL\n!macroend\n!macro NSIS_HOOK_PREUNINSTALL\n!macroend\n"
            "  nsExec::ExecToStack '\"$SYSDIR\\powershell.exe\" -Command \"$$root = $INSTDIR\"'\n"
        ))

        hooks_path = os.path.join(REPO_ROOT, "desktop", "src-tauri", "nsis", "hooks.nsh")
        with open(hooks_path, "r", encoding="utf-8") as fh:
            nsis_hits = _audit_nsis_hooks(fh.read())
        self.assertEqual(nsis_hits, [], "NSIS hooks guard failed:\n" + "\n".join(nsis_hits))

        # 43c. .github/workflows/release.yml top-level contents: read and heredoc $GITHUB_ENV writes
        def _audit_release_workflow(src_text):
            violations = []
            # Top-level permissions block before `jobs:`
            top_section = src_text.split("\njobs:", 1)[0]
            if not re.search(r"(?m)^permissions:\s*\n(?:\s+#.*\n)*\s+contents:\s*read\b", top_section):
                violations.append("release.yml must declare top-level `permissions:\\n  contents: read`")

            lines = src_text.splitlines()
            gh_env_lines = [i for i, ln in enumerate(lines) if "GITHUB_ENV" in ln]
            if not gh_env_lines:
                violations.append("release.yml expected $GITHUB_ENV secret propagation block")
            for idx in gh_env_lines:
                window = "\n".join(lines[max(0, idx - 6): idx + 1])
                if "<<" not in window:
                    violations.append(
                        f"release.yml:{idx + 1}: write to $GITHUB_ENV must use heredoc syntax (`<<`)"
                    )
            if "Contents/Resources/python" in src_text:
                violations.append(
                    "release.yml must not hardcode Contents/Resources/python (Tauri bundles resources under Contents/Resources/resources/python)"
                )
            sign_pos = src_text.find("desktop/src-tauri/resources/python")
            tauri_build_pos = src_text.find("npx tauri build")
            if sign_pos < 0 or tauri_build_pos < 0 or sign_pos > tauri_build_pos:
                violations.append(
                    "release.yml must codesign staged Mach-O binaries in desktop/src-tauri/resources/python BEFORE `npx tauri build`"
                )
            return violations

        # Self-checks for release workflow audit
        self.assertTrue(_audit_release_workflow(
            "permissions:\n  contents: write\njobs:\n  b:\n    run: echo FOO=$BAR >> \"$GITHUB_ENV\"\n"
        ))
        self.assertTrue(_audit_release_workflow(
            "permissions:\n  contents: read\njobs:\n  b:\n    run: |\n      printf 'A<<EOF\\n' >> \"$GITHUB_ENV\"\n      npx tauri build\n      PY_ROOT=\"${APP}/Contents/Resources/python\"\n"
        ))

        rel_wf_path = os.path.join(REPO_ROOT, ".github", "workflows", "release.yml")
        with open(rel_wf_path, "r", encoding="utf-8") as fh:
            wf_hits = _audit_release_workflow(fh.read())
        self.assertEqual(wf_hits, [], "release.yml security guard failed:\n" + "\n".join(wf_hits))

    # ==================== GUARD 44: PRINT DIALOG STRICT_CUSTOM & SHARED SELECTOR SSOT ====================

    def test_guard44_print_dialog_strict_custom_and_shared_selector_ssot(self):
        """Guard 44: AST-verify every printer_names_match(...) call in gui/printjob.py, gui/bambu_connect.py,
        and gui/cloud.py passes literal strict_custom=True; _read_send_dialog_printer_info never uses
        _PRINTER_MODEL_RE; and gui/printjob.py:send calls device._pick_printer_row and
        cloud.is_printer_explicitly_offline."""

        def _audit_strict_custom_calls(src_text, filename):
            tree = ast.parse(src_text, filename=filename)
            violations = []
            call_count = 0
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                is_match_call = (
                    (isinstance(node.func, ast.Name) and node.func.id == "printer_names_match")
                    or (isinstance(node.func, ast.Attribute) and node.func.attr == "printer_names_match")
                )
                if not is_match_call:
                    continue
                call_count += 1
                sc_kw = next((kw for kw in node.keywords if kw.arg == "strict_custom"), None)
                if sc_kw is None or not (isinstance(sc_kw.value, ast.Constant) and sc_kw.value.value is True):
                    violations.append(
                        f"{filename}:{node.lineno}: printer_names_match() must pass literal strict_custom=True"
                    )
            if call_count < 1:
                violations.append(f"{filename}: expected at least one printer_names_match(...) call")
            return violations

        def _audit_printjob_selector_ssot(src_text, filename="gui/printjob.py"):
            tree = ast.parse(src_text, filename=filename)
            funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
            violations = []

            read_info_fn = funcs.get("_read_send_dialog_printer_info")
            if read_info_fn is None:
                violations.append(f"{filename}: missing _read_send_dialog_printer_info()")
            else:
                for node in ast.walk(read_info_fn):
                    if (
                        (isinstance(node, ast.Name) and node.id in ("_PRINTER_MODEL_RE", "PRINTER_MODEL_RE"))
                        or (isinstance(node, ast.Attribute) and node.attr in ("_PRINTER_MODEL_RE", "PRINTER_MODEL_RE"))
                    ):
                        violations.append(
                            f"{filename}:{node.lineno}: _read_send_dialog_printer_info must not reference _PRINTER_MODEL_RE"
                        )

            send_fn = funcs.get("send")
            if send_fn is None:
                violations.append(f"{filename}: missing send()")
            else:
                has_pick_row = False
                has_offline_chk = False
                for node in ast.walk(send_fn):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                        if node.func.value.id in ("printer_picker", "device") and node.func.attr == "_pick_printer_row":
                            has_pick_row = True
                        elif node.func.value.id == "cloud" and node.func.attr == "is_printer_explicitly_offline":
                            has_offline_chk = True
                if not has_pick_row:
                    violations.append(f"{filename}: send() must call printer_picker._pick_printer_row(...)")
                if not has_offline_chk:
                    violations.append(f"{filename}: send() must call cloud.is_printer_explicitly_offline(...)")
            return violations

        # Negative self-checks so Guard 44 can never silently go blind
        self.assertTrue(_audit_strict_custom_calls("device.printer_names_match(a, b)\n", "<self-test-missing>"))
        self.assertTrue(_audit_strict_custom_calls("device.printer_names_match(a, b, strict_custom=False)\n", "<self-test-false>"))
        self.assertTrue(_audit_strict_custom_calls("device.printer_names_match(a, b, strict_custom=flag)\n", "<self-test-nonlit>"))
        self.assertEqual(_audit_strict_custom_calls("device.printer_names_match(a, b, strict_custom=True)\n", "<self-test-ok>"), [])
        self.assertTrue(
            _audit_printjob_selector_ssot(
                "def _read_send_dialog_printer_info(im, words, cat):\n"
                "    return _PRINTER_MODEL_RE.search('P3C'), None\n"
                "def send():\n"
                "    device._pick_printer_row([], 'P3C')\n"
                "    cloud.is_printer_explicitly_offline('P3C')\n",
                "<self-test-regex>",
            )
        )
        self.assertEqual(
            len(
                _audit_printjob_selector_ssot(
                    "def _read_send_dialog_printer_info(im, words, cat):\n"
                    "    return 'Workshop P3C', None\n"
                    "def send():\n"
                    "    pass\n",
                    "<self-test-missing-calls>",
                )
            ),
            2,
        )

        for rel in ("gui/printjob.py", "gui/bambu_connect.py", "gui/cloud.py"):
            fp = os.path.join(REPO_ROOT, rel)
            with open(fp, "r", encoding="utf-8") as fh:
                src = fh.read()
            hits = _audit_strict_custom_calls(src, rel)
            self.assertEqual(hits, [], f"Guard 44 strict_custom=True check failed for {rel}:\n" + "\n".join(hits))
            if rel == "gui/printjob.py":
                pj_hits = _audit_printjob_selector_ssot(src, rel)
                self.assertEqual(pj_hits, [], "Guard 44 printjob selector SSOT failed:\n" + "\n".join(pj_hits))

    # ==================== GUARD 45: STUDIO ISOLATION, SIM-STUDIO & PRINTERS CONFIG SSOT ====================

    def test_guard45_studio_isolation_sim_studio_and_printers_config_ssot(self):
        """Guard 45:
        - Every function in gui/bsapp.py containing a '/usr/bin/open' string literal must call _studio_isolation_pins(...).
        - bin/sim-studio passes '--no-ssdp' in single-printer mode, calls acquire_clone_lock(), and never
          constructs STUDIO_APP / 'Contents' / 'MacOS' / 'BambuStudio' inside main().
        - gui/cloud.py and bin/daily-selftest call printers_config_path() from platform_paths
          (no raw BAMBUILD_HOME-only printers.json resolver)."""

        def _docstring_const_ids(tree):
            ids = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if (
                        node.body
                        and isinstance(node.body[0], ast.Expr)
                        and isinstance(node.body[0].value, ast.Constant)
                        and isinstance(node.body[0].value.value, str)
                    ):
                        ids.add(id(node.body[0].value))
            return ids

        def _audit_bsapp_open_isolation(src_text, filename="gui/bsapp.py"):
            tree = ast.parse(src_text, filename=filename)
            doc_ids = _docstring_const_ids(tree)
            violations = []
            checked_fns = 0

            def _is_pins_call(expr):
                return isinstance(expr, ast.Call) and (
                    (isinstance(expr.func, ast.Name) and expr.func.id == "_studio_isolation_pins")
                    or (isinstance(expr.func, ast.Attribute) and expr.func.attr == "_studio_isolation_pins")
                )

            def _target_names(tgt):
                if isinstance(tgt, ast.Name):
                    return {tgt.id}
                if isinstance(tgt, (ast.Tuple, ast.List)):
                    names = set()
                    for elt in tgt.elts:
                        names.update(_target_names(elt))
                    return names
                if isinstance(tgt, ast.Starred):
                    return _target_names(tgt.value)
                return set()

            def _expr_uses_any(expr, names):
                if not names or expr is None:
                    return False
                return any(isinstance(sub, ast.Name) and sub.id in names for sub in ast.walk(expr))

            def _has_open_literal(expr):
                if expr is None:
                    return False
                return any(
                    isinstance(sub, ast.Constant)
                    and isinstance(sub.value, str)
                    and id(sub) not in doc_ids
                    and "/usr/bin/open" in sub.value
                    for sub in ast.walk(expr)
                )

            def _always_exits(stmts):
                for s in stmts:
                    if isinstance(s, (ast.Return, ast.Raise)):
                        return True
                    if isinstance(s, ast.If) and s.orelse and _always_exits(s.body) and _always_exits(s.orelse):
                        return True
                return False

            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not _has_open_literal(node):
                    continue
                checked_fns += 1

                # Collect variables bound from _studio_isolation_pins(...) and derived pin flags
                pin_vars = set()
                assigns = []
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assign):
                        if _is_pins_call(sub.value):
                            for tgt in sub.targets:
                                pin_vars.update(_target_names(tgt))
                        else:
                            assigns.append((sub.targets, sub.value))
                    elif isinstance(sub, ast.AnnAssign) and sub.value is not None:
                        if _is_pins_call(sub.value):
                            pin_vars.update(_target_names(sub.target))
                        else:
                            assigns.append(([sub.target], sub.value))

                changed = True
                while changed:
                    changed = False
                    for targets, val in assigns:
                        if _expr_uses_any(val, pin_vars):
                            for tgt in targets:
                                new_names = _target_names(tgt) - pin_vars
                                if new_names:
                                    pin_vars.update(new_names)
                                    changed = True

                if not pin_vars:
                    violations.append(
                        f"{filename}:{node.lineno}: {node.name}() references '/usr/bin/open' without binding _studio_isolation_pins(...)"
                    )
                    continue

                def _walk_block(stmts, gated):
                    block_gated = gated
                    for s in stmts:
                        if isinstance(s, ast.If):
                            if _has_open_literal(s.test) and not block_gated:
                                violations.append(
                                    f"{filename}:{s.lineno}: {node.name}() reaches '/usr/bin/open' without an isolation pin guard"
                                )
                            checks_pins = _expr_uses_any(s.test, pin_vars)
                            _walk_block(s.body, block_gated or checks_pins)
                            _walk_block(s.orelse, block_gated or checks_pins)
                            if checks_pins and (_always_exits(s.body) or _always_exits(s.orelse)):
                                block_gated = True
                        elif isinstance(s, ast.Try):
                            _walk_block(s.body, block_gated)
                            for h in s.handlers:
                                _walk_block(h.body, block_gated)
                            _walk_block(s.orelse, block_gated)
                            _walk_block(s.finalbody, block_gated)
                        elif isinstance(s, (ast.With, ast.AsyncWith)):
                            for item in s.items:
                                if _has_open_literal(item.context_expr) and not block_gated:
                                    violations.append(
                                        f"{filename}:{s.lineno}: {node.name}() reaches '/usr/bin/open' without an isolation pin guard"
                                    )
                            _walk_block(s.body, block_gated)
                        elif isinstance(s, (ast.For, ast.AsyncFor, ast.While)):
                            _walk_block(s.body, block_gated)
                            _walk_block(s.orelse, block_gated)
                        elif _has_open_literal(s) and not block_gated:
                            violations.append(
                                f"{filename}:{s.lineno}: {node.name}() reaches '/usr/bin/open' without an isolation pin guard"
                            )

                _walk_block(node.body, gated=False)

            if checked_fns < 1:
                violations.append(f"{filename}: expected >= 1 function containing '/usr/bin/open'")
            return violations

        def _flatten_div_chain(node):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                return _flatten_div_chain(node.left) + _flatten_div_chain(node.right)
            if isinstance(node, ast.Name):
                return [("name", node.id)]
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                return [("str", node.value)]
            return [("other", None)]

        def _audit_sim_studio(src_text, filename="bin/sim-studio"):
            tree = ast.parse(src_text, filename=filename)
            funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
            violations = []

            main_fn = funcs.get("main")
            if main_fn is None:
                return [f"{filename}: missing main()"]

            # 1. Single-printer mode passes "--no-ssdp"
            builder_fn = funcs.get("_build_single_printer_cmd")
            main_calls_builder = any(
                isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "_build_single_printer_cmd"
                for sub in ast.walk(main_fn)
            )
            builder_has_no_ssdp = builder_fn is not None and any(
                isinstance(sub, ast.Constant) and sub.value == "--no-ssdp"
                for sub in ast.walk(builder_fn)
            )
            main_has_no_ssdp = any(
                isinstance(sub, ast.Constant) and sub.value == "--no-ssdp"
                for sub in ast.walk(main_fn)
            )
            if not ((main_calls_builder and builder_has_no_ssdp) or main_has_no_ssdp):
                violations.append(f"{filename}: single-printer mode must pass '--no-ssdp'")

            # 2. main() calls acquire_clone_lock()
            calls_lock = any(
                isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id == "acquire_clone_lock"
                for sub in ast.walk(main_fn)
            )
            if not calls_lock:
                violations.append(f"{filename}: main() must call acquire_clone_lock()")

            # 3. main() must NEVER construct STUDIO_APP / "Contents" / "MacOS" / "BambuStudio"
            forbidden_chain = [
                ("name", "STUDIO_APP"),
                ("str", "Contents"),
                ("str", "MacOS"),
                ("str", "BambuStudio"),
            ]
            for sub in ast.walk(main_fn):
                if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.Div):
                    if _flatten_div_chain(sub) == forbidden_chain:
                        violations.append(
                            f"{filename}:{sub.lineno}: main() must not construct STUDIO_APP / 'Contents' / 'MacOS' / 'BambuStudio'"
                        )
            return violations

        def _audit_printers_config_ssot(src_text, filename):
            tree = ast.parse(src_text, filename=filename)
            doc_ids = _docstring_const_ids(tree)
            violations = []

            imports_platform_paths = False
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    names = {a.name for a in node.names}
                    if mod == "bambu_core" and "platform_paths" in names:
                        imports_platform_paths = True
                    elif mod == "bambu_core.platform_paths" and "printers_config_path" in names:
                        imports_platform_paths = True
                elif isinstance(node, ast.Import):
                    if any(a.name == "bambu_core.platform_paths" for a in node.names):
                        imports_platform_paths = True

            calls_printers_cfg = any(
                isinstance(sub, ast.Call)
                and (
                    (isinstance(sub.func, ast.Name) and sub.func.id == "printers_config_path")
                    or (isinstance(sub.func, ast.Attribute) and sub.func.attr == "printers_config_path")
                )
                for sub in ast.walk(tree)
            )
            if not imports_platform_paths or not calls_printers_cfg:
                violations.append(f"{filename}: must import platform_paths and call printers_config_path()")

            for sub in ast.walk(tree):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and id(sub) not in doc_ids:
                    if sub.value == "BAMBUILD_HOME" or "printers.json" in sub.value:
                        violations.append(
                            f"{filename}:{sub.lineno}: forbidden raw printers.json / BAMBUILD_HOME resolver literal {sub.value!r}"
                        )
            return violations

        # Negative self-checks so Guard 45 can never silently go blind
        self.assertTrue(
            _audit_bsapp_open_isolation(
                "def launch(app):\n    subprocess.run(['/usr/bin/open', '-a', app])\n",
                "<self-test-bsapp>",
            )
        )
        # Unused _studio_isolation_pins(app) statement MUST fail (not merely presence of call!)
        self.assertTrue(
            _audit_bsapp_open_isolation(
                "def launch(app):\n    _studio_isolation_pins(app)\n    subprocess.run(['/usr/bin/open', '-a', app])\n",
                "<self-test-bsapp-unused-pins>",
            )
        )
        # Bound pins without conditional guard MUST fail
        self.assertTrue(
            _audit_bsapp_open_isolation(
                "def launch(app):\n    pinned_pid, datadir = _studio_isolation_pins(app)\n    subprocess.run(['/usr/bin/open', '-a', app])\n",
                "<self-test-bsapp-unguarded-pins>",
            )
        )
        # Non-exiting if guard before unconditional /usr/bin/open MUST fail
        self.assertTrue(
            _audit_bsapp_open_isolation(
                "def launch(app):\n    pinned_pid, datadir = _studio_isolation_pins(app)\n"
                "    if pinned_pid is not None:\n        pass\n"
                "    subprocess.run(['/usr/bin/open', '-a', app])\n",
                "<self-test-bsapp-non-exiting-if>",
            )
        )
        # Properly gated inside conditional check on pins MUST pass
        self.assertEqual(
            _audit_bsapp_open_isolation(
                "def launch(app):\n    pinned_pid, datadir = _studio_isolation_pins(app)\n"
                "    if pinned_pid is None and datadir is None:\n"
                "        subprocess.run(['/usr/bin/open', '-a', app])\n",
                "<self-test-bsapp-ok-branch>",
            ),
            [],
        )
        # Properly gated by early-return guard on pins MUST pass
        self.assertEqual(
            _audit_bsapp_open_isolation(
                "def launch(app):\n    pinned_pid, datadir = _studio_isolation_pins(app)\n"
                "    if pinned_pid is not None or datadir is not None:\n"
                "        return None\n"
                "    subprocess.run(['/usr/bin/open', '-a', app])\n",
                "<self-test-bsapp-ok-early-return>",
            ),
            [],
        )
        self.assertTrue(
            _audit_sim_studio(
                "def _build_single_printer_cmd(a, serial):\n    return ['python', 'vp.py']\n"
                "def main():\n    _build_single_printer_cmd(a, s)\n    acquire_clone_lock()\n",
                "<self-test-no-ssdp>",
            )
        )
        self.assertTrue(
            _audit_sim_studio(
                "def _build_single_printer_cmd(a, serial):\n    return ['python', 'vp.py', '--no-ssdp']\n"
                "def main():\n    _build_single_printer_cmd(a, s)\n",
                "<self-test-no-lock>",
            )
        )
        self.assertTrue(
            _audit_sim_studio(
                "def _build_single_printer_cmd(a, serial):\n    return ['python', 'vp.py', '--no-ssdp']\n"
                "def main():\n    _build_single_printer_cmd(a, s)\n    acquire_clone_lock()\n"
                "    p = STUDIO_APP / 'Contents' / 'MacOS' / 'BambuStudio'\n",
                "<self-test-stock-bin>",
            )
        )
        self.assertTrue(
            _audit_printers_config_ssot(
                "def _cfg():\n    return os.path.join(os.environ.get('BAMBUILD_HOME', '~/.bambuild'), 'printers.json')\n",
                "<self-test-raw-printers>",
            )
        )

        bsapp_path = os.path.join(REPO_ROOT, "gui", "bsapp.py")
        with open(bsapp_path, "r", encoding="utf-8") as fh:
            self.assertEqual(_audit_bsapp_open_isolation(fh.read(), "gui/bsapp.py"), [])

        sim_studio_path = os.path.join(REPO_ROOT, "bin", "sim-studio")
        with open(sim_studio_path, "r", encoding="utf-8") as fh:
            self.assertEqual(_audit_sim_studio(fh.read(), "bin/sim-studio"), [])

        for rel in ("gui/cloud.py", "bin/daily-selftest"):
            fp = os.path.join(REPO_ROOT, rel)
            with open(fp, "r", encoding="utf-8") as fh:
                hits = _audit_printers_config_ssot(fh.read(), rel)
            self.assertEqual(hits, [], f"Guard 45 printers_config_path SSOT failed for {rel}:\n" + "\n".join(hits))

    # ==================== GUARD 46: CLEAN-HOME TEST ISOLATION & UNIQUE GUARD NUMBERS ====================

    def test_guard46_clean_home_test_isolation_and_unique_guard_numbers(self):
        """Guard 46:
        - Parse tests/test_arch_guards.py and assert NO duplicate test_guard<N>_ numbers exist.
        - AST-verify tests/test_ocr_ui.py has zero mock.patch.object(bambu_connect.cloud, 'read', ...)
          or mock.patch.object(printjob.cloud, 'read', ...) calls (preventing clean-HOME CI leaks)."""

        def _audit_unique_guard_numbers(src_text, filename="tests/test_arch_guards.py"):
            tree = ast.parse(src_text, filename=filename)
            guard_re = re.compile(r"^test_guard(\d+)([a-z]?)_")
            seen_exact = {}
            by_num = {}
            violations = []

            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                m = guard_re.match(node.name)
                if not m:
                    continue
                num_str, suffix = m.group(1), m.group(2)
                key = f"{num_str}{suffix}"
                if key in seen_exact:
                    violations.append(
                        f"{filename}:{node.lineno}: duplicate guard identifier test_guard{key}_ "
                        f"({node.name} collides with {seen_exact[key]})"
                    )
                else:
                    seen_exact[key] = f"{node.name}@L{node.lineno}"
                by_num.setdefault(num_str, []).append((suffix, node.name, node.lineno))

            for num_str, items in sorted(by_num.items(), key=lambda kv: int(kv[0])):
                suffixes = {s for s, _, _ in items}
                if "" in suffixes and len(suffixes) > 1:
                    names = ", ".join(f"{n}@L{ln}" for _, n, ln in items)
                    violations.append(
                        f"{filename}: guard {num_str} mixes bare and suffixed methods ({names})"
                    )
            return violations, len(seen_exact)

        def _is_forbidden_cloud_target(expr):
            if isinstance(expr, ast.Attribute) and expr.attr == "cloud":
                base = expr.value
                if isinstance(base, ast.Name) and base.id in ("bambu_connect", "printjob"):
                    return f"{base.id}.cloud"
                if isinstance(base, ast.Attribute) and base.attr in ("bambu_connect", "printjob"):
                    return f"{base.attr}.cloud"
            return None

        def _audit_no_raw_cloud_read_patches(src_text, filename="tests/test_ocr_ui.py"):
            tree = ast.parse(src_text, filename=filename)
            violations = []
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                # Check mock.patch.object(bambu_connect.cloud | printjob.cloud, "read" | "wait", ...)
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "object"
                    and (
                        (isinstance(node.func.value, ast.Name) and node.func.value.id == "patch")
                        or (isinstance(node.func.value, ast.Attribute) and node.func.value.attr == "patch")
                    )
                ):
                    target = node.args[0] if len(node.args) >= 1 else next(
                        (kw.value for kw in node.keywords if kw.arg == "target"), None
                    )
                    attr_expr = node.args[1] if len(node.args) >= 2 else next(
                        (kw.value for kw in node.keywords if kw.arg == "attribute"), None
                    )
                    tgt_label = _is_forbidden_cloud_target(target)
                    if (
                        tgt_label
                        and isinstance(attr_expr, ast.Constant)
                        and attr_expr.value in ("read", "wait")
                    ):
                        violations.append(
                            f"{filename}:{node.lineno}: forbidden patch.object({tgt_label}, {attr_expr.value!r}) "
                            f"(patch 'read_for_printer' / 'wait_for_printer' instead)"
                        )
                # Also catch string-target mock.patch("...bambu_connect.cloud.read" | "...printjob.cloud.read")
                elif (
                    (isinstance(node.func, ast.Name) and node.func.id == "patch")
                    or (isinstance(node.func, ast.Attribute) and node.func.attr == "patch")
                ):
                    target = node.args[0] if len(node.args) >= 1 else next(
                        (kw.value for kw in node.keywords if kw.arg == "target"), None
                    )
                    if isinstance(target, ast.Constant) and isinstance(target.value, str):
                        if re.search(r"\b(?:bambu_connect|printjob)\.cloud\.(?:read|wait)\b", target.value):
                            violations.append(
                                f"{filename}:{node.lineno}: forbidden string patch({target.value!r})"
                            )
            return violations

        # Negative self-checks so Guard 46 can never silently go blind
        dup_hits, _ = _audit_unique_guard_numbers(
            "class T:\n    def test_guard35_one(self): pass\n    def test_guard35_two(self): pass\n",
            "<self-test-dup>",
        )
        self.assertTrue(dup_hits, "Guard 46 must detect duplicate test_guard35_ numbers")

        mix_hits, _ = _audit_unique_guard_numbers(
            "class T:\n    def test_guard35_one(self): pass\n    def test_guard35a_two(self): pass\n",
            "<self-test-mix>",
        )
        self.assertTrue(mix_hits, "Guard 46 must detect bare + suffixed guard number collisions")

        self.assertTrue(
            _audit_no_raw_cloud_read_patches(
                "with mock.patch.object(bambu_connect.cloud, 'read', return_value=None): pass\n",
                "<self-test-bc>",
            )
        )
        self.assertTrue(
            _audit_no_raw_cloud_read_patches(
                "with mock.patch.object(printjob.cloud, 'read', return_value=None): pass\n",
                "<self-test-pj>",
            )
        )
        self.assertEqual(
            _audit_no_raw_cloud_read_patches(
                "with mock.patch.object(bambu_connect.cloud, 'read_for_printer', return_value=None): pass\n"
                "with mock.patch.object(printjob.cloud, 'read_for_printer', return_value=None): pass\n",
                "<self-test-ok>",
            ),
            [],
        )

        # 46a. Verify zero duplicate guard numbers across tests/test_arch_guards.py
        guards_path = os.path.join(REPO_ROOT, "tests", "test_arch_guards.py")
        with open(guards_path, "r", encoding="utf-8") as fh:
            guard_hits, guard_count = _audit_unique_guard_numbers(fh.read(), "tests/test_arch_guards.py")
        self.assertGreaterEqual(guard_count, 45, "Expected >= 45 numbered guard methods in tests/test_arch_guards.py")
        self.assertEqual(guard_hits, [], "Duplicate guard numbers detected:\n" + "\n".join(guard_hits))

        # 46b. Verify tests/test_ocr_ui.py never patches raw bambu_connect.cloud.read or printjob.cloud.read
        ocr_ui_test_path = os.path.join(REPO_ROOT, "tests", "test_ocr_ui.py")
        with open(ocr_ui_test_path, "r", encoding="utf-8") as fh:
            patch_hits = _audit_no_raw_cloud_read_patches(fh.read(), "tests/test_ocr_ui.py")
        self.assertEqual(patch_hits, [], "Forbidden raw cloud.read patch in tests/test_ocr_ui.py:\n" + "\n".join(patch_hits))

    # ==================== GUARD 47: i18n SSOT — NO HARDCODED LOCALIZED UI WORDS OUTSIDE gui/i18n.py ====================

    def test_guard47_no_hardcoded_locale_translations_outside_i18n(self):
        """Guard 47: Every gui/*.py module outside gui/i18n.py must derive localized UI labels,
        badges, status suffixes, and error patterns from gui/i18n.py instead of hardcoding
        non-English translation words or multi-language regexes."""
        multi_lang_status_re = re.compile(
            r"\b(?:leerlauf|inactif|inactivo|inattivo|hors\s+ligne|fuera\s+de\s+l[ií]nea|"
            r"drucken|impression|imprimiendo|fehler|fehlgeschlagen|erreur|besch[äa]ftigt)\b",
            re.I,
        )
        hardcoded_upload_err_re = re.compile(r"fail\\w\*\|error\|timed\?", re.I)

        def _docstring_const_ids(tree):
            ids = set()
            for node in ast.walk(tree):
                if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if (
                        node.body
                        and isinstance(node.body[0], ast.Expr)
                        and isinstance(node.body[0].value, ast.Constant)
                        and isinstance(node.body[0].value.value, str)
                    ):
                        ids.add(id(node.body[0].value))
            return ids

        def _audit_no_hardcoded_i18n(src_text, filename):
            tree = ast.parse(src_text, filename=filename)
            doc_ids = _docstring_const_ids(tree)
            violations = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
                    val = node.value
                    # Single-char OCR homoglyph maps (e.g. Cyrillic 'А' -> 'A') are allowed; 2+ non-ASCII letters
                    # outside gui/i18n.py indicate a hardcoded localized word or translation list.
                    non_ascii_letters = [ch for ch in val if ord(ch) > 127 and ch.isalpha()]
                    if len(non_ascii_letters) >= 2:
                        violations.append(
                            f"{filename}:{node.lineno}: hardcoded non-English string {val[:60]!r} — move into gui/i18n.py"
                        )
                    elif multi_lang_status_re.search(val):
                        violations.append(
                            f"{filename}:{node.lineno}: hardcoded foreign UI word {val[:60]!r} — use gui/i18n.py"
                        )
                    elif hardcoded_upload_err_re.search(val):
                        violations.append(
                            f"{filename}:{node.lineno}: hardcoded upload error regex {val[:60]!r} — use gui/i18n.upload_error_re()"
                        )
            return violations

        # Negative self-checks so Guard 47 can never silently go blind
        self.assertTrue(_audit_no_hardcoded_i18n('BAD = r"(?:空闲|离线)"\n', "<self-test-cjk>"))
        self.assertTrue(_audit_no_hardcoded_i18n('BAD = r"(?:leerlauf|inactif|inactivo)"\n', "<self-test-eu>"))
        self.assertTrue(_audit_no_hardcoded_i18n('BAD = "局域网"\n', "<self-test-lan>"))
        # Positive self-checks: docstrings, UI symbols, and 1-char homoglyphs are allowed
        self.assertEqual(
            _audit_no_hardcoded_i18n(
                'def f():\n    """Docstring mentioning 空闲 and Fuera de línea."""\n'
                '    HOMOGLYPHS = {"А": "A", "Ο": "O"}\n    CHEVRONS = "v∨>▾▼"\n    return i18n.status_and_lan_suffix_re()\n',
                "<self-test-ok>",
            ),
            [],
        )

        gui_dir = os.path.join(REPO_ROOT, "gui")
        all_hits = []
        for fn in sorted(os.listdir(gui_dir)):
            if not fn.endswith(".py") or fn == "i18n.py":
                continue
            fp = os.path.join(gui_dir, fn)
            with open(fp, "r", encoding="utf-8") as fh:
                all_hits.extend(_audit_no_hardcoded_i18n(fh.read(), f"gui/{fn}"))
        self.assertEqual(
            all_hits,
            [],
            "Hardcoded non-English UI translations found outside gui/i18n.py:\n" + "\n".join(all_hits),
        )

    # ==================== GUARD 48: CALIBRATION SCHEMA SSOT & NO JS CLAMP CLOBBER ====================

    def test_guard48_calibration_schema_ssot_and_no_frontend_clobber(self):
        """Guard 48: CALIBRATION_OPTION_SPECS must be defined ONLY in bambu_core/printer_specs.py,
        and frontend JS must be schema-driven without hardcoded calibration capability switches or
        destructive opts.calib.* = false/'off' mutations that bleed across printers."""
        scan_roots = ("bambu_core", "workspace", "gui", "cloud", "gcode_inspect")
        spec_defs = []
        for root_name in scan_roots:
            root_dir = os.path.join(REPO_ROOT, root_name)
            if not os.path.isdir(root_dir):
                continue
            for dirpath, dirnames, filenames in os.walk(root_dir):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                for fn in sorted(filenames):
                    if not fn.endswith(".py"):
                        continue
                    fpath = os.path.join(dirpath, fn)
                    rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
                    with open(fpath, "r", encoding="utf-8") as fh:
                        src = fh.read()
                    tree = ast.parse(src, filename=rel)
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Assign):
                            for tgt in node.targets:
                                if isinstance(tgt, ast.Name) and tgt.id == "CALIBRATION_OPTION_SPECS":
                                    spec_defs.append(rel)
        self.assertEqual(
            spec_defs,
            ["bambu_core/printer_specs.py"],
            f"CALIBRATION_OPTION_SPECS must be defined ONLY in bambu_core/printer_specs.py, found: {spec_defs}",
        )

        # Frontend JS must NEVER hardcode per-capability calibration branches, duplicate schema descriptors,
        # or destructively clobber opts.calib
        forbidden_cap_re = re.compile(
            r"\bcaps\.(?:bed_leveling_mode|flow_calibration|auto_flow_calibration|nozzle_offset_calibration|"
            r"first_layer_inspect|high_tempbed_calibration|multi_diameter_calibration|"
            r"build_plate_marker_detect|motor_noise_cali)\b"
        )
        forbidden_clobber_re = re.compile(
            r"\bopts\.calib\.[A-Za-z0-9_]+\s*=\s*(?:false|['\"]off['\"])"
        )
        forbidden_schema_re = re.compile(
            r"\bDEFAULT_CALIBRATION_SCHEMA\b|key\s*:\s*['\"]bed_leveling['\"]"
        )

        def _audit_js(src_text, rel_label):
            clean = _strip_js_comments(src_text)
            hits = []
            for m in forbidden_cap_re.finditer(clean):
                hits.append(f"{rel_label}: hardcoded calibration capability check {m.group(0)!r} (use calib_schema)")
            for m in forbidden_clobber_re.finditer(clean):
                hits.append(f"{rel_label}: destructive calibration clobber {m.group(0)!r} (use per-printer calib store)")
            for m in forbidden_schema_re.finditer(clean):
                hits.append(f"{rel_label}: hardcoded calibration schema descriptor {m.group(0)!r} (use server calib_schema)")
            return hits

        # Negative self-checks so Guard 48 can never silently go blind
        self.assertTrue(_audit_js("if (!caps.nozzle_offset_calibration) opts.calib.nozzle_offset_calibration = false;", "<self-test>"))
        self.assertTrue(_audit_js("if (caps.flow_calibration) render();", "<self-test>"))
        self.assertTrue(_audit_js("const DEFAULT_CALIBRATION_SCHEMA = [{ key: 'bed_leveling' }];", "<self-test>"))
        self.assertEqual(_audit_js("calibrationSummaryLabel(opts.calib, calibSchema);", "<self-test-ok>"), [])

        js_violations = []
        for fpath in _iter_non_vendor_js():
            rel = os.path.relpath(fpath, REPO_ROOT).replace(os.sep, "/")
            with open(fpath, "r", encoding="utf-8") as fh:
                js_violations.extend(_audit_js(fh.read(), rel))
        self.assertEqual(
            js_violations,
            [],
            "Frontend JS must drive calibration options from server calib_schema without destructive clamping:\n"
            + "\n".join(js_violations),
        )

    # ==================== GUARD 49: MODEL-AGNOSTIC BSGUI DEVICE GEOMETRY & PRINTER_MODEL SLICE ====================

    def test_guard49_bsgui_device_panel_boundary_and_printer_model_slice(self):
        """Guard 49: Device.geom() must clamp progress-bar scanning strictly left of Control
        header (never raw `int(lx) - 60` which overshoots into P3C/Vortek Filament), Device.read()
        must use i18n.preparing_status_re(), and printjob.send() must pass printer_model to
        slicer.slice_file()."""
        with open(os.path.join(REPO_ROOT, "gui", "device.py"), "r", encoding="utf-8") as fh:
            dev_src = fh.read()
        self.assertNotIn(
            "int(lx) - 60",
            dev_src,
            "gui/device.py must not use P1S-only `int(lx) - 60` (overshoots into P3C Vortek Filament panel)",
        )
        self.assertIn("i18n.preparing_status_re", dev_src, "gui/device.py must use i18n.preparing_status_re() for Downloading/PREPARE")
        self.assertIn("_discover_temp_rows", dev_src, "gui/device.py must dynamically discover Nozzle/Bed temp rows")

        with open(os.path.join(REPO_ROOT, "gui", "printjob.py"), "r", encoding="utf-8") as fh:
            pj_src = fh.read()
        tree = ast.parse(pj_src, filename="gui/printjob.py")
        slice_calls = [
            n for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "slice_file"
        ]
        self.assertTrue(slice_calls, "Expected slicer.slice_file call in gui/printjob.py")
        for call in slice_calls:
            kw_names = {kw.arg for kw in call.keywords}
            self.assertIn(
                "printer_model",
                kw_names,
                f"gui/printjob.py:{call.lineno} calls slicer.slice_file without printer_model= (defaults to P1S!)",
            )

    # ==================== GUARD 50: END-TO-END CALIBRATION DISPATCH PROPAGATION ====================

    def test_guard50_calibration_end_to_end_dispatch_propagation(self):
        """Guard 50: Saved per-printer calibration preferences must propagate end-to-end from
        workspace/print_pipeline.py -> workspace/printers.py -> cloud/lan_printer.py AND
        gui/server.py -> gui/printjob.py / gui/bambu_connect.py (never hardcoded False on LAN
        or dropped before dispatch)."""
        with open(os.path.join(REPO_ROOT, "cloud", "lan_printer.py"), "r", encoding="utf-8") as fh:
            lan_src = fh.read()
        for bad in ('"flow_cali": False', '"vibration_cali": False', '"layer_inspect": False'):
            self.assertNotIn(
                bad,
                lan_src,
                f"cloud/lan_printer.py must derive calibration fields from printer_specs.calib_to_lan_payload(), not hardcode {bad}",
            )
        self.assertIn("calib_to_lan_payload", lan_src)

        with open(os.path.join(REPO_ROOT, "workspace", "print_pipeline.py"), "r", encoding="utf-8") as fh:
            pp_src = fh.read()
        self.assertIn('send_kwargs["calib"]', pp_src, "print_pipeline._run_job must forward cur_job['calib'] to pm.send_print")

        with open(os.path.join(REPO_ROOT, "workspace", "printers.py"), "r", encoding="utf-8") as fh:
            pr_src = fh.read()
        self.assertIn('args["calib"]', pr_src, "PrinterManager.send_print must forward calib to bsgui /action")

        with open(os.path.join(REPO_ROOT, "gui", "printjob.py"), "r", encoding="utf-8") as fh:
            pj_src = fh.read()
        self.assertIn("calib_to_studio_targets", pj_src, "gui/printjob.py must apply tri-mode/bool calibration targets via printer_specs SSOT")

        with open(os.path.join(REPO_ROOT, "workspace", "cli_bridge.py"), "r", encoding="utf-8") as fh:
            cb_src = fh.read()
        self.assertIn('"calib": calib_opt', cb_src, "workspace/cli_bridge.py print start must nest options.calib (not top-level keys)")

    # ==================== GUARD 51: BACKEND MULTI-PRINTER SCOPING & SIDECAR ISOLATION ====================

    def test_guard51_backend_multi_printer_scoping_and_sidecars(self):
        """Guard 51: Enforce backend multi-printer state isolation across server.py, slice_service.py,
        print_pipeline.py, printers.py, video_recorder.py, and filaments.py."""
        with open(os.path.join(REPO_ROOT, "workspace", "server.py"), "r", encoding="utf-8") as fh:
            srv_src = fh.read()
        srv_tree = ast.parse(srv_src, filename="workspace/server.py")

        # 51a. get_selected_printer_ams_spools must resolve printer and call get_status(pr, include_plug=False),
        #      never get_status(pid, refresh=False) or silently falling back to load_ams_spools() when printer exists.
        ams_fn = next(
            (n for n in ast.walk(srv_tree) if isinstance(n, ast.FunctionDef) and n.name == "get_selected_printer_ams_spools"),
            None,
        )
        self.assertIsNotNone(ams_fn)
        ams_src = ast.get_source_segment(srv_src, ams_fn) or ""
        self.assertNotIn("refresh=False", ams_src, "get_selected_printer_ams_spools must not pass invalid refresh=False to get_status")
        self.assertIn("include_plug=False", ams_src)
        self.assertIn("if has_printers:", ams_src, "get_selected_printer_ams_spools must not fall back to load_ams_spools() when printers are configured")

        # 51b. start_print_job must resolve pr["id"] and gate video_mgr.set_mode on `not is_dry_run`
        spj_fn = next(
            (n for n in ast.walk(srv_tree) if isinstance(n, ast.FunctionDef) and n.name == "start_print_job"),
            None,
        )
        self.assertIsNotNone(spj_fn)
        spj_src = ast.get_source_segment(srv_src, spj_fn) or ""
        self.assertIn('printer_id = pr["id"]', spj_src)
        self.assertIn("if not is_dry_run:", spj_src)

        # 51c. slice_service.py: stamp printer_id in start_background_slice, hash full prof["id"] in
        #      resolve_profile_paths_for_mapping, route slice_disk_cache_dir through platform_paths.bambuild_cache_dir()
        with open(os.path.join(REPO_ROOT, "workspace", "slice_service.py"), "r", encoding="utf-8") as fh:
            ss_src = fh.read()
        ss_tree = ast.parse(ss_src, filename="workspace/slice_service.py")
        sbs_fn = next(
            (n for n in ast.walk(ss_tree) if isinstance(n, ast.FunctionDef) and n.name == "start_background_slice"),
            None,
        )
        self.assertIn('"printer_id": printer_id', ast.get_source_segment(ss_src, sbs_fn) or "")

        rpp_fn = next(
            (n for n in ast.walk(ss_tree) if isinstance(n, ast.FunctionDef) and n.name == "resolve_profile_paths_for_mapping"),
            None,
        )
        rpp_src = ast.get_source_segment(ss_src, rpp_fn) or ""
        self.assertNotIn('prof["id"][:32]', rpp_src, "resolve_profile_paths_for_mapping must not truncate prof['id'][:32]")
        self.assertIn("hashlib.sha256", rpp_src)

        sdc_fn = next(
            (n for n in ast.walk(ss_tree) if isinstance(n, ast.FunctionDef) and n.name == "slice_disk_cache_dir"),
            None,
        )
        self.assertIn("platform_paths.bambuild_cache_dir()", ast.get_source_segment(ss_src, sdc_fn) or "")

        # 51d. print_pipeline.py: stamp printer_id in start_print slice_req
        with open(os.path.join(REPO_ROOT, "workspace", "print_pipeline.py"), "r", encoding="utf-8") as fh:
            pp_src = fh.read()
        pp_tree = ast.parse(pp_src, filename="workspace/print_pipeline.py")
        sp_fn = next(
            (n for n in ast.walk(pp_tree) if isinstance(n, ast.FunctionDef) and n.name == "start_print"),
            None,
        )
        self.assertIn('"printer_id": pr["id"]', ast.get_source_segment(pp_src, sp_fn) or "")

        # 51e. printers.py: printer-scoped active_print_cache filename (with sha256 digest) + pruning
        with open(os.path.join(REPO_ROOT, "workspace", "printers.py"), "r", encoding="utf-8") as fh:
            pr_src = fh.read()
        self.assertIn("archive_%s_%s_%s.gcode.3mf", pr_src)
        self.assertIn("hashlib.sha256", pr_src)
        self.assertNotIn('"archive_%s.gcode.3mf"', pr_src)
        self.assertIn("_prune_active_print_cache", pr_src)

        # 51f. filaments.py: threading locks around ams_overrides.json & my-spools.json RMW
        with open(os.path.join(REPO_ROOT, "workspace", "filaments.py"), "r", encoding="utf-8") as fh:
            fil_src = fh.read()
        self.assertIn("_SPOOLS_LOCK = threading.RLock()", fil_src)
        self.assertIn("_OVERRIDES_LOCK = threading.RLock()", fil_src)
        self.assertIn("with _SPOOLS_LOCK:", fil_src)
        self.assertIn("with _OVERRIDES_LOCK:", fil_src)

    # ==================== GUARD 52: FRONTEND MULTI-PRINTER ISOLATION ====================

    def test_guard52_frontend_multi_printer_isolation(self):
        """Guard 52: Enforce frontend multi-printer state isolation: no global scalar activeJob/wakingManual,
        no destructive opts.preheat clamping, model-scoped ams_editor profile cache, and printer-keyed
        liveViolationsByPlate in plates_ui.js."""
        with open(os.path.join(REPO_ROOT, "workspace", "web", "print_ui.js"), "r", encoding="utf-8") as fh:
            pui_clean = _strip_js_comments(fh.read())

        self.assertIsNone(
            re.search(r"\blet\s+activeJob\b", pui_clean),
            "workspace/web/print_ui.js must use activeJobByPrinter Map, not global scalar `let activeJob`",
        )
        self.assertIsNone(
            re.search(r"\blet\s+wakingManual\b", pui_clean),
            "workspace/web/print_ui.js must use wakingPrinters Set, not global boolean `let wakingManual`",
        )
        self.assertIsNone(
            re.search(r"\bopts\.preheat\b", pui_clean),
            "workspace/web/print_ui.js must use per-printer preheatByPrinter Map, not global `opts.preheat`",
        )
        self.assertIsNone(
            re.search(r"\bfunction\s+clampOptsToPrinterCapabilities\b", pui_clean),
            "workspace/web/print_ui.js must not destructively clamp preheat opts in place across printers",
        )
        for required in ("activeJobByPrinter", "preheatByPrinter", "timelapseByPrinter", "wakingPrinters"):
            self.assertIn(required, pui_clean, f"workspace/web/print_ui.js must maintain per-printer {required}")

        with open(os.path.join(REPO_ROOT, "workspace", "web", "ams_editor.js"), "r", encoding="utf-8") as fh:
            ams_clean = _strip_js_comments(fh.read())
        self.assertIn("printer_model", ams_clean, "workspace/web/ams_editor.js must pass printer_model to /api/filaments/profiles")
        self.assertIn("printer_id", ams_clean, "workspace/web/ams_editor.js must pass printer_id to /api/filaments/profiles")
        self.assertRegex(
            ams_clean,
            r"`\$\{scopeKey\}::\$\{matKey\}`",
            "workspace/web/ams_editor.js must key _profilesByMat by `${scopeKey}::${matKey}`",
        )

        with open(os.path.join(REPO_ROOT, "workspace", "web", "plates_ui.js"), "r", encoding="utf-8") as fh:
            pl_clean = _strip_js_comments(fh.read())
        self.assertIn("function liveViolKey(", pl_clean, "workspace/web/plates_ui.js must key liveViolationsByPlate by `${printerId}::${plateId}`")
        self.assertRegex(
            pl_clean,
            r"liveViolationsByPlate\.set\(key,",
            "workspace/web/plates_ui.js must store live violations under printer-scoped key",
        )

    # ==================== GUARD 53: MULTI-PRINTER CLI/MCP SLOTS & CLOUD WATCH DISCONNECT ====================

    def test_guard53_slice4_cli_mcp_slots_and_cloud_watch_disconnect(self):
        """Guard 53: AST-verify zero ('A1','A2','A3','A4') slot allowlists in agentctl and bambuild-mcp
        (must validate via printer_specs.normalize_bsgui_slot), and verify cloud/bambu_cloud.py watch()
        preserves 'devices' on disconnect writes."""
        forbidden = {"A1", "A2", "A3", "A4"}
        for rel in ("agentctl", "bambuild-mcp"):
            full = os.path.join(REPO_ROOT, rel)
            with open(full, "r", encoding="utf-8") as fh:
                src = fh.read()
            tree = ast.parse(src, filename=rel)
            hits = []
            for node in ast.walk(tree):
                if isinstance(node, (ast.Tuple, ast.List, ast.Set)) and len(node.elts) == 4:
                    if all(isinstance(el, ast.Constant) and isinstance(el.value, str) for el in node.elts):
                        vals = {el.value.upper() for el in node.elts}
                        if vals == forbidden:
                            hits.append(getattr(node, "lineno", 0))
            self.assertEqual(
                hits,
                [],
                f"{rel} contains hardcoded A1..A4 slot allowlist literal(s) at lines {hits}; use printer_specs.normalize_bsgui_slot()",
            )
            self.assertIn(
                "normalize_bsgui_slot",
                src,
                f"{rel} must validate AMS slots through bambu_core.printer_specs.normalize_bsgui_slot()",
            )

        # Verify cloud/bambu_cloud.py watch() never writes a bare disconnect dict without preserving "devices"
        bc_path = os.path.join(REPO_ROOT, "cloud", "bambu_cloud.py")
        with open(bc_path, "r", encoding="utf-8") as fh:
            bc_src = fh.read()
        bc_tree = ast.parse(bc_src, filename="cloud/bambu_cloud.py")
        watch_fn = next(
            (n for n in bc_tree.body if isinstance(n, ast.FunctionDef) and n.name == "watch"),
            None,
        )
        self.assertIsNotNone(watch_fn, "cloud/bambu_cloud.py must define watch()")
        bare_disconnect_writes = []
        for node in ast.walk(watch_fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "write_status"
                and node.args
            ):
                arg0 = node.args[0]
                if isinstance(arg0, ast.Dict):
                    keys = {
                        k.value for k in arg0.keys
                        if isinstance(k, ast.Constant) and isinstance(k.value, str)
                    }
                    if "devices" not in keys:
                        bare_disconnect_writes.append(getattr(node, "lineno", 0))
        self.assertEqual(
            bare_disconnect_writes,
            [],
            f"cloud/bambu_cloud.py:watch() has write_status() dict literals missing 'devices' at lines {bare_disconnect_writes}",
        )
        disc_fn = next(
            (n for n in bc_tree.body if isinstance(n, ast.FunctionDef) and n.name == "_disconnect_status_payload"),
            None,
        )
        self.assertIsNotNone(disc_fn, "cloud/bambu_cloud.py must define _disconnect_status_payload()")
        disc_src = ast.get_source_segment(bc_src, disc_fn) or ""
        self.assertIn('"devices"', disc_src)
        self.assertIn('"connected"] = False', disc_src)

    # ==================== GUARD 54: DAEMON FRESHNESS & LAUNCHAGENT UNIFICATION ====================

    def test_guard54_slice5_daemon_freshness_and_launchagent_lifecycle(self):
        """Guard 54: Verify /health in workspace/http_routes.py and gui/server.py exposes cached
        git_sha/started_at/python_version via platform_paths.process_build_info(), LaunchAgent plists
        include @@REPO@@ in PYTHONPATH, and scripts/install.sh reloads all 6 LaunchAgents and upgrades
        < 3.10 Python plists without --force."""
        from bambu_core import platform_paths

        binfo = platform_paths.process_build_info()
        for k in ("git_sha", "started_at", "python_version"):
            self.assertIn(k, binfo, f"process_build_info() missing {k}")
        self.assertIsInstance(binfo["started_at"], (int, float))
        self.assertIsInstance(binfo["python_version"], str)
        self.assertTrue(binfo["python_version"])

        # Both workspace/http_routes.py and gui/server.py /health handlers must expose git_sha, started_at, python_version
        for rel in ("workspace/http_routes.py", "gui/server.py"):
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertIn("process_build_info", src, f"{rel} must call process_build_info() for /health")
            for field in ('"git_sha"', '"started_at"', '"python_version"'):
                self.assertIn(field, src, f"{rel} /health must include {field}")

        # LaunchAgent plist templates for cloud-status and bsgui must include @@REPO@@ in PYTHONPATH
        for rel in ("launchd/cloud-status.plist.in", "launchd/bsgui.plist.in"):
            with open(os.path.join(REPO_ROOT, rel), "r", encoding="utf-8") as fh:
                plist_src = fh.read()
            self.assertRegex(
                plist_src,
                r"<key>PYTHONPATH</key>\s*<string>[^<]*@@REPO@@[^<]*</string>",
                f"{rel} must include @@REPO@@ in PYTHONPATH",
            )

        # scripts/install.sh must upgrade Python < 3.10 plists without --force and reload all 6 services
        with open(os.path.join(REPO_ROOT, "scripts", "install.sh"), "r", encoding="utf-8") as fh:
            inst_src = fh.read()
        self.assertIn("sys.version_info >= (3, 10)", inst_src)
        self.assertIn("plistlib.load", inst_src, "scripts/install.sh must inspect existing plists for Python < 3.10 upgrade")
        m_loop = re.search(r"for\s+svc\s+in\s+([^;]+);\s*do", inst_src)
        self.assertIsNotNone(m_loop, "scripts/install.sh missing LaunchAgent reload loop")
        reloaded = set(m_loop.group(1).split())
        expected_svcs = {"workspace", "bsgui", "cloud-status", "camera", "sim-farm", "daily-selftest"}
        self.assertTrue(
            expected_svcs.issubset(reloaded),
            f"scripts/install.sh must reload all {sorted(expected_svcs)}, found {sorted(reloaded)}",
        )


if __name__ == "__main__":
    unittest.main()
