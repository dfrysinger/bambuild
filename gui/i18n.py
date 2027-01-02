"""Dynamic internationalization (i18n) SSOT for Bambu Studio and Bambu Connect GUI automation.

Zero hardcoded language allowlists:
  - Bambu Studio: dynamically discovers every `<app>/Contents/Resources/i18n/<lang>/BambuStudio.mo`
    compiled gettext catalog (all 23 bundled today + any new languages added in future releases)
    and reads the user's active language from `BambuStudio.conf`.
  - Bambu Connect: dynamically discovers every language in `app.asar`'s i18next `resources` map
    (`en`, `zh`, and any future languages Bambu adds) and extracts their exact translation strings.
  - Apple Vision OCR: dynamically queries `VNRecognizeTextRequest.supportedRecognitionLanguages`
    at runtime, resolving `[vision_lang, "en-US"]` automatically (with Latin-script fallback for
    Latin locales not listed by Vision, and fail-closed diagnostics for unsupported non-Latin
    scripts).
"""
import gettext
import json
import os
import re
import struct
import subprocess
import threading
import unicodedata

try:
    import Vision
except ImportError:
    Vision = None

DEFAULT_STUDIO_APP = os.environ.get("BSGUI_APP") or "/Applications/BambuStudio.app"
DEFAULT_STUDIO_CONF = os.path.expanduser("~/Library/Application Support/BambuStudio/BambuStudio.conf")
DEFAULT_CONNECT_APP = "/Applications/Bambu Connect.app"
DEFAULT_CONNECT_DATA = os.path.expanduser("~/Library/Application Support/Bambu Connect")


class GuiError(Exception):
    """exit_code: 3 control/landmark not found (nothing done), 6 outcome unknown."""
    def __init__(self, msg, exit_code=3, shot=None):
        super().__init__(msg)
        self.exit_code = exit_code
        self.shot = shot

_LANG_OVERRIDE = threading.local()
_CACHE_LOCK = threading.Lock()
_MO_CACHE = {}           # mo_path -> ((size, mtime_ns), dict[str, str])
_ASAR_CACHE = {}         # asar_path -> ((size, mtime_ns), dict[str, dict[str, str]])
_VISION_SUPPORTED = None # cached tuple[str, ...] from VNRecognizeTextRequest


class LangOverride:
    """Thread-local language override for offline & live multi-language QA testing."""

    def __init__(self, lang, app="all"):
        self.lang = lang
        self.app = app
        self._prev = None

    def __enter__(self):
        cur = dict(getattr(_LANG_OVERRIDE, "values", None) or {})
        self._prev = dict(cur)
        if self.lang:
            if self.app == "all":
                cur["studio"] = self.lang
                cur["connect"] = self.lang
            else:
                cur[self.app] = self.lang
            _LANG_OVERRIDE.values = cur
        return self

    def __exit__(self, *exc):
        _LANG_OVERRIDE.values = self._prev
        return False


def _norm_locale(code):
    return re.sub(r"[^A-Za-z0-9]+", "_", str(code or "").strip()).strip("_")


def _match_locale(requested, available):
    """Resolve `requested` (e.g. 'de_DE', 'zh-Hans', 'en_GB') against `available` catalog codes."""
    avail = list(available or ())
    if not avail:
        return "en"
    by_lower = {_norm_locale(a).lower(): a for a in avail}
    req = _norm_locale(requested).lower()
    if not req:
        return by_lower.get("en", "en")
    if req in by_lower:
        return by_lower[req]
    # Chinese script aliases
    if req in ("zh_hans", "zh_sg", "zh_chs", "zh"):
        for cand in ("zh_cn", "zh_hans", "zh"):
            if cand in by_lower:
                return by_lower[cand]
    if req in ("zh_hant", "zh_hk", "zh_mo", "zh_cht"):
        for cand in ("zh_tw", "zh_hant", "zh_hk", "zh"):
            if cand in by_lower:
                return by_lower[cand]
    # Primary subtag match (e.g. de_de -> de, ja_jp -> ja, pt_pt -> pt_br)
    primary = req.split("_", 1)[0]
    if primary in by_lower:
        return by_lower[primary]
    for k, orig in by_lower.items():
        if k.split("_", 1)[0] == primary:
            return orig
    return by_lower.get("en", "en")


