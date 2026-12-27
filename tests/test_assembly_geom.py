"""Unit tests for workspace/assembly_geom.py, shared triangle unpacking, and circular-import removal."""
import array
import ast
import math
import os
import struct
import subprocess
import sys
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from workspace import assembly, assembly_geom, threemf  # noqa: E402


def _pack_mesh_buffer(verts, tris):
    """Pack `(verts, tris)` into BamBuild binary mesh format (`<II` + Float32 + Uint32)."""
    v_arr = array.array("f")
    for x, y, z in verts:
        v_arr.extend((float(x), float(y), float(z)))
    i_arr = array.array("I")
    for a, b, c in tris:
        i_arr.extend((int(a), int(b), int(c)))
    return struct.pack("<II", len(verts), len(tris) * 3) + v_arr.tobytes() + i_arr.tobytes()


def _square_perimeter_ring(cx, cy, half_s, segs=16):
    """Return `segs` (multiple of 4) CCW perimeter points around square `[cx-s, cx+s] x [cy-s, cy+s]`
    aligned in angular order starting at angle 0 (`(cx + half_s, cy)`)."""
    assert segs % 4 == 0 and segs >= 8
    pts = []
    for k in range(segs):
        ang = (2.0 * math.pi * k) / segs
        ca, sa = math.cos(ang), math.sin(ang)
        scale = half_s / max(abs(ca), abs(sa))
        pts.append((cx + ca * scale, cy + sa * scale))
    return pts


def _make_plate_with_holes_mesh(z0, z1, holes, cell_size=20.0, segs=16):
    """Build a watertight rectangular plate in Z=[z0, z1] tiled from `cell_size x cell_size` cells.

    `holes` is a list of `(cx, cy, radius)` tuples where each cell is centered at `(cx, cy)`
    and cells are laid side by side along X: `[0, cell_size]`, `[cell_size, 2*cell_size]`, ...
    Each hole is a clean `segs`-segment circular through-hole.
    """
    half_s = cell_size * 0.5
    verts = []
    tris = []

    def _add_v(x, y, z):
        idx = len(verts)
        verts.append((x, y, z))
        return idx

    def _add_quad(i0, i1, i2, i3):
        tris.append((i0, i1, i2))
        tris.append((i0, i2, i3))

    for cx, cy, r in holes:
        outer_xy = _square_perimeter_ring(cx, cy, half_s, segs=segs)
        inner_xy = [
            (cx + r * math.cos(2.0 * math.pi * k / segs), cy + r * math.sin(2.0 * math.pi * k / segs))
            for k in range(segs)
        ]
        out_top = [_add_v(x, y, z1) for x, y in outer_xy]
        out_bot = [_add_v(x, y, z0) for x, y in outer_xy]
        in_top = [_add_v(x, y, z1) for x, y in inner_xy]
        in_bot = [_add_v(x, y, z0) for x, y in inner_xy]

        for k in range(segs):
            kn = (k + 1) % segs
            # Top face (+Z outward normal)
            _add_quad(out_top[k], out_top[kn], in_top[kn], in_top[k])
            # Bottom face (-Z outward normal)
            _add_quad(out_bot[k], in_bot[k], in_bot[kn], out_bot[kn])
            # Inner cylindrical bore wall (inward-facing toward hole center)
            _add_quad(in_top[k], in_top[kn], in_bot[kn], in_bot[k])
            # Outer perimeter side walls (outward-facing)
            _add_quad(out_bot[k], out_bot[kn], out_top[kn], out_top[k])

    return verts, tris


def _make_plate_with_holes_buf(z0, z1, holes, cell_size=20.0, segs=16):
    verts, tris = _make_plate_with_holes_mesh(z0, z1, holes, cell_size=cell_size, segs=segs)
    return _pack_mesh_buffer(verts, tris)


