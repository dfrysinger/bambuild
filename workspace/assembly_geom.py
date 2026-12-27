"""Pure-Python 3D geometric feature extraction, mating, Lay Flat, and 1-DOF hinge solver.

Zero external dependencies (stdlib only). Operates directly on BamBuild binary mesh
buffers (`<II` header + Float32 vertices + optional Uint32 indices) with live `asm_mat`
deltas so LLMs and CLI scripts can inspect planar faces/holes, lay parts flat, mate faces
flush with concentric hole alignment, and swing 1-DOF hinges without a browser tab.
"""
import math

from workspace import assembly


def _v_sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _v_add(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _v_scale(a, s):
    return (a[0] * s, a[1] * s, a[2] * s)


def _v_dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _v_cross(a, b):
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _v_norm(a):
    l = math.sqrt(a[0] * a[0] + a[1] * a[1] + a[2] * a[2])
    if l < 1e-9:
        return (0.0, 0.0, 1.0)
    return (a[0] / l, a[1] / l, a[2] / l)


def _quat_from_axis_angle(axis, rad):
    ax = _v_norm(axis)
    half = rad * 0.5
    s = math.sin(half)
    return (ax[0] * s, ax[1] * s, ax[2] * s, math.cos(half))


def _quat_mul(q1, q2):
    x1, y1, z1, w1 = q1
    x2, y2, z2, w2 = q2
    return (
        w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
        w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
        w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
        w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
    )


def _quat_norm(q):
    l = math.sqrt(q[0] * q[0] + q[1] * q[1] + q[2] * q[2] + q[3] * q[3])
    if l < 1e-9:
        return (0.0, 0.0, 0.0, 1.0)
    return (q[0] / l, q[1] / l, q[2] / l, q[3] / l)


def _quat_from_unit_vectors(u, v):
    u = _v_norm(u)
    v = _v_norm(v)
    dot = max(-1.0, min(1.0, _v_dot(u, v)))
    if dot > 0.999999:
        return (0.0, 0.0, 0.0, 1.0)
    if dot < -0.999999:
        ortho = _v_cross((1.0, 0.0, 0.0), u)
        if _v_dot(ortho, ortho) < 1e-5:
            ortho = _v_cross((0.0, 1.0, 0.0), u)
        return _quat_from_axis_angle(ortho, math.pi)
    c = _v_cross(u, v)
    return _quat_norm((c[0], c[1], c[2], 1.0 + dot))


def _quat_rotate_vec(q, v):
    qx, qy, qz, qw = q
    vx, vy, vz = v
    tx = 2.0 * (qy * vz - qz * vy)
    ty = 2.0 * (qz * vx - qx * vz)
    tz = 2.0 * (qx * vy - qy * vx)
    return (
        vx + qw * tx + (qy * tz - qz * ty),
        vy + qw * ty + (qz * tx - qx * tz),
        vz + qw * tz + (qx * ty - qy * tx),
    )


def _unpack_world_triangles(buf, part_meta=None, max_tris=60000):
    """Return list of `(p0, p1, p2)` CAD-space triangles applying live `asm_mat` delta."""
    return assembly.unpack_world_triangles(buf, part_meta=part_meta, max_tris=max_tris)


def _direction_label(n):
    nx, ny, nz = n
    ax, ay, az = abs(nx), abs(ny), abs(nz)
    if az >= 0.96:
        return "+z (top)" if nz > 0 else "-z (bottom)"
    if ax >= 0.96:
        return "+x (right)" if nx > 0 else "-x (left)"
    if ay >= 0.96:
        return "+y (back)" if ny > 0 else "-y (front)"
    return "angled"


def _plane_basis(normal):
    n = _v_norm(normal)
    ref = (1.0, 0.0, 0.0) if abs(n[0]) < 0.85 else (0.0, 1.0, 0.0)
    u = _v_norm(_v_cross(n, ref))
    v = _v_cross(n, u)
    return u, v


def _detect_face_circular_loops(face_tris, normal, origin):
    """Walk 2D boundary loops of a planar face cluster and identify circular bolt holes/bosses."""
    if len(face_tris) < 6 or len(face_tris) > 25000:
        return []
    u_ax, v_ax = _plane_basis(normal)
    q_scale = 50.0  # 0.02 mm vertex quantization (matches snap_geometry.js)

    def _proj(pt):
        d = _v_sub(pt, origin)
        return (_v_dot(d, u_ax), _v_dot(d, v_ax))

    def _qkey(uv):
        return (round(uv[0] * q_scale), round(uv[1] * q_scale))

    edge_counts = {}
    dir_edges = []
    v_coords = {}
    for p0, p1, p2 in face_tris:
        uv0, uv1, uv2 = _proj(p0), _proj(p1), _proj(p2)
        k0, k1, k2 = _qkey(uv0), _qkey(uv1), _qkey(uv2)
        if k0 == k1 or k1 == k2 or k2 == k0:
            continue
        v_coords.setdefault(k0, uv0)
        v_coords.setdefault(k1, uv1)
        v_coords.setdefault(k2, uv2)
        for a, b in ((k0, k1), (k1, k2), (k2, k0)):
            uk = (a, b) if a < b else (b, a)
            edge_counts[uk] = edge_counts.get(uk, 0) + 1
            dir_edges.append((a, b, uk))

    adj = {}
    for a, b, uk in dir_edges:
        if edge_counts.get(uk) == 1:
            adj.setdefault(a, []).append(b)

    visited = set()
    loops = []
    for start in list(adj.keys()):
        if start in visited:
            continue
        loop = []
        cur = start
        guard = 0
        while cur not in visited and guard < 4000:
            visited.add(cur)
            loop.append(v_coords[cur])
            nxts = adj.get(cur) or ()
            nxt = None
            for cand in nxts:
                if cand not in visited:
                    nxt = cand
                    break
            if nxt is None:
                if start in nxts and len(loop) >= 6:
                    loops.append(loop)
                break
            cur = nxt
            guard += 1

    # Compute signed area & circularity; identify closed circular loops (holes or circular outlines)
    circles = []
    for pts in loops:
        n = len(pts)
        if n < 6:
            continue
        area2 = 0.0
        cx = cy = 0.0
        for i in range(n):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % n]
            area2 += x0 * y1 - x1 * y0
            cx += x0
            cy += y0
        cx /= n
        cy /= n
        radii = [math.hypot(x - cx, y - cy) for x, y in pts]
        r_mean = sum(radii) / n
        if r_mean < 0.7 or r_mean > 60.0:
            continue
        max_dev = max(abs(r - r_mean) for r in radii)
        if max_dev > max(0.25, r_mean * 0.14):
            continue
        center3d = _v_add(origin, _v_add(_v_scale(u_ax, cx), _v_scale(v_ax, cy)))
        circles.append({
            "center": [round(center3d[0], 3), round(center3d[1], 3), round(center3d[2], 3)],
            "radius_mm": round(r_mean, 3),
            "kind": "hole" if area2 < 0 else "circular_rim",
            "n_verts": n,
        })
    # Sort holes first, then by radius
    circles.sort(key=lambda c: (0 if c["kind"] == "hole" else 1, c["radius_mm"]))
    return circles[:16]


