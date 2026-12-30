"""The app's top tab bar — the one landmark present on every screen. Every reader and action grounds here first:

    tabs.ensure(d, "Device")     # find the bar, see which tab is selected, switch if needed, verify

then looks for anchors that belong to its own subject (a section header, the control's own label) inside that
tab. A human switching tabs, or an app update moving something on another tab, then can't silently
mislead a reading: the wrong tab is detected and fixed, and a missing anchor names itself.

Learned 2026-12-17 (02.09.02.65, both themes): labels "Prepare Preview Device Project Calibration" in a dark bar
at y≈50 (OCR often glues the icon on: "Ea Device"); the selected tab is a green fill (≈57,150,60) behind its
label, unselected tabs sit on the dark bar.
"""
import re
import time

if __package__:
    from . import bsapp, evidence, i18n, ocr_ui
else:
    import bsapp
    import evidence
    import i18n
    import ocr_ui

NAMES = ("Prepare", "Preview", "Device", "Project", "Calibration")
BAR = (0, 28, 900, 75)          # window points; widened proportionally below for verbose locales (de/es/fr)
MIN_LABELS = 3                  # fewer = not the main window, a dialog covers it, or the layout changed


def _green(p):
    return ocr_ui.is_green_accent(p)


def read(im, words, catalog=None):
    """{"tabs": {name: word}, "selected": name|None}. Raises when the bar itself can't be found."""
    cat = catalog or i18n.studio()
    bar = (BAR[0], BAR[1], max(BAR[2], int(im.width * 0.72)), BAR[3])
    patterns = {n: re.compile(cat.suffix_re(n), re.I) for n in NAMES}
    tabs = {}

    def _scan(word_list):
        for t, b in word_list or ():
            cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
            if not (bar[0] <= cx <= bar[2] and bar[1] <= cy <= bar[3]):
                continue
            for n, pat in patterns.items():
                if pat.search(t) and n not in tabs:
                    tabs[n] = {"text": t, "box": tuple(b), "x": cx, "y": cy}

    _scan(words)
    # White text on the green selected tab (e.g. German "Gerät", Korean "장치") can drop from
    # full-window OCR; first try the tab bar strip, and if the green pill itself was missed,
    # crop tightly around the green-accent span (avoids 30:1 ultra-wide ribbon drop-outs).
    if len(tabs) < len(NAMES):
        _scan(ocr_ui.ocr_crop(im, bar, scale=2, languages=cat.vision_languages))
    if len(tabs) < len(NAMES):
        mid_y = (bar[1] + bar[3]) // 2
        gxs = [x for x in range(bar[0], min(im.width, bar[2]), 3)
               if ocr_ui.is_green_accent(im.getpixel((x, mid_y))[:3])]
        if gxs:
            pill = (max(0, min(gxs) - 12), bar[1], min(im.width, max(gxs) + 12), bar[3])
            _scan(ocr_ui.ocr_crop(im, pill, scale=2, languages=cat.vision_languages))
    evidence.expect(len(tabs) >= MIN_LABELS, "the top tab bar is visible (>= %d of its labels read)" % MIN_LABELS,
                    expected=list(NAMES), observed=sorted(tabs), im=im, box=bar, exit_code=3,
                    consts={"tabs.BAR": bar, "tabs.MIN_LABELS": MIN_LABELS, "lang": cat.lang})
    selected = []
    for n, w in tabs.items():
        x0, y0, x1, y1 = [int(v) for v in w["box"]]
        y = (y0 + y1) // 2
        # sample the fill just outside the label on both sides (the label itself is text, not fill)
        px = [im.getpixel((x, y))[:3] for x in list(range(x0 - 14, x0 - 4, 2)) + list(range(x1 + 4, x1 + 14, 2))
              if 0 <= x < im.width]
        if px and sum(map(_green, px)) >= len(px) * 0.7:
            selected.append(n)
    return {"tabs": tabs, "selected": selected[0] if len(selected) == 1 else None, "all_green": selected}


def ensure(d, name, settle=1.5):
    """Make `name` the selected tab and prove it. d: a device.Device (refresh/im/words/pid)."""
    cat = d._cat() if hasattr(d, "_cat") else i18n.studio()
    d.refresh()
    st = read(d.im, d.words, catalog=cat)
    evidence.step("tab bar", selected=st["selected"], want=name)
    if st["selected"] == name:
        return st
    evidence.expect(name in st["tabs"], "the %s tab label is on the tab bar" % name, expected=name,
                    observed=sorted(st["tabs"]), im=d.im, box=BAR, exit_code=3)
    w = st["tabs"][name]
    with bsapp.Foreground(d.pid):
        time.sleep(0.2)
        bsapp.click(w["x"], w["y"])
    time.sleep(settle)
    d.refresh()
    st = read(d.im, d.words, catalog=cat)
    evidence.expect(st["selected"] == name, "clicking the %s tab selects it (green fill)" % name,
                    expected=name, observed=st["selected"] or st["all_green"], im=d.im, box=w["box"],
                    click=(w["x"], w["y"]), exit_code=3)
    return st