def _apply_transform_pt(pt, tf):
    """Apply `assembly_geom` transform dict (`quat`, `pivot`, `dx_mm`, `dy_mm`, `dz_mm`) to 3D point."""
    q = tuple(tf["quat"])
    piv = tuple(tf["pivot"])
    rot = assembly_geom._quat_rotate_vec(q, assembly_geom._v_sub(pt, piv))
    return (
        piv[0] + rot[0] + float(tf["dx_mm"]),
        piv[1] + rot[1] + float(tf["dy_mm"]),
        piv[2] + rot[2] + float(tf["dz_mm"]),
    )


def _make_two_shell_buf():
    """Main 20x20x20 cube at [0,20]^3 + disconnected thin support tab at [25,31]x[0,6]x[0,0.4]."""
    verts = [
        (0, 0, 0), (20, 0, 0), (20, 20, 0), (0, 20, 0),
        (0, 0, 20), (20, 0, 20), (20, 20, 20), (0, 20, 20),
        (25, 0, 0), (31, 0, 0), (31, 6, 0.4), (25, 6, 0.4),
    ]
    tris = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
        (0, 1, 5), (0, 5, 4), (2, 3, 7), (2, 7, 6),
        (0, 4, 7), (0, 7, 3), (1, 2, 6), (1, 6, 5),
        (8, 9, 10), (8, 10, 11),
    ]
    return _pack_mesh_buffer(verts, tris)


