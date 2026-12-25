"""Isometric 3D and 2D Pillow thumbnail rendering for build plates."""
import array
import hashlib
import io
import math
import os
import struct
import zipfile

from workspace import assembly, layout, threemf


def _thumb_cache_dir():
    base = os.environ.get("BAM_WORK_DIR") or os.path.expanduser("~/.cache/bambu-workspace/work")
    return os.path.join(os.path.abspath(os.path.expanduser(base)), "_thumb_cache")


def disk_thumb_get(cache_key):
    """Read a cached thumbnail PNG from disk by opaque cache key (returns bytes or None)."""
    try:
        h = hashlib.sha1(repr(cache_key).encode("utf-8", errors="replace")).hexdigest()
        p = os.path.join(_thumb_cache_dir(), f"{h}.png")
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                data = fh.read()
            if data and data.startswith(b"\x89PNG\r\n\x1a\n"):
                return data
    except Exception:
        pass
    return None


def disk_thumb_put(cache_key, png_bytes):
    """Atomically persist a rendered thumbnail PNG to disk cache."""
    if not png_bytes or not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return
    try:
        d = _thumb_cache_dir()
        os.makedirs(d, exist_ok=True)
        h = hashlib.sha1(repr(cache_key).encode("utf-8", errors="replace")).hexdigest()
        dst = os.path.join(d, f"{h}.png")
        tmp = f"{dst}.{os.getpid()}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(png_bytes)
        os.replace(tmp, dst)
    except Exception:
        pass


def read_embedded_3mf_thumb(path, preferred_entry=None):
    """Fast ~2ms read of an embedded cover or plate PNG inside a .3mf archive (zero XML/mesh parsing)."""
    if not path or not str(path).lower().endswith(".3mf") or not os.path.isfile(path):
        return None
    candidates = []
    if preferred_entry:
        candidates.append(str(preferred_entry).lstrip("/"))
    candidates.extend([
        "Auxiliaries/.thumbnails/thumbnail_3mf.png",
        "Auxiliaries/.thumbnails/middle_1.png",
        "Metadata/plate_1.png",
        "Metadata/thumbnail_middle.png",
    ])
    try:
        with zipfile.ZipFile(path, "r") as z:
            names = set(z.namelist())
            for cand in candidates:
                if cand in names:
                    raw = z.read(cand)
                    if raw and raw.startswith(b"\x89PNG\r\n\x1a\n"):
                        return raw
            # Fallback: any plate_N.png in Metadata/
            for nm in sorted(names):
                low = nm.lower()
                if low.startswith("metadata/plate_") and low.endswith(".png") and "small" not in low:
                    raw = z.read(nm)
                    if raw and raw.startswith(b"\x89PNG\r\n\x1a\n"):
                        return raw
    except Exception:
        return None
    return None


def _hex_to_rgb(hex_s, default=(120, 136, 162)):
    s = str(hex_s or "").strip().lstrip("#")
    if len(s) >= 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            pass
    return default


_EMPTY_PLATE_THUMB_CACHE = {}