# ------------------------------------------------------------------ Apple Vision languages
def supported_vision_languages():
    """Return macOS Apple Vision's live supported recognition languages (dynamically queried)."""
    global _VISION_SUPPORTED
    if _VISION_SUPPORTED is not None:
        return _VISION_SUPPORTED
    if Vision is None:
        _VISION_SUPPORTED = ("en-US",)
        return _VISION_SUPPORTED
    try:
        req = Vision.VNRecognizeTextRequest.alloc().init()
        langs = req.supportedRecognitionLanguagesAndReturnError_(None)[0]
        _VISION_SUPPORTED = tuple(str(x) for x in (langs or ())) or ("en-US",)
    except Exception:
        _VISION_SUPPORTED = ("en-US",)
    return _VISION_SUPPORTED


def _is_latin_catalog(strings):
    """Heuristic check whether a locale's translated strings are predominantly Latin script."""
    letters = 0
    latin = 0
    for s in strings:
        for ch in str(s or ""):
            if ch.isalpha():
                letters += 1
                if "LATIN" in unicodedata.name(ch, ""):
                    latin += 1
    return letters == 0 or (latin / float(letters)) >= 0.70


def resolve_vision_support(lang, sample_strings=(), vision_supported=None):
    """Map any locale code to macOS Vision recognition languages dynamically.

    Returns `{lang, vision_langs, supported, exact_match, script_fallback}`.
    """
    sup = tuple(vision_supported) if vision_supported is not None else supported_vision_languages()
    sup_by_lower = {s.lower(): s for s in sup}
    norm = _norm_locale(lang).lower()
    bcp = norm.replace("_", "-")
    primary = norm.split("_", 1)[0] if norm else "en"

    if not primary or primary == "en":
        return {"lang": lang or "en", "vision_langs": ("en-US",), "supported": True,
                "exact_match": True, "script_fallback": False}

    matched = None
    # Chinese script mapping (Bambu uses zh_CN / zh_TW; Apple Vision uses zh-Hans / zh-Hant)
    if primary == "zh":
        want = "zh-hant" if any(t in norm for t in ("tw", "hk", "mo", "hant", "cht")) else "zh-hans"
        matched = sup_by_lower.get(want)
    if matched is None and bcp in sup_by_lower:
        matched = sup_by_lower[bcp]
    if matched is None:
        for s in sup:
            if s.lower().split("-", 1)[0] == primary:
                matched = s
                break

    if matched is not None:
        langs = (matched,) if matched == "en-US" else (matched, "en-US")
        return {"lang": lang, "vision_langs": langs, "supported": True,
                "exact_match": True, "script_fallback": False}

    # Not listed directly by Vision: if the catalog uses Latin script (e.g. Hungarian 'hu'),
    # Vision's Latin recognizers read it reliably; non-Latin scripts (e.g. Greek 'el') fail closed.
    if _is_latin_catalog(sample_strings):
        fallback_langs = ["en-US"]
        if "de-DE" in sup:
            fallback_langs.append("de-DE")
        return {"lang": lang, "vision_langs": tuple(fallback_langs), "supported": True,
                "exact_match": False, "script_fallback": True}

    return {"lang": lang, "vision_langs": ("en-US",), "supported": False,
            "exact_match": False, "script_fallback": False}


# ------------------------------------------------------------------ Bambu Studio .mo discovery
def studio_i18n_dir(app_path=None):
    ap = os.path.abspath(os.path.expanduser(app_path or DEFAULT_STUDIO_APP))
    return os.path.join(ap, "Contents", "Resources", "i18n")


def studio_available_languages(app_path=None):
    """Discover every language with a compiled `BambuStudio.mo` inside `BambuStudio.app`."""
    root = studio_i18n_dir(app_path=app_path)
    if not os.path.isdir(root):
        return ["en"]
    langs = []
    try:
        for entry in sorted(os.listdir(root)):
            if os.path.isfile(os.path.join(root, entry, "BambuStudio.mo")):
                langs.append(entry)
    except OSError:
        return ["en"]
    return langs or ["en"]


