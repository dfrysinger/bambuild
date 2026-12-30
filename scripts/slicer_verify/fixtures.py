"""Procedural Rosetta Stone test fixtures (STL & multi-part 3MF) for slicer verification.

Generates 6 tiny, deterministic, watertight meshes covering every major slicer feature:
  1. cube_20mm             - walls, infill, top/bottom shells, ironing, brim, fuzzy skin, speeds/temps
  2. shallow_dome          - curved shallow top surface (Z contouring zaa_*, adaptive layers, Fine Layers)
  3. overhang_bridge_hole  - 55° overhang + bridge span + 0.55 mm thin fin + counterbore hole
  4. cylinder_vase         - circular curved wall (scarf on circles, spiral vase, G2/G3 arc fitting)
  5. dual_color_blocks     - 2 touching bodies in Filament 1 & 2 (prime tower, flush, beam interlocking)
  6. multi_object_plate    - 2 spaced parts on one plate (Project/Plate/Object/Part override scoping, by-object)

Zero external dependencies (Python stdlib only).
"""
import hashlib
import json
import math
import os
import struct
import zipfile


def _tri_normal(p0, p1, p2):
    ux, uy, uz = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
    vx, vy, vz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
    nx = uy * vz - uz * vy
    ny = uz * vx - ux * vz
    nz = ux * vy - uy * vx
    ln = math.sqrt(nx * nx + ny * ny + nz * nz)
    if ln <= 1e-12:
        return (0.0, 0.0, 1.0)
    return (nx / ln, ny / ln, nz / ln)


def _box_tris(x0, y0, z0, x1, y1, z1):
    """Return 12 outward-facing triangles for an axis-aligned box."""
    v = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    idx = [
        (0, 2, 1), (0, 3, 2),  # bottom (-Z)
        (4, 5, 6), (4, 6, 7),  # top (+Z)
        (0, 1, 5), (0, 5, 4),  # front (-Y)
        (2, 3, 7), (2, 7, 6),  # back (+Y)
        (0, 4, 7), (0, 7, 3),  # left (-X)
        (1, 2, 6), (1, 6, 5),  # right (+X)
    ]
    return [(v[a], v[b], v[c]) for a, b, c in idx]


def _write_binary_stl(path, tris):
    buf = bytearray()
    buf.extend(b"BamBuild Verify Fixture".ljust(80, b"\x00"))
    buf.extend(struct.pack("<I", len(tris)))
    for p0, p1, p2 in tris:
        n = _tri_normal(p0, p1, p2)
        buf.extend(struct.pack(
            "<12fH",
            n[0], n[1], n[2],
            p0[0], p0[1], p0[2],
            p1[0], p1[1], p1[2],
            p2[0], p2[1], p2[2],
            0,
        ))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(buf)
    return path


def _tris_to_indexed(tris):
    """Deduplicate vertices and return (verts, tri_indices)."""
    vmap = {}
    verts = []
    faces = []
    for p0, p1, p2 in tris:
        ids = []
        for p in (p0, p1, p2):
            key = (round(p[0], 4), round(p[1], 4), round(p[2], 4))
            vi = vmap.get(key)
            if vi is None:
                vi = len(verts)
                vmap[key] = vi
                verts.append(key)
            ids.append(vi)
        faces.append(tuple(ids))
    return verts, faces


