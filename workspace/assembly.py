"""Universal multi-part 3D assembly loader (.3mf, .stl, .obj, .glb/.gltf, STL folders)
and .3mf palette exporter (pure Python standard library).

Unpacks Bambu Studio / OrcaSlicer Production-Extension .3mf files (including 3D/Objects/*.model,
Metadata/model_settings.config part names + extruder slots, and project_settings.config filament
colours) into normalized part metadata + compact binary Float32/Uint32 mesh buffers for Three.js.
"""
import array
import json
import math
import os
import re
import struct
import xml.etree.ElementTree as ET
import zipfile

from workspace import threemf
from workspace.filaments import infer_finish, normalize_hex

DEFAULT_PART_COLORS = [
    "#5C7FA3", "#B15533", "#4F8A6E", "#C9A24B", "#7E6BA8",
    "#3B8EA5", "#C4625A", "#6E7F80", "#D18D47", "#5A6B8C",
]


def infer_printed(name="", explicit=None):
    """Return True unless explicitly marked non-printed (Bambu Studio treats all model parts uniformly)."""
    if explicit is not None:
        return bool(explicit)
    return True
# Backwards-compatible aliases to workspace.threemf primitives
_local = threemf.local_tag
_mat_identity = threemf.mat_identity
_parse_3mf_transform = threemf.parse_transform
_mat_mul = threemf.mat_mul
_set_xml_meta = threemf.set_meta


def _convex_hull_2d(verts_flat):
    """Return 2D XY convex hull [[x, y], ...] of flat [x,y,z,...] vertices (Andrew's monotone chain)."""
    n = len(verts_flat)
    if n < 9:
        return []
    # Quantize to 0.1 mm grid so even 200k-vertex meshes reduce to a compact unique point set in <2 ms
    uniq = set()
    for i in range(0, n, 3):
        uniq.add((round(verts_flat[i], 1), round(verts_flat[i + 1], 1)))
    if len(uniq) < 3:
        return [[x, y] for x, y in sorted(uniq)]
    pts = sorted(uniq)

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    return [[round(p[0], 2), round(p[1], 2)] for p in hull]


def _apply_mat(m, verts_flat):
    """Apply 4x4 matrix to flat [x0,y0,z0, ...] float array; returns (new_array, bbox6)."""
    out = array.array("f", [0.0] * len(verts_flat))
    m0, m1, m2, m3 = m[0], m[1], m[2], m[3]
    m4, m5, m6, m7 = m[4], m[5], m[6], m[7]
    m8, m9, m10, m11 = m[8], m[9], m[10], m[11]
    minx = miny = minz = float("inf")
    maxx = maxy = maxz = float("-inf")
    for i in range(0, len(verts_flat), 3):
        x, y, z = verts_flat[i], verts_flat[i + 1], verts_flat[i + 2]
        nx = m0 * x + m1 * y + m2 * z + m3
        ny = m4 * x + m5 * y + m6 * z + m7
        nz = m8 * x + m9 * y + m10 * z + m11
        out[i] = nx
        out[i + 1] = ny
        out[i + 2] = nz
        if nx < minx: minx = nx
        if ny < miny: miny = ny
        if nz < minz: minz = nz
        if nx > maxx: maxx = nx
        if ny > maxy: maxy = ny
        if nz > maxz: maxz = nz
    if minx == float("inf"):
        return out, [0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    return out, [round(minx, 3), round(miny, 3), round(minz, 3),
                 round(maxx, 3), round(maxy, 3), round(maxz, 3)]


def _hex_to_rgb_bytes(hx):
    """Convert '#RRGGBB' hex string to 3-byte RGB bytes object."""
    s = (hx or "#888888").lstrip("#")
    if len(s) >= 6:
        try:
            return bytes((int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16)))
        except ValueError:
            pass
    return b"\x88\x88\x88"


def _decode_paint_color(tok):
    """Decode Bambu Studio / PrusaSlicer hex `paint_color` bit-tree into dominant 1-based extruder (0 = unpainted).

    Nibbles are consumed right-to-left (least significant hex char first):
      split_type = nib & 3
        0: leaf -> state = nib >> 2; if state == 3, continuation nibbles add 15 while == 15, then +n to base 3
        1..3: subdivided triangle with (split_type + 1) equal-area child subtrees
    """
    if not tok:
        return 0
    idx = len(tok) - 1
    weights = {}

    def read_nib():
        nonlocal idx
        if idx < 0:
            return 0
        c = tok[idx]
        idx -= 1
        return int(c, 16)

    def walk(area):
        nib = read_nib()
        split_type = nib & 3
        if split_type == 0:
            state = nib >> 2
            if state == 3:
                ext = 3
                while True:
                    n = read_nib()
                    if n == 15:
                        ext += 15
                    else:
                        ext += n
                        break
            else:
                ext = state
            weights[ext] = weights.get(ext, 0.0) + area
        else:
            n_children = split_type + 1
            child_area = area / n_children
            for _ in range(n_children):
                walk(child_area)

    try:
        walk(1.0)
    except ValueError:
        return 0
    if not weights:
        return 0
    best_ext = max(weights.items(), key=lambda kv: kv[1])[0]
    return best_ext if 0 <= best_ext <= 255 else 0


def _parse_model_xml(xml_bytes):
    """Parse one 3MF .model XML into objects dict {id: {name, mesh:(verts, indices, paint_exts), components:[...], pid, pindex}}."""
    has_paint_attr = b"paint_color" in xml_bytes
    root = ET.fromstring(xml_bytes)
    objects = {}
    build_items = []
    base_colors = {}   # (pid, idx) -> #RRGGBB
    pc_cache = {} if has_paint_attr else None

    for el in root:
        tag = _local(el.tag)
        if tag == "resources":
            for child in el:
                ctag = _local(child.tag)
                if ctag == "basematerials":
                    pid = child.get("id")
                    for bi, b in enumerate(child):
                        if _local(b.tag) == "base" and b.get("displaycolor"):
                            base_colors[(pid, bi)] = normalize_hex(b.get("displaycolor")[:7])
                elif ctag == "object":
                    oid = child.get("id")
                    obj_rec = {
                        "id": oid,
                        "name": child.get("name") or "",
                        "pid": child.get("pid"),
                        "pindex": child.get("pindex"),
                        "mesh": None,
                        "components": [],
                    }
                    for sub in child:
                        stag = _local(sub.tag)
                        if stag == "mesh":
                            verts = array.array("f")
                            idxs = array.array("I")
                            paint_exts = None
                            for mchild in sub:
                                mtag = _local(mchild.tag)
                                if mtag == "vertices":
                                    for v in mchild:
                                        verts.append(float(v.get("x")))
                                        verts.append(float(v.get("y")))
                                        verts.append(float(v.get("z")))
                                elif mtag == "triangles":
                                    if has_paint_attr:
                                        tri_idx = 0
                                        for t in mchild:
                                            idxs.append(int(t.get("v1")))
                                            idxs.append(int(t.get("v2")))
                                            idxs.append(int(t.get("v3")))
                                            pc = t.get("paint_color")
                                            if pc:
                                                e = pc_cache.get(pc)
                                                if e is None:
                                                    e = _decode_paint_color(pc)
                                                    pc_cache[pc] = e
                                                if paint_exts is None and e != 0:
                                                    paint_exts = array.array("B", [0]) * tri_idx
                                                if paint_exts is not None:
                                                    paint_exts.append(e)
                                            elif paint_exts is not None:
                                                paint_exts.append(0)
                                            tri_idx += 1
                                    else:
                                        for t in mchild:
                                            idxs.append(int(t.get("v1")))
                                            idxs.append(int(t.get("v2")))
                                            idxs.append(int(t.get("v3")))
                            if verts and idxs:
                                obj_rec["mesh"] = (verts, idxs, paint_exts)
                        elif stag == "components":
                            for comp in sub:
                                if _local(comp.tag) != "component":
                                    continue
                                ppath = None
                                for ak, av in comp.attrib.items():
                                    if _local(ak) == "path":
                                        ppath = av.lstrip("/")
                                obj_rec["components"].append({
                                    "objectid": comp.get("objectid"),
                                    "path": ppath,
                                    "transform": _parse_3mf_transform(comp.get("transform")),
                                })
                    objects[oid] = obj_rec
        elif tag == "build":
            for item in el:
                if _local(item.tag) == "item":
                    build_items.append({
                        "objectid": item.get("objectid"),
                        "transform": _parse_3mf_transform(item.get("transform")),
                    })
    return objects, build_items, base_colors


def _parse_model_settings_parts(xml_bytes):
    """Extract object and part names + extruder slots from Metadata/model_settings.config."""
    obj_meta = {}   # object_id -> {name, extruder, parts: {part_id: {name, extruder}}}
    if not xml_bytes:
        return obj_meta
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return obj_meta
    for obj in root.findall("object"):
        oid = obj.get("id")
        if not oid:
            continue
        md = {m.get("key"): m.get("value") for m in obj.findall("metadata")}
        parts = {}
        for pt in obj.findall("part"):
            pid = pt.get("id")
            pmd = {m.get("key"): m.get("value") for m in pt.findall("metadata")}
            if pid:
                pr_val = pmd.get("printed")
                parts[pid] = {
                    "name": pmd.get("name") or "",
                    "extruder": int(pmd["extruder"]) if (pmd.get("extruder") or "").isdigit() else None,
                    "subtype": pt.get("subtype") or "normal_part",
                    "printed": None if pr_val is None else (pr_val.lower() not in ("0", "false", "no")),
                }
        opr = md.get("printed")
        obj_meta[oid] = {
            "name": md.get("name") or "",
            "extruder": int(md["extruder"]) if (md.get("extruder") or "").isdigit() else None,
            "printed": None if opr is None else (opr.lower() not in ("0", "false", "no")),
            "hidden": (md.get("bam_hidden") or "").lower() == "true",
            "parked": (md.get("bam_parked") or "").lower() == "true",
            "parts": parts,
        }
    return obj_meta