def extract_part_features(buf, part_meta=None, max_faces=12):
    """Extract top planar faces (with circular bolt holes) and part bounding info."""
    tris = _unpack_world_triangles(buf, part_meta=part_meta)
    meta = part_meta if isinstance(part_meta, dict) else {}
    if not tris:
        return {
            "ok": False,
            "error": "empty mesh",
            "part_id": str(meta.get("id") or ""),
            "faces": [],
            "holes": [],
        }

    minx = miny = minz = float("inf")
    maxx = maxy = maxz = float("-inf")
    clusters = {}  # (qnx, qny, qnz, qd) -> {sum_n, sum_c, area, tris}

    for p0, p1, p2 in tris:
        for px, py, pz in (p0, p1, p2):
            if px < minx: minx = px
            if py < miny: miny = py
            if pz < minz: minz = pz
            if px > maxx: maxx = px
            if py > maxy: maxy = py
            if pz > maxz: maxz = pz
        e1 = _v_sub(p1, p0)
        e2 = _v_sub(p2, p0)
        cr = _v_cross(e1, e2)
        cr_len = math.sqrt(cr[0] * cr[0] + cr[1] * cr[1] + cr[2] * cr[2])
        if cr_len < 1e-6:
            continue
        area = 0.5 * cr_len
        n = (cr[0] / cr_len, cr[1] / cr_len, cr[2] / cr_len)
        tc = ((p0[0] + p1[0] + p2[0]) / 3.0, (p0[1] + p1[1] + p2[1]) / 3.0, (p0[2] + p1[2] + p2[2]) / 3.0)
        d = _v_dot(n, tc)
        key = (round(n[0] * 16.0), round(n[1] * 16.0), round(n[2] * 16.0), round(d * 4.0))
        cl = clusters.get(key)
        if cl is None:
            cl = {
                "nx": 0.0, "ny": 0.0, "nz": 0.0,
                "cx": 0.0, "cy": 0.0, "cz": 0.0,
                "area": 0.0, "tris": [],
            }
            clusters[key] = cl
        cl["nx"] += n[0] * area
        cl["ny"] += n[1] * area
        cl["nz"] += n[2] * area
        cl["cx"] += tc[0] * area
        cl["cy"] += tc[1] * area
        cl["cz"] += tc[2] * area
        cl["area"] += area
        cl["tris"].append((p0, p1, p2))

    # Merge adjacent quantized bins that share nearly identical plane normal & offset
    ranked = sorted(clusters.values(), key=lambda c: -c["area"])
    merged = []
    for cl in ranked:
        if cl["area"] < 1.0:
            break
        n = _v_norm((cl["nx"], cl["ny"], cl["nz"]))
        c = (cl["cx"] / cl["area"], cl["cy"] / cl["area"], cl["cz"] / cl["area"])
        placed = False
        for m in merged:
            if _v_dot(n, m["n"]) >= 0.996:
                dist = abs(_v_dot(_v_sub(c, m["c"]), m["n"]))
                if dist <= 0.35:
                    tot = m["area"] + cl["area"]
                    m["c"] = (
                        (m["c"][0] * m["area"] + c[0] * cl["area"]) / tot,
                        (m["c"][1] * m["area"] + c[1] * cl["area"]) / tot,
                        (m["c"][2] * m["area"] + c[2] * cl["area"]) / tot,
                    )
                    m["n"] = _v_norm((
                        m["n"][0] * m["area"] + n[0] * cl["area"],
                        m["n"][1] * m["area"] + n[1] * cl["area"],
                        m["n"][2] * m["area"] + n[2] * cl["area"],
                    ))
                    m["area"] = tot
                    m["tris"].extend(cl["tris"])
                    placed = True
                    break
        if not placed:
            merged.append({"n": n, "c": c, "area": cl["area"], "tris": list(cl["tris"])})

    merged.sort(key=lambda m: -m["area"])
    faces = []
    all_holes = []
    for idx_f, m in enumerate(merged[:max_faces]):
        fx0 = fy0 = fz0 = float("inf")
        fx1 = fy1 = fz1 = float("-inf")
        for p0, p1, p2 in m["tris"]:
            for px, py, pz in (p0, p1, p2):
                if px < fx0: fx0 = px
                if py < fy0: fy0 = py
                if pz < fz0: fz0 = pz
                if px > fx1: fx1 = px
                if py > fy1: fy1 = py
                if pz > fz1: fz1 = pz
        loops = _detect_face_circular_loops(m["tris"], m["n"], m["c"])
        f_rec = {
            "face_idx": idx_f,
            "normal": [round(m["n"][0], 5), round(m["n"][1], 5), round(m["n"][2], 5)],
            "centroid": [round(m["c"][0], 3), round(m["c"][1], 3), round(m["c"][2], 3)],
            "bbox": [round(fx0, 3), round(fy0, 3), round(fz0, 3), round(fx1, 3), round(fy1, 3), round(fz1, 3)],
            "area_mm2": round(m["area"], 2),
            "direction": _direction_label(m["n"]),
            "holes": loops,
        }
        faces.append(f_rec)
        for h in loops:
            all_holes.append({
                "face_idx": idx_f,
                "center": h["center"],
                "axis": f_rec["normal"],
                "radius_mm": h["radius_mm"],
                "kind": h["kind"],
            })

    center = [round((minx + maxx) * 0.5, 3), round((miny + maxy) * 0.5, 3), round((minz + maxz) * 0.5, 3)]
    return {
        "ok": True,
        "part_id": str(meta.get("id") or ""),
        "name": str(meta.get("name") or ""),
        "object_id": str(meta.get("object_id") or ""),
        "instance_id": int(meta.get("instance_id") or 0),
        "bbox": [round(minx, 3), round(miny, 3), round(minz, 3), round(maxx, 3), round(maxy, 3), round(maxz, 3)],
        "center": center,
        "faces": faces,
        "holes": all_holes,
    }