def _build_3mf_objects(path, objects, bed_center=(128.0, 128.0)):
    """Write a valid Bambu Studio / OrcaSlicer production-extension multi-object .3mf archive.

    objects: list of {id, name, tris, extruder (1-based), translate (tx, ty, tz)}
    """
    import uuid
    obj_xml = []
    build_xml = []
    ms_objs = []
    ms_insts = []
    rel_xml = []
    sub_models = {}
    # Support multi-part objects (`parts: [...]`) inside one assembly object for beam interlocking & multi-material
    total_meshes = sum(len(o.get("parts") or [o]) for o in objects)
    mesh_id_seq = 1
    comp_id_seq = total_meshes + 1
    max_ext = max(
        (int(p.get("extruder") or o.get("extruder") or 1) for o in objects for p in (o.get("parts") or [o])),
        default=1,
    )

    for idx, obj in enumerate(objects, start=1):
        oid = comp_id_seq + idx - 1
        name = str(obj["name"])
        ext = int(obj.get("extruder") or 1)
        tx, ty, tz = obj.get("translate") or (bed_center[0], bed_center[1], 0.0)
        parts = obj.get("parts") or [{"name": name, "tris": obj["tris"], "extruder": ext}]
        comp_lines = []
        part_xml_lines = []
        for p_idx, part in enumerate(parts):
            pname = str(part.get("name") or name)
            pext = int(part.get("extruder") or ext)
            verts, faces = _tris_to_indexed(part["tris"])
            v_lines = "\n".join(
                '          <vertex x="%.4f" y="%.4f" z="%.4f"/>' % p for p in verts
            )
            t_lines = "\n".join(
                '          <triangle v1="%d" v2="%d" v3="%d"/>' % f for f in faces
            )
            sub_path = "/3D/Objects/object_%d.model" % mesh_id_seq
            sub_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "bambuild.verify.%s.%d.%d" % (pname, idx, p_idx)))
            item_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "bambuild.verify.item.%s.%d.%d" % (pname, idx, p_idx)))
            sub_models["3D/Objects/object_%d.model" % mesh_id_seq] = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<model unit="millimeter" xml:lang="en-US" '
                'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
                'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
                '  <resources>\n'
                '    <object id="%d" p:UUID="%s" type="model">\n'
                '      <mesh>\n'
                '        <vertices>\n%s\n        </vertices>\n'
                '        <triangles>\n%s\n        </triangles>\n'
                '      </mesh>\n'
                '    </object>\n'
                '  </resources>\n'
                '  <build/>\n'
                '</model>\n' % (mesh_id_seq, sub_uuid, v_lines, t_lines)
            )
            rel_xml.append(
                '  <Relationship Target="%s" Id="rel-obj-%d" '
                'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>' % (sub_path, mesh_id_seq)
            )
            comp_lines.append(
                '        <component p:path="%s" objectid="%d" p:UUID="%s" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
                % (sub_path, mesh_id_seq, item_uuid)
            )
            part_xml_lines.append(
                '    <part id="%d" subtype="normal_part">\n'
                '      <metadata key="name" value="%s"/>\n'
                '      <metadata key="extruder" value="%d"/>\n'
                '      <metadata key="matrix" value="1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"/>\n'
                '      <metadata key="source_object_id" value="%d"/>\n'
                '      <metadata key="source_volume_id" value="%d"/>\n'
                '    </part>' % (mesh_id_seq, pname, pext, idx - 1, p_idx)
            )
            mesh_id_seq += 1

        comp_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "bambuild.verify.comp.%s.%d" % (name, idx)))
        obj_xml.append(
            '    <object id="%d" p:UUID="%s" type="model">\n'
            '      <components>\n%s\n      </components>\n'
            '    </object>' % (oid, comp_uuid, "\n".join(comp_lines))
        )
        build_xml.append(
            '    <item objectid="%d" p:UUID="%s" transform="1 0 0 0 1 0 0 0 1 %.4f %.4f %.4f" printable="1"/>'
            % (oid, str(uuid.uuid5(uuid.NAMESPACE_DNS, "bambuild.verify.build.%d" % idx)), tx, ty, tz)
        )
        ms_objs.append(
            '  <object id="%d">\n'
            '    <metadata key="name" value="%s"/>\n'
            '    <metadata key="extruder" value="%d"/>\n%s\n'
            '  </object>' % (oid, name, ext, "\n".join(part_xml_lines))
        )
        ms_insts.append(
            '    <model_instance>\n'
            '      <metadata key="object_id" value="%d"/>\n'
            '      <metadata key="instance_id" value="0"/>\n'
            '      <metadata key="identify_id" value="%d"/>\n'
            '    </model_instance>' % (oid, oid * 100)
        )

    build_uuid = str(uuid.uuid5(uuid.NAMESPACE_DNS, "bambuild.verify.rootbuild"))
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">\n'
        '  <metadata name="Application">BambuStudio-02.09.02.65</metadata>\n'
        '  <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
        '  <resources>\n%s\n  </resources>\n'
        '  <build p:UUID="%s">\n%s\n  </build>\n'
        '</model>\n' % ("\n".join(obj_xml), build_uuid, "\n".join(build_xml))
    )
    model_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n%s\n</Relationships>\n'
        % "\n".join(rel_xml)
    )
    ms_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<config>\n%s\n'
        '  <plate>\n'
        '    <metadata key="plater_id" value="1"/>\n'
        '    <metadata key="plater_name" value="Verify Plate"/>\n'
        '    <metadata key="locked" value="false"/>\n%s\n'
        '  </plate>\n'
        '  <assemble/>\n'
        '</config>\n' % ("\n".join(ms_objs), "\n".join(ms_insts))
    )
    palette = ["#38BDF8", "#F97316", "#22C55E", "#A855F7"]
    base_orig = {
        "curr_bed_type": "Textured PEI Plate",
        "enable_prime_tower": "0",
        "filament_colour": [palette[i % len(palette)] for i in range(max_ext)],
        "filament_type": (["PLA", "PETG"] + ["PLA"] * max(0, max_ext - 2))[:max_ext] if max_ext > 1 else ["PLA"],
    }
    try:
        from bambu_core import bambu_profiles
        from gui import slicer as gui_slicer
        sys_dir = bambu_profiles.bambu_system_profile_dir()
        proj_cfg, _ = gui_slicer._build_promoted_project_settings(
            sys_dir,
            base_orig,
            "Bambu Lab P1S 0.4 nozzle",
            "0.20mm Standard @BBL X1C",
            "Generic PLA",
            default_bed_type="Textured PEI Plate",
        )
        proj_cfg["version"] = "02.09.02.65"
        proj_cfg["different_settings_to_system"] = [""]
    except Exception:
        proj_cfg = {
            "from": "project",
            "version": "02.09.02.65",
            "printer_model": "Bambu Lab P1S",
            "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
            "print_settings_id": "0.20mm Standard @BBL X1C",
            "curr_bed_type": "Textured PEI Plate",
            "layer_height": "0.2",
            "initial_layer_print_height": "0.2",
            "wall_loops": "2",
            "sparse_infill_density": "15%",
            "filament_colour": [palette[i % len(palette)] for i in range(max_ext)],
            "filament_type": ["PLA"] * max_ext,
            "filament_settings_id": ["Generic PLA"] * max_ext,
            "filament_self_index": [str(i + 1) for i in range(max_ext)],
            "filament_extruder_id": ["1"] * max_ext,
            "filament_extruder_variant": ["Direct Drive Standard"] * max_ext,
            "filament_ids": ["GFL99"] * max_ext,
            "nozzle_temperature": ["220"] * max_ext,
            "nozzle_temperature_initial_layer": ["220"] * max_ext,
            "textured_plate_temp": ["55"] * max_ext,
            "textured_plate_temp_initial_layer": ["55"] * max_ext,
            "different_settings_to_system": [""],
        }
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        '  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        '  <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
        '</Types>\n'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        '  <Relationship Target="/3D/3dmodel.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        '</Relationships>\n'
    )
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("3D/3dmodel.model", model_xml)
        zf.writestr("3D/_rels/3dmodel.model.rels", model_rels)
        for sub_name, sub_xml in sub_models.items():
            zf.writestr(sub_name, sub_xml)
        zf.writestr("Metadata/model_settings.config", ms_xml)
        zf.writestr("Metadata/project_settings.config", json.dumps(proj_cfg, indent=2))
    return path