def _parse_assembly_steps_json(raw_bytes, ordered_oids, parts):
    """Parse Bambu Studio `Metadata/assembly_step.json` (AssemblyTreeJson.cpp v1 schema).

    Maps each step node's descendant `(object_idx, volume_idx)` leaves back to loaded `part_ids`.
    Returns a normalized list of step dicts `[{id, label, part_ids, object_ids, source}]`.
    """
    if not raw_bytes:
        return []
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    raw_nodes = data.get("nodes")
    if not isinstance(raw_nodes, list) or not raw_nodes:
        return []

    by_id = {}
    for idx, nd in enumerate(raw_nodes):
        if not isinstance(nd, dict):
            continue
        nid = nd.get("id")
        if nid is None or int(nid) < 0:
            nid = idx
        by_id[int(nid)] = nd

    roots = data.get("roots")
    if not isinstance(roots, list) or not roots:
        roots = [nid for nid, nd in by_id.items() if int(nd.get("parent_id", -1)) < 0]

    # Map (oid, vol_idx) and oid -> part_ids
    parts_by_oid = {}
    parts_by_oid_vol = {}
    for p in (parts or ()):
        oid = str(p.get("object_id") or "")
        pid = str(p.get("id") or "")
        vid = int(p.get("volume_id") or 0)
        if oid and pid:
            parts_by_oid.setdefault(oid, []).append(pid)
            parts_by_oid_vol.setdefault((oid, vid), []).append(pid)

    def collect_leaves(nid, seen=None):
        if seen is None:
            seen = set()
        if nid in seen or nid not in by_id:
            return []
        seen.add(nid)
        nd = by_id[nid]
        out = []
        oidx = int(nd.get("object_idx", -1))
        vidx = int(nd.get("volume_idx", -1))
        if 0 <= oidx < len(ordered_oids):
            oid = str(ordered_oids[oidx])
            if vidx >= 0 and (oid, vidx) in parts_by_oid_vol:
                for pid in parts_by_oid_vol[(oid, vidx)]:
                    out.append((oid, pid))
            else:
                for pid in parts_by_oid.get(oid, ()):
                    out.append((oid, pid))
        for cid in (nd.get("children") or ()):
            try:
                out.extend(collect_leaves(int(cid), seen))
            except (TypeError, ValueError):
                pass
        return out

    # Step containers are root nodes (or children of a single wrapper root if only 1 root holds step children)
    step_root_ids = [int(r) for r in roots if int(r) in by_id]
    if len(step_root_ids) == 1:
        r0 = by_id[step_root_ids[0]]
        ch0 = [int(c) for c in (r0.get("children") or ()) if int(c) in by_id]
        if ch0 and all(int(by_id[c].get("object_idx", -1)) < 0 for c in ch0):
            step_root_ids = ch0

    steps = []
    for idx, sid in enumerate(step_root_ids, 1):
        nd = by_id[sid]
        pairs = collect_leaves(sid)
        pids = []
        oids = []
        seen_p = set()
        seen_o = set()
        for oid, pid in pairs:
            if pid not in seen_p:
                seen_p.add(pid)
                pids.append(pid)
            if oid not in seen_o:
                seen_o.add(oid)
                oids.append(oid)
        if not pids:
            continue
        lbl = str(nd.get("label") or "").strip() or ("Step %d" % idx)
        steps.append({
            "id": str(nd.get("uid") or ("step_%d" % idx)),
            "label": lbl,
            "part_ids": pids,
            "object_ids": oids,
            "source": "bambu",
        })
    return steps


def _parse_model_settings_assemble(xml_bytes):
    """Parse Bambu Studio `<assemble><assemble_item .../></assemble>` from Metadata/model_settings.config.

    Returns `(instance_map, volume_map)` matching `bbs_3mf.cpp::_handle_start_assemble_item`:
      - `instance_map[(object_id, instance_id)] = {"transform": mat16, "offset": [ox, oy, oz]}`
      - `volume_map[(object_id, volume_id)] = mat16`
    """
    inst_map = {}
    vol_map = {}
    if not xml_bytes:
        return inst_map, vol_map
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return inst_map, vol_map
    asm_el = root.find("assemble")
    if asm_el is None:
        return inst_map, vol_map
    for item in asm_el.findall("assemble_item"):
        oid = str(item.get("object_id") or "").strip()
        if not oid:
            continue
        t_str = item.get("transform")
        mat = _parse_3mf_transform(t_str) if t_str else _mat_identity()
        vol_attr = item.get("volume_id")
        if vol_attr is not None and str(vol_attr).strip() != "":
            try:
                vid = int(vol_attr)
                if vid >= 0:
                    vol_map[(oid, vid)] = mat
            except ValueError:
                pass
        else:
            try:
                iid = int(item.get("instance_id") or 0)
            except ValueError:
                iid = 0
            ofs = [0.0, 0.0, 0.0]
            ofs_str = item.get("offset")
            if ofs_str:
                toks = ofs_str.split()
                if len(toks) >= 3:
                    try:
                        ofs = [float(toks[0]), float(toks[1]), float(toks[2])]
                    except ValueError:
                        ofs = [0.0, 0.0, 0.0]
            inst_map[(oid, iid)] = {"transform": mat, "offset": ofs}
    return inst_map, vol_map


def _parse_model_settings_plates(xml_bytes):
    """Extract Bambu Studio <plate> definitions from Metadata/model_settings.config."""
    plates = []
    if not xml_bytes:
        return plates
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return plates
    for idx, pl in enumerate(root.findall("plate"), 1):
        md = {m.get("key"): m.get("value") for m in pl.findall("metadata")}
        try:
            pnum = int(md.get("plater_id") or idx)
        except ValueError:
            pnum = idx
        obj_ids = []
        for inst in pl.findall("model_instance"):
            imd = {m.get("key"): m.get("value") for m in inst.findall("metadata")}
            oid = imd.get("object_id")
            if oid and oid not in obj_ids:
                obj_ids.append(oid)
        def _opt_float(val):
            try:
                return float(val) if val is not None and str(val).strip() != "" else None
            except ValueError:
                return None

        plates.append({
            "plate_num": pnum,
            "name": (md.get("plater_name") or "").strip() or ("Plate %d" % pnum),
            "object_ids": obj_ids,
            "gcode_file": (md.get("gcode_file") or "").lstrip("/") or None,
            "thumb_file": (md.get("thumbnail_file") or "").lstrip("/") or None,
            "keep_empty": md.get("bam_keep_empty") == "true",
            "origin_x": _opt_float(md.get("bam_origin_x")),
            "origin_y": _opt_float(md.get("bam_origin_y")),
        })
    return plates


def _parse_slice_info_plates(xml_bytes):
    """Extract per-plate print time prediction (seconds) and weight (grams) from Metadata/slice_info.config."""
    info = {}
    if not xml_bytes:
        return info
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return info
    for idx, pl in enumerate(root.findall("plate"), 1):
        md = {m.get("key"): m.get("value") for m in pl.findall("metadata")}
        try:
            pnum = int(md.get("index") or idx)
        except ValueError:
            pnum = idx
        pred = None
        wt = None
        try:
            if md.get("prediction"):
                pred = int(round(float(md["prediction"])))
        except ValueError:
            pass
        try:
            if md.get("weight"):
                wt = round(float(md["weight"]), 1)
        except ValueError:
            pass
        info[pnum] = {"prediction_s": pred, "weight_g": wt}
    return info


def _build_preview_parts_for_plate(obj_ids, obj_meta, fil_cols):
    """Build lightweight metadata-only part previews for a plate from model_settings.config (<1ms)."""
    if not obj_ids:
        return []
    out = []
    for idx, oid in enumerate(obj_ids, 1):
        oid_s = str(oid)
        om = obj_meta.get(oid_s) or {}
        name = str(om.get("name") or "").strip()
        colors = []
        parts_map = om.get("parts") or {}
        for _, pinfo in parts_map.items():
            sub = str(pinfo.get("subtype") or "normal_part")
            if sub not in ("normal_part", ""):
                continue
            if pinfo.get("printed") is False:
                continue
            if not name and pinfo.get("name"):
                name = str(pinfo["name"]).strip()
            ext = pinfo.get("extruder")
            if ext is None:
                ext = om.get("extruder")
            if ext and 1 <= int(ext) <= len(fil_cols):
                hx = str(fil_cols[int(ext) - 1] or "").strip().upper()
                if hx and not hx.startswith("#"):
                    hx = "#" + hx
                if hx and hx not in colors:
                    colors.append(hx[:7])
        if not colors:
            ext = om.get("extruder") or 1
            if 1 <= int(ext) <= len(fil_cols):
                hx = str(fil_cols[int(ext) - 1] or "").strip().upper()
                if hx and not hx.startswith("#"):
                    hx = "#" + hx
                if hx:
                    colors.append(hx[:7])
        if not colors:
            colors = ["#60708A"]
        out.append({
            "key": "obj:%s" % oid_s,
            "object_id": oid_s,
            "part_ids": [],
            "name": name or ("Part %d" % idx),
            "colors": colors,
            "hidden": bool(om.get("hidden")),
            "parked": bool(om.get("parked")),
        })
    return out