_DIR_VECTORS = {
    "+z": (0.0, 0.0, 1.0), "top": (0.0, 0.0, 1.0), "up": (0.0, 0.0, 1.0),
    "-z": (0.0, 0.0, -1.0), "bottom": (0.0, 0.0, -1.0), "down": (0.0, 0.0, -1.0),
    "+x": (1.0, 0.0, 0.0), "right": (1.0, 0.0, 0.0),
    "-x": (-1.0, 0.0, 0.0), "left": (-1.0, 0.0, 0.0),
    "+y": (0.0, 1.0, 0.0), "back": (0.0, 1.0, 0.0),
    "-y": (0.0, -1.0, 0.0), "front": (0.0, -1.0, 0.0),
}


def solve_lay_flat(buf, part_meta=None, face_idx=None, direction=None, drop_to_bed=False, sibling_parts=None):
    """Compute quaternion & pivot to rotate a chosen face flat onto CAD -Z (build plate).

    When `drop_to_bed=True`, rotates all unsampled world vertices of the part (plus any
    `sibling_parts` sharing its rigid build item) by the computed quaternion about `pivot`
    and sets `dz_mm = -min_z` so the entire build item seats flush at `Z = 0.0`.
    """
    feat = extract_part_features(buf, part_meta=part_meta, max_faces=16)
    if not feat.get("ok") or not feat.get("faces"):
        raise ValueError("no planar faces found on part")
    faces = feat["faces"]
    chosen = None
    if face_idx is not None:
        idx = int(face_idx)
        if 0 <= idx < len(faces):
            chosen = faces[idx]
        else:
            raise ValueError("face_idx %d out of range (0..%d)" % (idx, len(faces) - 1))
    elif direction is not None:
        if isinstance(direction, str):
            dv = _DIR_VECTORS.get(direction.strip().lower())
            if dv is None:
                raise ValueError("invalid direction %r (use +x,-x,+y,-y,+z,-z,top,bottom,front,back,left,right)" % direction)
        elif isinstance(direction, (list, tuple)) and len(direction) == 3:
            dv = _v_norm((float(direction[0]), float(direction[1]), float(direction[2])))
        else:
            raise ValueError("direction must be a cardinal name or [nx, ny, nz]")
        chosen = max(faces, key=lambda f: _v_dot(tuple(f["normal"]), dv))
    else:
        chosen = faces[0]

    n_cur = tuple(chosen["normal"])
    q = _quat_from_unit_vectors(n_cur, (0.0, 0.0, -1.0))
    pivot = tuple(feat["center"])
    dz_mm = 0.0
    if drop_to_bed:
        items_to_scan = [(part_meta, buf)]
        seen_pids = {str(part_meta.get("id") or "")} if isinstance(part_meta, dict) and part_meta.get("id") else set()
        for sp_meta, sp_buf in (sibling_parts or ()):
            sp_id = str(sp_meta.get("id") or "") if isinstance(sp_meta, dict) else ""
            if sp_id and sp_id in seen_pids:
                continue
            if sp_id:
                seen_pids.add(sp_id)
            if sp_buf:
                items_to_scan.append((sp_meta, sp_buf))
        min_z = float("inf")
        for item_meta, item_buf in items_to_scan:
            tris = assembly.unpack_world_triangles(item_buf, part_meta=item_meta, max_tris=None)
            for p0, p1, p2 in tris:
                for pt in (p0, p1, p2):
                    rz = pivot[2] + _quat_rotate_vec(q, _v_sub(pt, pivot))[2]
                    if rz < min_z:
                        min_z = rz
        if min_z != float("inf"):
            dz_mm = round(-min_z, 4)

    return {
        "ok": True,
        "face_idx": chosen["face_idx"],
        "face_normal": chosen["normal"],
        "face_area_mm2": chosen["area_mm2"],
        "transform": {
            "object_id": feat["object_id"],
            "instance_id": feat["instance_id"],
            "part_id": feat["part_id"],
            "quat": [round(v, 6) for v in q],
            "pivot": feat["center"],
            "dx_mm": 0.0,
            "dy_mm": 0.0,
            "dz_mm": dz_mm,
        },
    }


