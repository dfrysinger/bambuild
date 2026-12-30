"""macOS Vision OCR helpers for reading text from GUI window captures."""
import io

from PIL import Image

try:
    import Vision
    from Foundation import NSData
except ImportError:
    Vision = None
    NSData = None


# Vision sometimes returns Cyrillic/Greek look-alikes for short Latin tokens ("A3" -> "АЗ").
_LOOKALIKE = str.maketrans({"А": "A", "В": "B", "Е": "E", "З": "3", "К": "K", "М": "M", "Н": "H",
                            "О": "O", "Р": "P", "С": "C", "Т": "T", "Х": "X", "а": "a", "е": "e",
                            "о": "o", "р": "p", "с": "c", "х": "x", "Ο": "O", "Α": "A"})


def _default_languages():
    try:
        if __package__:
            from . import i18n
        else:
            import i18n
        return list(i18n.active_vision_languages("studio"))
    except Exception:
        return ["en-US"]


def ocr(im, scale=2, languages=None):
    """Return [(text, (x0, y0, x1, y1) in image px)] for a PIL image.

    `scale` controls single-pass upscaling before Vision OCR (default 2x for full windows;
    pass `scale=1` when the caller has already scaled a tight crop to avoid double-blurring).
    `languages` overrides Apple Vision's recognition language list (defaults to the active
    UI locale from `gui/i18n.py`, e.g. `["en-US"]` for English or `["de-DE", "en-US"]` for German).
    """
    buf = io.BytesIO()
    if scale and scale > 1:
        w = max(1, int(round(im.width * scale)))
        h = max(1, int(round(im.height * scale)))
        target = im.resize((w, h), Image.Resampling.LANCZOS)
    else:
        target = im
    target.save(buf, format="PNG")
    data = NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue()))
    # Explicitly pass EXIF orientation=1 (kCGImagePropertyOrientationUp) so Vision knows desktop
    # UI captures are upright and stops misclassifying short labels ("Send"->"puas", "On Off"->"HO UO")
    # as 180-degree rotated text.
    if hasattr(Vision.VNImageRequestHandler.alloc(), "initWithData_orientation_options_"):
        handler = Vision.VNImageRequestHandler.alloc().initWithData_orientation_options_(data, 1, None)
    else:
        handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
    eff_langs = [str(x) for x in languages] if languages else _default_languages()
    if not eff_langs:
        eff_langs = ["en-US"]
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    req.setUsesLanguageCorrection_(False)
    req.setRecognitionLanguages_(eff_langs)
    ok, err = handler.performRequests_error_([req], None)
    # Only normalize Cyrillic/Greek look-alikes when we are NOT intentionally reading Cyrillic/Greek UI text
    apply_lookalike = not any(l.lower().startswith(("ru", "uk", "bg", "sr", "el")) for l in eff_langs)
    out = []
    for r in req.results() or []:
        c = r.topCandidates_(1)
        if not c:
            continue
        bb = r.boundingBox()   # normalised, origin bottom-left
        x0 = bb.origin.x * im.width
        y1 = (1 - bb.origin.y) * im.height
        x1 = x0 + bb.size.width * im.width
        y0 = y1 - bb.size.height * im.height
        txt = c[0].string()
        if apply_lookalike:
            txt = txt.translate(_LOOKALIKE)
        out.append((txt, (x0, y0, x1, y1)))
    return out


class OcrSnapshot:
    """Immutable (image, words) pair avoiding global id(im) cache hazards."""

    def __init__(self, im, words=None, scale=2, languages=None):
        self.im = im
        self.words = list(words) if words is not None else ocr(im, scale=scale, languages=languages)

    def text_in(self, box):
        x0, y0, x1, y1 = box
        hits = [(b[1], b[0], t) for t, b in self.words
                if x0 <= (b[0] + b[2]) / 2 <= x1 and y0 <= (b[1] + b[3]) / 2 <= y1]
        return " ".join(t for _, _, t in sorted(hits))


_CACHE = {}
_CACHE_REFS = {}  # keeps cached PIL image alive while its id() is in _CACHE so Python cannot reuse id()


def cache_set(im, words):
    """Store `(im, words)` in the single-entry cache while holding a strong ref against id() recycling."""
    _CACHE.clear()
    _CACHE_REFS.clear()
    key = id(im)
    _CACHE[key] = words
    _CACHE_REFS[key] = im


def cache_clear():
    _CACHE.clear()
    _CACHE_REFS.clear()


def text_in(im, box):
    """Text whose centre falls inside box, from one OCR pass over the whole image (cached per image)."""
    key = id(im)
    # If _CACHE_REFS tracked an older object at this id() (unlikely while ref is held) or cache missed, re-OCR.
    if key not in _CACHE or (key in _CACHE_REFS and _CACHE_REFS[key] is not im):
        cache_set(im, ocr(im))
    x0, y0, x1, y1 = box
    hits = [(b[1], b[0], t) for t, b in _CACHE[key]
            if x0 <= (b[0] + b[2]) / 2 <= x1 and y0 <= (b[1] + b[3]) / 2 <= y1]
    return " ".join(t for _, _, t in sorted(hits))
