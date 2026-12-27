"""Extract Bambu Studio / MakerWorld project details and Auxiliaries from .3mf archives.

Single source of truth for reading `3D/3dmodel.model` metadata (Title, Designer, License,
Description, ProfileTitle, ProfileDescription, dates, cover) and embedded `Auxiliaries/`
files (Model Pictures, Profile Pictures, Assembly Guide, Bill of Materials, Others).
"""

import html as _html
import mimetypes
import os
import posixpath
import xml.etree.ElementTree as ET
import zipfile

_SAFE_INLINE_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "application/pdf",
    "text/plain",
})

_EXTRA_MIMES = {
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})

_META_KEYS = (
    "Title",
    "Designer",
    "DesignerUserId",
    "License",
    "Copyright",
    "CreationDate",
    "ModificationDate",
    "Application",
    "Origin",
    "ProfileTitle",
    "ProfileDescription",
    "ProfileCover",
    "DesignerCover",
    "Description",
    "Thumbnail_Middle",
)


def _normalize_aux_rel_path(rel_path):
    """Validate and normalize an internal .3mf ZIP path restricted to Auxiliaries/ or Metadata/."""
    if not rel_path or not isinstance(rel_path, str):
        return None
    raw = rel_path.strip().replace("\\", "/")
    if raw.startswith("/") or "\x00" in raw:
        return None
    norm = posixpath.normpath(raw)
    if norm.startswith("..") or "/../" in f"/{norm}/":
        return None
    if not (norm.startswith("Auxiliaries/") or norm.startswith("Metadata/")):
        return None
    return norm


def _file_kind(ext):
    if ext in _IMAGE_EXTS:
        return "image"
    if ext == ".pdf":
        return "pdf"
    if ext in (".txt", ".md", ".csv"):
        return "text"
    return "file"


def _unescape_rich(val):
    if not val:
        return ""
    s = str(val).strip()
    if not s:
        return ""
    # MakerWorld often double-encodes HTML inside 3MF XML attributes/elements
    if "&lt;" in s or "&gt;" in s or "&amp;" in s or "&#" in s:
        s = _html.unescape(s)
    return s.strip()


def extract_project_details(threemf_path, xml_overrides=None):
    """Parse MakerWorld/Bambu Studio project metadata & Auxiliaries lists from a .3mf file."""
    meta = {k: "" for k in _META_KEYS}
    model_pictures = []
    profile_pictures = []
    assembly_guides = []
    bom_files = []
    other_files = []
    cover_path = None
    aux_paths = set()

    if not threemf_path or not os.path.isfile(threemf_path):
        return {
            "meta": meta,
            "cover_path": None,
            "model_pictures": [],
            "profile_pictures": [],
            "assembly_guides": [],
            "bom_files": [],
            "other_files": [],
            "has_rich_details": False,
        }

    ov = xml_overrides if isinstance(xml_overrides, dict) else {}
    try:
        with zipfile.ZipFile(threemf_path, "r") as zf:
            names = zf.namelist()
            name_set = set(names)
            model_bytes = ov.get("3D/3dmodel.model")
            if model_bytes is None and "3D/3dmodel.model" in name_set:
                model_bytes = zf.read("3D/3dmodel.model")
            if model_bytes:
                try:
                    root = ET.fromstring(model_bytes)
                    for el in root:
                        if el.tag.endswith("metadata"):
                            k = el.attrib.get("name") or ""
                            if k in meta and el.text:
                                meta[k] = el.text.strip()
                except Exception:
                    pass

            for info in zf.infolist():
                fn = info.filename
                if not fn or fn.endswith("/"):
                    continue
                if fn.startswith("Auxiliaries/"):
                    aux_paths.add(fn)
                    rel = fn[len("Auxiliaries/"):]
                    parts = rel.split("/")
                    if not parts or parts[0].startswith("."):
                        continue
                    folder = parts[0].lower()
                    base = posixpath.basename(fn)
                    if not base or base.startswith("."):
                        continue
                    ext = posixpath.splitext(base)[1].lower()
                    rec = {
                        "path": fn,
                        "name": base,
                        "size": int(info.file_size or 0),
                        "ext": ext,
                        "kind": _file_kind(ext),
                    }
                    if folder == "model pictures" and ext in _IMAGE_EXTS:
                        model_pictures.append(rec)
                    elif folder == "profile pictures" and ext in _IMAGE_EXTS:
                        profile_pictures.append(rec)
                    elif folder in ("assembly guide", "assembly guides"):
                        assembly_guides.append(rec)
                    elif folder in ("bill of materials", "bom"):
                        bom_files.append(rec)
                    else:
                        other_files.append(rec)

            if model_pictures:
                cover_path = model_pictures[0]["path"]
            elif profile_pictures:
                cover_path = profile_pictures[0]["path"]
            else:
                for cand in (
                    "Auxiliaries/.thumbnails/thumbnail_3mf.png",
                    "Auxiliaries/.thumbnails/thumbnail_middle.png",
                    "Metadata/plate_1.png",
                ):
                    if cand in name_set:
                        cover_path = cand
                        break
    except Exception:
        pass

    meta["Description"] = _unescape_rich(meta.get("Description"))
    meta["ProfileDescription"] = _unescape_rich(meta.get("ProfileDescription"))
    if meta.get("Copyright") in ("[]", "{}"):
        meta["Copyright"] = ""

    has_rich = bool(
        meta.get("Description")
        or meta.get("ProfileDescription")
        or meta.get("Designer")
        or model_pictures
        or profile_pictures
        or assembly_guides
        or bom_files
        or other_files
    )

    return {
        "meta": meta,
        "cover_path": cover_path,
        "model_pictures": model_pictures,
        "profile_pictures": profile_pictures,
        "assembly_guides": assembly_guides,
        "bom_files": bom_files,
        "other_files": other_files,
        "has_rich_details": has_rich,
    }


def read_project_aux(threemf_path, rel_path):
    """Safely read an embedded Auxiliaries/ or Metadata/ file from a .3mf ZIP.

    Returns `(bytes, mime_type, filename, inline_safe)` or `None` if missing/invalid.
    """
    norm = _normalize_aux_rel_path(rel_path)
    if not norm or not threemf_path or not os.path.isfile(threemf_path):
        return None
    try:
        with zipfile.ZipFile(threemf_path, "r") as zf:
            if norm not in zf.namelist():
                return None
            info = zf.getinfo(norm)
            if info.file_size > 48 * 1024 * 1024:
                return None
            data = zf.read(norm)
    except Exception:
        return None

    name = posixpath.basename(norm) or "attachment"
    ext = posixpath.splitext(name)[1].lower()
    # Never serve SVG inline to avoid active script execution
    if ext == ".svg":
        return (data, "application/octet-stream", name, False)
    mime = _EXTRA_MIMES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    base_mime = mime.split(";")[0].strip().lower()
    inline_safe = base_mime in _SAFE_INLINE_MIMES
    return (data, mime, name, inline_safe)
