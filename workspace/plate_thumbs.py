"""Isometric 3D and 2D Pillow thumbnail rendering for build plates."""
import array
import hashlib
import io
import math
import os
import struct
import sys
import threading
import uuid
import zipfile

from bambu_core import platform_paths
from workspace import assembly, layout

EMBEDDED_PLATE_THUMB_TEMPLATES = (
    "Metadata/plate_%d_small.png",
    "Metadata/plate_%d.png",
    "Metadata/plate_no_light_%d.png",
    "Metadata/top_%d.png",
)


def _thumb_cache_dir():
    return os.path.join(platform_paths.bambuild_work_dir(), "_thumb_cache")


def disk_thumb_get(cache_key):
    """Read a cached thumbnail PNG from disk by opaque cache key (returns bytes or None)."""
    try:
        h = hashlib.sha1(repr(cache_key).encode("utf-8", errors="replace")).hexdigest()
        p = os.path.join(_thumb_cache_dir(), f"{h}.png")
        if os.path.isfile(p):
            with open(p, "rb") as fh:
                data = fh.read()
            if data and data.startswith(b"\x89PNG\r\n\x1a\n"):
                try:
                    os.utime(p, None)
                except OSError:
                    pass
                return data
    except Exception:
        pass
    return None


def disk_thumb_put(cache_key, png_bytes, max_entries=200):
    """Atomically persist a rendered thumbnail PNG to disk cache with mtime LRU pruning."""
    if not png_bytes or not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return
    tmp = None
    try:
        d = _thumb_cache_dir()
        os.makedirs(d, exist_ok=True)
        h = hashlib.sha1(repr(cache_key).encode("utf-8", errors="replace")).hexdigest()
        dst = os.path.join(d, f"{h}.png")
        tmp = f"{dst}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(png_bytes)
        platform_paths.atomic_replace(tmp, dst)
        tmp = None
        if max_entries and max_entries > 0:
            pngs = []
            with os.scandir(d) as it:
                for entry in it:
                    if entry.name.endswith(".png") and entry.is_file():
                        try:
                            st = entry.stat()
                            pngs.append((st.st_mtime_ns, entry.name, entry.path))
                        except OSError:
                            pass
            if len(pngs) > max_entries:
                pngs.sort()
                for _, _, old_path in pngs[:len(pngs) - max_entries]:
                    if old_path == dst:
                        continue
                    try:
                        os.remove(old_path)
                    except OSError:
                        pass
    except Exception as exc:
        if tmp:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
        sys.stderr.write("[plate_thumbs] disk_thumb_put failed for %s: %s\n" % (cache_key, exc))


