"""Shared 3MF XML, affine transform, ZIP validation, atomic rewrite, and metadata primitives.

Zero-dependency Python standard library leaf module shared by `gui/`, `workspace/`,
`cloud/`, and `gcode_inspect/`.
"""
import copy
import math
import os
import re
import struct
import threading
import uuid
import xml.etree.ElementTree as ET
import zipfile

MAX_ZIP_ENTRIES = 2000
MAX_ZIP_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024  # 1 GB (high-poly MakerWorld 3MF XML meshes easily reach 300-600 MB)
MAX_ZIP_ENTRY_RATIO = 120.0
ZIP_RATIO_CHECK_MIN_BYTES = 50 * 1024 * 1024

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
ET.register_namespace("", NS_CORE)
ET.register_namespace("p", NS_PROD)


class Unsafe3MFError(ValueError):
    """Raised when an untrusted .3mf fails zip-slip, symlink, or size bounds."""


def validate_3mf_zip(path, allow_gcode_only=False):
    """Validate an untrusted .3mf ZIP archive before reading or copying (fail-closed)."""
    ap = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(ap):
        raise Unsafe3MFError("file not found: %s" % path)
    if not zipfile.is_zipfile(ap):
        raise Unsafe3MFError("not a valid .3mf ZIP archive")
    with zipfile.ZipFile(ap, "r") as z:
        infos = z.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise Unsafe3MFError("archive exceeds max entry count (%d)" % MAX_ZIP_ENTRIES)
        total_bytes = 0
        for info in infos:
            fn = info.filename
            norm = os.path.normpath(fn).replace("\\", "/")
            if fn.startswith("/") or fn.startswith("\\") or norm.startswith("..") or "/../" in ("/" + norm + "/"):
                raise Unsafe3MFError("unsafe archive path traversal: %s" % fn)
            # Reject Unix symlinks inside ZIP (S_IFLNK = 0o120000 in upper 16 bits of external_attr)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise Unsafe3MFError("symlinks forbidden in archive: %s" % fn)
            total_bytes += info.file_size
            if total_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise Unsafe3MFError("archive exceeds max uncompressed size (1 GB)")
            if info.file_size >= ZIP_RATIO_CHECK_MIN_BYTES:
                comp = max(1, int(info.compress_size or 0))
                if (info.file_size / comp) > MAX_ZIP_ENTRY_RATIO:
                    raise Unsafe3MFError("suspicious zip compression ratio in entry: %s" % fn)
        names = set(z.namelist())
        if "3D/3dmodel.model" not in names:
            has_plate_gcode = allow_gcode_only and any(
                re.fullmatch(r"Metadata/plate_\d+\.gcode", n) for n in names
            )
            if not has_plate_gcode:
                raise Unsafe3MFError("missing 3D/3dmodel.model")
    return True


def _raw_copy_zip_entry(src_fp, info, zout):
    """Copy an unchanged ZIP entry's compressed payload verbatim without decompressing/recompressing.

    Returns True on fast raw copy, or False when caller should fall back to standard read/writestr
    (e.g., encrypted entries or ZIP64 >4 GiB bounds).
    """
    if (info.flag_bits & 0x01) != 0:
        return False
    cur_off = zout.fp.tell()
    if info.compress_size >= 0xFFFFFFFF or info.file_size >= 0xFFFFFFFF or cur_off >= 0xFFFFFFFF:
        return False
    src_fp.seek(info.header_offset)
    lfh = src_fp.read(30)
    if len(lfh) != 30 or lfh[:4] != b"PK\x03\x04":
        return False
    fname_len, extra_len = struct.unpack("<HH", lfh[26:30])
    src_fp.seek(info.header_offset + 30 + fname_len + extra_len)

    ni = copy.copy(info)
    # Clear data-descriptor bit since exact CRC & sizes are written directly in the local header
    ni.flag_bits = ni.flag_bits & ~0x08
    ni.header_offset = cur_off
    zout.fp.write(ni.FileHeader(zip64=False))
    remaining = info.compress_size
    chunk_sz = 1048576
    while remaining > 0:
        buf = src_fp.read(chunk_sz if remaining > chunk_sz else remaining)
        if not buf:
            raise EOFError("unexpected EOF copying ZIP entry %s" % info.filename)
        zout.fp.write(buf)
        remaining -= len(buf)
    zout.start_dir = zout.fp.tell()
    zout.filelist.append(ni)
    zout.NameToInfo[ni.filename] = ni
    zout._didModify = True
    return True