def _shallow_dome_tris(radius=14.0, base_h=2.0, dome_h=4.0, rings=10, segs=32):
    """Watertight disc topped by a shallow spherical dome (5°–25° slopes for Z contouring & adaptive layers)."""
    tris = []
    # Bottom cap (center at z=0)
    c_bot = (0.0, 0.0, 0.0)
    bot_ring = [
        (radius * math.cos(2 * math.pi * i / segs), radius * math.sin(2 * math.pi * i / segs), 0.0)
        for i in range(segs)
    ]
    wall_top = [
        (radius * math.cos(2 * math.pi * i / segs), radius * math.sin(2 * math.pi * i / segs), base_h)
        for i in range(segs)
    ]
    for i in range(segs):
        j = (i + 1) % segs
        tris.append((c_bot, bot_ring[j], bot_ring[i]))
        tris.append((bot_ring[i], bot_ring[j], wall_top[j]))
        tris.append((bot_ring[i], wall_top[j], wall_top[i]))

    # Dome rings from outer edge (r=radius, z=base_h) up to apex (r=0, z=base_h+dome_h)
    ring_pts = [wall_top]
    for r_i in range(1, rings):
        t = r_i / float(rings)  # 0 at rim, 1 at apex
        rr = radius * (1.0 - t)
        # Smooth cosine cap so slopes stay gentle (triggers Z contouring across many layers)
        zz = base_h + dome_h * math.sin(t * math.pi * 0.5)
        ring_pts.append([
            (rr * math.cos(2 * math.pi * i / segs), rr * math.sin(2 * math.pi * i / segs), zz)
            for i in range(segs)
        ])
    for r_i in range(len(ring_pts) - 1):
        a_ring = ring_pts[r_i]
        b_ring = ring_pts[r_i + 1]
        for i in range(segs):
            j = (i + 1) % segs
            tris.append((a_ring[i], a_ring[j], b_ring[j]))
            tris.append((a_ring[i], b_ring[j], b_ring[i]))
    apex = (0.0, 0.0, base_h + dome_h)
    top_r = ring_pts[-1]
    for i in range(segs):
        j = (i + 1) % segs
        tris.append((top_r[i], top_r[j], apex))
    return tris