def solve_mate_faces(
    moving_buf,
    moving_meta,
    target_buf,
    target_meta,
    moving_face_idx=0,
    target_face_idx=0,
    twist_deg=0.0,
    offset_mm=0.0,
    align_holes=True,
):
    """Compute exact rigid transform (quat + pivot + translation) to mate moving face flush to target face."""
    mf = extract_part_features(moving_buf, part_meta=moving_meta, max_faces=16)
    tf = extract_part_features(target_buf, part_meta=target_meta, max_faces=16)
    if not mf.get("ok") or not mf.get("faces"):
        raise ValueError("no planar faces found on moving part")
    if not tf.get("ok") or not tf.get("faces"):
        raise ValueError("no planar faces found on target part")
    m_idx = int(moving_face_idx)
    t_idx = int(target_face_idx)
    if not (0 <= m_idx < len(mf["faces"])):
        raise ValueError("moving_face_idx %d out of range" % m_idx)
    if not (0 <= t_idx < len(tf["faces"])):
        raise ValueError("target_face_idx %d out of range" % t_idx)

    fa = mf["faces"][m_idx]
    fb = tf["faces"][t_idx]
    na = tuple(fa["normal"])
    nb = tuple(fb["normal"])
    ca = tuple(fa["centroid"])
    cb = tuple(fb["centroid"])
    pivot = tuple(mf["center"])

    # Step 1: Rotate moving face normal to be anti-parallel to target face normal (front-to-front contact)
    q_align = _quat_from_unit_vectors(na, (-nb[0], -nb[1], -nb[2]))

    # Step 2: Optional twist around target face normal
    if abs(float(twist_deg or 0.0)) > 1e-5:
        q_tw = _quat_from_axis_angle(nb, math.radians(float(twist_deg)))
        q_align = _quat_norm(_quat_mul(q_tw, q_align))

    # Step 3: Check for matching circular holes on both faces for concentric keying
    matched_holes = 0
    anchor_a = ca
    anchor_b = cb
    if align_holes and fa.get("holes") and fb.get("holes"):
        ha_list = [h for h in fa["holes"] if h.get("kind") == "hole"] or fa["holes"]
        hb_list = [h for h in fb["holes"] if h.get("kind") == "hole"] or fb["holes"]
        pairs = []
        used_b = set()
        for ha in ha_list:
            best_j = None
            best_dr = 0.45
            for j, hb in enumerate(hb_list):
                if j in used_b:
                    continue
                dr = abs(ha["radius_mm"] - hb["radius_mm"])
                if dr <= best_dr:
                    best_dr = dr
                    best_j = j
            if best_j is not None:
                used_b.add(best_j)
                pairs.append((ha, hb_list[best_j]))
        if pairs:
            matched_holes = len(pairs)
            ha0, hb0 = pairs[0]
            anchor_a = tuple(ha0["center"])
            anchor_b = tuple(hb0["center"])
            # If 2+ holes match and user didn't pass explicit twist, also align second hole vector!
            if len(pairs) >= 2 and abs(float(twist_deg or 0.0)) <= 1e-5:
                ha1, hb1 = pairs[1]
                va_rot = _quat_rotate_vec(q_align, _v_sub(tuple(ha1["center"]), anchor_a))
                vb_tgt = _v_sub(tuple(hb1["center"]), anchor_b)
                # Project onto target plane perpendicular to nb
                va_p = _v_sub(va_rot, _v_scale(nb, _v_dot(va_rot, nb)))
                vb_p = _v_sub(vb_tgt, _v_scale(nb, _v_dot(vb_tgt, nb)))
                if _v_dot(va_p, va_p) > 0.25 and _v_dot(vb_p, vb_p) > 0.25:
                    va_u = _v_norm(va_p)
                    vb_u = _v_norm(vb_p)
                    sin_a = _v_dot(_v_cross(va_u, vb_u), nb)
                    cos_a = max(-1.0, min(1.0, _v_dot(va_u, vb_u)))
                    ang = math.atan2(sin_a, cos_a)
                    q_align = _quat_norm(_quat_mul(_quat_from_axis_angle(nb, ang), q_align))

    # Position of anchor_a after rotation about pivot
    rot_a = _v_add(pivot, _quat_rotate_vec(q_align, _v_sub(anchor_a, pivot)))
    desired = _v_add(anchor_b, _v_scale(nb, float(offset_mm or 0.0)))
    delta = _v_sub(desired, rot_a)

    return {
        "ok": True,
        "moving_face_idx": m_idx,
        "target_face_idx": t_idx,
        "matched_holes": matched_holes,
        "transform": {
            "object_id": mf["object_id"],
            "instance_id": mf["instance_id"],
            "part_id": mf["part_id"],
            "quat": [round(v, 6) for v in q_align],
            "pivot": [round(v, 3) for v in pivot],
            "dx_mm": round(delta[0], 4),
            "dy_mm": round(delta[1], 4),
            "dz_mm": round(delta[2], 4),
        },
    }