def _load_mo(mo_path):
    """Load a gettext `.mo` file into a `{msgid: translated}` dict, cached by (size, mtime_ns)."""
    if not mo_path or not os.path.isfile(mo_path):
        return {}
    try:
        st = os.stat(mo_path)
        sig = (st.st_size, st.st_mtime_ns)
    except OSError:
        return {}
    with _CACHE_LOCK:
        cached = _MO_CACHE.get(mo_path)
        if cached and cached[0] == sig:
            return cached[1]
    out = {}
    try:
        with open(mo_path, "rb") as fh:
            tr = gettext.GNUTranslations(fh)
        for k, v in tr._catalog.items():
            if not v:
                continue
            if isinstance(k, str) and k:
                out[k] = v
                if "\x04" in k:
                    plain = k.split("\x04", 1)[1]
                    out.setdefault(plain, v)
            elif isinstance(k, tuple) and len(k) == 2 and isinstance(k[1], str) and k[1]:
                out.setdefault(k[1], v)
    except Exception:
        out = {}
    with _CACHE_LOCK:
        _MO_CACHE[mo_path] = (sig, out)
    return out


def studio_configured_language(conf_path=None):
    """Read Bambu Studio's configured UI language (override -> env -> BambuStudio.conf -> 'en')."""
    ov = (getattr(_LANG_OVERRIDE, "values", None) or {}).get("studio")
    if ov:
        return str(ov)
    env_lang = os.environ.get("BSGUI_LANG")
    if env_lang:
        return str(env_lang).strip()
    cp = os.path.expanduser(conf_path or os.environ.get("BSGUI_STUDIO_CONF") or DEFAULT_STUDIO_CONF)
    if os.path.isfile(cp):
        try:
            with open(cp, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            lang = ((data.get("app") or {}).get("language") or data.get("language") or "").strip()
            if lang:
                return lang
        except Exception:
            pass
    return "en"


# ------------------------------------------------------------------ Bambu Connect app.asar discovery
def _extract_js_object(src, brace_start):
    """Return slice `{...}` starting at `brace_start`, respecting quoted JS strings."""
    if brace_start < 0 or brace_start >= len(src) or src[brace_start] != "{":
        return ""
    depth = 0
    in_str = None
    esc = False
    for i in range(brace_start, len(src)):
        ch = src[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ('"', "'"):
                in_str = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return src[brace_start:i + 1]
    return ""


def _parse_js_translation_object(obj_src, consts):
    """Parse a minified JS `{key:"val", "key 2":constVar}` translation object into a Python dict."""
    out = {}
    if not obj_src:
        return out
    pat = re.compile(
        r'[,{]\s*(?:"([^"\\]*(?:\\.[^"\\]*)*)"|([A-Za-z_$][\w$]*))\s*:\s*'
        r'(?:"([^"\\]*(?:\\.[^"\\]*)*)"|([A-Za-z_$][\w$]*))'
    )
    for m in pat.finditer(obj_src):
        key = m.group(1) if m.group(1) is not None else m.group(2)
        if not key:
            continue
        if m.group(3) is not None:
            raw_val = m.group(3)
            try:
                val = json.loads('"' + raw_val + '"')
            except Exception:
                val = raw_val
        else:
            val = consts.get(m.group(4))
        if isinstance(val, str) and val:
            out[key] = val
    return out


_MAX_ASAR_JSON_BYTES = 16 * 1024 * 1024
_MAX_ASAR_ASSET_BYTES = 32 * 1024 * 1024


def _load_connect_asar_bundles(app_path=None):
    """Dynamically discover and extract every i18next language bundle inside Bambu Connect's `app.asar`."""
    ap = os.path.abspath(os.path.expanduser(
        app_path or os.environ.get("BAM_BAMBU_CONNECT_APP") or DEFAULT_CONNECT_APP
    ))
    asar = os.path.join(ap, "Contents", "Resources", "app.asar")
    if not os.path.isfile(asar):
        return {}
    try:
        st = os.stat(asar)
        sig = (st.st_size, st.st_mtime_ns)
    except OSError:
        return {}
    with _CACHE_LOCK:
        cached = _ASAR_CACHE.get(asar)
        if cached and cached[0] == sig:
            return cached[1]

    bundles = {}
    try:
        with open(asar, "rb") as fh:
            hdr = fh.read(16)
            if len(hdr) < 16:
                return {}
            hdr_pickle = struct.unpack("<I", hdr[4:8])[0]
            _, json_size = struct.unpack("<II", hdr[8:16])
            if json_size <= 0 or json_size > _MAX_ASAR_JSON_BYTES:
                return {}
            meta = json.loads(fh.read(json_size).decode("utf-8"))
            data_start = 8 + hdr_pickle
            cur = meta
            for part in (".vite", "renderer", "main_window", "assets"):
                cur = (cur.get("files") or {}).get(part) or {}
            assets = cur.get("files") or {}
            for fn, info in assets.items():
                if not (fn.startswith("index-") and fn.endswith(".js")):
                    continue
                try:
                    offset = int(info["offset"])
                    size = int(info["size"])
                except (KeyError, TypeError, ValueError):
                    continue
                if offset < 0 or size < 0 or size > _MAX_ASAR_ASSET_BYTES:
                    continue
                fh.seek(data_start + offset)
                txt = fh.read(size).decode("utf-8", errors="ignore")
                consts = None
                for res_m in re.finditer(r"resources\s*:\s*\{", txt):
                    res_obj = _extract_js_object(txt, res_m.end() - 1)
                    lang_vars = re.findall(
                        r'(?:["\']?([A-Za-z]{2}(?:[-_][A-Za-z0-9]+)?)["\']?)\s*:\s*\{\s*translation\s*:\s*([A-Za-z_$][\w$]*)\s*\}',
                        res_obj,
                    )
                    if not lang_vars:
                        continue
                    if consts is None:
                        consts = {}
                        for cm in re.finditer(r'(?:^|[,;])\s*([A-Za-z_$][\w$]*)\s*=\s*"([^"\\]*(?:\\.[^"\\]*)*)"', txt):
                            try:
                                consts[cm.group(1)] = json.loads('"' + cm.group(2) + '"')
                            except Exception:
                                consts[cm.group(1)] = cm.group(2)
                    for lang_code, var_name in lang_vars:
                        vm = re.search(r'(?:^|[,;\s])' + re.escape(var_name) + r'\s*=\s*\{', txt)
                        if not vm:
                            continue
                        obj_src = _extract_js_object(txt, vm.end() - 1)
                        parsed = _parse_js_translation_object(obj_src, consts)
                        if parsed:
                            bundles.setdefault(lang_code, {}).update(parsed)
    except Exception:
        bundles = {}

    with _CACHE_LOCK:
        _ASAR_CACHE[asar] = (sig, bundles)
    return bundles


def connect_available_languages(app_path=None):
    bundles = _load_connect_asar_bundles(app_path=app_path)
    return sorted(bundles.keys()) or ["en"]


def _macos_preferred_language():
    try:
        r = subprocess.run(
            ["/usr/bin/defaults", "read", "-g", "AppleLanguages"],
            capture_output=True, text=True, timeout=2,
        )
        m = re.search(r'"?([A-Za-z]{2}(?:[-_][A-Za-z0-9]+)*)"?', r.stdout or "")
        if m:
            return m.group(1)
    except Exception:
        pass
    return "en"


def _connect_localstorage_language(data_dir=None):
    """Best-effort read of Bambu Connect's persisted UI language from Chromium Local Storage."""
    ldb_dir = os.path.join(os.path.expanduser(data_dir or DEFAULT_CONNECT_DATA), "Local Storage", "leveldb")
    if not os.path.isdir(ldb_dir):
        return None
    try:
        files = sorted(
            (os.path.join(ldb_dir, f) for f in os.listdir(ldb_dir) if f.endswith((".log", ".ldb"))),
            key=lambda p: os.path.getmtime(p),
            reverse=True,
        )
        for fp in files[:6]:
            with open(fp, "rb") as fh:
                raw = fh.read(256 * 1024)
            # Bambu Connect stores its UI language under localStorage key "LANGUAGE" (e.g. "en"/"zh")
            for pat in (
                rb'LANGUAGE[^\x20-\x7e]{1,8}([A-Za-z]{2}(?:[-_][A-Za-z]{2,4})?)',
                rb'i18nextLng[^\x20-\x7e]{0,8}([A-Za-z]{2}(?:[-_][A-Za-z]{2,4})?)',
                rb'"language"\s*:\s*"([A-Za-z]{2}(?:[-_][A-Za-z]{2,4})?)"',
            ):
                hits = re.findall(pat, raw)
                if hits:
                    return hits[-1].decode("ascii", errors="ignore")
    except Exception:
        pass
    return None


def connect_configured_language(data_dir=None):
    ov = (getattr(_LANG_OVERRIDE, "values", None) or {}).get("connect")
    if ov:
        return str(ov)
    for env_k in ("BSGUI_CONNECT_LANG", "BSGUI_LANG"):
        val = os.environ.get(env_k)
        if val:
            return str(val).strip()
    ls_lang = _connect_localstorage_language(data_dir=data_dir)
    if ls_lang:
        return ls_lang
    return _macos_preferred_language()


# ------------------------------------------------------------------ Catalog SSOT
def _flex_escape(text):
    """Regex-escape `text`, turning internal whitespace runs into `\\s+` for OCR tolerance."""
    parts = re.split(r"\s+", str(text or "").strip())
    return r"\s+".join(re.escape(p) for p in parts if p)


def _strip_accents(text):
    """Strip accents/combining marks from Latin (and Japanese kana dakuten) only.

    Never decomposes Korean Hangul syllables into Jamo or strips Thai tone/vowel marks
    (which would collapse distinct words like ส่ง/สง or ใช่/ใช).
    """
    out = []
    for ch in str(text or ""):
        cp = ord(ch)
        if (0x0E00 <= cp <= 0x0E7F) or (0xAC00 <= cp <= 0xD7AF) or (0x1100 <= cp <= 0x11FF) or (0x3130 <= cp <= 0x318F):
            out.append(ch)
            continue
        if unicodedata.combining(ch):
            if (0x0300 <= cp <= 0x036F) or cp in (0x3099, 0x309A):
                continue
            out.append(ch)
            continue
        name = unicodedata.name(ch, "")
        if "LATIN" in name or "KATAKANA" in name or "HIRAGANA" in name:
            for d in unicodedata.normalize("NFKD", ch):
                if not unicodedata.combining(d):
                    out.append(d)
        else:
            out.append(ch)
    return "".join(out)


class Catalog:
    """Active-locale UI translation catalog with bilingual (active + English) pattern builders."""

    def __init__(self, app, lang, mapping, vision_info=None):
        self.app = app
        self.lang = lang or "en"
        self._map = dict(mapping or {})
        sample = [self._map.get(k, "") for k in ("Device", "Control", "Send", "Cancel", "Send to print", "Print")]
        self.vision_info = vision_info or resolve_vision_support(self.lang, sample_strings=sample)
        self.vision_languages = tuple(self.vision_info["vision_langs"])

    @property
    def is_english(self):
        return _norm_locale(self.lang).lower().split("_", 1)[0] == "en"

    def require_vision_support(self):
        """Fail closed with a clear message if the active locale's script isn't supported by macOS Vision."""
        if not self.vision_info.get("supported"):
            raise GuiError(
                "%s UI language %r uses a script not supported by macOS Vision OCR on this Mac "
                "(supported Vision languages: %s); switch %s to a supported language such as English"
                % (self.app, self.lang, ", ".join(supported_vision_languages()[:12]) + "...", self.app),
                exit_code=3,
            )

    def text(self, msgid):
        """Return translated string for `msgid` in this locale, falling back to `msgid`."""
        val = self._map.get(msgid)
        return val if val else msgid

    def variants(self, msgid, *extras):
        """Return deduplicated candidate strings translating every key in `(msgid, *extras)` plus English fallbacks."""
        raw = []
        for item in (msgid,) + extras:
            if item:
                raw.append(self.text(item))
                raw.append(item)
        out = []
        seen = set()
        for item in raw:
            s = str(item or "").strip()
            if not s:
                continue
            key = s.lower()
            if key not in seen:
                seen.add(key)
                out.append(s)
            # Vision OCR on low-contrast UI fills (e.g. white-on-green tabs) occasionally drops Latin
            # diacritics (Gerät -> Gerat, Contrôle -> Controle) or trailing periods (Вкл. -> Вкл, Lum. -> Lum).
            extras_norm = [_strip_accents(s)]
            if s.endswith(".") and len(s) >= 3:
                extras_norm.append(s.rstrip("."))
                extras_norm.append(_strip_accents(s.rstrip(".")))
            for plain in extras_norm:
                if plain and plain.lower() not in seen:
                    seen.add(plain.lower())
                    out.append(plain)
        return out

    def pattern(self, msgid, *extras):
        """Unanchored alternation regex matching active locale or English fallback."""
        parts = [_flex_escape(v) for v in self.variants(msgid, *extras)]
        return "(?:" + "|".join(parts) + ")" if parts else re.escape(str(msgid))

    def prefix_re(self, msgid, *extras, min_chars=12):
        """Like `pattern()`, also matching UI-ellipsized prefixes of long labels (e.g. 'Automatische Bettnive...')."""
        parts = []
        seen = set()
        for v in self.variants(msgid, *extras):
            esc = _flex_escape(v)
            if esc not in seen:
                seen.add(esc)
                parts.append(esc)
            if len(v) > min_chars + 3:
                pref = _flex_escape(v[:min_chars].rstrip())
                if pref:
                    ell = pref + r"[^\n]{0,20}(?:\.{2,}|…)"
                    if ell not in seen:
                        seen.add(ell)
                        parts.append(ell)
        return "(?:" + "|".join(parts) + ")" if parts else re.escape(str(msgid))

    def exact_re(self, msgid, *extras):
        """Full-token regex `^(?:...)$` matching active locale or English fallback."""
        return "^" + self.pattern(msgid, *extras) + "$"

    def suffix_re(self, msgid, *extras):
        """Suffix regex tolerating a leading icon glyph OCR'd before the word.

        In Latin scripts Vision separates the tab/button icon with whitespace ('Ea Device'),
        whereas in non-spaced scripts (CJK, Hangul, Thai) Vision may glue a leading icon symbol,
        digit/circled-digit ('②准备'), or single CJK-glyph misread of a square icon ('目项目', '本校准')
        at token start without matching arbitrary longer compound words.
        """
        parts = []
        for v in self.variants(msgid, *extras):
            esc = _flex_escape(v)
            if any(ord(ch) > 0x058F for ch in v):
                parts.append(r"(?:^|\s|^(?:[^\w\s]|[0-9①-⑳]){1,2}|^[\u3000-\u9fff])" + esc + "$")
            else:
                parts.append(r"(?:^|\s)" + esc + "$")
        return "(?:" + "|".join(parts) + ")" if parts else r"(?:^|\s)" + re.escape(str(msgid)) + "$"

    def dialog_titles(self, msgid, prefix="", *extras):
        """Candidate window/dialog titles (localized first, then English fallback)."""
        out = []
        seen = set()
        for v in self.variants(msgid, *extras):
            title = f"{prefix}{v}" if prefix else v
            if title not in seen:
                seen.add(title)
                out.append(title)
        return out


def studio(app_path=None, conf_path=None, lang=None):
    """Return the active Bambu Studio `Catalog` (auto-discovered from installed `.mo` files)."""
    avail = studio_available_languages(app_path=app_path)
    raw = lang if lang is not None else studio_configured_language(conf_path=conf_path)
    resolved = _match_locale(raw, avail)
    mapping = {}
    if _norm_locale(resolved).lower().split("_", 1)[0] != "en":
        mo = os.path.join(studio_i18n_dir(app_path=app_path), resolved, "BambuStudio.mo")
        mapping = _load_mo(mo)
    return Catalog("Bambu Studio", resolved, mapping)


def connect(app_path=None, data_dir=None, lang=None):
    """Return the active Bambu Connect `Catalog` (auto-discovered from installed `app.asar`)."""
    bundles = _load_connect_asar_bundles(app_path=app_path)
    avail = sorted(bundles.keys()) or ["en"]
    raw = lang if lang is not None else connect_configured_language(data_dir=data_dir)
    resolved = _match_locale(raw, avail)
    mapping = bundles.get(resolved) or {}
    return Catalog("Bambu Connect", resolved, mapping)


def active_vision_languages(app="studio"):
    """Return Vision recognition languages for the active `studio` or `connect` locale."""
    cat = connect() if app == "connect" else studio()
    return cat.vision_languages


# ------------------------------------------------------------------ Shared dynamic multi-locale regex SSOT
_ROW_STATUS_WORD_LATIN_FALLBACK = (
    "lan only", "lan", "idle", "printing", "offline", "online", "busy", "paused", "pause",
    "finished", "finish", "ready", "connected", "disconnected", "preparing", "running", "failed",
    "leerlauf", "druckt", "drucken", "pausiert", "verbunden", "getrennt", "inaktiv", "beschäftigt",
    "inactif", "impression", "en pause", "connecté", "connecte", "déconnecté", "deconnecte", "hors ligne", "en ligne", "occupé",
    "inactivo", "imprimiendo", "pausado", "conectado", "desconectado", "fuera de línea", "en línea", "ocupado",
    "inattivo", "in stampa", "occupato", "boşta", "çevrim dışı", "çevrim içi", "meşgul",
    "не в сети", "в сети", "не в мережі", "у мережі", "εκτός σύνδεσης", "σε σύνδεση",
    "inactief", "bezet", "nie pracuje", "zajęte", "ocioso", "siaga", "nečinný", "ngoại tuyến", "trực tuyến",
)
_ROW_STATUS_WORD_CJK_FALLBACK = (
    "局域网", "區域網", "區域網路",
    "空闲", "空閒", "离线", "離線", "在线", "在線", "打印中", "列印中", "暂停", "暫停", "忙碌",
    "待機中", "印刷中", "一時停止", "オフライン", "オンライン",
    "대기 중", "대기중", "출력 중", "출력중", "오프라인", "온라인",
    "ออฟไลน์", "ออนไลน์",
)
_ROW_STATUS_I18N_KEYS = (
    "(LAN)", "LAN", "LAN Only",
    "Idle", "Offline", "Online", "Printing", "Busy", "Pause", "Paused",
    "Connected", "Disconnected", "Preparing", "Running", "Failed", "Finish", "Finished", "Ready",
)
_UPLOAD_ERROR_FALLBACK = (
    r"fail\w*", r"error", r"timed?\s*out", r"disconnect\w*", r"not\s+(?:connected|ready)", r"offline", r"insufficient",
    "失败", "错误", "超时", "断开", "离线", "無法連接", "失敗", "錯誤", "超時",
    "fehler", "fehlgeschlagen", "échec", "erreur", "エラー", "실패", "오류", "ล้มเหลว", "ผิดพลาด",
)
_UPLOAD_ERROR_I18N_KEYS = ("Failed", "Error", "Offline", "Disconnected")
_PREPARING_STATUS_FALLBACK = (
    r"download\w*", r"prepar\w*", r"send(?:ing|…|\.\.\.)", r"upload\w*",
    "下载", "下載", "准备", "準備", "发送", "發送",
    "herunterladen", "vorbereit", "téléchargement", "préparation", "descargando", "preparando",
    "ダウンロード", "準備中", "다운로드", "준비",
)
_PREPARING_STATUS_I18N_KEYS = ("Downloading", "Preparing", "Sending")
_ROW_STATUS_RE_CACHE = {}
_UPLOAD_ERROR_RE_CACHE = {}
_PREPARING_STATUS_RE_CACHE = {}


def _is_nonspaced_script(text):
    return any(
        ("\u3000" <= ch <= "\u9fff")
        or ("\uac00" <= ch <= "\ud7af")
        or ("\u0e00" <= ch <= "\u0e7f")
        for ch in text
    )


def status_and_lan_suffix_re(cat=None):
    """Return a compiled regex matching localized printer status & `(LAN)` badges across ALL
    installed Bambu Studio `.mo` locales (plus static fallback when Studio is not installed).

    Single source of truth for stripping status/LAN suffixes without ever stripping arbitrary
    custom parenthesized qualifiers like `(West)`.
    """
    avail = tuple(studio_available_languages())
    extra_lang = getattr(cat, "lang", None) if cat is not None else None
    cache_key = (avail, extra_lang)
    with _CACHE_LOCK:
        cached = _ROW_STATUS_RE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    spaced_tokens = set(_ROW_STATUS_WORD_LATIN_FALLBACK)
    nonspaced_tokens = set(_ROW_STATUS_WORD_CJK_FALLBACK)

    def _add_token(raw):
        s = str(raw or "").strip()
        if not s:
            return
        s = re.sub(r"^[\(\[（【\s]+|[\)\]）】\s\.…]+$", "", s).strip()
        if not s or len(s) > 32 or (not _is_nonspaced_script(s) and len(s) < 2):
            return
        if _is_nonspaced_script(s):
            nonspaced_tokens.add(s)
        else:
            spaced_tokens.add(s)
            plain = _strip_accents(s)
            if plain and plain != s:
                spaced_tokens.add(plain)

    cats = []
    if cat is not None:
        cats.append(cat)
    for lang in avail:
        try:
            cats.append(studio(lang=lang))
        except Exception:
            continue
    for c in cats:
        for k in _ROW_STATUS_I18N_KEYS:
            try:
                for v in c.variants(k):
                    _add_token(v)
            except Exception:
                continue

    def _pat(tok):
        return r"\s+".join(re.escape(p) for p in tok.split())

    spaced_alt = "|".join(_pat(t) for t in sorted(spaced_tokens, key=lambda x: (-len(x), x)))
    nonspaced_alt = "|".join(_pat(t) for t in sorted(nonspaced_tokens, key=lambda x: (-len(x), x)))
    all_alt = f"(?:{spaced_alt}|{nonspaced_alt})" if nonspaced_alt else f"(?:{spaced_alt})"
    compiled = re.compile(
        rf"(?:\s*[\(\[（【]\s*{all_alt}\s*(?:\.\.\.|…)?\s*[\)\]）】]"
        rf"|\s+(?:{spaced_alt})(?:\.\.\.|…)?"
        rf"|\s*(?:{nonspaced_alt})(?:\.\.\.|…)?)+$",
        re.I,
    )
    with _CACHE_LOCK:
        _ROW_STATUS_RE_CACHE[cache_key] = compiled
    return compiled


def upload_error_re(cat=None):
    """Return a compiled regex matching localized upload/connection error text across installed locales."""
    avail = tuple(studio_available_languages())
    extra_lang = getattr(cat, "lang", None) if cat is not None else None
    cache_key = (avail, extra_lang)
    with _CACHE_LOCK:
        cached = _UPLOAD_ERROR_RE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    raw_pats = list(_UPLOAD_ERROR_FALLBACK)
    seen = {p.lower() for p in raw_pats}
    cats = [cat] if cat is not None else []
    for lang in avail:
        try:
            cats.append(studio(lang=lang))
        except Exception:
            continue
    for c in cats:
        for k in _UPLOAD_ERROR_I18N_KEYS:
            try:
                for v in c.variants(k):
                    tok = str(v or "").strip().rstrip(".…")
                    if tok and 2 <= len(tok) <= 32 and tok.lower() not in seen:
                        seen.add(tok.lower())
                        raw_pats.append(re.escape(tok))
            except Exception:
                continue
    compiled = re.compile(r"(?:" + "|".join(raw_pats) + r")[^.\n]*", re.I)
    with _CACHE_LOCK:
        _UPLOAD_ERROR_RE_CACHE[cache_key] = compiled
    return compiled


def preparing_status_re(cat=None):
    """Return a compiled regex matching localized Downloading/Preparing/Sending progress text across locales."""
    avail = tuple(studio_available_languages())
    extra_lang = getattr(cat, "lang", None) if cat is not None else None
    cache_key = (avail, extra_lang)
    with _CACHE_LOCK:
        cached = _PREPARING_STATUS_RE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    raw_pats = list(_PREPARING_STATUS_FALLBACK)
    seen = {p.lower() for p in raw_pats}
    cats = [cat] if cat is not None else []
    for lang in avail:
        try:
            cats.append(studio(lang=lang))
        except Exception:
            continue
    for c in cats:
        for k in _PREPARING_STATUS_I18N_KEYS:
            try:
                for v in c.variants(k):
                    tok = str(v or "").strip().rstrip(".…")
                    if tok and 2 <= len(tok) <= 32 and tok.lower() not in seen:
                        seen.add(tok.lower())
                        raw_pats.append(re.escape(tok))
                        plain = _strip_accents(tok)
                        if plain and plain.lower() not in seen:
                            seen.add(plain.lower())
                            raw_pats.append(re.escape(plain))
            except Exception:
                continue
    compiled = re.compile(r"(?:" + "|".join(raw_pats) + r")", re.I)
    with _CACHE_LOCK:
        _PREPARING_STATUS_RE_CACHE[cache_key] = compiled
    return compiled