def _cylinder_tris(radius=10.0, height=14.0, segs=48):
    """Watertight circular cylinder (triggers G2/G3 arc fitting, scarf on circles, spiral vase)."""
    tris = []
    c_bot = (0.0, 0.0, 0.0)
    c_top = (0.0, 0.0, height)
    bot = [(radius * math.cos(2 * math.pi * i / segs), radius * math.sin(2 * math.pi * i / segs), 0.0) for i in range(segs)]
    top = [(radius * math.cos(2 * math.pi * i / segs), radius * math.sin(2 * math.pi * i / segs), height) for i in range(segs)]
    for i in range(segs):
        j = (i + 1) % segs
        tris.append((c_bot, bot[j], bot[i]))
        tris.append((c_top, top[i], top[j]))
        tris.append((bot[i], bot[j], top[j]))
        tris.append((bot[i], top[j], top[i]))
    return tris


def _prism_extrude_y(poly_xz, y0, y1):
    """Extrude a CCW 2D polygon in (x, z) along Y from y0 to y1 as watertight triangles (fan from centroid)."""
    n = len(poly_xz)
    cx = sum(p[0] for p in poly_xz) / n
    cz = sum(p[1] for p in poly_xz) / n
    tris = []
    for i in range(n):
        j = (i + 1) % n
        x0, z0 = poly_xz[i]
        x1, z1 = poly_xz[j]
        # Front cap (y=y0, outward -Y)
        tris.append(((cx, y0, cz), (x0, y0, z0), (x1, y0, z1)))
        # Back cap (y=y1, outward +Y)
        tris.append(((cx, y1, cz), (x1, y1, z1), (x0, y1, z0)))
        # Side quad
        tris.append(((x0, y0, z0), (x0, y1, z0), (x1, y1, z1)))
        tris.append(((x0, y0, z0), (x1, y1, z1), (x1, y0, z1)))
    return tris


def _overhang_bridge_hole_tris():
    """Composite manifold geometry: arch bridge + 55° overhang wing + 0.55 mm thin fin + through-hole collar.

    Built from non-overlapping clean watertight sub-volumes touching/slightly overlapped by 0.05 mm
    (Bambu Studio / OrcaSlicer boolean-union clean multi-shell STLs cleanly during slicing).
    """
    tris = []
    # Left & right bridge piers + top bridge span (10 mm unsupported horizontal gap at Z=8..12)
    tris.extend(_box_tris(0.0, 0.0, 0.0, 5.0, 14.0, 12.0))
    tris.extend(_box_tris(15.0, 0.0, 0.0, 20.0, 14.0, 12.0))
    tris.extend(_box_tris(4.9, 0.0, 8.0, 15.1, 14.0, 12.0))
    # 55° overhang wing extending from right pier (x=20 -> 28, z=2 -> 12)
    wing_xz = [(19.9, 2.0), (28.0, 12.0), (19.9, 12.0)]
    tris.extend(_prism_extrude_y(wing_xz, 1.0, 13.0))
    # Thin 0.55 mm vertical fin on top of left pier (triggers Arachne / detect_thin_wall)
    tris.extend(_box_tris(2.2, 2.0, 11.9, 2.75, 12.0, 16.0))
    # Counterbore-like recessed hole block (hollow square collar with narrow upper bore + wider lower bore)
    # Four walls forming a 6x6 lower cavity (z=0..4) under a 3x3 upper hole (z=4..8)
    # Lower hollow base at y=16..28, x=2..14
    tris.extend(_box_tris(2.0, 16.0, 0.0, 5.0, 28.0, 8.0))   # left wall
    tris.extend(_box_tris(11.0, 16.0, 0.0, 14.0, 28.0, 8.0))  # right wall
    tris.extend(_box_tris(4.9, 16.0, 0.0, 11.1, 19.0, 8.0))   # front wall
    tris.extend(_box_tris(4.9, 25.0, 0.0, 11.1, 28.0, 8.0))   # back wall
    # Upper counterbore ledge (narrows hole to 3x3 from z=4..8)
    tris.extend(_box_tris(4.9, 18.9, 4.0, 6.5, 25.1, 8.0))
    tris.extend(_box_tris(9.5, 18.9, 4.0, 11.1, 25.1, 8.0))
    tris.extend(_box_tris(6.4, 18.9, 4.0, 9.6, 20.5, 8.0))
    tris.extend(_box_tris(6.4, 23.5, 4.0, 9.6, 25.1, 8.0))
    return tris