def _faces_contact_score(fa, fb, max_gap_mm=1.5, min_opp_dot=-0.985):
    """Return `(signed_sep, score)` if opposing planar faces `(fa, fb)` contact front-to-front, else None."""
    na = _v_norm(tuple(fa["normal"]))
    nb = _v_norm(tuple(fb["normal"]))
    if _v_dot(na, nb) > min_opp_dot:
        return None
    signed_sep = _v_dot(_v_sub(tuple(fa["centroid"]), tuple(fb["centroid"])), nb)
    if signed_sep < -0.08 or signed_sep > float(max_gap_mm):
        return None
    ba = fa.get("bbox")
    bb = fb.get("bbox")
    if not ba or not bb or len(ba) < 6 or len(bb) < 6:
        return None
    if (
        ba[3] < bb[0] - 2.5 or ba[0] > bb[3] + 2.5
        or ba[4] < bb[1] - 2.5 or ba[1] > bb[4] + 2.5
        or ba[5] < bb[2] - 2.5 or ba[2] > bb[5] + 2.5
    ):
        return None
    ov_x = max(0.0, min(ba[3], bb[3]) - max(ba[0], bb[0]))
    ov_y = max(0.0, min(ba[4], bb[4]) - max(ba[1], bb[1]))
    ov_z = max(0.0, min(ba[5], bb[5]) - max(ba[2], bb[2]))
    dims = sorted((ov_x, ov_y, ov_z), reverse=True)
    ov_area = dims[0] * dims[1]
    if ov_area < 4.0:
        return None
    sep = abs(signed_sep)
    score = ov_area / (1.0 + sep * 4.0) + min(float(fa.get("area_mm2") or 0.0), float(fb.get("area_mm2") or 0.0)) * 0.15
    return sep, score