class AssemblyGeomParityTest(unittest.TestCase):
    def test_extract_part_features_detects_circular_bolt_hole(self):
        buf = _make_plate_with_holes_buf(0.0, 4.0, [(10.0, 10.0, 3.0)], cell_size=20.0, segs=16)
        meta = {"id": "plate_1", "name": "Plate1", "object_id": "1", "instance_id": 0}
        feat = assembly_geom.extract_part_features(buf, part_meta=meta)
        self.assertTrue(feat["ok"])

        top_faces = [f for f in feat["faces"] if f["normal"][2] > 0.99]
        bot_faces = [f for f in feat["faces"] if f["normal"][2] < -0.99]
        self.assertEqual(len(top_faces), 1)
        self.assertEqual(len(bot_faces), 1)

        top_holes = [h for h in top_faces[0]["holes"] if h["kind"] == "hole"]
        self.assertEqual(len(top_holes), 1)
        h = top_holes[0]
        self.assertAlmostEqual(h["radius_mm"], 3.0, delta=0.05)
        self.assertAlmostEqual(h["center"][0], 10.0, delta=0.05)
        self.assertAlmostEqual(h["center"][1], 10.0, delta=0.05)
        self.assertAlmostEqual(h["center"][2], 4.0, delta=0.05)

        # Also exposed in top-level holes summary with matching axis normal
        matching = [x for x in feat["holes"] if x["kind"] == "hole" and x["axis"][2] > 0.99]
        self.assertEqual(len(matching), 1)
        self.assertAlmostEqual(matching[0]["radius_mm"], 3.0, delta=0.05)

    def test_solve_lay_flat_rotates_face_down_and_drops_to_bed(self):
        # Test 1: side face (+X) on a raised plate -> rotates +X to (0,0,-1) and drops min_z to 0.0
        buf = _make_plate_with_holes_buf(12.0, 16.0, [(10.0, 10.0, 3.0)], cell_size=20.0, segs=16)
        meta = {"id": "p_side", "name": "SidePlate", "object_id": "2", "instance_id": 0}

        lf_no_drop = assembly_geom.solve_lay_flat(buf, part_meta=meta, direction="+x", drop_to_bed=False)
        self.assertEqual(lf_no_drop["transform"]["dz_mm"], 0.0)

        lf = assembly_geom.solve_lay_flat(buf, part_meta=meta, direction="+x", drop_to_bed=True)
        self.assertTrue(lf["ok"])
        tf = lf["transform"]
        rot_n = assembly_geom._quat_rotate_vec(tuple(tf["quat"]), tuple(lf["face_normal"]))
        dot_down = assembly_geom._v_dot(rot_n, (0.0, 0.0, -1.0))
        self.assertGreater(dot_down, 0.999, f"Expected rotated face normal to point -Z, got {rot_n}")

        # Verify actual transformed mesh vertices seat flush at Z = 0.0
        tris = assembly.unpack_world_triangles(buf, part_meta=meta)
        min_z = min(_apply_transform_pt(pt, tf)[2] for tri in tris for pt in tri)
        self.assertAlmostEqual(min_z, 0.0, delta=1e-3)

        # Test 2: 35-degree tilted plate via live asm_mat -> largest face lands on -Z at Z = 0.0
        tilt_mat = threemf.mat_mul(threemf.mat_translate(0.0, 0.0, 25.0), threemf.mat_rot_x(35.0))
        tilted_meta = {
            "id": "p_tilt", "name": "TiltedPlate", "object_id": "3", "instance_id": 0,
            "buf_mat": threemf.mat_identity(), "asm_mat": tilt_mat,
        }
        lf_t = assembly_geom.solve_lay_flat(buf, part_meta=tilted_meta, drop_to_bed=True)
        tf_t = lf_t["transform"]
        rot_nt = assembly_geom._quat_rotate_vec(tuple(tf_t["quat"]), tuple(lf_t["face_normal"]))
        self.assertGreater(assembly_geom._v_dot(rot_nt, (0.0, 0.0, -1.0)), 0.999)
        t_tris = assembly.unpack_world_triangles(buf, part_meta=tilted_meta)
        min_z_t = min(_apply_transform_pt(pt, tf_t)[2] for tri in t_tris for pt in tri)
        self.assertAlmostEqual(min_z_t, 0.0, delta=1e-3)

    def test_solve_mate_faces_aligns_two_hole_plates_flush_and_concentric(self):
        # Stationary target 2-hole plate in Z=[0, 4], holes at (10,10) and (30,10), r=3.0
        target_buf = _make_plate_with_holes_buf(
            0.0, 4.0, [(10.0, 10.0, 3.0), (30.0, 10.0, 3.0)], cell_size=20.0, segs=16,
        )
        target_meta = {"id": "target", "name": "Base", "object_id": "10", "instance_id": 0}

        # Moving 2-hole plate rotated 90 deg in Z, flipped 180 deg in X, and shifted in space
        moving_buf = _make_plate_with_holes_buf(
            0.0, 4.0, [(10.0, 10.0, 3.0), (30.0, 10.0, 3.0)], cell_size=20.0, segs=16,
        )
        m_pose = threemf.mat_mul(
            threemf.mat_translate(55.0, -30.0, 22.0),
            threemf.mat_mul(threemf.mat_rot_z(90.0), threemf.mat_rot_x(40.0)),
        )
        moving_meta = {
            "id": "moving", "name": "TopPlate", "object_id": "11", "instance_id": 0,
            "buf_mat": threemf.mat_identity(), "asm_mat": m_pose,
        }

        tf_feat = assembly_geom.extract_part_features(target_buf, part_meta=target_meta)
        mf_feat = assembly_geom.extract_part_features(moving_buf, part_meta=moving_meta)

        # Pick target top face (+Z) and moving plate's first 2-hole face
        t_face = next(f for f in tf_feat["faces"] if f["normal"][2] > 0.99)
        m_face = next(f for f in mf_feat["faces"] if len([h for h in f["holes"] if h["kind"] == "hole"]) == 2)

        solved = assembly_geom.solve_mate_faces(
            moving_buf, moving_meta,
            target_buf, target_meta,
            moving_face_idx=m_face["face_idx"],
            target_face_idx=t_face["face_idx"],
            align_holes=True,
        )
        self.assertTrue(solved["ok"])
        self.assertEqual(solved["matched_holes"], 2)

        tr = solved["transform"]
        # 1. Opposing normals must dot to -1.0
        rot_ma = assembly_geom._quat_rotate_vec(tuple(tr["quat"]), tuple(m_face["normal"]))
        self.assertLess(assembly_geom._v_dot(rot_ma, tuple(t_face["normal"])), -0.999)

        # 2. Both moving hole centers must coincide with target hole centers within < 0.1 mm
        m_holes = [tuple(h["center"]) for h in m_face["holes"] if h["kind"] == "hole"]
        t_holes = [tuple(h["center"]) for h in t_face["holes"] if h["kind"] == "hole"]
        self.assertEqual(len(m_holes), 2)
        self.assertEqual(len(t_holes), 2)

        transformed_m_holes = [_apply_transform_pt(c, tr) for c in m_holes]
        for mh in transformed_m_holes:
            best_d = min(
                math.sqrt(sum((mh[k] - th[k]) ** 2 for k in range(3)))
                for th in t_holes
            )
            self.assertLess(best_d, 0.1, f"Transformed hole {mh} missed target holes {t_holes} by {best_d:.4f}mm")

    def test_detect_hinges_one_hole_contact_vs_two_hole_lock_and_distant_gap(self):
        # 1. Single-hole contacting pair (0.2 mm gap) -> detected as 1-DOF hinge!
        base_1 = _make_plate_with_holes_buf(0.0, 4.0, [(10.0, 10.0, 3.0)], cell_size=20.0, segs=16)
        arm_1 = _make_plate_with_holes_buf(4.2, 8.2, [(10.0, 10.0, 3.0)], cell_size=20.0, segs=16)
        m_base1 = {"id": "base1", "name": "Base1", "object_id": "1", "instance_id": 0}
        m_arm1 = {"id": "arm1", "name": "Arm1", "object_id": "2", "instance_id": 0}

        hinges = assembly_geom.detect_hinges([(m_base1, base_1), (m_arm1, arm_1)], ["arm1"])
        self.assertEqual(len(hinges), 1)
        h = hinges[0]
        self.assertAlmostEqual(h["pivot"][0], 10.0, delta=0.1)
        self.assertAlmostEqual(h["pivot"][1], 10.0, delta=0.1)
        self.assertAlmostEqual(h["pivot"][2], 4.1, delta=0.1)
        self.assertGreater(abs(h["axis"][2]), 0.999)
        self.assertAlmostEqual(h["radius_mm"], 3.0, delta=0.05)
        self.assertAlmostEqual(h["gap_mm"], 0.2, delta=0.05)

        # 2. Two-hole contacting pair -> rigid 2-bolt lock, MUST NOT emit a hinge!
        base_2 = _make_plate_with_holes_buf(0.0, 4.0, [(10.0, 10.0, 3.0), (30.0, 10.0, 3.0)], cell_size=20.0, segs=16)
        arm_2 = _make_plate_with_holes_buf(4.0, 8.0, [(10.0, 10.0, 3.0), (30.0, 10.0, 3.0)], cell_size=20.0, segs=16)
        m_base2 = {"id": "base2", "name": "Base2", "object_id": "3", "instance_id": 0}
        m_arm2 = {"id": "arm2", "name": "Arm2", "object_id": "4", "instance_id": 0}

        hinges_2 = assembly_geom.detect_hinges([(m_base2, base_2), (m_arm2, arm_2)], ["arm2"])
        self.assertEqual(hinges_2, [], "2-hole contacting pair is a rigid lock and must not be reported as a hinge")

        # 3. Distant 20 mm non-contacting coaxial hole -> MUST NOT emit a hinge with require_contact=True!
        far_arm = _make_plate_with_holes_buf(24.0, 28.0, [(10.0, 10.0, 3.0)], cell_size=20.0, segs=16)
        m_far = {"id": "far1", "name": "FarArm", "object_id": "5", "instance_id": 0}

        hinges_far = assembly_geom.detect_hinges([(m_base1, base_1), (m_far, far_arm)], ["far1"])
        self.assertEqual(hinges_far, [], "Non-contacting coaxial hole 20mm away must be rejected")

    def test_analyze_mesh_subparts_reflects_updated_asm_mat_transform(self):
        buf = _make_two_shell_buf()
        shifted = threemf.mat_translate(25.0, -10.0, 15.0)
        meta = {
            "id": "p_shift", "name": "ShiftedPart", "object_id": "7", "instance_id": 0,
            "buf_mat": threemf.mat_identity(),
            "asm_mat": shifted,
        }
        res = assembly.analyze_mesh_subparts(buf, part_meta=meta)
        self.assertTrue(res["ok"])
        self.assertEqual(res["shell_count"], 2)
        main_s, tab_s = res["shells"]
        # Main cube [0,20]^3 translated by (+25, -10, +15) -> [25, -10, 15, 45, 10, 35]
        self.assertEqual(main_s["bbox"], [25.0, -10.0, 15.0, 45.0, 10.0, 35.0])
        self.assertEqual(main_s["center"], [35.0, 0.0, 25.0])
        # Support tab [25,0,0, 31,6,0.4] translated by (+25, -10, +15) -> [50, -10, 15, 56, -4, 15.4]
        self.assertEqual(tab_s["bbox"], [50.0, -10.0, 15.0, 56.0, -4.0, 15.4])
        self.assertEqual(tab_s["center"], [53.0, -7.0, 15.2])

    def test_plate_thumbs_has_zero_dependency_on_plate_ops(self):
        thumbs_path = os.path.join(REPO_ROOT, "workspace", "plate_thumbs.py")
        with open(thumbs_path, "r", encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=thumbs_path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("plate_ops", alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn("plate_ops", str(node.module or ""))
                for alias in node.names:
                    self.assertNotEqual(alias.name, "plate_ops")

        # Runtime proof in a clean interpreter: importing workspace.plate_thumbs never loads workspace.plate_ops
        proc = subprocess.run(
            [
                sys.executable, "-c",
                "import sys, workspace.plate_thumbs; "
                "assert 'workspace.plate_ops' not in sys.modules, list(sys.modules)",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_server_assembly_mate_wires_drop_to_bed_for_print_world(self):
        from unittest import mock
        from workspace import server as ws_server

        buf = _make_plate_with_holes_buf(10.0, 14.0, [(10.0, 10.0, 3.0)], cell_size=20.0, segs=16)
        part = {"id": "p1", "name": "Plate1", "object_id": "1", "instance_id": 0}
        mesh_data = {"parts": [part], "buffers": {"p1": buf}}

        hub = object.__new__(ws_server.WorkspaceHub)
        hub._get_print_mesh_data = mock.MagicMock(return_value=mesh_data)
        hub._ensure_project_assembly = mock.MagicMock(return_value=mesh_data)
        hub.plate_edit = mock.MagicMock(return_value={"ok": True})
        hub.assembly_edit = mock.MagicMock(return_value={"ok": True})

        res_print = hub.assembly_mate({"op": "lay_flat", "world": "print", "part_id": "p1", "direction": "+x"})
        self.assertTrue(res_print["ok"])
        tf_print = res_print["solved"]["transform"]
        self.assertNotEqual(tf_print["dz_mm"], 0.0, "Print-world lay_flat must drop part to Z=0.0")
        tris = assembly.unpack_world_triangles(buf, part_meta=part)
        min_z = min(_apply_transform_pt(pt, tf_print)[2] for tri in tris for pt in tri)
        self.assertAlmostEqual(min_z, 0.0, delta=1e-3)

        res_asm = hub.assembly_mate({"op": "lay_flat", "world": "assembly", "part_id": "p1", "direction": "+x", "skip_group": True})
        self.assertTrue(res_asm["ok"])
        self.assertEqual(res_asm["solved"]["transform"]["dz_mm"], 0.0, "Assembly-world lay_flat must keep dz_mm=0")

    def test_print_world_lay_flat_uses_live_pose_and_multi_subpart_unsampled_min_z(self):
        """C2-2 & C2-3: Print-world unpack applies live pose vs buf_pose, and drop_to_bed scans all sibling sub-parts."""
        from unittest import mock
        from workspace import server as ws_server

        def _box_buf(x0, y0, z0, x1, y1, z1):
            verts = [
                (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
                (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
            ]
            tris = [
                (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
                (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
                (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
            ]
            return _pack_mesh_buffer(verts, tris)

        # Multi-subpart build item (object_id="10", instance_id=0):
        # Sub-part A: [0..20] x [0..10] x [0..30]; Sub-part B (protruding foot): [20..35] x [0..10] x [0..5]
        # Baked at buf_pose=(cx=17.5, cy=5, rot=0, scale=1), then moved/rotated/scaled in live pose:
        #   cx=120, cy=130, rot_z_deg=90 (+X baked -> +Y live!), scale_z=1.5
        buf_a = _box_buf(0.0, 0.0, 0.0, 20.0, 10.0, 30.0)
        buf_b = _box_buf(20.0, 0.0, 0.0, 35.0, 10.0, 5.0)
        buf_pose = {"cx": 17.5, "cy": 5.0, "rot_z_deg": 0.0, "scale": 1.0, "scale_x": 1.0, "scale_y": 1.0, "scale_z": 1.0}
        live_pose = {"cx": 120.0, "cy": 130.0, "rot_z_deg": 90.0, "scale": 1.0, "scale_x": 1.0, "scale_y": 1.0, "scale_z": 1.5}
        meta_a = {"id": "p10_a", "name": "Body", "object_id": "10", "instance_id": 0, "buf_pose": buf_pose, "pose": live_pose}
        meta_b = {"id": "p10_b", "name": "Foot", "object_id": "10", "instance_id": 0, "buf_pose": buf_pose, "pose": live_pose}

        # Verify live vertex unpacking reflects +90° Z rotation, XY translation to (120, 130), and 1.5x Z scale
        live_tris_a = assembly.unpack_world_triangles(buf_a, part_meta=meta_a)
        live_tris_b = assembly.unpack_world_triangles(buf_b, part_meta=meta_b)
        max_z_a = max(pt[2] for tri in live_tris_a for pt in tri)
        max_y_b = max(pt[1] for tri in live_tris_b for pt in tri)
        self.assertAlmostEqual(max_z_a, 45.0, delta=1e-3, msg="1.5x Z scale on 30mm body must give 45mm live height")
        self.assertAlmostEqual(max_y_b, 130.0 + (35.0 - 17.5), delta=1e-3, msg="+90deg Z rotation maps baked +X foot to live +Y")

        # Wire via server.WorkspaceHub.assembly_mate(world="print", op="lay_flat", direction="+y"):
        # Laying Body's live +Y face flat onto -Z puts Foot at the very bottom!
        mesh_data = {"parts": [meta_a, meta_b], "buffers": {"p10_a": buf_a, "p10_b": buf_b}}
        hub = object.__new__(ws_server.WorkspaceHub)
        hub._get_print_mesh_data = mock.MagicMock(return_value=mesh_data)
        hub.plate_edit = mock.MagicMock(return_value={"ok": True})

        res = hub.assembly_mate({"op": "lay_flat", "world": "print", "part_id": "p10_a", "direction": "+y"})
        self.assertTrue(res["ok"])
        tf = res["solved"]["transform"]
        # Pivot must be in live coordinates around cx=120, cy~122.5, cz=22.5 (NOT baked cx=10, cy=5, cz=15!)
        self.assertAlmostEqual(tf["pivot"][0], 120.0, delta=0.5)
        self.assertAlmostEqual(tf["pivot"][2], 22.5, delta=0.5)

        all_post_z = [
            _apply_transform_pt(pt, tf)[2]
            for tri in (live_tris_a + live_tris_b)
            for pt in tri
        ]
        # Minimum Z across BOTH Body and Foot MUST be 0.0 (Foot must NOT sink to -15mm below bed!)
        self.assertAlmostEqual(min(all_post_z), 0.0, delta=1e-3)
        body_post_z = [_apply_transform_pt(pt, tf)[2] for tri in live_tris_a for pt in tri]
        self.assertAlmostEqual(min(body_post_z), 15.0, delta=1e-2, msg="Body rests 15mm above bed on its 15mm protruding foot")

    def test_streaming_min_rotated_z_and_iter_world_vertices_parity(self):
        """R2-codex-9: streaming iter_world_vertices & min_rotated_z_world match unpack_world_triangles
        without allocating triangle lists, ignore unreferenced vertices, and power solve_lay_flat."""
        from unittest import mock

        # Indexed mesh with an UNREFERENCED decoy vertex at z = -999.0 that must be ignored!
        verts = [
            (0.0, 0.0, 10.0), (20.0, 0.0, 10.0), (20.0, 10.0, 10.0), (0.0, 10.0, 10.0),
            (0.0, 0.0, 25.0), (20.0, 0.0, 25.0), (20.0, 10.0, 25.0), (0.0, 10.0, 25.0),
            (5.0, 5.0, -999.0),  # decoy unreferenced vertex index 8
        ]
        tris = [
            (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7),
            (0, 1, 5), (0, 5, 4), (1, 2, 6), (1, 6, 5),
            (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
        ]
        buf_idx = _pack_mesh_buffer(verts, tris)

        # Non-indexed buffer (ni == 0)
        v_arr = array.array("f")
        for a, b, c in tris:
            for vi in (a, b, c):
                v_arr.extend(verts[vi])
        buf_raw = struct.pack("<II", len(tris) * 3, 0) + v_arr.tobytes()

        buf_pose = {"cx": 10.0, "cy": 5.0, "rot_z_deg": 0.0, "scale": 1.0, "scale_x": 1.0, "scale_y": 1.0, "scale_z": 1.0}
        live_pose = {"cx": 50.0, "cy": 70.0, "rot_z_deg": 45.0, "scale": 1.0, "scale_x": 1.0, "scale_y": 1.0, "scale_z": 1.2}
        meta = {"id": "p_stream", "object_id": "1", "instance_id": 0, "buf_pose": buf_pose, "pose": live_pose}
        pivot = (50.0, 70.0, 20.0)
        q = assembly_geom._quat_from_axis_angle((0.3, 0.7, 0.6), 1.1)

        for label, b in (("indexed", buf_idx), ("non_indexed", buf_raw)):
            for pm in (None, meta):
                ref_tris = assembly.unpack_world_triangles(b, part_meta=pm, max_tris=None)
                ref_min_z = min(
                    pivot[2] + assembly_geom._quat_rotate_vec(q, assembly_geom._v_sub(pt, pivot))[2]
                    for tri in ref_tris for pt in tri
                )
                stream_min_z = assembly.min_rotated_z_world(b, pm, pivot, q)
                self.assertIsNotNone(stream_min_z)
                self.assertAlmostEqual(stream_min_z, ref_min_z, delta=1e-4, msg=f"mismatch for {label} pm={bool(pm)}")

                stream_verts = list(assembly.iter_world_vertices(b, part_meta=pm))
                self.assertGreater(len(stream_verts), 0)
                self.assertAlmostEqual(
                    min(pt[2] for pt in stream_verts),
                    min(pt[2] for tri in ref_tris for pt in tri),
                    delta=1e-4,
                )

        # Verify solve_lay_flat does NOT call unpack_world_triangles(..., max_tris=None)
        orig_unpack = assembly.unpack_world_triangles

        def _forbid_unsampled(b, part_meta=None, max_tris=None, include_pcol=False):
            if max_tris is None:
                raise AssertionError("solve_lay_flat must use streaming min_rotated_z_world, not unsampled unpack_world_triangles")
            return orig_unpack(b, part_meta=part_meta, max_tris=max_tris, include_pcol=include_pcol)

        with mock.patch.object(assembly, "unpack_world_triangles", side_effect=_forbid_unsampled):
            lf = assembly_geom.solve_lay_flat(buf_idx, part_meta=meta, direction="+x", drop_to_bed=True)
        self.assertTrue(lf["ok"])


if __name__ == "__main__":
    unittest.main()