def inspect_3mf_plates(path):
    """Inspect all plates inside a Bambu Studio .3mf / .gcode.3mf without parsing full meshes."""
    ap = os.path.abspath(os.path.expanduser(path))
    if not ap.lower().endswith(".3mf") or not zipfile.is_zipfile(ap):
        return [{
            "plate_num": 1,
            "name": os.path.splitext(os.path.basename(ap))[0],
            "object_ids": None,
            "has_gcode": False,
            "gcode_file": None,
            "thumb_file": None,
            "prediction_s": None,
            "weight_g": None,
            "object_count": None,
            "preview_parts": [],
        }]
    with zipfile.ZipFile(ap) as z:
        names = set(z.namelist())
        ms_bytes = z.read("Metadata/model_settings.config") if "Metadata/model_settings.config" in names else None
        ms_plates = _parse_model_settings_plates(ms_bytes)
        obj_meta = _parse_model_settings_parts(ms_bytes)
        fil_cols = []
        if "Metadata/project_settings.config" in names:
            try:
                pcfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8", errors="replace"))
                if isinstance(pcfg, dict) and isinstance(pcfg.get("filament_colour"), list):
                    fil_cols = pcfg["filament_colour"]
            except Exception:
                pass
        si_map = _parse_slice_info_plates(
            z.read("Metadata/slice_info.config") if "Metadata/slice_info.config" in names else None
        )
        gcode_entries = sorted(n for n in names if n.startswith("Metadata/plate_") and n.endswith(".gcode"))

        if not ms_plates:
            # Synthesize plate entries from Metadata/plate_*.gcode or a single default plate
            if gcode_entries:
                for ge in gcode_entries:
                    m = re.search(r"plate_(\d+)\.gcode$", ge)
                    pnum = int(m.group(1)) if m else 1
                    ms_plates.append({
                        "plate_num": pnum,
                        "name": "Plate %d" % pnum,
                        "object_ids": None,
                        "gcode_file": ge,
                        "thumb_file": None,
                    })
            else:
                ms_plates.append({
                    "plate_num": 1,
                    "name": os.path.splitext(os.path.basename(ap))[0],
                    "object_ids": None,
                    "gcode_file": None,
                    "thumb_file": None,
                })

        out = []
        for pl in ms_plates:
            pnum = pl["plate_num"]
            gc = pl.get("gcode_file")
            if not gc or gc not in names:
                cand = "Metadata/plate_%d.gcode" % pnum
                gc = cand if cand in names else None
            th = None
            for cand in (
                "Metadata/plate_%d_small.png" % pnum,
                pl.get("thumb_file") or "",
                "Metadata/plate_%d.png" % pnum,
                "Metadata/plate_no_light_%d.png" % pnum,
                "Metadata/top_%d.png" % pnum,
            ):
                if cand and cand in names:
                    th = cand
                    break
            si = si_map.get(pnum) or {}
            # Skip empty placeholder plates left by single-plate Bambu Studio CLI exports,
            # while keeping explicitly user-created empty plates (bam_keep_empty="true")
            if not gc and not pl.get("keep_empty") and pl["object_ids"] is not None and len(pl["object_ids"]) == 0:
                continue
            prev_parts = _build_preview_parts_for_plate(pl["object_ids"], obj_meta, fil_cols)
            out.append({
                "plate_num": pnum,
                "name": pl["name"],
                "object_ids": pl["object_ids"],
                "has_gcode": bool(gc),
                "gcode_file": gc,
                "thumb_file": th,
                "prediction_s": si.get("prediction_s"),
                "weight_g": si.get("weight_g"),
                "object_count": len(pl["object_ids"]) if pl["object_ids"] is not None else None,
                "preview_parts": prev_parts,
            })
        return out


def read_3mf_entry(path, entry_name):
    """Read a binary entry (such as a plate thumbnail PNG) from a .3mf archive."""
    if not path or not entry_name or not zipfile.is_zipfile(path):
        return None
    with zipfile.ZipFile(path) as z:
        if entry_name in z.namelist():
            return z.read(entry_name)
    return None


def _bed_mm_from_project_cfg(cfg):
    """Extract `(bed_w, bed_h)` from Bambu Studio `project_settings.config` `printable_area`, or None."""
    if not isinstance(cfg, dict):
        return None
    area = cfg.get("printable_area")
    if isinstance(area, list) and len(area) >= 3:
        xs, ys = [], []
        for pt in area:
            parts = str(pt or "").lower().split("x")
            if len(parts) != 2:
                continue
            try:
                xs.append(float(parts[0]))
                ys.append(float(parts[1]))
            except ValueError:
                return None
        if xs and ys:
            w, h = max(xs) - min(xs), max(ys) - min(ys)
            if w > 0.0 and h > 0.0:
                return (w, h)
    return None