def read_embedded_plate_thumb(path, plate_num=1, preferred_entry=None):
    """Fast ~2ms read of an embedded per-plate PNG inside a .3mf archive (zero XML/mesh parsing)."""
    if not path or not str(path).lower().endswith(".3mf") or not os.path.isfile(path):
        return None
    pnum = max(1, int(plate_num or 1))
    candidates = []
    if preferred_entry:
        candidates.append(str(preferred_entry).lstrip("/"))
    candidates.extend(tmpl % pnum for tmpl in EMBEDDED_PLATE_THUMB_TEMPLATES)
    try:
        with zipfile.ZipFile(path, "r") as z:
            names = set(z.namelist())
            seen = set()
            for cand in candidates:
                if not cand or cand in seen or cand not in names:
                    continue
                seen.add(cand)
                raw = z.read(cand)
                if raw and raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    return raw
    except Exception:
        return None
    return None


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
    raw_tris = []  # (p0, p1, p2, base_rgb, stride)
    for obj in (objs or ()):
        if obj.get("hidden"):
            continue
        subparts = obj.get("subparts") or [{
            "triangles_3d": obj.get("triangles_3d") or [],
            "triangles_2d": obj.get("triangles_2d") or [],
            "color_hex": obj.get("color_hex"),
            "stride": obj.get("stride", 1.0),
        }]
        bb = obj.get("bbox") or [0, 0, 0, 20, 20, 10]
        z_hi = max(1.0, float(bb[5]) if len(bb) >= 6 else 10.0)
        z_lo = float(bb[2]) if len(bb) >= 6 else 0.0
        for sp in subparts:
            col = _hex_to_rgb(sp.get("color_hex") or obj.get("color_hex"))
            sp_stride = max(1.0, float(sp.get("stride") or 1.0))
            t3 = sp.get("triangles_3d")
            if t3:
                for tri in t3:
                    if len(tri) == 4:
                        raw_tris.append((tri[0], tri[1], tri[2], tri[3], sp_stride))
                    elif len(tri) == 3:
                        raw_tris.append((tri[0], tri[1], tri[2], col, sp_stride))
            else:
                for tri in (sp.get("triangles_2d") or ()):
                    if len(tri) == 3:
                        raw_tris.append((
                            (tri[0][0], tri[0][1], z_hi),
                            (tri[1][0], tri[1][1], z_hi),
                            (tri[2][0], tri[2][1], z_hi),
                            col,
                            1.0,
                        ))
                        raw_tris.append((
                            (tri[0][0], tri[0][1], z_lo),
                            (tri[1][0], tri[1][1], z_lo),
                            (tri[2][0], tri[2][1], z_lo),
                            col,
                            1.0,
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

    for p0, p1, p2, col, sp_stride in raw_tris:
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
        projected.append((depth, u0, v0, u1, v1, u2, v2, (rr, gg, bb_c), sp_stride))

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
    ss_norm = ss / 360.0

    for _, u0, v0, u1, v1, u2, v2, fill_rgb, sp_stride in projected:
        x0p = half + (u0 - cu) * scale
        y0p = half - (v0 - cv) * scale
        x1p = half + (u1 - cu) * scale
        y1p = half - (v1 - cv) * scale
        x2p = half + (u2 - cu) * scale
        y2p = half - (v2 - cv) * scale
        rgba = (fill_rgb[0], fill_rgb[1], fill_rgb[2], 255)
        if sp_stride > 1.5:
            # High-poly strided sculpt: splat a shaded surfel disc when the sampled micro-triangle
            # is smaller than the inter-sample spacing so dense sculpts render 100% solid (never Swiss-cheese!).
            span_px = max(
                max(x0p, x1p, x2p) - min(x0p, x1p, x2p),
                max(y0p, y1p, y2p) - min(y0p, y1p, y2p),
            )
            r_px = min(4.2, max(1.2, math.sqrt(sp_stride) * 0.30)) * ss_norm
            if span_px < r_px * 2.0:
                cxp = (x0p + x1p + x2p) * 0.3333333
                cyp = (y0p + y1p + y2p) * 0.3333333
                draw.ellipse((cxp - r_px, cyp - r_px, cxp + r_px, cyp + r_px), fill=rgba)
                continue
        draw.polygon(((x0p, y0p), (x1p, y1p), (x2p, y2p)), fill=rgba)

    out = img.resize((size, size), Image.Resampling.LANCZOS)
    pnginfo = PngInfo()
    pnginfo.add_text("bam_thumb_style", "iso3d_v2")
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True, pnginfo=pnginfo)
    return buf.getvalue()


_render_plate_thumb_png = render_plate_thumb_png


def _extract_part_subparts_3d(p, buf, max_tris=24000):
    """Extract 3D triangle subparts with live `asm_mat` delta, `PCOL` vertex paint, and sampling stride.

    - Normal CAD meshes (`total_tris <= max_tris`): single fast unpack at `stride=1.0` (exact polygons).
    - Dense adaptive-subdivided sculpts (`total_tris > max_tris`, e.g. Bambu Studio painted multi-million-tri
      models): area-stratified pass that keeps ALL large structural triangles at `stride=1.0` (preventing
      giant holes on smooth unpainted cheeks/domes) alongside evenly strided micro-triangles at `stride=step`
      (which the rasterizer surfel-fills solidly without losing fine painted details).
    """
    if not buf or len(buf) < 8:
        return []
    nv, ni = struct.unpack_from("<II", buf, 0)
    total_tris = (ni // 3) if ni > 0 else (nv // 3)
    if total_tris <= 0:
        return []
    cap = max(2000, int(max_tris or 24000))
    col_hex = p.get("color_hex")

    if total_tris <= cap:
        raw_tris = assembly.unpack_world_triangles(buf, part_meta=p, max_tris=None, include_pcol=True)
        kept = []
        for tri in raw_tris:
            p0, p1, p2 = tri[0], tri[1], tri[2]
            ax, ay, az_ = p1[0] - p0[0], p1[1] - p0[1], p1[2] - p0[2]
            bx, by, bz = p2[0] - p0[0], p2[1] - p0[1], p2[2] - p0[2]
            cx = ay * bz - az_ * by
            cy = az_ * bx - ax * bz
            cz = ax * by - ay * bx
            if (cx * cx + cy * cy + cz * cz) >= 1e-12:
                kept.append(tri)
        return [{"triangles_3d": kept, "color_hex": col_hex, "stride": 1.0}] if kept else []

    v_end = 8 + nv * 12
    i_end = v_end + (ni * 4 if ni > 0 else 0)
    if len(buf) < v_end or (ni > 0 and len(buf) < i_end):
        return []

    verts = array.array("f")
    verts.frombytes(buf[8:v_end])
    idxs = None
    if ni > 0:
        idxs = array.array("I")
        idxs.frombytes(buf[v_end:i_end])

    pcol_base = None
    pcol_n = 0
    if len(buf) >= i_end + 8 and buf[i_end:i_end + 4] == b"PCOL":
        pcol_n = struct.unpack_from("<I", buf, i_end + 4)[0]
        if len(buf) >= i_end + 8 + pcol_n * 3:
            pcol_base = i_end + 8

    rel = assembly._mesh_delta_matrix(p)
    bb = p.get("bbox")
    if bb and len(bb) >= 6:
        diag = math.sqrt((bb[3] - bb[0]) ** 2 + (bb[4] - bb[1]) ** 2 + (bb[5] - bb[2]) ** 2)
    else:
        diag = 100.0
    big_thr = max(1.0, diag * 0.008)
    step = max(2, total_tris // cap)
    big_tris = []
    small_tris = []
    has_pcol = pcol_base is not None

    if rel is not None:
        m0, m1, m2, m3 = rel[0], rel[1], rel[2], rel[3]
        m4, m5, m6, m7 = rel[4], rel[5], rel[6], rel[7]
        m8, m9, m10, m11 = rel[8], rel[9], rel[10], rel[11]

        def _xform(x, y, z):
            return (
                m0 * x + m1 * y + m2 * z + m3,
                m4 * x + m5 * y + m6 * z + m7,
                m8 * x + m9 * y + m10 * z + m11,
            )
    else:
        _xform = None

    if idxs is not None:
        for ti in range(total_tris):
            b = ti * 3
            i0 = idxs[b]
            i1 = idxs[b + 1]
            i2 = idxs[b + 2]
            if i0 >= nv or i1 >= nv or i2 >= nv:
                continue
            j0, j1, j2 = i0 * 3, i1 * 3, i2 * 3
            x0, y0, z0 = verts[j0], verts[j0 + 1], verts[j0 + 2]
            x1, y1, z1 = verts[j1], verts[j1 + 1], verts[j1 + 2]
            x2, y2, z2 = verts[j2], verts[j2 + 1], verts[j2 + 2]
            is_big = (
                (abs(x1 - x0) + abs(y1 - y0) + abs(z1 - z0) > big_thr)
                or (abs(x2 - x0) + abs(y2 - y0) + abs(z2 - z0) > big_thr)
            )
            if not is_big and (ti % step != 0):
                continue
            q0 = _xform(x0, y0, z0) if _xform else (x0, y0, z0)
            q1 = _xform(x1, y1, z1) if _xform else (x1, y1, z1)
            q2 = _xform(x2, y2, z2) if _xform else (x2, y2, z2)
            if has_pcol and ti < pcol_n:
                co = pcol_base + ti * 3
                tri = (q0, q1, q2, (buf[co], buf[co + 1], buf[co + 2]))
            else:
                tri = (q0, q1, q2)
            if is_big:
                big_tris.append(tri)
            else:
                small_tris.append(tri)
    else:
        for ti in range(total_tris):
            j0 = ti * 9
            x0, y0, z0 = verts[j0], verts[j0 + 1], verts[j0 + 2]
            x1, y1, z1 = verts[j0 + 3], verts[j0 + 4], verts[j0 + 5]
            x2, y2, z2 = verts[j0 + 6], verts[j0 + 7], verts[j0 + 8]
            is_big = (
                (abs(x1 - x0) + abs(y1 - y0) + abs(z1 - z0) > big_thr)
                or (abs(x2 - x0) + abs(y2 - y0) + abs(z2 - z0) > big_thr)
            )
            if not is_big and (ti % step != 0):
                continue
            q0 = _xform(x0, y0, z0) if _xform else (x0, y0, z0)
            q1 = _xform(x1, y1, z1) if _xform else (x1, y1, z1)
            q2 = _xform(x2, y2, z2) if _xform else (x2, y2, z2)
            if has_pcol and ti < pcol_n:
                co = pcol_base + ti * 3
                tri = (q0, q1, q2, (buf[co], buf[co + 1], buf[co + 2]))
            else:
                tri = (q0, q1, q2)
            if is_big:
                big_tris.append(tri)
            else:
                small_tris.append(tri)

    out = []
    if big_tris:
        big_stride = 1.0
        big_cap = max(cap * 2, 48000)
        if len(big_tris) > big_cap:
            b_step = max(1, len(big_tris) // big_cap)
            big_tris = big_tris[::b_step]
            big_stride = float(b_step)
        out.append({"triangles_3d": big_tris, "color_hex": col_hex, "stride": big_stride})
    if small_tris:
        out.append({"triangles_3d": small_tris, "color_hex": col_hex, "stride": float(step)})
    return out


def _extract_part_triangles_3d(p, buf, large_cap=12000, small_cap=4000):
    """Extract 3D triangles (with live `asm_mat` delta & `PCOL` vertex paint) from one part buffer."""
    sps = _extract_part_subparts_3d(p, buf, max_tris=max(2000, int(large_cap) + int(small_cap)))
    out = []
    for sp in sps:
        out.extend(sp["triangles_3d"])
    return out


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
    per_part_cap = max(4000, min(20000, 28000 // max(1, len(picked))))
    objs = []
    for p in picked:
        sps = _extract_part_subparts_3d(p, buffers.get(p["id"]), max_tris=per_part_cap)
        if not sps:
            continue
        objs.append({
            "hidden": False,
            "bbox": p.get("bbox"),
            "color_hex": p.get("color_hex"),
            "subparts": sps,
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

    per_part_cap = max(4000, min(24000, 48000 // max(1, len(visible_parts))))
    objs = []
    for p in visible_parts:
        sps = _extract_part_subparts_3d(p, buffers.get(p["id"]), max_tris=per_part_cap)
        if not sps:
            continue
        objs.append({
            "hidden": False,
            "bbox": p.get("bbox"),
            "color_hex": p.get("color_hex"),
            "subparts": sps,
        })
    return render_plate_thumb_png(objs, size=size, elev_deg=30.0, z_bias=0.0)


def render_plate_thumb_from_file(path, plate_num=1, size=160, parts_reader=None, xml_overrides=None, bed_mm=layout.DEFAULT_BED_MM):
    """Render a zoomed-in isometric 3D PNG thumbnail directly from a .3mf/.stl/.obj file."""
    ap = os.path.abspath(os.path.expanduser(path))
    if ap.lower().endswith(".3mf") and parts_reader is not None and not xml_overrides:
        objs = parts_reader(ap, plate_num)
        return render_plate_thumb_png(objs, bed_mm=bed_mm, size=size)
    asm = assembly.load(ap, plate_num=plate_num, bed_mm=bed_mm, xml_overrides=xml_overrides)
    parts = asm.get("parts") or []
    buffers = asm.get("buffers") or {}
    visible = [p for p in parts if not p.get("hidden") and buffers.get(p.get("id"))]
    if not visible:
        return render_empty_plate_thumb_png(size=size)
    per_part_cap = max(4000, min(24000, 48000 // max(1, len(visible))))
    objs = []
    for p in visible:
        sps = _extract_part_subparts_3d(p, buffers.get(p["id"]), max_tris=per_part_cap)
        if not sps:
            continue
        objs.append({
            "hidden": False,
            "bbox": p.get("bbox"),
            "color_hex": p.get("color_hex"),
            "subparts": sps,
        })
    return render_plate_thumb_png(objs, bed_mm=bed_mm, size=size)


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

VIEW_PRESETS = {
    "iso": (-38.0, 30.0),
    "iso_front": (-38.0, 30.0),
    "iso_back": (142.0, 30.0),
    "iso_left": (-128.0, 30.0),
    "iso_right": (52.0, 30.0),
    "front": (-90.0, 6.0),
    "back": (90.0, 6.0),
    "right": (0.0, 6.0),
    "left": (180.0, 6.0),
    "top": (-90.0, 89.5),
    "bottom": (-90.0, -89.5),
}


def _camera_basis(view="iso", azim_deg=None, elev_deg=None, camera_pos=None, camera_target=None):
    """Return (rx,ry,rz), (ux,uy,uz), (vx,vy,vz) orthonormal basis where V points toward camera."""
    if camera_pos and len(camera_pos) == 3:
        tgt = camera_target if (camera_target and len(camera_target) == 3) else (0.0, 0.0, 0.0)
        vx = float(camera_pos[0]) - float(tgt[0])
        vy = float(camera_pos[1]) - float(tgt[1])
        vz = float(camera_pos[2]) - float(tgt[2])
        vlen = math.sqrt(vx * vx + vy * vy + vz * vz)
        if vlen > 1e-6:
            vx, vy, vz = vx / vlen, vy / vlen, vz / vlen
            # World Z-up (fallback Y-up when looking straight down/up Z)
            upx, upy, upz = (0.0, 1.0, 0.0) if abs(vz) > 0.995 else (0.0, 0.0, 1.0)
            # R = normalize(up x V)
            rx = upy * vz - upz * vy
            ry = upz * vx - upx * vz
            rz = upx * vy - upy * vx
            rlen = math.sqrt(rx * rx + ry * ry + rz * rz)
            if rlen > 1e-6:
                rx, ry, rz = rx / rlen, ry / rlen, rz / rlen
                ux = vy * rz - vz * ry
                uy = vz * rx - vx * rz
                uz = vx * ry - vy * rx
                return (rx, ry, rz), (ux, uy, uz), (vx, vy, vz)
    p_az, p_el = VIEW_PRESETS.get(str(view or "iso").lower(), VIEW_PRESETS["iso"])
    az = math.radians(float(azim_deg if azim_deg is not None else p_az))
    el = math.radians(float(elev_deg if elev_deg is not None else p_el))
    ca, sa = math.cos(az), math.sin(az)
    ce, se = math.cos(el), math.sin(el)
    return (-sa, ca, 0.0), (-ca * se, -sa * se, ce), (ca * ce, sa * ce, se)


def render_3d_view_png(
    asm_data,
    view="iso",
    azim_deg=None,
    elev_deg=None,
    camera_pos=None,
    camera_target=None,
    width=960,
    height=720,
    part_ids=None,
    explode=0.0,
    bg_rgb=(20, 24, 33),
    bed_mm=None,
    show_grid=True,
    pins=None,
    label=None,
):
    """Render a headless shaded 3D PNG of an assembly or print plate from any camera angle."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    if not asm_data:
        return None

    w = max(240, min(1600, int(width or 960)))
    h = max(180, min(1600, int(height or 720)))
    parts = asm_data.get("parts") or []
    buffers = asm_data.get("buffers") or {}
    id_set = set(part_ids) if part_ids else None
    picked = [
        p for p in parts
        if not p.get("hidden") and buffers.get(p.get("id")) and (id_set is None or p.get("id") in id_set or p.get("name") in id_set)
    ]
    if not picked:
        img = Image.new("RGB", (w, h), tuple(bg_rgb))
        draw = ImageDraw.Draw(img)
        draw.text((16, 16), label or "No visible 3D parts", fill=(180, 192, 210))
        out_b = io.BytesIO()
        img.save(out_b, format="PNG")
        return out_b.getvalue()

    # Compute assembly center & span for optional explode vector
    asm_c = asm_data.get("center") or [0.0, 0.0, 0.0]
    asm_bb = asm_data.get("bbox") or [0.0, 0.0, 0.0, 100.0, 100.0, 100.0]
    asm_diag = math.sqrt(
        (asm_bb[3] - asm_bb[0]) ** 2 + (asm_bb[4] - asm_bb[1]) ** 2 + (asm_bb[5] - asm_bb[2]) ** 2
    )
    exp_amt = max(0.0, min(1.5, float(explode or 0.0)))

    per_part_cap = max(5000, min(28000, 56000 // max(1, len(picked))))
    raw_tris = []
    for p in picked:
        sps = _extract_part_subparts_3d(p, buffers.get(p["id"]), max_tris=per_part_cap)
        if not sps:
            continue
        col = _hex_to_rgb(p.get("color_hex"))
        ox = oy = oz = 0.0
        if exp_amt > 1e-4:
            pbb = p.get("bbox") or asm_bb
            pcx = (pbb[0] + pbb[3]) * 0.5
            pcy = (pbb[1] + pbb[4]) * 0.5
            pcz = (pbb[2] + pbb[5]) * 0.5
            dx, dy, dz = pcx - asm_c[0], pcy - asm_c[1], pcz - asm_c[2]
            dlen = math.sqrt(dx * dx + dy * dy + dz * dz)
            if dlen > 1e-3:
                push = exp_amt * asm_diag * 0.35
                ox, oy, oz = dx / dlen * push, dy / dlen * push, dz / dlen * push
        for sp in sps:
            sp_stride = sp["stride"]
            for tri in sp["triangles_3d"]:
                p0, p1, p2 = tri[0], tri[1], tri[2]
                c_rgb = tri[3] if len(tri) == 4 else col
                if exp_amt > 1e-4:
                    p0 = (p0[0] + ox, p0[1] + oy, p0[2] + oz)
                    p1 = (p1[0] + ox, p1[1] + oy, p1[2] + oz)
                    p2 = (p2[0] + ox, p2[1] + oy, p2[2] + oz)
                raw_tris.append((p0, p1, p2, c_rgb, sp_stride))

    (rx, ry, rz), (ux, uy, uz), (vx, vy, vz) = _camera_basis(
        view=view, azim_deg=azim_deg, elev_deg=elev_deg,
        camera_pos=camera_pos, camera_target=camera_target,
    )

    # Studio lights relative to camera + world up so every angle (including back/bottom) is clearly lit
    l1x = 0.52 * vx - 0.52 * rx + 0.68 * ux
    l1y = 0.52 * vy - 0.52 * ry + 0.68 * uy
    l1z = 0.52 * vz - 0.52 * rz + 0.68 * uz
    l1n = math.sqrt(l1x * l1x + l1y * l1y + l1z * l1z) or 1.0
    l1x, l1y, l1z = l1x / l1n, l1y / l1n, l1z / l1n

    l2x = 0.45 * vx + 0.72 * rx + 0.52 * ux
    l2y = 0.45 * vy + 0.72 * ry + 0.52 * uy
    l2z = 0.45 * vz + 0.72 * rz + 0.52 * uz
    l2n = math.sqrt(l2x * l2x + l2y * l2y + l2z * l2z) or 1.0
    l2x, l2y, l2z = l2x / l2n, l2y / l2n, l2z / l2n

    projected = []
    min_u = min_v = float("inf")
    max_u = max_v = float("-inf")

    for p0, p1, p2, col, sp_stride in raw_tris:
        x0, y0, z0 = p0
        x1, y1, z1 = p1
        x2, y2, z2 = p2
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
        rim = (1.0 - min(1.0, ndv)) * 0.16
        shade = 0.34 + 0.50 * k_dot + 0.24 * f_dot

        r0, g0, b0 = col
        luma = 0.299 * r0 + 0.587 * g0 + 0.114 * b0
        dark_lift = max(0.0, (55.0 - luma) / 55.0) * 26.0
        spec = rim * (32.0 + dark_lift * 0.8)
        rr = min(255, int(r0 * shade + dark_lift * (0.45 + 0.55 * k_dot) + spec))
        gg = min(255, int(g0 * shade + dark_lift * (0.48 + 0.55 * k_dot) + spec))
        bb_c = min(255, int(b0 * shade + dark_lift * (0.55 + 0.55 * k_dot) + spec))

        depth = ((x0 + x1 + x2) * vx + (y0 + y1 + y2) * vy + (z0 + z1 + z2) * vz) * 0.3333333
        projected.append((depth, u0, v0, u1, v1, u2, v2, (rr, gg, bb_c), sp_stride))

    # Include build-plate footprint in framing when bed_mm is passed without part_ids filter
    if bed_mm and not id_set and len(bed_mm) >= 2:
        bw, bh = float(bed_mm[0]), float(bed_mm[1])
        for gx in (0.0, bw):
            for gy in (0.0, bh):
                gu = gx * rx + gy * ry
                gv = gx * ux + gy * uy
                if gu < min_u: min_u = gu
                if gu > max_u: max_u = gu
                if gv < min_v: min_v = gv
                if gv > max_v: max_v = gv

    ss_w, ss_h = w * 2, h * 2
    img = Image.new("RGB", (ss_w, ss_h), tuple(bg_rgb))
    draw = ImageDraw.Draw(img)

    if max_u > min_u and max_v > min_v:
        span_u = max(max_u - min_u, 1e-3)
        span_v = max(max_v - min_v, 1e-3)
        scale = min((ss_w * 0.84) / span_u, (ss_h * 0.84) / span_v)
        cu = (min_u + max_u) * 0.5
        cv = (min_v + max_v) * 0.5
        half_w, half_h = ss_w * 0.5, ss_h * 0.5

        def to_px(x, y, z=0.0):
            u = x * rx + y * ry + z * rz
            v = x * ux + y * uy + z * uz
            return (half_w + (u - cu) * scale, half_h - (v - cv) * scale)

        # Draw ground plate / subtle reference grid at z=0
        if show_grid:
            if bed_mm and len(bed_mm) >= 2:
                bw, bh = float(bed_mm[0]), float(bed_mm[1])
                plate_pts = [to_px(0, 0, 0), to_px(bw, 0, 0), to_px(bw, bh, 0), to_px(0, bh, 0)]
                draw.polygon(plate_pts, fill=(32, 38, 50), outline=(74, 88, 112))
                step = 32.0
                x_g = step
                while x_g < bw:
                    draw.line([to_px(x_g, 0, 0), to_px(x_g, bh, 0)], fill=(44, 52, 68), width=2)
                    x_g += step
                y_g = step
                while y_g < bh:
                    draw.line([to_px(0, y_g, 0), to_px(bw, y_g, 0)], fill=(44, 52, 68), width=2)
                    y_g += step
            else:
                z_base = float(asm_bb[2])
                g_span = max(asm_bb[3] - asm_bb[0], asm_bb[4] - asm_bb[1], 40.0) * 0.7
                gx0, gy0 = asm_c[0] - g_span, asm_c[1] - g_span
                gx1, gy1 = asm_c[0] + g_span, asm_c[1] + g_span
                for k in range(5):
                    t = k / 4.0
                    xk = gx0 + (gx1 - gx0) * t
                    yk = gy0 + (gy1 - gy0) * t
                    draw.line([to_px(xk, gy0, z_base), to_px(xk, gy1, z_base)], fill=(36, 42, 56), width=2)
                    draw.line([to_px(gx0, yk, z_base), to_px(gx1, yk, z_base)], fill=(36, 42, 56), width=2)

        projected.sort(key=lambda t: t[0])
        ss_norm = min(ss_w, ss_h) / 360.0
        for _, u0, v0, u1, v1, u2, v2, fill_rgb, sp_stride in projected:
            x0p = half_w + (u0 - cu) * scale
            y0p = half_h - (v0 - cv) * scale
            x1p = half_w + (u1 - cu) * scale
            y1p = half_h - (v1 - cv) * scale
            x2p = half_w + (u2 - cu) * scale
            y2p = half_h - (v2 - cv) * scale
            if sp_stride > 1.5:
                span_px = max(
                    max(x0p, x1p, x2p) - min(x0p, x1p, x2p),
                    max(y0p, y1p, y2p) - min(y0p, y1p, y2p),
                )
                r_px = min(4.2, max(1.2, math.sqrt(sp_stride) * 0.30)) * ss_norm
                if span_px < r_px * 2.0:
                    cxp = (x0p + x1p + x2p) * 0.3333333
                    cyp = (y0p + y1p + y2p) * 0.3333333
                    draw.ellipse((cxp - r_px, cyp - r_px, cxp + r_px, cyp + r_px), fill=fill_rgb)
                    continue
            draw.polygon(((x0p, y0p), (x1p, y1p), (x2p, y2p)), fill=fill_rgb)

        # Draw optional 3D pin callouts
        for pin in (pins or ()):
            px, py = pin.get("x"), pin.get("y")
            pz = pin.get("z") if pin.get("z") is not None else 0.0
            if px is None or py is None:
                continue
            sx, sy = to_px(float(px), float(py), float(pz))
            pcol = (56, 189, 248) if pin.get("author") == "agent" else (245, 158, 11)
            r_dot = 12
            draw.ellipse((sx - r_dot, sy - r_dot, sx + r_dot, sy + r_dot), fill=pcol, outline=(255, 255, 255), width=3)
            pid_txt = str(pin.get("id") or "")
            if pid_txt:
                draw.text((sx + 16, sy - 10), pid_txt, fill=(240, 246, 255))

    out = img.resize((w, h), Image.Resampling.LANCZOS)
    if label:
        od = ImageDraw.Draw(out)
        od.rectangle((8, 8, 8 + len(label) * 7 + 16, 30), fill=(15, 19, 28))
        od.text((16, 13), label, fill=(216, 228, 244))
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_contact_sheet_png(
    asm_data,
    views=("iso", "front", "right", "top"),
    width=1280,
    height=960,
    part_ids=None,
    explode=0.0,
    bed_mm=None,
    show_grid=True,
    pins=None,
):
    """Render a 2x2 labeled multi-angle contact sheet PNG for rapid LLM spatial inspection."""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    w = max(480, min(2000, int(width or 1280)))
    h = max(360, min(2000, int(height or 960)))
    cw, ch = w // 2, h // 2
    sheet = Image.new("RGB", (w, h), (12, 15, 22))
    positions = [(0, 0), (cw, 0), (0, ch), (cw, ch)]
    for idx_v, vname in enumerate(list(views)[:4]):
        cell_png = render_3d_view_png(
            asm_data,
            view=vname,
            width=cw,
            height=ch,
            part_ids=part_ids,
            explode=explode,
            bed_mm=bed_mm,
            show_grid=show_grid,
            pins=pins,
            label=str(vname).upper(),
        )
        if cell_png:
            cell_im = Image.open(io.BytesIO(cell_png))
            sheet.paste(cell_im, positions[idx_v])
    draw = ImageDraw.Draw(sheet)
    draw.line([(cw, 0), (cw, h)], fill=(48, 58, 76), width=2)
    draw.line([(0, ch), (w, ch)], fill=(48, 58, 76), width=2)
    buf = io.BytesIO()
    sheet.save(buf, format="PNG", optimize=True)
    return buf.getvalue()