def atomic_rewrite_3mf(src_path, dst_path, overrides, drop_names=None):
    """Rewrite a .3mf ZIP atomically (`dst.tmp` -> `os.replace`) with updated entries.

    Unchanged entries (e.g. 50-300 MB 3D/Objects/*.model meshes) are raw-streamed verbatim
    without decompression or recompression (~25ms vs ~1600ms and zero GIL contention).
    """
    drop = set(drop_names or ())
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)) or ".", exist_ok=True)
    tmp_path = "%s.tmp.%d.%d.%s" % (dst_path, os.getpid(), threading.get_ident(), uuid.uuid4().hex[:8])
    written = set()
    try:
        with open(src_path, "rb") as src_fp, zipfile.ZipFile(src_path, "r") as zin, zipfile.ZipFile(
            tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
        ) as zout:
            for info in zin.infolist():
                fn = info.filename
                if fn in drop:
                    continue
                if fn in overrides:
                    zout.writestr(fn, overrides[fn], compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
                    written.add(fn)
                else:
                    if not _raw_copy_zip_entry(src_fp, info, zout):
                        zout.writestr(fn, zin.read(fn), compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
            for fn, data in overrides.items():
                if fn not in written and fn not in drop:
                    zout.writestr(fn, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=1)
        os.replace(tmp_path, dst_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def local_tag(tag):
    """Strip XML namespace URI prefix from an ElementTree tag or attribute name."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def mat_identity():
    """Return 4x4 identity matrix as row-major 16-float list (column-vector multiply M * v)."""
    return [
        1.0, 0.0, 0.0, 0.0,
        0.0, 1.0, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def parse_transform(s):
    """Parse 3MF 12-float affine transform string into 4x4 column-vector matrix.

    3MF spec defines row-vector transform:
      [x' y' z' 1] = [x y z 1] * [[m00 m01 m02 0], [m10 m11 m12 0], [m20 m21 m22 0], [m30 m31 m32 1]]
    So x' = m00*x + m10*y + m20*z + m30.
    """
    if not s:
        return mat_identity()
    vals = [float(v) for v in s.split()]
    if len(vals) != 12:
        return mat_identity()
    m00, m01, m02, m10, m11, m12, m20, m21, m22, m30, m31, m32 = vals
    return [
        m00, m10, m20, m30,
        m01, m11, m21, m31,
        m02, m12, m22, m32,
        0.0, 0.0, 0.0, 1.0,
    ]


def format_transform(m):
    """Convert 4x4 column-vector matrix list[16] to 3MF 12-float row-vector transform string."""
    vals = [
        m[0], m[4], m[8],
        m[1], m[5], m[9],
        m[2], m[6], m[10],
        m[3], m[7], m[11],
    ]
    return " ".join("%.6g" % (0.0 if abs(v) < 1e-9 else v) for v in vals)


def mat_mul(a, b):
    """Multiply two 4x4 row-major matrices (16-float lists)."""
    out = [0.0] * 16
    for r in range(4):
        for c in range(4):
            out[r * 4 + c] = (
                a[r * 4 + 0] * b[0 * 4 + c]
                + a[r * 4 + 1] * b[1 * 4 + c]
                + a[r * 4 + 2] * b[2 * 4 + c]
                + a[r * 4 + 3] * b[3 * 4 + c]
            )
    return out


def mat_translate(dx, dy, dz=0.0):
    """Return 4x4 translation matrix."""
    return [
        1.0, 0.0, 0.0, float(dx),
        0.0, 1.0, 0.0, float(dy),
        0.0, 0.0, 1.0, float(dz),
        0.0, 0.0, 0.0, 1.0,
    ]


def mat_rot_x(deg):
    """Return 4x4 X-axis rotation matrix for `deg` degrees."""
    r = math.radians(float(deg))
    c, s = math.cos(r), math.sin(r)
    return [
        1.0, 0.0, 0.0, 0.0,
        0.0,  c,  -s,  0.0,
        0.0,  s,   c,  0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def mat_rot_y(deg):
    """Return 4x4 Y-axis rotation matrix for `deg` degrees."""
    r = math.radians(float(deg))
    c, s = math.cos(r), math.sin(r)
    return [
         c,  0.0,  s,  0.0,
        0.0, 1.0, 0.0, 0.0,
        -s,  0.0,  c,  0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def mat_rot_z(deg):
    """Return 4x4 Z-axis rotation matrix for `deg` degrees."""
    r = math.radians(float(deg))
    c, s = math.cos(r), math.sin(r)
    return [
        c, -s, 0.0, 0.0,
        s,  c, 0.0, 0.0,
        0.0, 0.0, 1.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def mat_scale(sx, sy, sz):
    """Return 4x4 non-uniform scale matrix."""
    return [
        float(sx), 0.0, 0.0, 0.0,
        0.0, float(sy), 0.0, 0.0,
        0.0, 0.0, float(sz), 0.0,
        0.0, 0.0, 0.0, 1.0,
    ]


def mat_from_quat(qx, qy, qz, qw):
    """Return 4x4 rotation matrix from unit quaternion (x, y, z, w)."""
    x, y, z, w = float(qx), float(qy), float(qz), float(qw)
    n = math.sqrt(x * x + y * y + z * z + w * w)
    if n < 1e-12:
        return mat_identity()
    x, y, z, w = x / n, y / n, z / n, w / n
    xx, yy, zz = x * x, y * y, z * z
    xy, xz, yz = x * y, x * z, y * z
    wx, wy, wz = w * x, w * y, w * z
    return [
        1.0 - 2.0 * (yy + zz), 2.0 * (xy - wz),       2.0 * (xz + wy),       0.0,
        2.0 * (xy + wz),       1.0 - 2.0 * (xx + zz), 2.0 * (yz - wx),       0.0,
        2.0 * (xz - wy),       2.0 * (yz + wx),       1.0 - 2.0 * (xx + yy), 0.0,
        0.0,                   0.0,                   0.0,                   1.0,
    ]


def mat_inv(m):
    """Return inverse of an invertible 4x4 affine matrix (row-major list[16])."""
    a, b, c, tx = m[0], m[1], m[2], m[3]
    d, e, f, ty = m[4], m[5], m[6], m[7]
    g, h, i, tz = m[8], m[9], m[10], m[11]
    c00 = e * i - f * h
    c01 = -(d * i - f * g)
    c02 = d * h - e * g
    det = a * c00 + b * c01 + c * c02
    if abs(det) < 1e-12:
        return mat_identity()
    inv_d = 1.0 / det
    r00 = c00 * inv_d
    r01 = -(b * i - c * h) * inv_d
    r02 = (b * f - c * e) * inv_d
    r10 = c01 * inv_d
    r11 = (a * i - c * g) * inv_d
    r12 = -(a * f - c * d) * inv_d
    r20 = c02 * inv_d
    r21 = -(a * h - b * g) * inv_d
    r22 = (a * e - b * d) * inv_d
    ntx = -(r00 * tx + r01 * ty + r02 * tz)
    nty = -(r10 * tx + r11 * ty + r12 * tz)
    ntz = -(r20 * tx + r21 * ty + r22 * tz)
    return [
        r00, r01, r02, ntx,
        r10, r11, r12, nty,
        r20, r21, r22, ntz,
        0.0, 0.0, 0.0, 1.0,
    ]


def set_meta(elem, key, value):
    """Set or insert a `<metadata key="..." value="..."/>` child on `elem`."""
    for m in elem.findall("metadata"):
        if m.get("key") == key:
            m.set("value", str(value))
            return
    m = ET.SubElement(elem, "metadata")
    m.set("key", str(key))
    m.set("value", str(value))


def get_meta(elem, key, default=None):
    """Read `<metadata key="..."/>` value from `elem`, or return `default`."""
    if elem is None:
        return default
    for m in elem.findall("metadata"):
        if m.get("key") == key:
            return m.get("value")
    return default


def del_meta(elem, key):
    """Remove all `<metadata key="..."/>` children matching `key` from `elem`."""
    for m in list(elem.findall("metadata")):
        if m.get("key") == key:
            elem.remove(m)


def detect_capabilities(path):
    """Return (has_slice, has_assembly) for a file or STL directory."""
    ap = os.path.abspath(os.path.expanduser(path))
    if os.path.isdir(ap):
        return False, True
    low = ap.lower()
    if low.endswith(".gcode"):
        return True, False
    if low.endswith((".stl", ".obj", ".glb", ".gltf")):
        return False, True
    if low.endswith(".3mf"):
        has_slice = has_mesh = False
        with zipfile.ZipFile(ap) as z:
            for n in z.namelist():
                if n.startswith("Metadata/plate_") and n.endswith(".gcode"):
                    has_slice = True
                if n.startswith("3D/Objects/") and n.endswith(".model"):
                    has_mesh = True
            if not has_mesh and "3D/3dmodel.model" in z.namelist():
                # Check if 3dmodel.model contains inline <mesh>
                if b"<mesh" in z.read("3D/3dmodel.model"):
                    has_mesh = True
        return has_slice, has_mesh
    return False, False


def read_gcode_bed_type(gcode_3mf_path, plate_num=1):
    """Read `(curr_bed_type, first_m140_temp_c)` emitted inside a sliced `.gcode.3mf`."""
    if not gcode_3mf_path or not os.path.isfile(gcode_3mf_path) or not zipfile.is_zipfile(gcode_3mf_path):
        return None, None
    try:
        with zipfile.ZipFile(gcode_3mf_path, "r") as z:
            names = z.namelist()
            target = "Metadata/plate_%d.gcode" % int(plate_num or 1)
            if target not in names:
                gcs = [n for n in names if n.startswith("Metadata/plate_") and n.endswith(".gcode")]
                target = gcs[0] if gcs else None
            if not target:
                return None, None
            raw = z.read(target)
            # Check header (first 128KB) and footer/config block (last 64KB) where BambuStudio writes curr_bed_type & M140
            head = raw[:131072].decode("utf-8", "ignore")
            tail = raw[-65536:].decode("utf-8", "ignore") if len(raw) > 131072 else ""
            combined = head + "\n" + tail
            m_bed = re.search(r"^;\s*curr_bed_type\s*=\s*(.+?)\s*$", combined, re.M)
            bed = m_bed.group(1).strip() if m_bed else None
            m_tmp = re.search(r"^M1[49]0\s+S(\d+(?:\.\d+)?)\b", head, re.M)
            temp_c = int(round(float(m_tmp.group(1)))) if m_tmp else None
            return bed, temp_c
    except Exception:
        return None, None