def _match_face_holes(fa, fb, axis_n, max_dr=0.45, max_radial_err=0.85):
    """Match concentric circular holes between two faces along `axis_n` within tight JS-parity tolerances."""
    ha_list = [h for h in (fa.get("holes") or ()) if h.get("kind") == "hole"] or list(fa.get("holes") or ())
    hb_list = [h for h in (fb.get("holes") or ()) if h.get("kind") == "hole"] or list(fb.get("holes") or ())
    if not ha_list or not hb_list:
        return []
    matches = []
    used_b = set()
    for ha in ha_list:
        ca = tuple(ha["center"])
        best_j = None
        best_err = max_radial_err
        for j, hb in enumerate(hb_list):
            if j in used_b:
                continue
            if abs(ha["radius_mm"] - hb["radius_mm"]) > max_dr:
                continue
            diff = _v_sub(tuple(hb["center"]), ca)
            axial = _v_dot(diff, axis_n)
            perp = _v_sub(diff, _v_scale(axis_n, axial))
            radial_err = math.sqrt(_v_dot(perp, perp))
            if radial_err <= best_err:
                best_err = radial_err
                best_j = j
        if best_j is not None:
            used_b.add(best_j)
            matches.append((ha, hb_list[best_j], best_err))
    return matches


def detect_hinges(parts_with_bufs, moving_part_ids, require_contact=True, max_gap_mm=1.5):
    """Detect coaxial 1-DOF shared bolt-hole hinge axes between moving parts and stationary neighbors.

    Matches `snap_geometry.js:findSharedHingePivots` semantics when `require_contact=True`:
      - Requires opposing front-to-front contacting faces (`gap <= max_gap_mm`, default 1.5 mm).
      - Uses tight tolerances (`dr <= 0.45 mm`, `radial_err <= 0.85 mm`).
      - Enforces strictly 1 matched hole per contacting face pair (2+ aligned holes = rigid lock).
    """
    move_set = set(moving_part_ids or ())
    if not move_set:
        return []
    moving_feats = []
    other_feats = []
    for p, buf in parts_with_bufs:
        if not buf or p.get("hidden"):
            continue
        feat = extract_part_features(buf, part_meta=p, max_faces=12)
        if not feat.get("ok"):
            continue
        if p.get("id") in move_set:
            moving_feats.append(feat)
        else:
            other_feats.append(feat)

    hinges = []

    def _add_hinge(mid, axis_v, radius_mm, radial_err, gap_mm, moving_pid, target_pid):
        for ex in hinges:
            ex_p = tuple(ex["pivot"])
            ex_a = tuple(ex["axis"])
            if abs(_v_dot(axis_v, ex_a)) > 0.97:
                d2 = _v_sub(mid, ex_p)
                p2 = _v_sub(d2, _v_scale(ex_a, _v_dot(d2, ex_a)))
                if math.sqrt(_v_dot(p2, p2)) <= 1.5:
                    return
        hinges.append({
            "hinge_idx": len(hinges),
            "pivot": [round(mid[0], 3), round(mid[1], 3), round(mid[2], 3)],
            "axis": [round(axis_v[0], 5), round(axis_v[1], 5), round(axis_v[2], 5)],
            "radius_mm": round(radius_mm, 3),
            "radial_err_mm": round(radial_err, 3),
            "gap_mm": round(gap_mm, 3),
            "moving_part_id": moving_pid,
            "target_part_id": target_pid,
        })

    if require_contact:
        for mf in moving_feats:
            for tf in other_feats:
                best_pair = None
                for fa in mf.get("faces") or ():
                    for fb in tf.get("faces") or ():
                        hit = _faces_contact_score(fa, fb, max_gap_mm=max_gap_mm)
                        if hit is not None:
                            sep, score = hit
                            if best_pair is None or score > best_pair[0]:
                                best_pair = (score, sep, fa, fb)
                if best_pair is None:
                    continue
                _, sep, fa, fb = best_pair
                nb = _v_norm(tuple(fb["normal"]))
                matches = _match_face_holes(fa, fb, nb, max_dr=0.45, max_radial_err=0.85)
                # Strictly 1 matched hole per contacting face pair (2+ = rigid multi-bolt lock)
                if len(matches) != 1:
                    continue
                ha, hb, radial_err = matches[0]
                ca = tuple(ha["center"])
                cb = tuple(hb["center"])
                mid = _v_add(ca, _v_scale(_v_sub(cb, ca), 0.5))
                _add_hinge(
                    mid, nb,
                    (ha["radius_mm"] + hb["radius_mm"]) * 0.5,
                    radial_err, sep,
                    mf["part_id"], tf["part_id"],
                )
        return hinges

    # Explicit non-contact mode (`require_contact=False`): coaxial holes within 45 mm axial span
    for mf in moving_feats:
        for tf in other_feats:
            for fa in mf.get("faces") or ():
                na = _v_norm(tuple(fa["normal"]))
                for fb in tf.get("faces") or ():
                    nb = _v_norm(tuple(fb["normal"]))
                    if abs(_v_dot(na, nb)) < 0.985:
                        continue
                    axial_gap = abs(_v_dot(_v_sub(tuple(fa["centroid"]), tuple(fb["centroid"])), nb))
                    if axial_gap > 45.0:
                        continue
                    matches = _match_face_holes(fa, fb, nb, max_dr=0.45, max_radial_err=0.85)
                    if len(matches) != 1:
                        continue
                    ha, hb, radial_err = matches[0]
                    ca = tuple(ha["center"])
                    cb = tuple(hb["center"])
                    mid = _v_add(ca, _v_scale(_v_sub(cb, ca), 0.5))
                    _add_hinge(
                        mid, nb,
                        (ha["radius_mm"] + hb["radius_mm"]) * 0.5,
                        radial_err, axial_gap,
                        mf["part_id"], tf["part_id"],
                    )
    return hinges


def solve_hinge_rotate(pivot, axis, angle_deg, targets):
    """Build rigid `<assemble>` transform payloads rotating `targets` around a 1-DOF hinge axis."""
    q = _quat_from_axis_angle(tuple(axis), math.radians(float(angle_deg)))
    pv = [round(float(pivot[0]), 3), round(float(pivot[1]), 3), round(float(pivot[2]), 3)]
    out = []
    for t in targets:
        out.append({
            "object_id": str(t["object_id"]),
            "instance_id": int(t.get("instance_id") or 0),
            "part_id": str(t.get("part_id") or t.get("id") or ""),
            "quat": [round(v, 6) for v in q],
            "pivot": pv,
            "dx_mm": 0.0,
            "dy_mm": 0.0,
            "dz_mm": 0.0,
        })
    return {
        "ok": True,
        "pivot": pv,
        "axis": [round(float(v), 5) for v in _v_norm(tuple(axis))],
        "angle_deg": float(angle_deg),
        "transforms": out,
    }