def _load_3mf(path, plate_num=None, bed_mm=None, use_assemble=False, xml_overrides=None):
    """Load a multi-object .3mf into normalized assembly dict + binary mesh buffers.

    When `plate_num` is given on a multi-plate Bambu Studio .3mf, loads only the objects
    assigned to that plate and shifts the plate's Bambu grid offset (`bed_mm * 1.2` steps)
    back to `[0..bed_w, 0..bed_h]` build-plate coordinates so it aligns 1:1 with
    `Metadata/plate_N.gcode`.

    When `use_assemble=True`, loads all objects across all plates using Bambu Studio's
    `<assemble>` instance & per-volume transforms from `Metadata/model_settings.config`
    (`M_world = M_inst_assemble * M_vol_assemble`, falling back to print transforms when unset).
    """
    ov = xml_overrides if isinstance(xml_overrides, dict) else {}
    with zipfile.ZipFile(path) as z:
        names = set(z.namelist())
        if "3D/3dmodel.model" not in names and "3D/3dmodel.model" not in ov:
            raise ValueError("3D/3dmodel.model not found in %s" % path)

        def read_entry(entry_name):
            if entry_name in ov and ov[entry_name] is not None:
                return ov[entry_name]
            return z.read(entry_name) if entry_name in names else None

        cfg = {}
        cfg_bytes = read_entry("Metadata/project_settings.config")
        if cfg_bytes:
            try:
                cfg = json.loads(cfg_bytes)
            except ValueError:
                pass
        fil_cols = cfg.get("filament_colour") or []
        fil_types = cfg.get("filament_type") or []
        fil_ids = cfg.get("filament_settings_id") or []

        ms_bytes = read_entry("Metadata/model_settings.config")
        asm_steps_bytes = read_entry("Metadata/assembly_step.json") if use_assemble else None
        ms_meta = _parse_model_settings_parts(ms_bytes)
        ms_plates = _parse_model_settings_plates(ms_bytes) if (plate_num is not None or use_assemble) else []
        asm_inst_map, asm_vol_map = _parse_model_settings_assemble(ms_bytes) if use_assemble else ({}, {})
        oid_to_plate = {}
        if use_assemble:
            for pl_rec in ms_plates:
                for p_oid in (pl_rec.get("object_ids") or ()):
                    oid_to_plate.setdefault(str(p_oid), int(pl_rec["plate_num"]))

        model_cache = {}

        def get_model(mpath):
            mpath = mpath.lstrip("/")
            if mpath not in model_cache:
                raw_m = read_entry(mpath)
                if raw_m is None:
                    model_cache[mpath] = ({}, [], {})
                else:
                    model_cache[mpath] = _parse_model_xml(raw_m)
            return model_cache[mpath]

        root_objs, build_items, root_base_colors = get_model("3D/3dmodel.model")
        if not build_items:
            build_items = [{"objectid": oid, "transform": _mat_identity()} for oid in root_objs]

        # Optional per-plate filtering + Bambu multi-plate grid normalization (bed_mm * 1.2 plate step)
        from workspace import layout as _layout
        eff_bed_mm = bed_mm if bed_mm is not None else (_bed_mm_from_project_cfg(cfg) or _layout.DEFAULT_BED_MM)
        plate_offset = (0.0, 0.0)
        allow_empty_plate = False
        if plate_num is not None and not use_assemble:
            target_pl = next((pl for pl in ms_plates if pl["plate_num"] == int(plate_num)), None)
            if target_pl is not None and target_pl.get("object_ids") is not None and len(target_pl["object_ids"]) == 0:
                build_items = []
                allow_empty_plate = True
            elif target_pl and target_pl.get("object_ids"):
                allowed_oids = set(target_pl["object_ids"])
                filtered = [it for it in build_items if it["objectid"] in allowed_oids]
                if filtered:
                    build_items = filtered
                    po_x, po_y = (0.0, 0.0)
                    if target_pl.get("origin_x") is not None and target_pl.get("origin_y") is not None:
                        po_x, po_y = (float(target_pl["origin_x"]), float(target_pl["origin_y"]))
                    elif int(plate_num) != 1:
                        # Exclude off-bed parked objects when inferring the Bambu multi-plate grid cell
                        # so parked overflow copies never skew the plate offset and shift legal originals off-bed!
                        active_items = [
                            it for it in build_items
                            if not (ms_meta.get(it["objectid"]) or {}).get("parked")
                        ] or build_items
                        xs = [it["transform"][3] for it in active_items]
                        ys = [it["transform"][7] for it in active_items]
                        mx = sum(xs) / len(xs)
                        my = sum(ys) / len(ys)
                        step_x, step_y = _layout.plate_stride_xy(eff_bed_mm)
                        cx_bed, cy_bed = _layout.bed_center_xy(eff_bed_mm)
                        col = round((mx - cx_bed) / step_x)
                        row = round((my - cy_bed) / step_y)
                        po_x, po_y = (col * step_x, row * step_y)
                    if po_x != 0.0 or po_y != 0.0:
                        plate_offset = (po_x, po_y)
                        shifted = []
                        for it in build_items:
                            m = list(it["transform"])
                            m[3] -= plate_offset[0]
                            m[7] -= plate_offset[1]
                            shifted.append({"objectid": it["objectid"], "transform": m})
                        build_items = shifted

        parts = []
        buffers = {}
        fil_norm_hex = [normalize_hex(c, "#DCDCDC") for c in fil_cols]
        fil_rgb_bytes = [_hex_to_rgb_bytes(c) for c in fil_norm_hex]

        def emit_mesh(part_key, name, verts, idxs, mat, extruder, default_hex, obj_id, sub_part_id, printed=None,
                      hidden=False, parked=False, paint_exts=None, instance_id=0, volume_id=0,
                      part_plate_num=None, assemble_offset=None, inst_mat=None):
            t_verts, bbox = _apply_mat(mat, verts)
            # Determine initial color & finish
            hx = default_hex
            fin = "satin"
            fil_label = ""
            mat_type = "PLA"
            if extruder is not None and 1 <= extruder <= len(fil_cols):
                hx = fil_norm_hex[extruder - 1]
                ft = fil_types[extruder - 1] if extruder - 1 < len(fil_types) else "PLA"
                fid = fil_ids[extruder - 1] if extruder - 1 < len(fil_ids) else ft
                fin = infer_finish(str(fid), str(ft), "")
                fil_label = str(fid)
                mat_type = str(ft or "PLA")

            n_tris = len(idxs) // 3
            pcol_tail = b""
            has_vertex_colors = False
            paint_colors = None
            paint_extruders = None
            paint_ext_max_z = None
            if paint_exts is not None and len(paint_exts) == n_tris and fil_rgb_bytes:
                def_rgb = _hex_to_rgb_bytes(hx)
                lut_bytes = [def_rgb] * 256
                lut_hex = [hx] * 256
                for fi, rgb_b in enumerate(fil_rgb_bytes, 1):
                    if fi < 256:
                        lut_bytes[fi] = rgb_b
                        lut_hex[fi] = fil_norm_hex[fi - 1]
                used_exts = set(paint_exts.tobytes())
                used_hex = []
                seen_hex = set()
                resolved_exts = []
                seen_ext_nums = set()
                for ue in sorted(used_exts):
                    uh = lut_hex[ue]
                    if uh not in seen_hex:
                        seen_hex.add(uh)
                        used_hex.append(uh)
                    ext_num = int(ue) if ue > 0 else int(extruder or 1)
                    if ext_num not in seen_ext_nums:
                        seen_ext_nums.add(ext_num)
                        resolved_exts.append(ext_num)
                if len(used_hex) > 1:
                    tri_rgb = b"".join(map(lut_bytes.__getitem__, paint_exts))
                    pcol_tail = b"PCOL" + struct.pack("<I", n_tris) + tri_rgb
                    has_vertex_colors = True
                    paint_colors = used_hex
                    paint_extruders = sorted(resolved_exts)
                    # Record actual max Z per painted extruder so pre-slice prime tower height
                    # reflects the highest color-swap layer instead of assuming every color reaches bbox[5].
                    base_ext = int(extruder or 1)
                    ext_z = {}
                    step = max(1, n_tris // 80000)
                    for ti in range(0, n_tris, step):
                        ue = paint_exts[ti]
                        en = ue if ue > 0 else base_ext
                        bi = ti * 3
                        z0 = t_verts[idxs[bi] * 3 + 2]
                        z1 = t_verts[idxs[bi + 1] * 3 + 2]
                        z2 = t_verts[idxs[bi + 2] * 3 + 2]
                        tz = z0 if (z0 >= z1 and z0 >= z2) else (z1 if z1 >= z2 else z2)
                        prev_z = ext_z.get(en)
                        if prev_z is None or tz > prev_z:
                            ext_z[en] = tz
                    if ext_z:
                        paint_ext_max_z = {str(k): round(float(v), 3) for k, v in sorted(ext_z.items())}
                elif len(used_hex) == 1:
                    hx = used_hex[0]
                    if resolved_exts:
                        paint_extruders = sorted(resolved_exts)

            cx = round((bbox[0] + bbox[3]) / 2.0, 3)
            cy = round((bbox[1] + bbox[4]) / 2.0, 3)
            cz = round((bbox[2] + bbox[5]) / 2.0, 3)
            part_rec = {
                "id": part_key,
                "name": name or part_key,
                "object_id": obj_id,
                "part_id": sub_part_id,
                "extruder": extruder,
                "printed": infer_printed(name or part_key, printed),
                "hidden": bool(hidden),
                "parked": bool(parked),
                "material": mat_type,
                "color_hex": hx,
                "finish": fin,
                "filament": fil_label,
                "bbox": bbox,
                "hull_2d": _convex_hull_2d(t_verts),
                "center": [cx, cy, cz],
                "vertex_count": len(t_verts) // 3,
                "triangle_count": n_tris,
                "indexed": True,
            }
            if has_vertex_colors:
                part_rec["has_vertex_colors"] = True
                part_rec["paint_colors"] = paint_colors
            if paint_extruders:
                part_rec["paint_extruders"] = paint_extruders
            if paint_ext_max_z:
                part_rec["paint_ext_max_z"] = paint_ext_max_z
            if use_assemble:
                part_rec["instance_id"] = int(instance_id)
                part_rec["volume_id"] = int(volume_id)
                part_rec["buf_mat"] = [round(float(v), 6) for v in mat]
                part_rec["asm_mat"] = [round(float(v), 6) for v in mat]
                part_rec["buf_bbox"] = list(bbox)
                if inst_mat is not None:
                    part_rec["buf_inst_mat"] = [round(float(v), 6) for v in inst_mat]
                if part_plate_num is not None:
                    part_rec["plate_num"] = int(part_plate_num)
                if assemble_offset is not None:
                    part_rec["assemble_offset"] = [round(float(v), 3) for v in assemble_offset[:3]]
            parts.append(part_rec)
            # Pack binary payload: [uint32 n_verts][uint32 n_indices][float32...][uint32...][optional PCOL tail]
            header = struct.pack("<II", len(t_verts) // 3, len(idxs))
            buffers[part_key] = header + t_verts.tobytes() + idxs.tobytes() + pcol_tail

        counter = 0

        def walk(mpath, oid, mat, top_oid, top_meta, inherited_ext, instance_id=0, volume_id=0,
                 part_plate_num=None, assemble_offset=None, inst_mat=None):
            nonlocal counter
            objs, _, bcols = get_model(mpath)
            obj = objs.get(oid)
            if not obj:
                return
            om = ms_meta.get(oid) if mpath == "3D/3dmodel.model" else None
            if om:
                top_oid = oid
                top_meta = om
                if om.get("extruder") is not None:
                    inherited_ext = om["extruder"]

            if obj["mesh"] is not None:
                counter += 1
                sub_meta = (top_meta.get("parts") or {}).get(oid) if top_meta else None
                if sub_meta and sub_meta.get("subtype") not in ("normal_part", ""):
                    # Skip modifier / negative volumes from visual render
                    if sub_meta.get("subtype") in ("negative_part", "modifier_part", "support_blocker", "support_enforcer"):
                        return
                ext = (sub_meta.get("extruder") if sub_meta and sub_meta.get("extruder") is not None else inherited_ext)
                name = (
                    (sub_meta.get("name") if sub_meta else "")
                    or (top_meta.get("name") if top_meta else "")
                    or obj.get("name")
                    or ("part_%d" % counter)
                )
                def_hex = DEFAULT_PART_COLORS[(counter - 1) % len(DEFAULT_PART_COLORS)]
                if obj.get("pid") and obj.get("pindex") is not None:
                    try:
                        def_hex = bcols.get((obj["pid"], int(obj["pindex"])),
                                            root_base_colors.get((obj["pid"], int(obj["pindex"])), def_hex))
                    except ValueError:
                        pass
                pkey = "p%d_%s_%s" % (counter, top_oid or oid, oid)
                pr_flag = sub_meta.get("printed") if sub_meta and sub_meta.get("printed") is not None else (
                    top_meta.get("printed") if top_meta else None
                )
                hid_flag = bool(top_meta.get("hidden")) if top_meta else False
                prk_flag = bool(top_meta.get("parked")) if top_meta else False
                eff_mat = mat
                if use_assemble and mpath == "3D/3dmodel.model" and (str(top_oid or oid), 0) in asm_vol_map:
                    eff_mat = _mat_mul(mat, asm_vol_map[(str(top_oid or oid), 0)])
                emit_mesh(pkey, name, obj["mesh"][0], obj["mesh"][1], eff_mat, ext, def_hex, top_oid or oid, oid,
                          printed=pr_flag, hidden=hid_flag, parked=prk_flag, paint_exts=obj["mesh"][2],
                          instance_id=instance_id, volume_id=volume_id,
                          part_plate_num=part_plate_num, assemble_offset=assemble_offset, inst_mat=inst_mat)

            for c_idx, comp in enumerate(obj["components"]):
                cpath = comp["path"] or mpath
                vol_mat = comp["transform"]
                child_vol_id = c_idx if mpath == "3D/3dmodel.model" else volume_id
                if use_assemble and mpath == "3D/3dmodel.model":
                    ov_vmat = asm_vol_map.get((str(top_oid or oid), c_idx))
                    if ov_vmat is not None:
                        vol_mat = ov_vmat
                cmat = _mat_mul(mat, vol_mat)
                walk(cpath, comp["objectid"], cmat, top_oid, top_meta, inherited_ext,
                     instance_id=instance_id, volume_id=child_vol_id,
                     part_plate_num=part_plate_num, assemble_offset=assemble_offset, inst_mat=inst_mat)

        inst_counts = {}
        for item in build_items:
            oid = str(item["objectid"])
            inst_idx = inst_counts.get(oid, 0)
            inst_counts[oid] = inst_idx + 1
            inst_mat = item["transform"]
            asm_ofs = None
            if use_assemble:
                ai = asm_inst_map.get((oid, inst_idx))
                if ai is not None:
                    inst_mat = ai["transform"]
                    asm_ofs = ai["offset"]
                else:
                    asm_ofs = [0.0, 0.0, 0.0]
            walk("3D/3dmodel.model", oid, inst_mat, oid,
                 ms_meta.get(oid), (ms_meta.get(oid) or {}).get("extruder"),
                 instance_id=inst_idx, volume_id=0,
                 part_plate_num=oid_to_plate.get(oid) if use_assemble else None,
                 assemble_offset=asm_ofs, inst_mat=inst_mat)

    if not parts and not allow_empty_plate:
        raise ValueError("no renderable meshes found in %s (note: --min-save .gcode.3mf files strip 3D meshes)" % path)
    from workspace import layout as _layout
    extra_meta = {
        "filament_colours": fil_cols,
        "filament_types": fil_types,
        "filament_settings_id": fil_ids,
        "bed_type": str(cfg.get("curr_bed_type") or "Textured PEI Plate"),
        "prime_tower_cfg": _layout.extract_prime_tower_cfg(cfg),
    }
    if use_assemble:
        extra_meta["has_bambu_assemble"] = bool(asm_inst_map or asm_vol_map)
        ordered_oids = []
        for it in build_items:
            oid_s = str(it["objectid"])
            if oid_s not in ordered_oids:
                ordered_oids.append(oid_s)
        bambu_steps = _parse_assembly_steps_json(
            asm_steps_bytes, ordered_oids, parts
        )
        extra_meta["assembly_steps"] = bambu_steps
        extra_meta["has_bambu_steps"] = bool(bambu_steps)
    return _finalize_assembly(path, "3mf", parts, buffers, extra=extra_meta)


def _parse_stl(path):
    """Parse binary or ASCII STL into flat Float32 vertex array (3 vertices per triangle)."""
    raw = open(path, "rb").read()
    verts = array.array("f")
    # Check binary STL size match first (80 header + 4 count + 50 * n)
    if len(raw) >= 84:
        n_tris = struct.unpack_from("<I", raw, 80)[0]
        if 84 + n_tris * 50 == len(raw) and n_tris > 0:
            off = 84
            for _ in range(n_tris):
                # skip 3 normal floats (12 bytes), read 9 vertex floats (36 bytes), skip 2 attr bytes
                vals = struct.unpack_from("<9f", raw, off + 12)
                verts.extend(vals)
                off += 50
            return verts
    # Fallback: ASCII STL
    text = raw.decode("utf-8", "replace")
    for m in re.finditer(r"vertex\s+([-+eE0-9.]+)\s+([-+eE0-9.]+)\s+([-+eE0-9.]+)", text):
        verts.append(float(m.group(1)))
        verts.append(float(m.group(2)))
        verts.append(float(m.group(3)))
    return verts


def _rot_xyz_mat(rx_deg, ry_deg, rz_deg, tx=0.0, ty=0.0, tz=0.0):
    rx, ry, rz = math.radians(rx_deg), math.radians(ry_deg), math.radians(rz_deg)
    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)
    mx = [1, 0, 0, 0,  0, cx, -sx, 0,  0, sx, cx, 0,  0, 0, 0, 1]
    my = [cy, 0, sy, 0,  0, 1, 0, 0,  -sy, 0, cy, 0,  0, 0, 0, 1]
    mz = [cz, -sz, 0, 0,  sz, cz, 0, 0,  0, 0, 1, 0,  0, 0, 0, 1]
    m = _mat_mul(mz, _mat_mul(my, mx))
    m[3], m[7], m[11] = tx, ty, tz
    return m


def _load_stl_or_dir(path):
    """Load one STL file or a directory of STLs (+ optional assembly.json)."""
    specs = []
    if os.path.isdir(path):
        manifest_path = os.path.join(path, "assembly.json")
        if os.path.isfile(manifest_path):
            mdata = json.loads(open(manifest_path, encoding="utf-8").read())
            for item in mdata.get("parts") or []:
                fp = os.path.join(path, item["file"])
                if os.path.isfile(fp):
                    specs.append((fp, item))
        if not specs:
            for fn in sorted(os.listdir(path)):
                if fn.lower().endswith(".stl"):
                    specs.append((os.path.join(path, fn), {}))
    else:
        specs.append((path, {}))

    if not specs:
        raise ValueError("no .stl files found at %s" % path)

    parts = []
    buffers = {}
    for idx, (fp, spec) in enumerate(specs, 1):
        verts = _parse_stl(fp)
        if not verts:
            continue
        pos = spec.get("position") or [0.0, 0.0, 0.0]
        rot = spec.get("rotation_deg") or [0.0, 0.0, 0.0]
        mat = _rot_xyz_mat(rot[0], rot[1], rot[2], pos[0], pos[1], pos[2])
        t_verts, bbox = _apply_mat(mat, verts)
        stem = os.path.splitext(os.path.basename(fp))[0]
        pkey = re.sub(r"[^a-zA-Z0-9_-]+", "_", spec.get("id") or ("stl_%d_%s" % (idx, stem)))
        hx = normalize_hex(spec.get("color_hex"), DEFAULT_PART_COLORS[(idx - 1) % len(DEFAULT_PART_COLORS)])
        fin = spec.get("finish") or "satin"
        parts.append({
            "id": pkey,
            "name": spec.get("name") or stem,
            "printed": infer_printed(spec.get("name") or stem, spec.get("printed")),
            "color_hex": hx,
            "finish": fin,
            "filament": spec.get("filament") or "",
            "bbox": bbox,
            "hull_2d": _convex_hull_2d(t_verts),
            "center": [round((bbox[0] + bbox[3]) / 2.0, 3),
                       round((bbox[1] + bbox[4]) / 2.0, 3),
                       round((bbox[2] + bbox[5]) / 2.0, 3)],
            "vertex_count": len(t_verts) // 3,
            "triangle_count": len(t_verts) // 9,
            "indexed": False,
        })
        header = struct.pack("<II", len(t_verts) // 3, 0)
        buffers[pkey] = header + t_verts.tobytes()
    return _finalize_assembly(path, "stl", parts, buffers)


def _load_obj(path):
    """Parse a Wavefront .obj split into o/g groups."""
    all_v = []
    groups = {}
    cur = os.path.splitext(os.path.basename(path))[0]
    for raw in open(path, encoding="utf-8", errors="replace"):
        line = raw.strip()
        if not line or line[0] == "#":
            continue
        if line.startswith("v "):
            p = line.split()
            all_v.append((float(p[1]), float(p[2]), float(p[3])))
        elif line.startswith(("o ", "g ")):
            cur = line[2:].strip() or cur
        elif line.startswith("f "):
            toks = line.split()[1:]
            idxs = []
            for t in toks:
                vi = int(t.split("/")[0])
                idxs.append(vi - 1 if vi > 0 else len(all_v) + vi)
            arr = groups.setdefault(cur, array.array("f"))
            for k in range(1, len(idxs) - 1):
                for vi in (idxs[0], idxs[k], idxs[k + 1]):
                    arr.extend(all_v[vi])
    parts = []
    buffers = {}
    for idx, (name, verts) in enumerate(groups.items(), 1):
        if not verts:
            continue
        t_verts, bbox = _apply_mat(_mat_identity(), verts)
        pkey = "obj_%d_%s" % (idx, re.sub(r"[^a-zA-Z0-9_-]+", "_", name))
        parts.append({
            "id": pkey,
            "name": name,
            "printed": infer_printed(name),
            "color_hex": DEFAULT_PART_COLORS[(idx - 1) % len(DEFAULT_PART_COLORS)],
            "finish": "satin",
            "filament": "",
            "bbox": bbox,
            "hull_2d": _convex_hull_2d(t_verts),
            "center": [round((bbox[0] + bbox[3]) / 2.0, 3),
                       round((bbox[1] + bbox[4]) / 2.0, 3),
                       round((bbox[2] + bbox[5]) / 2.0, 3)],
            "vertex_count": len(t_verts) // 3,
            "triangle_count": len(t_verts) // 9,
            "indexed": False,
        })
        buffers[pkey] = struct.pack("<II", len(t_verts) // 3, 0) + t_verts.tobytes()
    if not parts:
        raise ValueError("no faces found in %s" % path)
    return _finalize_assembly(path, "obj", parts, buffers)


def _finalize_assembly(path, fmt, parts, buffers, extra=None):
    if parts:
        minx = min(p["bbox"][0] for p in parts)
        miny = min(p["bbox"][1] for p in parts)
        minz = min(p["bbox"][2] for p in parts)
        maxx = max(p["bbox"][3] for p in parts)
        maxy = max(p["bbox"][4] for p in parts)
        maxz = max(p["bbox"][5] for p in parts)
    else:
        minx, miny, minz, maxx, maxy, maxz = 0.0, 0.0, 0.0, 256.0, 256.0, 1.0
    bbox = [round(minx, 3), round(miny, 3), round(minz, 3),
            round(maxx, 3), round(maxy, 3), round(maxz, 3)]
    out = {
        "file": os.path.abspath(path),
        "format": fmt,
        "bbox": bbox,
        "center": [round((minx + maxx) / 2.0, 3), round((miny + maxy) / 2.0, 3), round((minz + maxz) / 2.0, 3)],
        "parts": parts,
        "buffers": buffers,
    }
    if extra:
        out.update(extra)
    return out


def load(path, plate_num=None, bed_mm=None, use_assemble=False, xml_overrides=None):
    """Load an assembly (.3mf, .stl, directory of .stl, .obj, or .glb/.gltf).

    On multi-plate Bambu Studio .3mf files, pass `plate_num` (1-based) to load only that
    plate's objects normalized to `[0..bed_w, 0..bed_h]` build-plate coordinates, or
    `use_assemble=True` to load all objects across all plates using Bambu Studio's
    `<assemble>` transforms from `Metadata/model_settings.config`.
    """
    ap = os.path.abspath(os.path.expanduser(path))
    if not os.path.exists(ap):
        raise FileNotFoundError(ap)
    if os.path.isdir(ap):
        return _load_stl_or_dir(ap)
    low = ap.lower()
    if low.endswith(".3mf"):
        return _load_3mf(ap, plate_num=plate_num, bed_mm=bed_mm, use_assemble=use_assemble, xml_overrides=xml_overrides)
    if low.endswith(".stl"):
        return _load_stl_or_dir(ap)
    if low.endswith(".obj"):
        return _load_obj(ap)
    if low.endswith((".glb", ".gltf")):
        return {"file": ap, "format": "gltf", "bbox": None, "center": [0, 0, 0], "parts": [], "buffers": {}}
    raise ValueError("unsupported assembly format: %s" % ap)


def export_recolored_3mf(src_3mf, palette, out_3mf):
    """Write a copy of a Bambu .3mf with updated filament_colour and per-part extruder assignments.

    `palette` maps part_id (from load(src_3mf)) -> {"hex": "#RRGGBB", ...}.
    """
    src_3mf = os.path.abspath(src_3mf)
    out_3mf = os.path.abspath(out_3mf)
    asm = load(src_3mf)
    if asm["format"] != "3mf":
        raise ValueError("export_recolored_3mf requires a .3mf source")

    # Collect unique chosen hex colors -> 1-based extruder slot index
    unique_hex = []
    part_slot = {}   # (object_id, part_id) -> 1-based extruder index
    for p in asm["parts"]:
        entry = palette.get(p["id"]) or {}
        hx = normalize_hex(entry.get("hex") or entry.get("color_hex") or p["color_hex"])
        if hx not in unique_hex:
            unique_hex.append(hx)
        part_slot[(str(p.get("object_id") or ""), str(p.get("part_id") or ""))] = unique_hex.index(hx) + 1

    with zipfile.ZipFile(src_3mf, "r") as zin, zipfile.ZipFile(out_3mf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            if info.filename == "Metadata/project_settings.config":
                try:
                    cfg = json.loads(data)
                    old_cols = cfg.get("filament_colour") or []
                    new_cols = list(unique_hex)
                    # Preserve remaining array length if existing config had more filaments
                    while len(new_cols) < len(old_cols):
                        new_cols.append(old_cols[len(new_cols)])
                    cfg["filament_colour"] = new_cols
                    data = json.dumps(cfg, indent=4).encode("utf-8")
                except ValueError:
                    pass
            elif info.filename == "Metadata/model_settings.config":
                try:
                    root = ET.fromstring(data)
                    for obj in root.findall("object"):
                        oid = str(obj.get("id") or "")
                        obj_slots = set()
                        for pt in obj.findall("part"):
                            pid = str(pt.get("id") or "")
                            sl = part_slot.get((oid, pid))
                            if sl is not None:
                                obj_slots.add(sl)
                                _set_xml_meta(pt, "extruder", str(sl))
                        if len(obj_slots) == 1:
                            _set_xml_meta(obj, "extruder", str(next(iter(obj_slots))))
                    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                except ET.ParseError:
                    pass
            zout.writestr(info, data)
    return {"ok": True, "out_3mf": out_3mf, "filament_colours": unique_hex, "parts_updated": len(part_slot)}


def write_assembly_3mf(parts, out_3mf, title="Assembled Model"):
    """Write a clean multi-part assembled-in-use .3mf for the Assembly Color Studio.

    `parts` is an iterable of dicts:
      {
        "name": str,
        "vertices": iterable of (x, y, z) floats,
        "triangles": iterable of (i0, i1, i2) ints,
        "color_hex": "#RRGGBB",
        "finish": optional ("matte"|"satin"|"gloss"|"silk"|"metal"|"tpu"|...),
      }
    """
    out_3mf = os.path.abspath(os.path.expanduser(out_3mf))
    os.makedirs(os.path.dirname(out_3mf) or ".", exist_ok=True)

    unique_fils = []   # list of (hex, finish)
    fil_map = {}

    def slot_for(hx, fin):
        hx = normalize_hex(hx)
        fin = fin or "satin"
        k = (hx, fin)
        if k not in fil_map:
            unique_fils.append(k)
            fil_map[k] = len(unique_fils)
        return fil_map[k]

    obj_xmls = []
    build_items = []
    ms_objs = []
    root_objs = []

    for idx, p in enumerate(parts, 1):
        name = str(p.get("name") or ("part_%d" % idx))
        verts = p["vertices"]
        tris = p["triangles"]
        if len(verts) == 0 or len(tris) == 0:
            continue
        ext = slot_for(p.get("color_hex") or DEFAULT_PART_COLORS[(idx - 1) % len(DEFAULT_PART_COLORS)],
                       p.get("finish"))
        v_lines = ['<vertex x="%.4f" y="%.4f" z="%.4f"/>' % (float(v[0]), float(v[1]), float(v[2])) for v in verts]
        t_lines = ['<triangle v1="%d" v2="%d" v3="%d"/>' % (int(t[0]), int(t[1]), int(t[2])) for t in tris]
        obj_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            '<resources><object id="%d" type="model"><mesh>'
            '<vertices>%s</vertices><triangles>%s</triangles>'
            '</mesh></object></resources></model>'
        ) % (idx, "".join(v_lines), "".join(t_lines))
        obj_xmls.append(("3D/Objects/object_%d.model" % idx, obj_xml))

        oid = 1000 + idx
        root_objs.append(
            '<object id="%d" type="model"><components>'
            '<component p:path="/3D/Objects/object_%d.model" objectid="%d" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>'
            '</components></object>' % (oid, idx, idx)
        )
        build_items.append('<item objectid="%d" transform="1 0 0 0 1 0 0 0 1 0 0 0"/>' % oid)
        safe_name = name.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;")
        is_pr = infer_printed(name, p.get("printed"))
        pr_xml = "" if is_pr else '<metadata key="printed" value="false"/>'
        ms_objs.append(
            '<object id="%d"><metadata key="name" value="%s"/><metadata key="extruder" value="%d"/>%s'
            '<part id="%d" subtype="normal_part"><metadata key="name" value="%s"/>'
            '<metadata key="extruder" value="%d"/>%s</part></object>'
            % (oid, safe_name, ext, pr_xml, idx, safe_name, ext, pr_xml)
        )

    safe_title = str(title).replace("&", "&amp;").replace("<", "&lt;")
    root_model = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
        ' xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06" requiredextensions="p">'
        '<metadata name="Title">%s</metadata>'
        '<resources>%s</resources><build>%s</build></model>'
    ) % (safe_title, "".join(root_objs), "".join(build_items))

    ms_xml = '<?xml version="1.0" encoding="UTF-8"?>\n<config>%s</config>' % "".join(ms_objs)
    finish_to_id = {
        "matte": "PLA Matte", "satin": "PLA Basic", "gloss": "PETG HF",
        "silk": "PLA Silk", "metal": "PLA Metal", "sparkle": "PLA Sparkle",
        "wood": "PLA Wood", "translucent": "PLA Translucent", "tpu": "TPU 95A",
    }
    cfg = {
        "filament_colour": [hx for hx, _ in unique_fils],
        "filament_type": ["TPU" if fin == "tpu" else ("PETG" if fin == "gloss" else "PLA") for _, fin in unique_fils],
        "filament_settings_id": [finish_to_id.get(fin, "PLA Basic") for _, fin in unique_fils],
    }
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel-1"'
        ' Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
        '</Relationships>'
    )

    model_rels_items = [
        '<Relationship Target="/%s" Id="rel-%d" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
        % (path_in_zip, i)
        for i, (path_in_zip, _) in enumerate(obj_xmls, 1)
    ]
    model_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">%s</Relationships>'
        % "".join(model_rels_items)
    )

    with zipfile.ZipFile(out_3mf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", root_model)
        z.writestr("3D/_rels/3dmodel.model.rels", model_rels)
        for path_in_zip, xml_str in obj_xmls:
            z.writestr(path_in_zip, xml_str)
        z.writestr("Metadata/model_settings.config", ms_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(cfg, indent=2))
    return {"ok": True, "out_3mf": out_3mf, "parts": len(obj_xmls), "colors": len(unique_fils)}


def _mesh_delta_matrix(part_meta):
    """Return 4x4 live delta matrix from baked buffer coordinates to current world coordinates, else None.

    Supports both Assembly-world (`asm_mat * inv(buf_mat)`) and Print-world (`pose` vs `buf_pose`:
    translation `(cx, cy)`, Z rotation `rot_z_deg`, and local pre-rotation scale `(scale_x, scale_y, scale_z)`).
    """
    if not isinstance(part_meta, dict):
        return None
    cur_m = part_meta.get("asm_mat")
    buf_m = part_meta.get("buf_mat")
    if cur_m and buf_m and len(cur_m) == 16 and len(buf_m) == 16:
        if any(abs(a - b) > 1e-6 for a, b in zip(cur_m, buf_m)):
            inv_b = threemf.mat_inv(buf_m)
            if inv_b is not None:
                return threemf.mat_mul(cur_m, inv_b)
        return None
    cur_p = part_meta.get("pose")
    buf_p = part_meta.get("buf_pose")
    if isinstance(cur_p, dict) and isinstance(buf_p, dict):
        bcx = float(buf_p.get("cx") or 0.0)
        bcy = float(buf_p.get("cy") or 0.0)
        brot = float(buf_p.get("rot_z_deg") or 0.0)
        bs = float(buf_p.get("scale") if buf_p.get("scale") is not None else 1.0) or 1.0
        bsx = float(buf_p.get("scale_x") if buf_p.get("scale_x") is not None else bs) or 1.0
        bsy = float(buf_p.get("scale_y") if buf_p.get("scale_y") is not None else bs) or 1.0
        bsz = float(buf_p.get("scale_z") if buf_p.get("scale_z") is not None else bs) or 1.0

        ccx = float(cur_p.get("cx") if cur_p.get("cx") is not None else bcx)
        ccy = float(cur_p.get("cy") if cur_p.get("cy") is not None else bcy)
        crot = float(cur_p.get("rot_z_deg") if cur_p.get("rot_z_deg") is not None else brot)
        cs = float(cur_p.get("scale") if cur_p.get("scale") is not None else bs) or 1.0
        csx = float(cur_p.get("scale_x") if cur_p.get("scale_x") is not None else cs)
        csy = float(cur_p.get("scale_y") if cur_p.get("scale_y") is not None else cs)
        csz = float(cur_p.get("scale_z") if cur_p.get("scale_z") is not None else cs)

        rel_sx = csx / bsx
        rel_sy = csy / bsy
        rel_sz = csz / bsz
        d_deg = (crot - brot) % 360.0
        if d_deg > 180.0:
            d_deg -= 360.0
        if (
            abs(ccx - bcx) > 1e-6
            or abs(ccy - bcy) > 1e-6
            or abs(d_deg) > 1e-6
            or abs(rel_sx - 1.0) > 1e-6
            or abs(rel_sy - 1.0) > 1e-6
            or abs(rel_sz - 1.0) > 1e-6
        ):
            m = threemf.mat_translate(-bcx, -bcy, 0.0)
            if abs(rel_sx - 1.0) > 1e-6 or abs(rel_sy - 1.0) > 1e-6 or abs(rel_sz - 1.0) > 1e-6:
                m = threemf.mat_mul(threemf.mat_scale(rel_sx, rel_sy, rel_sz), m)
            if abs(d_deg) > 1e-6:
                m = threemf.mat_mul(threemf.mat_rot_z(d_deg), m)
            return threemf.mat_mul(threemf.mat_translate(ccx, ccy, 0.0), m)
    return None


def iter_world_vertices(buf, part_meta=None):
    """Stream unique referenced world-mm `(x, y, z)` vertices directly from a binary mesh buffer
    without allocating intermediate Python triangle lists."""
    if not buf or len(buf) < 8:
        return
    nv, ni = struct.unpack_from("<II", buf, 0)
    v_end = 8 + nv * 12
    if nv <= 0 or len(buf) < v_end:
        return

    mv = memoryview(buf)
    rel = _mesh_delta_matrix(part_meta)
    i_end = v_end + (ni * 4 if ni > 0 else 0)

    used = None
    if ni > 0 and len(buf) >= i_end:
        used = bytearray(nv)
        n_tris = ni // 3
        tri_end = v_end + n_tris * 12
        for i0, i1, i2 in struct.iter_unpack("<III", mv[v_end:tri_end]):
            if i0 < nv and i1 < nv and i2 < nv:
                used[i0] = 1
                used[i1] = 1
                used[i2] = 1
    else:
        nv_eff = (nv // 3) * 3
        if nv_eff <= 0:
            return
        v_end = 8 + nv_eff * 12

    if rel is not None:
        m0, m1, m2, m3 = rel[0], rel[1], rel[2], rel[3]
        m4, m5, m6, m7 = rel[4], rel[5], rel[6], rel[7]
        m8, m9, m10, m11 = rel[8], rel[9], rel[10], rel[11]
        if used is not None:
            for idx, (x, y, z) in enumerate(struct.iter_unpack("<fff", mv[8:v_end])):
                if used[idx]:
                    yield (
                        m0 * x + m1 * y + m2 * z + m3,
                        m4 * x + m5 * y + m6 * z + m7,
                        m8 * x + m9 * y + m10 * z + m11,
                    )
        else:
            for x, y, z in struct.iter_unpack("<fff", mv[8:v_end]):
                yield (
                    m0 * x + m1 * y + m2 * z + m3,
                    m4 * x + m5 * y + m6 * z + m7,
                    m8 * x + m9 * y + m10 * z + m11,
                )
    else:
        if used is not None:
            for idx, pt in enumerate(struct.iter_unpack("<fff", mv[8:v_end])):
                if used[idx]:
                    yield pt
        else:
            yield from struct.iter_unpack("<fff", mv[8:v_end])


def min_rotated_z_world(buf, part_meta, pivot, quat):
    """Stream exact minimum world-mm Z after rotating buffer vertices around `pivot` by `quat` `(qx, qy, qz, qw)`."""
    if not buf or len(buf) < 8:
        return None
    nv, ni = struct.unpack_from("<II", buf, 0)
    v_end = 8 + nv * 12
    if nv <= 0 or len(buf) < v_end:
        return None

    mv = memoryview(buf)
    i_end = v_end + (ni * 4 if ni > 0 else 0)
    used = None
    if ni > 0 and len(buf) >= i_end:
        used = bytearray(nv)
        n_tris = ni // 3
        tri_end = v_end + n_tris * 12
        for i0, i1, i2 in struct.iter_unpack("<III", mv[v_end:tri_end]):
            if i0 < nv and i1 < nv and i2 < nv:
                used[i0] = 1
                used[i1] = 1
                used[i2] = 1
    else:
        nv_eff = (nv // 3) * 3
        if nv_eff <= 0:
            return None
        v_end = 8 + nv_eff * 12

    qx, qy, qz, qw = quat
    px, py, pz = pivot
    r20 = 2.0 * (qx * qz - qw * qy)
    r21 = 2.0 * (qy * qz + qw * qx)
    r22 = 1.0 - 2.0 * (qx * qx + qy * qy)

    rel = _mesh_delta_matrix(part_meta)
    if rel is not None:
        m0, m1, m2, m3 = rel[0], rel[1], rel[2], rel[3]
        m4, m5, m6, m7 = rel[4], rel[5], rel[6], rel[7]
        m8, m9, m10, m11 = rel[8], rel[9], rel[10], rel[11]
        ax = r20 * m0 + r21 * m4 + r22 * m8
        ay = r20 * m1 + r21 * m5 + r22 * m9
        az = r20 * m2 + r21 * m6 + r22 * m10
        c = pz + r20 * (m3 - px) + r21 * (m7 - py) + r22 * (m11 - pz)
    else:
        ax, ay, az = r20, r21, r22
        c = pz - (r20 * px + r21 * py + r22 * pz)

    min_z = float("inf")
    if used is not None:
        for idx, (x, y, z) in enumerate(struct.iter_unpack("<fff", mv[8:v_end])):
            if used[idx]:
                rz = ax * x + ay * y + az * z + c
                if rz < min_z:
                    min_z = rz
    else:
        for x, y, z in struct.iter_unpack("<fff", mv[8:v_end]):
            rz = ax * x + ay * y + az * z + c
            if rz < min_z:
                min_z = rz
    return None if min_z == float("inf") else min_z


def unpack_world_triangles(buf, part_meta=None, max_tris=None, include_pcol=False):
    """Unpack a binary mesh buffer (`<II` + Float32 verts + optional Uint32 indices + optional `PCOL`)
    into world-mm triangles `(p0, p1, p2)` (or `(p0, p1, p2, (r, g, b))` when `include_pcol=True` and
    a `PCOL` chunk is present), applying live `asm_mat * inv(buf_mat)` transforms from `part_meta`.

    When `max_tris` is set and the triangle count exceeds `max_tris`, evenly strides triangles.
    """
    if not buf or len(buf) < 8:
        return []
    nv, ni = struct.unpack_from("<II", buf, 0)
    v_end = 8 + nv * 12
    if nv <= 0 or len(buf) < v_end:
        return []

    rel = _mesh_delta_matrix(part_meta)
    verts = array.array("f")
    verts.frombytes(buf[8:v_end])
    if rel is not None:
        m0, m1, m2, m3 = rel[0], rel[1], rel[2], rel[3]
        m4, m5, m6, m7 = rel[4], rel[5], rel[6], rel[7]
        m8, m9, m10, m11 = rel[8], rel[9], rel[10], rel[11]

        def _vtx(i):
            b = i * 3
            x, y, z = verts[b], verts[b + 1], verts[b + 2]
            return (
                m0 * x + m1 * y + m2 * z + m3,
                m4 * x + m5 * y + m6 * z + m7,
                m8 * x + m9 * y + m10 * z + m11,
            )
    else:
        def _vtx(i):
            b = i * 3
            return (verts[b], verts[b + 1], verts[b + 2])

    i_end = v_end + (ni * 4 if ni > 0 else 0)
    pcol_off = None
    pcol_n = 0
    if include_pcol and len(buf) >= i_end + 8 and buf[i_end:i_end + 4] == b"PCOL":
        pcol_n = struct.unpack_from("<I", buf, i_end + 4)[0]
        if len(buf) >= i_end + 8 + pcol_n * 3:
            pcol_off = i_end + 8

    tris = []
    if ni > 0 and len(buf) >= i_end:
        idxs = array.array("I")
        idxs.frombytes(buf[v_end:i_end])
        n_tris = ni // 3
        step = max(1, n_tris // max_tris) if (max_tris and n_tris > max_tris) else 1
        for ti in range(0, n_tris, step):
            b = ti * 3
            i0, i1, i2 = idxs[b], idxs[b + 1], idxs[b + 2]
            if i0 < nv and i1 < nv and i2 < nv:
                if pcol_off is not None and ti < pcol_n:
                    co = pcol_off + ti * 3
                    tris.append((_vtx(i0), _vtx(i1), _vtx(i2), (buf[co], buf[co + 1], buf[co + 2])))
                else:
                    tris.append((_vtx(i0), _vtx(i1), _vtx(i2)))
    else:
        n_tris = nv // 3
        step = max(1, n_tris // max_tris) if (max_tris and n_tris > max_tris) else 1
        for ti in range(0, n_tris, step):
            b = ti * 3
            if pcol_off is not None and ti < pcol_n:
                co = pcol_off + ti * 3
                tris.append((_vtx(b), _vtx(b + 1), _vtx(b + 2), (buf[co], buf[co + 1], buf[co + 2])))
            else:
                tris.append((_vtx(b), _vtx(b + 1), _vtx(b + 2)))
    return tris


def read_3mf_parts_for_layout(path, plate_num, bed_mm=None):
    """Load a plate's parts with compact 2D/3D triangle projections for layout & thumbnail rendering."""
    asm = load(path, plate_num=plate_num, bed_mm=bed_mm)
    with zipfile.ZipFile(path, "r") as z:
        names = set(z.namelist())
        cfg = {}
        if "Metadata/project_settings.config" in names:
            try:
                cfg = json.loads(z.read("Metadata/project_settings.config"))
            except ValueError:
                pass
        fil_types = cfg.get("filament_type") or []
        ms_root = ET.fromstring(z.read("Metadata/model_settings.config")) if "Metadata/model_settings.config" in names else None

    obj_flags = {}
    obj_names = {}
    if ms_root is not None:
        for obj in ms_root.findall("object"):
            oid = str(obj.get("id") or "")
            obj_flags[oid] = {
                "hidden": threemf.get_meta(obj, "bam_hidden") == "true",
                "parked": threemf.get_meta(obj, "bam_parked") == "true",
            }
            nm = threemf.get_meta(obj, "name")
            if nm:
                obj_names[oid] = str(nm)

    # Group multi-mesh sub-parts that share the same 3MF `object_id` into ONE rigid build-plate
    # layout object! In Bambu Studio, multi-color painted/assembled models share one <build><item>
    # and MUST move, pack, and transform together as a single rigid unit.
    grouped = {}
    group_order = []
    buffers = asm["buffers"]
    for p in asm["parts"]:
        oid = str(p.get("object_id") or "")
        key = oid if oid else p["id"]
        ext = p.get("extruder")
        mat = fil_types[ext - 1] if (ext and 1 <= ext <= len(fil_types)) else "PLA"
        flags = obj_flags.get(oid) or {}
        raw_tris = unpack_world_triangles(buffers.get(p["id"]), part_meta=p)
        tris_2d = []
        tris_3d = []
        if raw_tris:
            large_tris = []
            small_tris = []
            large_3d = []
            small_3d = []
            for p0, p1, p2 in raw_tris:
                x0, y0, z0 = p0
                x1, y1, z1 = p1
                x2, y2, z2 = p2
                ax, ay, az_ = x1 - x0, y1 - y0, z1 - z0
                bx, by, bz = x2 - x0, y2 - y0, z2 - z0
                cx = ay * bz - az_ * by
                cy = az_ * bx - ax * bz
                cz = ax * by - ay * bx
                a3_sq = cx * cx + cy * cy + cz * cz
                if a3_sq >= 0.0004:
                    tri3 = [p0, p1, p2]
                    if a3_sq >= 0.25:
                        large_3d.append(tri3)
                    else:
                        small_3d.append(tri3)
                area2 = abs(cz)
                if area2 < 0.01:
                    continue
                tri = [(x0, y0), (x1, y1), (x2, y2)]
                if area2 >= 0.5:
                    large_tris.append(tri)
                else:
                    small_tris.append(tri)
            if len(small_tris) > 4000:
                s_step = max(1, len(small_tris) // 4000)
                small_tris = small_tris[::s_step]
            if len(small_3d) > 6000:
                s3_step = max(1, len(small_3d) // 6000)
                small_3d = small_3d[::s3_step]
            tris_2d = large_tris + small_tris
            tris_3d = large_3d + small_3d

        col_hex = str(p.get("color_hex") or "#60708A")
        if key not in grouped:
            rec = dict(p)
            if oid and oid in obj_names:
                rec["name"] = obj_names[oid]
            rec["part_ids"] = [p["id"]]
            rec["material"] = str(mat)
            rec["colors"] = [col_hex]
            rec["multi_color"] = False
            rec["hidden"] = bool(flags.get("hidden"))
            rec["parked"] = bool(flags.get("parked"))
            rec["triangles_2d"] = list(tris_2d)
            rec["subparts"] = [{"triangles_2d": tris_2d, "triangles_3d": tris_3d, "color_hex": col_hex}]
            grouped[key] = rec
            group_order.append(key)
        else:
            rec = grouped[key]
            rec["part_ids"].append(p["id"])
            if col_hex not in rec["colors"]:
                rec["colors"].append(col_hex)
                rec["multi_color"] = len(rec["colors"]) > 1
            pb = p.get("bbox")
            rb = rec.get("bbox")
            if pb and rb and len(pb) == 6 and len(rb) == 6:
                ub = [
                    min(rb[0], pb[0]), min(rb[1], pb[1]), min(rb[2], pb[2]),
                    max(rb[3], pb[3]), max(rb[4], pb[4]), max(rb[5], pb[5]),
                ]
                rec["bbox"] = ub
                rec["center"] = [
                    round((ub[0] + ub[3]) * 0.5, 3),
                    round((ub[1] + ub[4]) * 0.5, 3),
                    round((ub[2] + ub[5]) * 0.5, 3),
                ]
                rec["size"] = [
                    round(ub[3] - ub[0], 3),
                    round(ub[4] - ub[1], 3),
                    round(ub[5] - ub[2], 3),
                ]
            rec["triangles_2d"].extend(tris_2d)
            rec["subparts"].append({"triangles_2d": tris_2d, "triangles_3d": tris_3d, "color_hex": col_hex})

    out = []
    for k in group_order:
        rec = grouped[k]
        t2 = rec["triangles_2d"]
        if len(t2) > 6000:
            step = max(1, len(t2) // 6000)
            rec["triangles_2d"] = t2[::step]
        out.append(rec)
    return out


def analyze_mesh_subparts(buf, part_meta=None):
    """Decompose a binary assembly mesh buffer into connected triangle shells.

    Returns shell metadata including `seed_tri`, `n_tris`, `bbox`, `center`, `size_mm`,
    `is_main_shell`, `likely_support`, and a ready-to-persist `hide_item` dict
    compatible with `/api/assembly/hidden-subregions`. Applies live `asm_mat` transforms.
    """
    if not buf or len(buf) < 8:
        return {"ok": False, "error": "empty mesh buffer", "shells": []}
    tris = unpack_world_triangles(buf, part_meta=part_meta)
    n_tris = len(tris)
    if n_tris <= 0:
        return {"ok": True, "n_tris": 0, "shell_count": 0, "shells": []}

    # Weld coincident world vertices at 0.02 mm so split-normal meshes connect cleanly
    weld_map = {}
    tri_weld = []
    next_w = 0
    for p0, p1, p2 in tris:
        w = []
        for vx, vy, vz in (p0, p1, p2):
            k = (round(vx * 50.0), round(vy * 50.0), round(vz * 50.0))
            wid = weld_map.get(k)
            if wid is None:
                wid = next_w
                weld_map[k] = wid
                next_w += 1
            w.append(wid)
        tri_weld.append((w[0], w[1], w[2]))

    parent = list(range(next_w))

    def _find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a, b):
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for w0, w1, w2 in tri_weld:
        _union(w0, w1)
        _union(w1, w2)

    comp = {}
    for ti, (p0, p1, p2) in enumerate(tris):
        r = _find(tri_weld[ti][0])
        c = comp.get(r)
        if c is None:
            x0, y0, z0 = p0
            c = [ti, 0, x0, y0, z0, x0, y0, z0]
            comp[r] = c
        c[1] += 1
        for vx, vy, vz in (p0, p1, p2):
            if vx < c[2]:
                c[2] = vx
            if vy < c[3]:
                c[3] = vy
            if vz < c[4]:
                c[4] = vz
            if vx > c[5]:
                c[5] = vx
            if vy > c[6]:
                c[6] = vy
            if vz > c[7]:
                c[7] = vz

    meta = part_meta if isinstance(part_meta, dict) else {}
    oid = str(meta.get("object_id") or "")
    iid = int(meta.get("instance_id") or 0)
    pid = str(meta.get("id") or "")

    ranked = sorted(comp.values(), key=lambda x: (-x[1], x[0]))
    main_tris = ranked[0][1] if ranked else 0
    shells = []
    for idx_s, c in enumerate(ranked):
        seed_tri, tri_cnt, x0, y0, z0, x1, y1, z1 = c
        sx, sy, sz = round(x1 - x0, 3), round(y1 - y0, 3), round(z1 - z0, 3)
        is_main = (idx_s == 0)
        likely_support = (not is_main) and (
            min(sx, sy, sz) <= 1.5 or tri_cnt <= max(120, int(main_tris * 0.15))
        )
        shells.append({
            "index": idx_s,
            "seed_tri": seed_tri,
            "n_tris": tri_cnt,
            "bbox": [round(x0, 3), round(y0, 3), round(z0, 3), round(x1, 3), round(y1, 3), round(z1, 3)],
            "center": [round((x0 + x1) * 0.5, 3), round((y0 + y1) * 0.5, 3), round((z0 + z1) * 0.5, 3)],
            "size_mm": [sx, sy, sz],
            "is_main_shell": is_main,
            "likely_support": likely_support,
            "hide_item": {
                "oid": oid,
                "iid": iid,
                "seed_tri": seed_tri,
                "n_tris": tri_cnt,
                "part_id": pid,
            },
        })
    return {
        "ok": True,
        "part_id": pid,
        "name": str(meta.get("name") or ""),
        "object_id": oid,
        "instance_id": iid,
        "n_tris": n_tris,
        "shell_count": len(shells),
        "shells": shells,
    }