def render_empty_plate_thumb_png(size=160):
    """Render a crisp isometric 3D empty build-plate PNG matching the zoomed-in 3D object style."""
    cached = _EMPTY_PLATE_THUMB_CACHE.get(size)
    if cached is not None:
        return cached
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None

    ss = size * 2
    img = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Isometric projection matching the 3D object thumbnails (azimuth -38 deg, elevation 32 deg)
    az = math.radians(-38.0)
    el = math.radians(32.0)
    ca, sa = math.cos(az), math.sin(az)
    ce, se = math.cos(el), math.sin(el)
    rx, ry, rz = -sa, ca, 0.0
    ux, uy, uz = -ca * se, -sa * se, ce

    def proj(x, y, z):
        return (x * rx + y * ry + z * rz, x * ux + y * uy + z * uz)

    # Normalized plate [-1..1] x [-1..1], thickness 0.09
    corners = [proj(x, y, z) for x in (-1.0, 1.0) for y in (-1.0, 1.0) for z in (-0.09, 0.0)]
    min_u = min(p[0] for p in corners)
    max_u = max(p[0] for p in corners)
    min_v = min(p[1] for p in corners)
    max_v = max(p[1] for p in corners)
    span = max(max_u - min_u, max_v - min_v, 1e-3)
    scale = (ss * 0.78) / span
    cu = (min_u + max_u) * 0.5
    cv = (min_v + max_v) * 0.5

    def to_px(x, y, z=0.0):
        u, v = proj(x, y, z)
        return (ss * 0.5 + (u - cu) * scale, ss * 0.52 - (v - cv) * scale)

    # Visible front/side slab thickness edges (z=0 down to z=-0.09)
    # Front-left edge (y=-1) & Front-right edge (x=+1) are camera-facing for az=-38 deg
    e_front = [to_px(-1, -1, 0), to_px(1, -1, 0), to_px(1, -1, -0.09), to_px(-1, -1, -0.09)]
    e_right = [to_px(1, -1, 0), to_px(1, 1, 0), to_px(1, 1, -0.09), to_px(1, -1, -0.09)]
    draw.polygon(e_front, fill=(42, 50, 65, 255))
    draw.polygon(e_right, fill=(30, 36, 48, 255))

    # Top textured dark build-plate surface
    top_pts = [to_px(-1, -1, 0), to_px(1, -1, 0), to_px(1, 1, 0), to_px(-1, 1, 0)]
    draw.polygon(top_pts, fill=(38, 45, 58, 255))

    # Subtle 4x4 isometric grid lines on top face
    for i in range(1, 4):
        t = -1.0 + (2.0 * i / 4.0)
        draw.line([to_px(t, -1, 0), to_px(t, 1, 0)], fill=(54, 64, 82, 255), width=2)
        draw.line([to_px(-1, t, 0), to_px(1, t, 0)], fill=(54, 64, 82, 255), width=2)

    # Subtle front tab handle & crisp rim highlight
    tab_pts = [to_px(-0.28, -1.0, 0), to_px(0.28, -1.0, 0), to_px(0.22, -1.12, 0), to_px(-0.22, -1.12, 0)]
    draw.polygon(tab_pts, fill=(56, 66, 84, 255), outline=(88, 102, 128, 255))
    draw.line(top_pts + [top_pts[0]], fill=(84, 98, 122, 255), width=3)

    # Crisp subtle center crosshair hinting "empty plate"
    cx0, cy0 = to_px(-0.22, 0, 0)
    cx1, cy1 = to_px(0.22, 0, 0)
    dx0, dy0 = to_px(0, -0.22, 0)
    dx1, dy1 = to_px(0, 0.22, 0)
    draw.line([(cx0, cy0), (cx1, cy1)], fill=(78, 92, 118, 255), width=3)
    draw.line([(dx0, dy0), (dx1, dy1)], fill=(78, 92, 118, 255), width=3)

    out = img.resize((size, size), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    png = buf.getvalue()
    _EMPTY_PLATE_THUMB_CACHE[size] = png
    return png


def render_plate_thumb_png(objs, bed_mm=layout.DEFAULT_BED_MM, size=160, elev_deg=46.0, z_bias=6.0):
    """Render a zoomed-in isometric 3D shaded PNG thumbnail matching Bambu Studio's 3D style.

    Renders a clean isometric empty build plate when no visible objects exist.
    """
    try:
        from PIL import Image, ImageDraw
        from PIL.PngImagePlugin import PngInfo
    except ImportError:
        return None

    # Gather 3D triangles (or fallback extruded bbox/2D triangles) across all visible objects
    raw_tris = []  # (p0, p1, p2, base_rgb)
    for obj in (objs or ()):
        if obj.get("hidden"):
            continue
        subparts = obj.get("subparts") or [{
            "triangles_3d": obj.get("triangles_3d") or [],
            "triangles_2d": obj.get("triangles_2d") or [],
            "color_hex": obj.get("color_hex"),
        }]
        bb = obj.get("bbox") or [0, 0, 0, 20, 20, 10]
        z_hi = max(1.0, float(bb[5]) if len(bb) >= 6 else 10.0)
        z_lo = float(bb[2]) if len(bb) >= 6 else 0.0
        for sp in subparts:
            col = _hex_to_rgb(sp.get("color_hex") or obj.get("color_hex"))
            t3 = sp.get("triangles_3d")
            if t3:
                for tri in t3:
                    if len(tri) == 4:
                        raw_tris.append((tri[0], tri[1], tri[2], tri[3]))
                    elif len(tri) == 3:
                        raw_tris.append((tri[0], tri[1], tri[2], col))
            else:
                for tri in (sp.get("triangles_2d") or ()):
                    if len(tri) == 3:
                        raw_tris.append((
                            (tri[0][0], tri[0][1], z_hi),
                            (tri[1][0], tri[1][1], z_hi),
                            (tri[2][0], tri[2][1], z_hi),
                            col,
                        ))
                        raw_tris.append((
                            (tri[0][0], tri[0][1], z_lo),
                            (tri[1][0], tri[1][1], z_lo),
                            (tri[2][0], tri[2][1], z_lo),
                            col,
                        ))

    if not raw_tris:
        return render_empty_plate_thumb_png(size=size)

    # Isometric 3/4 view matching Bambu Studio's plate thumbnails (azimuth -38 deg)
    az = math.radians(-38.0)
    el = math.radians(float(elev_deg))
    ca, sa = math.cos(az), math.sin(az)
    ce, se = math.cos(el), math.sin(el)
    # Camera basis: R (screen right), U (screen up), V (toward camera)
    rx, ry, rz = -sa, ca, 0.0
    ux, uy, uz = -ca * se, -sa * se, ce
    vx, vy, vz = ca * ce, sa * ce, se

    # 3-point studio directional lights (normalized)
    l1x, l1y, l1z = -0.45, -0.42, 0.79   # Key: upper front-left
    l2x, l2y, l2z = 0.64, 0.28, 0.71     # Fill: upper right

    projected = []
    min_u = min_v = float("inf")
    max_u = max_v = float("-inf")

    for p0, p1, p2, col in raw_tris:
        x0, y0, z0 = p0[0], p0[1], p0[2]
        x1, y1, z1 = p1[0], p1[1], p1[2]
        x2, y2, z2 = p2[0], p2[1], p2[2]

        # Compute face normal & back-face cull FIRST (cuts draw list in half & hides underside faces!)
        ax, ay, az_ = x1 - x0, y1 - y0, z1 - z0
        bx, by, bz = x2 - x0, y2 - y0, z2 - z0
        nx = ay * bz - az_ * by
        ny = az_ * bx - ax * bz
        nz = ax * by - ay * bx
        nlen = math.sqrt(nx * nx + ny * ny + nz * nz)
        if nlen < 1e-8:
            continue
        inv_n = 1.0 / nlen
        nx *= inv_n
        ny *= inv_n
        nz *= inv_n
        ndv = nx * vx + ny * vy + nz * vz
        if ndv <= 0.0:
            continue

        # Project vertices to (u, v)
        u0 = x0 * rx + y0 * ry + z0 * rz
        v0 = x0 * ux + y0 * uy + z0 * uz
        u1 = x1 * rx + y1 * ry + z1 * rz
        v1 = x1 * ux + y1 * uy + z1 * uz
        u2 = x2 * rx + y2 * ry + z2 * rz
        v2 = x2 * ux + y2 * uy + z2 * uz

        if u0 < min_u: min_u = u0
        if u1 < min_u: min_u = u1
        if u2 < min_u: min_u = u2
        if u0 > max_u: max_u = u0
        if u1 > max_u: max_u = u1
        if u2 > max_u: max_u = u2
        if v0 < min_v: min_v = v0
        if v1 < min_v: min_v = v1
        if v2 < min_v: min_v = v2
        if v0 > max_v: max_v = v0
        if v1 > max_v: max_v = v1
        if v2 > max_v: max_v = v2

        k_dot = max(0.0, nx * l1x + ny * l1y + nz * l1z)
        f_dot = max(0.0, nx * l2x + ny * l2y + nz * l2z)
        top_lift = max(0.0, nz) * 0.14
        rim = (1.0 - min(1.0, ndv)) * 0.18
        shade = 0.34 + 0.52 * k_dot + 0.22 * f_dot + top_lift

        # Subtle lift on very dark charcoal/black filaments so 3D form pops cleanly on dark cards
        r0, g0, b0 = col
        luma = 0.299 * r0 + 0.587 * g0 + 0.114 * b0
        dark_lift = max(0.0, (55.0 - luma) / 55.0) * 28.0
        spec = rim * (34.0 + dark_lift * 0.9)
        rr = min(255, int(r0 * shade + dark_lift * (0.45 + 0.55 * k_dot) + spec))
        gg = min(255, int(g0 * shade + dark_lift * (0.48 + 0.55 * k_dot) + spec))
        bb_c = min(255, int(b0 * shade + dark_lift * (0.55 + 0.55 * k_dot) + spec))

        # Depth along camera view vector (uniform gentle Z lift keeps top layers above buried sub-meshes
        # while preserving vertical walls/pegs rising above flat decks!)
        avg_z = (z0 + z1 + z2) * 0.3333333
        depth = ((x0 + x1 + x2) * vx + (y0 + y1 + y2) * vy + (z0 + z1 + z2) * vz) * 0.3333333 + avg_z * float(z_bias)
        projected.append((depth, u0, v0, u1, v1, u2, v2, (rr, gg, bb_c)))

    if not projected or max_u <= min_u or max_v <= min_v:
        return render_empty_plate_thumb_png(size=size)

    # Painter's sort back-to-front (smaller dot(C, V) = farther from camera)
    projected.sort(key=lambda t: t[0])

    ss = size * 2
    img = Image.new("RGBA", (ss, ss), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    span = max(max_u - min_u, max_v - min_v, 1e-3)
    scale = (ss * 0.80) / span
    cu = (min_u + max_u) * 0.5
    cv = (min_v + max_v) * 0.5
    half = ss * 0.5

    for _, u0, v0, u1, v1, u2, v2, fill_rgb in projected:
        pts = (
            (half + (u0 - cu) * scale, half - (v0 - cv) * scale),
            (half + (u1 - cu) * scale, half - (v1 - cv) * scale),
            (half + (u2 - cu) * scale, half - (v2 - cv) * scale),
        )
        draw.polygon(pts, fill=(fill_rgb[0], fill_rgb[1], fill_rgb[2], 255))

    out = img.resize((size, size), Image.Resampling.LANCZOS)
    pnginfo = PngInfo()
    pnginfo.add_text("bam_thumb_style", "iso3d_v2")
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True, pnginfo=pnginfo)
    return buf.getvalue()


_render_plate_thumb_png = render_plate_thumb_png


def _extract_part_triangles_3d(p, buf, large_cap=12000, small_cap=4000):
    """Extract area-filtered 3D triangles (with live `asm_mat` delta & `PCOL` vertex paint) from one part buffer."""
    if not buf or len(buf) < 8:
        return []
    nv, ni = struct.unpack_from("<II", buf, 0)
    v_end = 8 + nv * 12
    if len(buf) < v_end:
        return []

    rel = None
    cur_m = p.get("asm_mat")
    buf_m = p.get("buf_mat")
    if cur_m and buf_m and len(cur_m) == 16 and len(buf_m) == 16:
        if any(abs(a - b) > 1e-6 for a, b in zip(cur_m, buf_m)):
            inv_b = threemf.mat_inv(buf_m)
            if inv_b is not None:
                rel = threemf.mat_mul(cur_m, inv_b)

    verts = array.array("f")
    verts.frombytes(buf[8:v_end])
    if rel is not None:
        m0, m1, m2, m3 = rel[0], rel[1], rel[2], rel[3]
        m4, m5, m6, m7 = rel[4], rel[5], rel[6], rel[7]
        m8, m9, m10, m11 = rel[8], rel[9], rel[10], rel[11]
        def _vtx(idx):
            b = idx * 3
            x, y, z = verts[b], verts[b + 1], verts[b + 2]
            return (
                m0 * x + m1 * y + m2 * z + m3,
                m4 * x + m5 * y + m6 * z + m7,
                m8 * x + m9 * y + m10 * z + m11,
            )
    else:
        def _vtx(idx):
            b = idx * 3
            return (verts[b], verts[b + 1], verts[b + 2])

    i_end = v_end + (ni * 4 if ni > 0 else 0)
    pcol_off = None
    pcol_n = 0
    if len(buf) >= i_end + 8 and buf[i_end:i_end + 4] == b"PCOL":
        pcol_n = struct.unpack_from("<I", buf, i_end + 4)[0]
        if len(buf) >= i_end + 8 + pcol_n * 3:
            pcol_off = i_end + 8

    large_3d = []
    small_3d = []
    if ni > 0 and len(buf) >= i_end:
        idxs = array.array("I")
        idxs.frombytes(buf[v_end:i_end])
        n_tris = ni // 3
        # On massive sculpts (>80k triangles, e.g. 3M-tri helmets), pre-stride to ~50k candidates
        # so thumbnails render in <60ms instead of 3+ seconds while keeping CAD meshes (<80k) 100% intact.
        scan_step = max(1, n_tris // 50000) if n_tris > 80000 else 1
        for t_idx in range(0, n_tris, scan_step):
            ti = t_idx * 3
            i0, i1, i2 = idxs[ti], idxs[ti + 1], idxs[ti + 2]
            if i0 >= nv or i1 >= nv or i2 >= nv:
                continue
            p0 = _vtx(i0)
            p1 = _vtx(i1)
            p2 = _vtx(i2)
            ax, ay, az_ = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
            bx, by, bz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
            cx = ay * bz - az_ * by
            cy = az_ * bx - ax * bz
            cz = ax * by - ay * bx
            a3_sq = cx * cx + cy * cy + cz * cz
            if a3_sq < 0.0004:
                continue
            if pcol_off is not None and t_idx < pcol_n:
                co = pcol_off + t_idx * 3
                tri = (p0, p1, p2, (buf[co], buf[co + 1], buf[co + 2]))
            else:
                tri = (p0, p1, p2)
            if a3_sq >= 0.25:
                large_3d.append(tri)
            else:
                small_3d.append(tri)
    else:
        n_tris = nv // 3
        scan_step = max(1, n_tris // 50000) if n_tris > 80000 else 1
        for t_idx in range(0, n_tris, scan_step):
            v0 = t_idx * 3
            p0 = _vtx(v0)
            p1 = _vtx(v0 + 1)
            p2 = _vtx(v0 + 2)
            ax, ay, az_ = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
            bx, by, bz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
            cx = ay * bz - az_ * by
            cy = az_ * bx - ax * bz
            cz = ax * by - ay * bx
            a3_sq = cx * cx + cy * cy + cz * cz
            if a3_sq < 0.0004:
                continue
            if pcol_off is not None and t_idx < pcol_n:
                co = pcol_off + t_idx * 3
                tri = (p0, p1, p2, (buf[co], buf[co + 1], buf[co + 2]))
            else:
                tri = (p0, p1, p2)
            if a3_sq >= 0.25:
                large_3d.append(tri)
            else:
                small_3d.append(tri)

    if len(large_3d) > large_cap:
        l_step = max(1, len(large_3d) // large_cap)
        large_3d = large_3d[::l_step]
    if len(small_3d) > small_cap:
        s_step = max(1, len(small_3d) // small_cap)
        small_3d = small_3d[::s_step]
    return large_3d + small_3d


def render_parts_thumb_png(asm_data, part_ids=None, size=72):
    """Render a crisp isometric 3D shaded PNG thumbnail for a specific subset of part IDs."""
    if not asm_data:
        return None
    parts = asm_data.get("parts") or []
    buffers = asm_data.get("buffers") or {}
    id_set = set(part_ids) if part_ids is not None else None
    picked = [
        p for p in parts
        if buffers.get(p.get("id")) and (id_set is None or p.get("id") in id_set)
    ]
    if not picked:
        return None
    small_cap = max(1200, min(4000, 12000 // max(1, len(picked))))
    large_cap = max(3000, min(12000, 24000 // max(1, len(picked))))
    objs = []
    for p in picked:
        t3 = _extract_part_triangles_3d(p, buffers.get(p["id"]), large_cap=large_cap, small_cap=small_cap)
        if not t3:
            continue
        objs.append({
            "hidden": False,
            "bbox": p.get("bbox"),
            "color_hex": p.get("color_hex"),
            "subparts": [{"triangles_3d": t3, "color_hex": p.get("color_hex")}],
        })
    if not objs:
        return None
    return render_plate_thumb_png(objs, size=size, elev_deg=30.0, z_bias=0.0)


def render_assembly_thumb_png(asm_data, size=180):
    """Render an isometric 3D shaded PNG thumbnail directly from a loaded assembly dict.

    Applies any live `asm_mat` delta relative to `buf_mat` and respects per-triangle `PCOL`
    paint colors so the thumbnail reflects live assembly poses and filament colors.
    """
    if not asm_data:
        return None
    parts = asm_data.get("parts") or []
    buffers = asm_data.get("buffers") or {}
    visible_parts = [p for p in parts if not p.get("hidden") and buffers.get(p.get("id"))]
    if not visible_parts:
        return render_empty_plate_thumb_png(size=size)

    small_cap = max(1800, min(6000, 20000 // max(1, len(visible_parts))))
    large_cap = max(4000, min(18000, 36000 // max(1, len(visible_parts))))
    objs = []
    for p in visible_parts:
        t3 = _extract_part_triangles_3d(p, buffers.get(p["id"]), large_cap=large_cap, small_cap=small_cap)
        objs.append({
            "hidden": False,
            "bbox": p.get("bbox"),
            "color_hex": p.get("color_hex"),
            "subparts": [{"triangles_3d": t3, "color_hex": p.get("color_hex")}],
        })
    return render_plate_thumb_png(objs, size=size, elev_deg=30.0, z_bias=0.0)


def render_plate_thumb_from_file(path, plate_num=1, size=160, parts_reader=None):
    """Render a zoomed-in isometric 3D PNG thumbnail directly from a .3mf/.stl/.obj file."""
    ap = os.path.abspath(os.path.expanduser(path))
    if ap.lower().endswith(".3mf"):
        if parts_reader is None:
            from workspace.plate_ops import _read_3mf_parts_for_layout
            parts_reader = _read_3mf_parts_for_layout
        objs = parts_reader(ap, plate_num)
        return render_plate_thumb_png(objs, size=size)
    asm = assembly.load(ap, plate_num=plate_num)
    parts = asm.get("parts") or []
    buffers = asm.get("buffers") or {}
    objs = []
    for p in parts:
        buf = buffers.get(p["id"])
        t3 = []
        if buf and len(buf) >= 8:
            nv, ni = struct.unpack_from("<II", buf, 0)
            v_end = 8 + nv * 12
            if len(buf) >= v_end:
                verts = array.array("f")
                verts.frombytes(buf[8:v_end])
                if ni > 0 and len(buf) >= v_end + ni * 4:
                    idxs = array.array("I")
                    idxs.frombytes(buf[v_end:v_end + ni * 4])
                    step = max(1, (ni // 3) // 1800)
                    for ti in range(0, ni - 2, 3 * step):
                        i0, i1, i2 = idxs[ti], idxs[ti + 1], idxs[ti + 2]
                        if i0 < nv and i1 < nv and i2 < nv:
                            t3.append([
                                (verts[i0 * 3], verts[i0 * 3 + 1], verts[i0 * 3 + 2]),
                                (verts[i1 * 3], verts[i1 * 3 + 1], verts[i1 * 3 + 2]),
                                (verts[i2 * 3], verts[i2 * 3 + 1], verts[i2 * 3 + 2]),
                            ])
                else:
                    nt = nv // 3
                    step = max(1, nt // 1800)
                    for ti in range(0, nt, step):
                        b = ti * 9
                        t3.append([
                            (verts[b], verts[b + 1], verts[b + 2]),
                            (verts[b + 3], verts[b + 4], verts[b + 5]),
                            (verts[b + 6], verts[b + 7], verts[b + 8]),
                        ])
        objs.append({
            "hidden": bool(p.get("hidden")),
            "bbox": p.get("bbox"),
            "color_hex": p.get("color_hex"),
            "subparts": [{"triangles_3d": t3, "color_hex": p.get("color_hex")}],
        })
    return render_plate_thumb_png(objs, size=size)


def transform_obj_2d_for_thumb(obj, x_mm, y_mm, rot_z_deg=0.0):
    """Rotate & translate an object's 3D/2D subparts in memory for instant thumbnail rendering."""
    cx, cy = float(obj["center"][0]), float(obj["center"][1])
    tx, ty = float(x_mm), float(y_mm)
    rad = math.radians(float(rot_z_deg or 0.0))
    c, s = math.cos(rad), math.sin(rad)

    def _xform_tris_2d(tris):
        out = []
        for tri in (tris or ()):
            if len(tri) == 3:
                pts = []
                for px, py in tri:
                    dx, dy = px - cx, py - cy
                    pts.append((dx * c - dy * s + tx, dx * s + dy * c + ty))
                out.append(pts)
        return out

    def _xform_tris_3d(tris):
        out = []
        for tri in (tris or ()):
            if len(tri) == 3:
                pts = []
                for px, py, pz in tri:
                    dx, dy = px - cx, py - cy
                    pts.append((dx * c - dy * s + tx, dx * s + dy * c + ty, pz))
                out.append(pts)
        return out

    sps = obj.get("subparts") or [{
        "triangles_3d": obj.get("triangles_3d") or [],
        "triangles_2d": obj.get("triangles_2d") or [],
        "color_hex": obj.get("color_hex"),
    }]
    return {
        "hidden": bool(obj.get("hidden")),
        "bbox": obj.get("bbox"),
        "color_hex": obj.get("color_hex"),
        "subparts": [{
            "triangles_3d": _xform_tris_3d(sp.get("triangles_3d")),
            "triangles_2d": _xform_tris_2d(sp.get("triangles_2d")),
            "color_hex": sp.get("color_hex"),
        } for sp in sps],
    }


_transform_obj_2d_for_thumb = transform_obj_2d_for_thumb