FIXTURE_SPECS = (
    "cube_20mm",
    "shallow_dome",
    "overhang_bridge_hole",
    "cylinder_vase",
    "dual_color_blocks",
    "multi_object_plate",
)


def default_fixture_dir():
    st = os.environ.get("BAM_STATE_DIR")
    if st:
        return os.path.join(st, "verify-fixtures")
    return os.path.join(os.path.expanduser("~"), ".cache", "bambuild", "verify-fixtures")


def ensure_fixtures(out_dir=None):
    """Build (or reuse) all 6 Rosetta Stone fixtures -> {name: {path, sha256, ext}}."""
    root = os.path.abspath(out_dir or default_fixture_dir())
    os.makedirs(root, exist_ok=True)
    builders = {
        "cube_20mm": (".3mf", lambda p: _build_3mf_objects(p, [
            {"id": 1, "name": "Cube20", "tris": _box_tris(-10, -10, 0, 10, 10, 10), "extruder": 1, "translate": (128.0, 128.0, 0.0)},
        ])),
        "shallow_dome": (".3mf", lambda p: _build_3mf_objects(p, [
            {"id": 1, "name": "ShallowDome", "tris": _shallow_dome_tris(), "extruder": 1, "translate": (128.0, 128.0, 0.0)},
        ])),
        "overhang_bridge_hole": (".3mf", lambda p: _build_3mf_objects(p, [
            {"id": 1, "name": "OverhangBridgeHole", "tris": _overhang_bridge_hole_tris(), "extruder": 1, "translate": (114.0, 114.0, 0.0)},
        ])),
        "cylinder_vase": (".3mf", lambda p: _build_3mf_objects(p, [
            {"id": 1, "name": "CylinderVase", "tris": _cylinder_tris(), "extruder": 1, "translate": (128.0, 128.0, 0.0)},
        ])),
        "dual_color_blocks": (".3mf", lambda p: _build_3mf_objects(p, [
            {
                "id": 1,
                "name": "DualColorAssembly",
                "extruder": 1,
                "translate": (128.0, 128.0, 0.0),
                "parts": [
                    {"name": "BlockA_Fil1", "tris": _box_tris(-12, -6, 0, 0, 6, 8), "extruder": 1},
                    {"name": "BlockB_Fil2", "tris": _box_tris(0, -6, 0, 12, 6, 8), "extruder": 2},
                ],
            },
        ])),
        "multi_object_plate": (".3mf", lambda p: _build_3mf_objects(p, [
            {"id": 1, "name": "PartLeft", "tris": _box_tris(-6, -6, 0, 6, 6, 8), "extruder": 1, "translate": (58.0, 128.0, 0.0)},
            {"id": 2, "name": "PartRight", "tris": _box_tris(-6, -6, 0, 6, 6, 8), "extruder": 1, "translate": (198.0, 128.0, 0.0)},
        ])),
    }
    out = {}
    for name, (ext, fn) in builders.items():
        fp = os.path.join(root, "%s%s" % (name, ext))
        fn(fp)
        with open(fp, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()[:16]
        out[name] = {"name": name, "path": fp, "ext": ext, "sha256": digest}
    return out
