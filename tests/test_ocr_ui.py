#!/usr/bin/env python3
"""Offline OCR, anchor-relative geometry, perturbation fuzzing, framing, and occlusion QA suite."""
import io
import json
import os
import re
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

REPO = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from gui import bambu_connect, bsapp, device, i18n, ocr_ui, printjob, screen_status, server as gui_server, tabs


def _load_font(size, cjk=False, script="latin"):
    if script == "thai":
        prefix = (
            "/System/Library/Fonts/ThonburiUI.ttc",
            "/System/Library/Fonts/Supplemental/Thonburi.ttc",
            "/System/Library/Fonts/Supplemental/SukhumvitSet.ttc",
            "/System/Library/Fonts/Supplemental/Ayuthaya.ttf",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        )
    elif script == "ko":
        prefix = (
            "/System/Library/Fonts/AppleSDGothicNeo.ttc",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        )
    elif script == "ja":
        prefix = (
            "/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc",
            "/System/Library/Fonts/ヒラギノ角ゴシック W4.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
        )
    elif cjk or script in ("cjk", "zh"):
        prefix = (
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/AppleSDGothicNeo.ttc",
        )
    else:
        prefix = ()
    paths = prefix + (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    )
    for p in paths:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _vision_script_installed(sample_text, vision_languages, script):
    """True when the host macOS Vision VM actually recognizes `sample_text` in its native script."""
    im = Image.new("RGB", (360, 80), (30, 32, 36))
    f = _load_font(24, cjk=(script in ("cjk", "zh", "ja")), script=script)
    ImageDraw.Draw(im).text((20, 22), sample_text, fill=(242, 244, 248), font=f)
    words = screen_status.ocr(im, scale=2, languages=vision_languages)
    return any(sample_text in t for t, _ in words)


# CI-portable real translations from Bambu Studio's bundled .mo catalogs covering every distinct
# writing system (runs real macOS Apple Vision OCR on GitHub Actions `macos-latest` even without
# BambuStudio.app installed; local Macs additionally validate all 23 live .mo files dynamically).
_CI_LOCALE_MATRIX = {
    "de": ("latin", {"Prepare": "Vorbereiten", "Preview": "Vorschau", "Device": "Gerät", "Project": "Projekt",
                     "Calibration": "Kalibrierung", "Control": "Steuerung", "Lamp": "Licht",
                     "Send to print": "Druckauftrag senden", "Timelapse": "Zeitraffer",
                     "Bed leveling": "Automatische Bettnive...", "On": "An", "Off": "Aus",
                     "Cancel": "Abbrechen", "Send": "Senden"}),
    "fr": ("latin", {"Prepare": "Préparation", "Preview": "Aperçu", "Device": "Imprimante", "Project": "Projet",
                     "Calibration": "Calibration", "Control": "Contrôle", "Lamp": "Lum.",
                     "Send to print": "Envoi impression", "Timelapse": "Timelapse",
                     "Bed leveling": "Nivellement Auto du Plateau", "On": "Activé", "Off": "Arrêté",
                     "Cancel": "Annuler", "Send": "Envoyer"}),
    "es": ("latin", {"Prepare": "Preparar", "Preview": "Previsualización", "Device": "Dispositivo", "Project": "Proyecto",
                     "Calibration": "Calibración", "Control": "Control", "Lamp": "Luz",
                     "Send to print": "Enviar trabajo de impresión", "Timelapse": "Timelapse",
                     "Bed leveling": "Nivelación automática de la cama", "On": "Activado", "Off": "Apagado",
                     "Cancel": "Cancelar", "Send": "Enviar"}),
    "hu": ("latin", {"Prepare": "Előkészítés", "Preview": "Előnézet", "Device": "Nyomtató", "Project": "Projekt",
                     "Calibration": "Kalibrálás", "Control": "Vezérlés", "Lamp": "Világítás",
                     "Send to print": "Nyomtatási feladat küldése", "Timelapse": "Timelapse",
                     "Bed leveling": "Automatikus asztalszintezés", "On": "Be", "Off": "Ki",
                     "Cancel": "Mégse", "Send": "Küldés"}),
    "ru": ("latin", {"Prepare": "Подготовка", "Preview": "Предпросмотр", "Device": "Устройство", "Project": "Проект",
                     "Calibration": "Калибровка", "Control": "Управление", "Lamp": "Лампа",
                     "Send to print": "Отправить задание на печать", "Timelapse": "Таймлапс",
                     "Bed leveling": "Автоматическое выравнивание", "On": "Вкл.", "Off": "Выкл.",
                     "Cancel": "Отмена", "Send": "Отправить"}),
    "zh_CN": ("cjk", {"Prepare": "准备", "Preview": "预览", "Device": "设备", "Project": "项目",
                      "Calibration": "校准", "Control": "控制", "Lamp": "LED灯",
                      "Send to print": "发送打印任务至", "Timelapse": "延时摄影",
                      "Bed leveling": "热床调平", "On": "打开", "Off": "关闭",
                      "Cancel": "取消", "Send": "发送"}),
    "zh_TW": ("cjk", {"Prepare": "準備", "Preview": "預覽", "Device": "裝置", "Project": "專案",
                      "Calibration": "校準", "Control": "控制", "Lamp": "LED燈",
                      "Send to print": "傳送列印任務", "Timelapse": "延時攝影",
                      "Bed leveling": "自動熱床調平", "On": "開啟", "Off": "關閉",
                      "Cancel": "取消", "Send": "傳送"}),
    "ja": ("ja", {"Prepare": "準備", "Preview": "プレビュー", "Device": "デバイス", "Project": "プロジェクト",
                  "Calibration": "キャリブレーション", "Control": "コントロール", "Lamp": "照明",
                  "Send to print": "印刷ジョブを送信", "Timelapse": "タイムラプス",
                  "Bed leveling": "自動ベッドレベリング", "On": "オン", "Off": "オフ",
                  "Cancel": "取消し", "Send": "送信"}),
    "ko": ("ko", {"Prepare": "준비", "Preview": "미리보기", "Device": "장치", "Project": "프로젝트",
                  "Calibration": "캘리브레이션", "Control": "컨트롤", "Lamp": "램프",
                  "Send to print": "출력 작업 보내기", "Timelapse": "타임랩스",
                  "Bed leveling": "자동 베드 레벨링", "On": "켜기", "Off": "끄기",
                  "Cancel": "취소", "Send": "보내기"}),
    "th": ("thai", {"Prepare": "เตรียมการ", "Preview": "ดูตัวอย่าง", "Device": "อุปกรณ์", "Project": "โปรเจกต์",
                    "Calibration": "การปรับเทียบ", "Control": "ควบคุม", "Lamp": "ไฟ",
                    "Send to print": "ส่งงานพิมพ์", "Timelapse": "ไทม์แลปส์",
                    "Bed leveling": "การปรับระดับฐานอัตโนมัติ", "On": "เปิด", "Off": "ปิด",
                    "Cancel": "ยกเลิก", "Send": "ส่ง"}),
    "vi": ("latin", {"Prepare": "Chuẩn bị", "Preview": "Xem trước", "Device": "Thiết bị", "Project": "Dự án",
                     "Calibration": "Hiệu chuẩn", "Control": "Điều khiển", "Lamp": "Đèn",
                     "Send to print": "Gửi lệnh in", "Timelapse": "Quay phim Timelapse",
                     "Bed leveling": "Tự động cân chỉnh bàn in", "On": "Bật", "Off": "Tắt",
                     "Cancel": "Hủy", "Send": "Gửi"}),
}


def _build_mo_bytes(entries):
    """Build a valid binary GNU gettext `.mo` catalog in pure Python (no msgfmt dependency)."""
    pairs = [("", "Content-Type: text/plain; charset=UTF-8\n")] + sorted(entries.items())
    ids_b = [k.encode("utf-8") for k, _ in pairs]
    strs_b = [v.encode("utf-8") for _, v in pairs]
    n = len(pairs)
    orig_tbl_off = 28
    trans_tbl_off = orig_tbl_off + n * 8
    str_start = trans_tbl_off + n * 8
    orig_meta, trans_meta = [], []
    blob = bytearray()
    for b in ids_b:
        orig_meta.append((len(b), str_start + len(blob)))
        blob.extend(b + b"\x00")
    for b in strs_b:
        trans_meta.append((len(b), str_start + len(blob)))
        blob.extend(b + b"\x00")
    out = bytearray(struct.pack("<Iiiiiii", 0x950412DE, 0, n, orig_tbl_off, trans_tbl_off, 0, 0))
    for length, off in orig_meta:
        out.extend(struct.pack("<ii", length, off))
    for length, off in trans_meta:
        out.extend(struct.pack("<ii", length, off))
    out.extend(blob)
    return bytes(out)


def _apply_night_shift(im):
    """Simulate macOS Night Shift / True Tone warm color temperature shift."""
    r, g, b = im.split()
    r = r.point(lambda v: min(255, int(v * 1.08)))
    g = g.point(lambda v: min(255, int(v * 0.98)))
    b = b.point(lambda v: min(255, int(v * 0.80)))
    return Image.merge("RGB", (r, g, b))


def _apply_jpeg(im, quality=70):
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality)
    buf.seek(0)
    return Image.open(buf).convert("RGB")


def _render_connect_send_modal(
    win_size=(1920, 964),
    modal_origin=None,
    printer_label="Bambu Labs P1S",
    slots=("A1",),
    timelapse_on=False,
    bed_level_on=True,
    time_str="32m",
    weight_str="5.43g",
    show_ams_popup=False,
    popup_tile_pitch=82,
    obscure_a1=False,
    labels=None,
    cjk=False,
    script="latin",
):
    """Render a clean synthetic Bambu Connect dark-mode 'Send to print' UI for offline Vision OCR tests."""
    lbl = {
        "title": "Send to print",
        "timelapse": "Timelapse",
        "bed_level": "Bed leveling",
        "on": "On",
        "off": "Off",
        "cancel": "Cancel",
        "send": "Send",
        "bed_type": "Bed type",
        "time": "Time",
        "weight": "Weight",
    }
    if labels:
        lbl.update(labels)
    W, H = win_size
    mw = min(840 if labels else 800, W - 80)
    mh = min(420 if len(slots) > 4 else 400, H - 120)
    mx0 = modal_origin[0] if modal_origin else (W - mw) // 2
    my0 = modal_origin[1] if modal_origin else (H - mh) // 2
    im = Image.new("RGB", (W, H), (22, 25, 31))
    dr = ImageDraw.Draw(im)

    f_title = _load_font(20, cjk=cjk, script=script)
    f_med = _load_font(15, cjk=cjk, script=script)
    f_sm = _load_font(13, cjk=cjk, script=script)
    # macOS CoreText uses system Latin font for ASCII printer models & slot chips even in CJK/Thai UIs
    f_ascii_med = _load_font(15, script="latin")
    f_ascii_sm = _load_font(13, script="latin")

    # Top preview toolbar + right metadata card
    dr.text((W // 2 - 90, int(H * 0.17)), "TestPart.3mf", fill=(210, 215, 222), font=f_ascii_med)
    meta_x = max(mx0 + mw + 16, W - 320)
    meta_y = int(H * 0.25)
    if meta_x + 180 < W:
        dr.rectangle((meta_x - 10, meta_y - 10, W - 16, meta_y + 150), fill=(18, 20, 25))
        dr.text((meta_x, meta_y), f"{lbl['bed_type']}: High Temp Plate", fill=(200, 205, 212), font=f_sm)
        dr.text((meta_x, meta_y + 30), f"{lbl['time']}: {time_str}", fill=(200, 205, 212), font=f_sm)
        dr.text((meta_x, meta_y + 60), f"{lbl['weight']}: {weight_str}", fill=(200, 205, 212), font=f_sm)

    # Modal card
    dr.rounded_rectangle((mx0, my0, mx0 + mw, my0 + mh), radius=10, fill=(42, 44, 49))
    dr.text((mx0 + 24, my0 + 24), lbl["title"], fill=(238, 240, 244), font=f_title)

    # Printer selector box
    dr.rounded_rectangle((mx0 + 24, my0 + 70, mx0 + min(340, int(mw * 0.48)), my0 + 122), radius=6, fill=(10, 12, 15))
    dr.text((mx0 + 50, my0 + 88), printer_label, fill=(235, 238, 242), font=f_ascii_med)

    # Filament slot chips (supports wrapped 2-row strips for 5-8 colors)
    chip_w = 88 if len(slots) <= 4 else 82
    chip_h = 74 if len(slots) <= 4 else 52
    step_x = 104 if len(slots) <= 4 else 94
    for idx, slot in enumerate(slots):
        row = idx // 4
        col = idx % 4
        cx = mx0 + 24 + col * step_x
        cy = my0 + 138 + row * (chip_h + 6)
        dr.rounded_rectangle((cx, cy, cx + chip_w, cy + chip_h), radius=6, fill=(52, 55, 62), outline=(80, 84, 92))
        dr.rectangle((cx, cy, cx + chip_w, cy + 18), fill=(120, 124, 130))
        dr.text((cx + 26, cy + 2), "PLA", fill=(245, 245, 245), font=f_ascii_sm)
        dr.text((cx + 38, cy + 24), slot, fill=(235, 238, 242), font=f_ascii_sm)

    # Print Options row (proportional to modal height, sized so verbose locales never collide)
    opt_y = my0 + int(mh * 0.70)
    dr.text((mx0 + 24, opt_y - 34), "Print Options", fill=(230, 234, 240), font=f_med)
    dr.text((mx0 + 24, opt_y), lbl["timelapse"], fill=(230, 234, 240), font=f_med)
    green = (51, 184, 100)
    muted = (210, 214, 220)
    half_w = max(44, int(max(len(lbl["on"]), len(lbl["off"])) * (13 if cjk else 8.5)) + 16)
    pill_w = half_w * 2
    tl_x = mx0 + int(mw * 0.48) - pill_w - 14
    dr.rounded_rectangle((tl_x, opt_y - 4, tl_x + pill_w, opt_y + 24), radius=4, fill=(58, 61, 68))
    dr.text((tl_x + 8, opt_y), lbl["on"], fill=green if timelapse_on else muted, font=f_sm)
    dr.text((tl_x + half_w + 6, opt_y), lbl["off"], fill=muted if timelapse_on else green, font=f_sm)

    bl_lbl_x = mx0 + int(mw * 0.50)
    bl_x = mx0 + mw - pill_w - 16
    dr.text((bl_lbl_x, opt_y), lbl["bed_level"], fill=(230, 234, 240), font=f_med)
    dr.rounded_rectangle((bl_x, opt_y - 4, bl_x + pill_w, opt_y + 24), radius=4, fill=(58, 61, 68))
    dr.text((bl_x + 8, opt_y), lbl["on"], fill=green if bed_level_on else muted, font=f_sm)
    dr.text((bl_x + half_w + 6, opt_y), lbl["off"], fill=muted if bed_level_on else green, font=f_sm)

    # Footer buttons
    fy = my0 + mh - 50
    c_w = max(86, len(lbl["cancel"]) * 10 + 26)
    s_w = max(78, len(lbl["send"]) * 10 + 26)
    sx0 = mx0 + mw - s_w - 20
    cx0 = sx0 - c_w - 14
    dr.rounded_rectangle((cx0, fy, cx0 + c_w, fy + 32), radius=6, fill=(72, 75, 82))
    dr.text((cx0 + 14, fy + 8), lbl["cancel"], fill=(235, 238, 242), font=f_sm)
    dr.rounded_rectangle((sx0, fy, sx0 + s_w, fy + 32), radius=6, fill=(51, 184, 100))
    dr.text((sx0 + 14, fy + 8), lbl["send"], fill=(250, 252, 250), font=f_sm)

    # Optional in-DOM AMS popover
    if show_ams_popup:
        px0 = max(16, mx0 - 40)
        py0 = my0 + int(mh * 0.56)
        pop_w = max(360, 40 + 4 * popup_tile_pitch)
        dr.rounded_rectangle((px0, py0, px0 + pop_w, py0 + 250), radius=8, fill=(52, 54, 60), outline=(85, 88, 96))
        dr.text((px0 + 16, py0 + 12), "AMS", fill=(230, 234, 240), font=f_sm)
        dr.text((px0 + 20, py0 + 38), "AMS-A", fill=(215, 220, 226), font=f_sm)
        for i, (sl, bg, fg) in enumerate([
            ("A1", (130, 134, 138), (245, 245, 245)),
            ("A2", (240, 242, 245), (25, 28, 32)),
            ("A3", (20, 175, 182), (20, 24, 28)),
            ("A4", (26, 28, 32), (235, 238, 242)),
        ]):
            tx = px0 + 20 + i * popup_tile_pitch
            ty = py0 + 62
            tw = min(64, popup_tile_pitch - 12)
            dr.rounded_rectangle((tx, ty, tx + tw, ty + 66), radius=6, fill=bg)
            if not (obscure_a1 and sl == "A1"):
                dr.text((tx + 18, ty + 16), sl, fill=fg, font=f_sm)
            else:
                # Draw a green active checkmark covering A1 label to test dynamic A3-A2 pitch inference
                dr.ellipse((tx + 10, ty + 8, tx + 44, ty + 42), fill=(51, 184, 100))
            dr.text((tx + 16, ty + 38), "PLA", fill=fg, font=f_sm)
        dr.text((px0 + 16, py0 + 148), "External", fill=(230, 234, 240), font=f_sm)
        dr.rounded_rectangle((px0 + 20, py0 + 172, px0 + 84, py0 + 236), radius=6, fill=(242, 136, 24))
        dr.text((px0 + 38, py0 + 188), "Ext", fill=(250, 250, 250), font=f_sm)
        dr.text((px0 + 34, py0 + 210), "TPU", fill=(250, 250, 250), font=f_sm)

    return im, (mx0, my0, mx0 + mw, my0 + mh)


def _render_studio_send_dialog(
    printer_name="Bambu Lab H2D",
    job_title="part.gcode_Plate 1",
    time_str="1h24m",
    weight_str="42.50g",
    slots=("A1", "B2", "HT1"),
    nozzle_groups=None,
    timelapse_on=False,
    bed_level_on=True,
    extra_checkboxes=(),
    size=(700, 692),
):
    """Render a crisp synthetic Bambu Studio dark-mode 'Send print job' dialog matching real window geometry."""
    W, H = size
    im = Image.new("RGB", (W, H), (36, 38, 43))
    dr = ImageDraw.Draw(im)

    f_hdr = _load_font(18, script="latin")
    f_med = _load_font(15, script="latin")
    f_sm = _load_font(14, script="latin")
    f_chip = _load_font(15, script="latin")

    green = (51, 184, 100)
    muted = (212, 216, 222)

    # Title bar
    dr.rectangle((0, 0, W, 44), fill=(28, 30, 34))
    dr.text((22, 12), "Send print job", fill=(240, 242, 246), font=f_hdr)

    # Plate preview thumbnail + job title / time / weight (title band: 0.12*H..0.18*H, x > 0.25*W)
    dr.rounded_rectangle((24, 66, 196, 182), radius=6, fill=(48, 52, 58), outline=(72, 76, 84))
    dr.text((216, int(H * 0.135)), job_title, fill=(240, 242, 246), font=f_med)
    dr.text((216, int(H * 0.185)), f"{time_str}   {weight_str}", fill=(196, 202, 210), font=f_sm)

    # Printer selector row (upper half < 0.52*H)
    dr.text((24, 214), "Printer", fill=(224, 228, 234), font=f_med)
    dr.rounded_rectangle((116, 202, 560, 240), radius=6, fill=(24, 26, 30), outline=(76, 80, 88))
    dr.text((132, 212), printer_name, fill=(242, 244, 248), font=f_med)
    dr.text((536, 212), "v", fill=(180, 184, 192), font=f_sm)

    # Filament mapping strip band (0.50*H .. 0.74*H -> y in [346, 512])
    dr.text((24, 314), "Enable AMS", fill=(224, 228, 234), font=f_med)
    dr.rounded_rectangle((20, 342, W - 20, 502), radius=8, fill=(44, 46, 52), outline=(68, 72, 80))

    if nozzle_groups:
        # Dual-nozzle layout (e.g. H2D: "Nozzle L" group on left, "Nozzle R" group on right)
        cur_x = 34
        for grp_lbl, grp_slots in nozzle_groups:
            dr.text((cur_x, 352), grp_lbl, fill=(188, 210, 235), font=f_sm)
            for idx_s, sl in enumerate(grp_slots):
                cx = cur_x + idx_s * 112
                cy = 378
                dr.rounded_rectangle((cx, cy, cx + 96, cy + 78), radius=6, fill=(56, 60, 68), outline=(92, 96, 106))
                dr.rectangle((cx, cy, cx + 96, cy + 22), fill=(96, 104, 118))
                dr.text((cx + 30, cy + 3), "PLA", fill=(245, 245, 245), font=f_sm)
                dr.text((cx + 30, cy + 38), sl, fill=(242, 244, 248), font=f_chip)
            cur_x += len(grp_slots) * 112 + 44
    else:
        # Single-row (<=5) or wrapped 2-row (6..9) strip for AMS Lite / 7-slot P3C / 9-slot H3C
        per_row = 5 if len(slots) > 4 else max(1, len(slots))
        chip_w = 104 if per_row <= 4 else 112
        chip_h = 74 if len(slots) <= 5 else 62
        step_x = 126 if per_row <= 4 else 124
        for idx, sl in enumerate(slots):
            row = idx // per_row
            col = idx % per_row
            cx = 36 + col * step_x
            cy = 354 + row * (chip_h + 10)
            dr.rounded_rectangle((cx, cy, cx + chip_w, cy + chip_h), radius=6, fill=(56, 60, 68), outline=(92, 96, 106))
            dr.rectangle((cx, cy, cx + chip_w, cy + 20), fill=(96, 104, 118))
            dr.text((cx + 34, cy + 2), "PLA", fill=(245, 245, 245), font=f_sm)
            dr.text((cx + 34, cy + 30), sl, fill=(242, 244, 248), font=f_chip)

    # Print Options band (0.72*H .. 0.90*H -> y in [498, 623])
    opt_y1 = int(H * 0.755)
    dr.text((28, opt_y1), "Timelapse", fill=(232, 236, 242), font=f_med)
    tl_pill_x = 196
    dr.rounded_rectangle((tl_pill_x, opt_y1 - 4, tl_pill_x + 112, opt_y1 + 24), radius=4, fill=(58, 61, 68))
    dr.text((tl_pill_x + 12, opt_y1), "On", fill=green if timelapse_on else muted, font=f_sm)
    dr.text((tl_pill_x + 64, opt_y1), "Off", fill=muted if timelapse_on else green, font=f_sm)

    bl_lbl_x = int(W * 0.52)
    bl_pill_x = W - 134
    dr.text((bl_lbl_x, opt_y1), "Auto Bed Leveling", fill=(232, 236, 242), font=f_med)
    dr.rounded_rectangle((bl_pill_x, opt_y1 - 4, bl_pill_x + 112, opt_y1 + 24), radius=4, fill=(58, 61, 68))
    dr.text((bl_pill_x + 12, opt_y1), "On", fill=green if bed_level_on else muted, font=f_sm)
    dr.text((bl_pill_x + 64, opt_y1), "Off", fill=muted if bed_level_on else green, font=f_sm)

    # Extra model-specific option checkboxes (Row 2: e.g. Flow Dynamics Calibration, Vision Encoder, Nozzle Clumping Detection)
    opt_y2 = int(H * 0.83)
    checkbox_boxes = {}
    for idx_cb, (cb_label, cb_checked) in enumerate(extra_checkboxes):
        col = idx_cb % 2
        row = idx_cb // 2
        bx = 28 if col == 0 else int(W * 0.52)
        by = opt_y2 + row * 32
        box = (bx, by, bx + 18, by + 18)
        if cb_checked:
            dr.rounded_rectangle(box, radius=3, fill=green, outline=green)
            dr.line([(bx + 4, by + 9), (bx + 8, by + 14), (bx + 14, by + 4)], fill=(250, 252, 250), width=2)
        else:
            dr.rounded_rectangle(box, radius=3, fill=(48, 50, 56), outline=(120, 124, 132))
        dr.text((bx + 28, by), cb_label, fill=(232, 236, 242), font=f_sm)
        checkbox_boxes[cb_label] = box

    # Footer Cancel / Send buttons
    fy = H - 52
    dr.rounded_rectangle((W - 224, fy, W - 130, fy + 34), radius=6, fill=(72, 75, 82))
    dr.text((W - 202, fy + 8), "Cancel", fill=(236, 240, 244), font=f_sm)
    dr.rounded_rectangle((W - 116, fy, W - 24, fy + 34), radius=6, fill=green)
    dr.text((W - 90, fy + 8), "Send", fill=(250, 252, 250), font=f_sm)

    return im, checkbox_boxes


def _render_studio_mapping_popup(rows, size=(560, 320)):
    """Render a crisp synthetic Bambu Studio filament mapping popup and return `(im, expected_boxes)`."""
    W, H = size
    im = Image.new("RGB", (W, H), (44, 46, 52))
    dr = ImageDraw.Draw(im)
    f_hdr = _load_font(14, script="latin")
    f_lbl = _load_font(18, script="latin")
    f_mat = _load_font(13, script="latin")

    expected = {}
    y = 18
    for row_title, tiles in rows:
        dr.text((20, y), row_title, fill=(196, 202, 212), font=f_hdr)
        y += 24
        for idx, (slot_lbl, mat_lbl, bg_rgb, fg_rgb) in enumerate(tiles):
            tx = 20 + idx * 104
            ty = y
            tw, th = 90, 56
            dr.rounded_rectangle((tx, ty, tx + tw, ty + th), radius=6, fill=bg_rgb, outline=(96, 100, 110))
            dr.text((tx + 24, ty + 8), slot_lbl, fill=fg_rgb, font=f_lbl)
            dr.text((tx + 24, ty + 34), mat_lbl, fill=fg_rgb, font=f_mat)
            expected[slot_lbl] = (tx, ty, tx + tw, ty + th)
        y += 72
    return im, expected


class TestOcrUiRobustness(unittest.TestCase):
    def test_hsv_green_accent_works_in_light_dark_and_night_shift(self):
        # Light-theme Bambu Studio, dark-theme Bambu Connect, and warm Night-Shift shifted green
        for rgb in ((57, 150, 60), (51, 184, 100), (46, 168, 96), (0, 174, 66), (62, 147, 48), (55, 180, 80)):
            self.assertTrue(ocr_ui.is_green_accent(rgb), f"expected green accent for {rgb}")
        for rgb in ((255, 255, 255), (0, 0, 0), (140, 145, 142), (220, 60, 50), (40, 110, 220), (242, 160, 24)):
            self.assertFalse(ocr_ui.is_green_accent(rgb), f"unexpected green accent for {rgb}")

    def test_print_plate_enabled_samples_full_button_box_not_single_text_pixel(self):
        # Wide localized button ("Druckplatte drucken") where (cx - 40) lands on a white letter stroke
        im = Image.new("RGB", (300, 100), (30, 32, 36))
        dr = ImageDraw.Draw(im)
        dr.rounded_rectangle((40, 30, 260, 68), radius=6, fill=(57, 150, 60))
        # Paint white text strip directly over (cx - 40)
        dr.rectangle((60, 44, 240, 54), fill=(245, 248, 246))
        d = object.__new__(device.Device)
        d._catalog = i18n.Catalog("Bambu Studio", "de", {"Print plate": "Druckplatte drucken"})
        d.im = im
        d.words = [("Druckplatte drucken", (55.0, 42.0, 245.0, 56.0))]
        self.assertTrue(printjob._print_plate_enabled(d))
        # Disabled grey button must return False
        im_dis = Image.new("RGB", (300, 100), (30, 32, 36))
        ImageDraw.Draw(im_dis).rounded_rectangle((40, 30, 260, 68), radius=6, fill=(75, 78, 84))
        d.im = im_dis
        self.assertFalse(printjob._print_plate_enabled(d))

    def test_printjob_ellipsis_matches_trailing_pencil_icon_ocr_junk(self):
        for title in (
            "8497b04e451c87dc6aaf35bc.gcode_Full arm a... 4",
            "8497b04e451c87dc6aaf35bc.gcode_Full arm a… 2",
            "8497b04e451c87dc6aaf35bc.gcode_Full arm a... /1",
        ):
            self.assertTrue(printjob._send_dialog_matches_plate(title, "Full arm and head"), title)

        # Out-of-order Vision results ('25m49s' emitted before title) must still pick top-most job title
        fake_im = Image.new("RGB", (700, 692), (34, 36, 40))
        fake_words = [
            ("25m49s", (247.0, 129.0, 300.0, 142.0)),
            ("8497b04e451c87dc6aaf35bc.gcode_Full arm a...", (221.0, 100.0, 565.0, 121.0)),
        ]
        with mock.patch.object(printjob, "_ocr_window", return_value=(fake_im, fake_words)), \
             mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
             mock.patch.object(ocr_ui, "ocr_crop", return_value=[]):
            st = printjob.read_send_dialog({"id": 1})
            self.assertEqual(st["job"], "8497b04e451c87dc6aaf35bc.gcode_Full arm a...")

    def test_slot_chip_parser_handles_chevron_glyph_glue_and_rejects_prose(self):
        # Real Vision OCR outputs observed on Bambu Studio dark-mode Send print job chips:
        # dropdown chevron '∨' frequently reads as V, Y, v, ~, or \; spool icon as leading punctuation.
        words = [
            ("PLA", (67.0, 382.0, 91.0, 394.0)),
            ("A4Y", (75.0, 405.0, 103.0, 418.0)),
            ("• A3V", (153.0, 405.0, 181.0, 418.0)),
            ("] A1\\", (232.0, 405.0, 260.0, 418.0)),
            ("Extv", (310.0, 405.0, 342.0, 418.0)),
            ("Multi-color with external", (534.0, 461.0, 684.0, 474.0)),
            ("external", (534.0, 480.0, 600.0, 492.0)),
        ]
        chips = ocr_ui._chips_from_words(words, (20, 340, 690, 510), row_bucket_px=36.0, dedup_px=28.0)
        self.assertEqual([lbl for lbl, _ in chips], ["A4", "A3", "A1", "Ext"])

    def test_screen_status_cache_retains_ref_and_snapshot_avoids_global_cache(self):
        im = Image.new("RGB", (100, 50), (0, 0, 0))
        words = [("Hello", (10.0, 10.0, 50.0, 30.0))]
        snap = screen_status.OcrSnapshot(im, words=words)
        self.assertEqual(snap.text_in((0, 0, 60, 40)), "Hello")
        self.assertEqual(snap.text_in((60, 0, 100, 40)), "")

        screen_status.cache_set(im, words)
        try:
            self.assertIn(id(im), screen_status._CACHE_REFS)
            self.assertIs(screen_status._CACHE_REFS[id(im)], im)
            self.assertEqual(screen_status.text_in(im, (0, 0, 60, 40)), "Hello")
        finally:
            screen_status.cache_clear()
            self.assertEqual(screen_status._CACHE_REFS, {})

    def test_bsapp_frame_override_clamping_and_screen_locked_fast_fail(self):
        self.assertEqual(bsapp.parse_frame_override("1280,800"), (0, 30, 1280, 800))
        self.assertEqual(bsapp.parse_frame_override([10, 40, 1440, 860]), (10, 40, 1440, 860))
        with self.assertRaises(bsapp.GuiError):
            bsapp.parse_frame_override([0, 30, 300, 200])

        fake_bounds = SimpleNamespace(
            origin=SimpleNamespace(x=0.0, y=0.0),
            size=SimpleNamespace(width=1440.0, height=900.0),
        )
        fake_quartz = SimpleNamespace(
            CGMainDisplayID=lambda: 1,
            CGDisplayBounds=lambda _did: fake_bounds,
            CGDisplayIsAsleep=lambda _did: False,
            CGSessionCopyCurrentDictionary=lambda: {"CGSSessionScreenIsLocked": True},
        )
        with mock.patch.object(bsapp, "Quartz", fake_quartz):
            self.assertEqual(bsapp.target_frame(), (0, 30, 1440, 800))
            with bsapp.FrameOverride([0, 30, 1280, 760]):
                self.assertEqual(bsapp.target_frame(), (0, 30, 1280, 760))
            # Clamps oversized override cleanly to display bounds
            with bsapp.FrameOverride([0, 30, 2560, 1400]):
                self.assertEqual(bsapp.target_frame(), (0, 30, 1440, 800))
            self.assertTrue(bsapp.screen_locked())
            code, res = gui_server._run_action("light", {"on": True}, dry=True)
            self.assertEqual(code, 8)
            self.assertFalse(res["ok"])
            self.assertIn("locked", res["error"].lower())

        # Asleep display with screenLock off: CGSSessionScreenIsLocked clears once wake_display() runs
        awake = {"on": False}
        def _fake_wake():
            awake["on"] = True
            return True
        with mock.patch.object(bsapp, "screen_locked", side_effect=lambda: not awake["on"]), \
             mock.patch.object(bsapp, "display_asleep", side_effect=lambda: not awake["on"]), \
             mock.patch.object(bsapp, "wake_display", side_effect=_fake_wake) as m_wake:
            self.assertTrue(bsapp.ensure_unlocked())
            m_wake.assert_called_once()

    def test_app_pid_prefers_live_process_table_over_stale_nsworkspace_cache(self):
        stale_app = SimpleNamespace(
            bundleURL=lambda: SimpleNamespace(path=lambda: "/Applications/BambuStudio.app"),
            processIdentifier=lambda: 999999,
        )
        fake_ws = SimpleNamespace(sharedWorkspace=lambda: SimpleNamespace(runningApplications=lambda: [stale_app]))
        with mock.patch.object(bsapp, "NSWorkspace", fake_ws), \
             mock.patch.object(bsapp, "process_pid", return_value=42424):
            self.assertEqual(bsapp.app_pid("/Applications/BambuStudio.app"), 42424)
        # If process_pid returns None and NSWorkspace holds a dead PID, reject dead PID
        with mock.patch.object(bsapp, "NSWorkspace", fake_ws), \
             mock.patch.object(bsapp, "process_pid", return_value=None), \
             mock.patch.object(bsapp.os, "kill", side_effect=ProcessLookupError):
            self.assertIsNone(bsapp.app_pid("/Applications/BambuStudio.app"))

    def test_bsapp_visible_frame_respects_dock_on_any_side_and_notch_menubar(self):
        def _rect(x, y, w, h):
            return SimpleNamespace(origin=SimpleNamespace(x=float(x), y=float(y)),
                                   size=SimpleNamespace(width=float(w), height=float(h)))

        # 1) 1920x1080 with 30px menu bar + 86px bottom Dock -> visible (0, 30, 1920, 964)
        fake_q = SimpleNamespace(CGMainDisplayID=lambda: 1, CGDisplayBounds=lambda _d: _rect(0, 0, 1920, 1080))
        fake_ns = SimpleNamespace(mainScreen=lambda: SimpleNamespace(
            frame=lambda: _rect(0, 0, 1920, 1080),
            visibleFrame=lambda: _rect(0, 86, 1920, 964),
        ))
        with mock.patch.object(bsapp, "Quartz", fake_q), mock.patch.object(bsapp, "NSScreen", fake_ns):
            with bsapp.FrameOverride([0, 30, 1512, 982]):
                self.assertEqual(bsapp.target_frame(), (0, 30, 1512, 964))

        # 2) 1512x982 MacBook Pro notch (38px menu bar) + 72px left Dock -> visible (72, 38, 1440, 944)
        fake_q2 = SimpleNamespace(CGMainDisplayID=lambda: 1, CGDisplayBounds=lambda _d: _rect(0, 0, 1512, 982))
        fake_ns2 = SimpleNamespace(mainScreen=lambda: SimpleNamespace(
            frame=lambda: _rect(0, 0, 1512, 982),
            visibleFrame=lambda: _rect(72, 0, 1440, 944),
        ))
        with mock.patch.object(bsapp, "Quartz", fake_q2), mock.patch.object(bsapp, "NSScreen", fake_ns2):
            self.assertEqual(bsapp.target_frame(), (72, 38, 1440, 944))

    def test_device_control_header_proportional_across_window_widths(self):
        for w, h, ctl_x in ((1280, 800, 850), (1440, 900, 870), (1920, 964, 1351)):
            d = object.__new__(device.Device)
            d.im = Image.new("RGB", (w, h), (30, 30, 30))
            d.words = [
                ("Camera", (240.0, 88.0, 310.0, 106.0)),
                ("Control", (float(ctl_x - 28), 88.0, float(ctl_x + 28), 106.0)),
            ]
            hdr = d.control_header()
            self.assertIsNotNone(hdr, f"Control header missed at {w}x{h}")
            self.assertAlmostEqual(hdr["x"], float(ctl_x), delta=1.0)

    def test_bsapp_occlusion_offsets_escape_all_screen_quadrants(self):
        # Verify _offsets() always generates legal in-screen shifts even at screen corners/edges
        with mock.patch.object(bsapp, "_screen", return_value=(0, 0, 1440, 900)):
            for sx, sy in ((80, 120), (720, 450), (1360, 120), (1360, 760), (80, 760)):
                offs = bsapp._offsets(sx, sy, cover_pid=None)
                self.assertGreater(len(offs), 5, f"too few escape offsets for ({sx},{sy})")
                for dx, dy in offs:
                    nx, ny = sx + dx, sy + dy
                    self.assertTrue(10 <= nx < 1430 and 40 <= ny < 810, f"out-of-bounds shift {(nx, ny)}")

    def test_server_cleanup_skips_bambu_studio_popovers_on_connect_failure(self):
        with mock.patch.object(bsapp, "screen_locked", return_value=False), \
             mock.patch.object(bambu_connect, "is_orca_artifact", return_value=True), \
             mock.patch.object(bambu_connect, "send", side_effect=bsapp.GuiError("boom", exit_code=6)), \
             mock.patch.object(device.Device, "close_popovers") as m_close:
            code, res = gui_server._run_action(
                "print",
                {"file": "/tmp/fake_orca.gcode.3mf", "plate": 1, "slicer_engine": "orca_slicer"},
                dry=False,
            )
            self.assertEqual(code, 6)
            self.assertFalse(res["ok"])
            m_close.assert_not_called()

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_send_modal_ocr_across_resolutions_and_shifted_modal(self):
        cases = [
            ((1280, 800), None, ("A1",), False, True),
            ((1440, 900), (160, 200), ("A2", "A4"), True, False),
            ((1512, 982), None, ("A1", "A2", "A3", "Ext"), True, True),
            ((1920, 964), None, ("A1",), False, True),
            ((2560, 1340), (1100, 520), ("A3", "B2"), False, False),
        ]
        for win_size, origin, slots, tl_on, bl_on in cases:
            with self.subTest(win_size=win_size, origin=origin, slots=slots):
                im, _ = _render_connect_send_modal(
                    win_size=win_size, modal_origin=origin,
                    slots=slots, timelapse_on=tl_on, bed_level_on=bl_on,
                )
                st = bambu_connect.read_send_modal(im)
                self.assertEqual(st["printer"], "Bambu Labs P1S")
                self.assertEqual(st["mapping"], list(slots))
                self.assertEqual(st["timelapse"], "on" if tl_on else "off")
                self.assertEqual(st["bed_leveling"], "on" if bl_on else "off")
                self.assertIsNotNone(st["cancel_xy"])
                self.assertIsNotNone(st["send_xy"])
                self.assertIsNotNone(st["printer_xy"])

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_send_modal_survives_display_perturbations(self):
        base_im, _ = _render_connect_send_modal(
            win_size=(1440, 900), slots=("A1", "A3"), timelapse_on=True, bed_level_on=False,
        )
        perturbations = {
            "night_shift_warm": _apply_night_shift(base_im),
            "dim_brightness": ImageEnhance.Brightness(base_im).enhance(0.82),
            "high_brightness": ImageEnhance.Brightness(base_im).enhance(1.18),
            "low_contrast": ImageEnhance.Contrast(base_im).enhance(0.85),
            "mild_blur_hidpi": base_im.filter(ImageFilter.GaussianBlur(radius=0.6)),
            "jpeg_q70": _apply_jpeg(base_im, quality=70),
        }
        for name, pim in perturbations.items():
            with self.subTest(perturbation=name):
                st = bambu_connect.read_send_modal(pim)
                self.assertEqual(st["printer"], "Bambu Labs P1S")
                self.assertEqual(st["mapping"], ["A1", "A3"])
                self.assertEqual(st["timelapse"], "on")
                self.assertEqual(st["bed_leveling"], "off")

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_send_modal_wrapped_eight_slot_strip(self):
        slots = ("A1", "A2", "A3", "A4", "B1", "B2", "HT1", "Ext")
        im, _ = _render_connect_send_modal(win_size=(1920, 964), slots=slots, timelapse_on=False, bed_level_on=True)
        st = bambu_connect.read_send_modal(im)
        self.assertEqual(st["mapping"], list(slots))

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_connect_ams_popover_ocr_and_dynamic_pitch_inference(self):
        # Standard popover: all 5 tiles legible
        im, mbox = _render_connect_send_modal(win_size=(1440, 860), modal_origin=(240, 180), show_ams_popup=True)
        for slot in ("A1", "A2", "A3", "A4", "Ext"):
            xy = bambu_connect._find_connect_popup_slot(im, slot, modal_box=mbox)
            self.assertIsNotNone(xy, f"failed to locate slot {slot} in AMS popover")

        # Obscured A1 checkmark tile at non-default pitches (68px and 96px): dynamic A3-A2 pitch must beat static 82px
        for pitch in (68, 96):
            with self.subTest(pitch=pitch):
                im_p, mbox_p = _render_connect_send_modal(
                    win_size=(1440, 860), modal_origin=(240, 180),
                    show_ams_popup=True, popup_tile_pitch=pitch, obscure_a1=True,
                )
                a1 = bambu_connect._find_connect_popup_slot(im_p, "A1", modal_box=mbox_p)
                a2 = bambu_connect._find_connect_popup_slot(im_p, "A2", modal_box=mbox_p)
                self.assertIsNotNone(a1)
                self.assertIsNotNone(a2)
                self.assertAlmostEqual(a2[0] - a1[0], float(pitch), delta=6.0)

    def test_i18n_discovers_all_installed_studio_catalogs_and_auto_supports_future_languages(self):
        # 1) All bundled Bambu Studio .mo catalogs load dynamically with non-empty core UI strings
        avail = i18n.studio_available_languages()
        if os.path.isdir(i18n.studio_i18n_dir()):
            self.assertGreaterEqual(len(avail), 20, f"expected >=20 Studio .mo catalogs, got {avail}")
            core_keys = (
                "Prepare", "Preview", "Device", "Project", "Calibration",
                "Control", "Lamp", "Printing Progress", "Print plate",
                "Send print job", "Send", "Cancel", "Timelapse", "Auto Bed Leveling", "On", "Off",
            )
            for lang in avail:
                cat = i18n.studio(lang=lang)
                for k in core_keys:
                    self.assertTrue(cat.text(k).strip(), f"empty translation for {k!r} in {lang}")

        # 2) Future language dropped into a new i18n/<lang>/BambuStudio.mo works with zero code changes
        with tempfile.TemporaryDirectory() as td:
            mo_dir = os.path.join(td, "BambuStudio.app", "Contents", "Resources", "i18n", "eo_FUTURE")
            os.makedirs(mo_dir)
            with open(os.path.join(mo_dir, "BambuStudio.mo"), "wb") as fh:
                fh.write(_build_mo_bytes({
                    "Device": "Aparato",
                    "Control": "Regilo",
                    "Send": "Sendi",
                    "On": "En",
                    "Off": "El",
                    "Save": "Konservi",
                }))
            conf = os.path.join(td, "BambuStudio.conf")
            with open(conf, "w", encoding="utf-8") as fh:
                json.dump({"app": {"language": "eo_FUTURE"}}, fh)
            fake_app = os.path.join(td, "BambuStudio.app")
            self.assertIn("eo_FUTURE", i18n.studio_available_languages(app_path=fake_app))
            cat = i18n.studio(app_path=fake_app, conf_path=conf)
            self.assertEqual(cat.lang, "eo_FUTURE")
            self.assertEqual(cat.text("Device"), "Aparato")
            self.assertEqual(cat.text("Control"), "Regilo")
            self.assertEqual(cat.dialog_titles("Save", prefix="Bambu Studio - "),
                             ["Bambu Studio - Konservi", "Bambu Studio - Save"])
            # Latin-script future language automatically gets Latin Vision fallback
            self.assertTrue(cat.vision_info["supported"])

    def test_i18n_discovers_bambu_connect_asar_bundles(self):
        if not bambu_connect.is_available():
            self.skipTest("Bambu Connect.app not installed")
        langs = i18n.connect_available_languages()
        self.assertIn("en", langs)
        self.assertIn("zh", langs)
        cat_zh = i18n.connect(lang="zh")
        for k in ("Send to print", "Import file", "Import Gcode 3MF", "Print", "Send", "Cancel",
                  "Timelapse", "Bed leveling", "Bed type", "Time", "Weight", "On", "Off"):
            self.assertNotEqual(cat_zh.text(k), k, f"Connect zh key {k!r} failed to extract from app.asar")

    def test_i18n_vision_language_resolution_and_fail_closed_unsupported_script(self):
        sample_vision = ("en-US", "de-DE", "zh-Hans", "zh-Hant", "ja-JP", "ru-RU", "pt-BR", "fr-FR", "es-ES")
        self.assertEqual(i18n.resolve_vision_support("en_GB", vision_supported=sample_vision)["vision_langs"], ("en-US",))
        self.assertEqual(i18n.resolve_vision_support("de", vision_supported=sample_vision)["vision_langs"], ("de-DE", "en-US"))
        self.assertEqual(i18n.resolve_vision_support("zh_CN", vision_supported=sample_vision)["vision_langs"], ("zh-Hans", "en-US"))
        self.assertEqual(i18n.resolve_vision_support("zh_TW", vision_supported=sample_vision)["vision_langs"], ("zh-Hant", "en-US"))
        self.assertEqual(i18n.resolve_vision_support("ja", vision_supported=sample_vision)["vision_langs"], ("ja-JP", "en-US"))
        self.assertEqual(i18n.resolve_vision_support("pt_BR", vision_supported=sample_vision)["vision_langs"], ("pt-BR", "en-US"))

        # Hungarian (Latin script not listed by Vision) -> supported via Latin fallback
        hu = i18n.resolve_vision_support("hu", sample_strings=("Eszköz", "Vezérlés", "Küldés"), vision_supported=sample_vision)
        self.assertTrue(hu["supported"])
        self.assertTrue(hu["script_fallback"])

        # Greek (non-Latin not in Vision) -> fails closed cleanly today, auto-enables if future macOS adds el-GR
        el = i18n.resolve_vision_support("el", sample_strings=("Συσκευή", "Έλεγχος", "Αποστολή"), vision_supported=sample_vision)
        self.assertFalse(el["supported"])
        with self.assertRaises(bsapp.GuiError):
            i18n.Catalog("Bambu Studio", "el", {"Device": "Συσκευή"}, vision_info=el).require_vision_support()
        el_future = i18n.resolve_vision_support("el", sample_strings=("Συσκευή",), vision_supported=sample_vision + ("el-GR",))
        self.assertTrue(el_future["supported"])
        self.assertEqual(el_future["vision_langs"], ("el-GR", "en-US"))

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_real_vision_ocr_multilingual_studio_tabs_and_device_control(self):
        # Sweeps all script families supported by the host macOS Vision framework across BOTH narrow
        # (1280x800) and desktop (1920x964) window widths — CI-portable on GitHub Actions `macos-latest`.
        non_latin_tested = []
        for lang, (script, strings) in _CI_LOCALE_MATRIX.items():
            cat = i18n.Catalog("Bambu Studio", lang, strings)
            if not cat.vision_info.get("supported"):
                # Older macOS VMs (e.g. macOS 15 without Thai Vision) must fail closed cleanly
                with self.assertRaises(bsapp.GuiError):
                    cat.require_vision_support()
                continue
            if script != "latin" and not _vision_script_installed(cat.text("Device"), cat.vision_languages, script):
                continue
            if script != "latin":
                non_latin_tested.append(lang)
            for win_w, win_h in ((1280, 800), (1920, 964)):
                with self.subTest(lang=lang, win=(win_w, win_h)):
                    im = Image.new("RGB", (win_w, win_h), (36, 38, 42))
                    dr = ImageDraw.Draw(im)
                    f = _load_font(16, cjk=(script in ("cjk", "ja")), script=script)
                    dr.rectangle((0, 28, win_w, 74), fill=(26, 28, 32))
                    x = 36
                    for name in tabs.NAMES:
                        txt = cat.text(name)
                        bbox = dr.textbbox((0, 0), txt, font=f)
                        tw = max(68, (bbox[2] - bbox[0]) + 28)
                        if name == "Device":
                            dr.rectangle((x - 8, 32, x + tw, 70), fill=(57, 150, 60))
                        dr.text((x + 12, 42), txt, fill=(242, 244, 248), font=f)
                        x += tw + 14
                    # Control panel card + header left-aligned at proportional panel start (66% width)
                    ctl_x0 = int(win_w * 0.66)
                    dr.rounded_rectangle((220, 80, ctl_x0 - 24, win_h - 40), radius=8, fill=(28, 30, 34))
                    dr.rounded_rectangle((ctl_x0 - 16, 80, win_w - 20, win_h - 40), radius=8, fill=(44, 46, 52))
                    dr.text((ctl_x0, 88), cat.text("Control"), fill=(235, 238, 242), font=f)
                    lamp_txt = cat.text("Lamp")
                    lb = dr.textbbox((0, 0), lamp_txt, font=f)
                    dr.text((int(ctl_x0 + 105 - (lb[2] - lb[0]) / 2), 381), lamp_txt, fill=(235, 238, 242), font=f)

                    words = screen_status.ocr(im, languages=cat.vision_languages)
                    st = tabs.read(im, words, catalog=cat)
                    self.assertEqual(st["selected"], "Device", f"failed to detect Device tab in {lang}@{win_w}: {st}")
                    d = object.__new__(device.Device)
                    d._catalog = cat
                    d.im = im
                    d.words = words
                    ctl = d.control_header()
                    self.assertIsNotNone(ctl, f"Control header missed in {lang}@{win_w}: {words}")
                    lamp = d.lamp_label()
                    self.assertIsNotNone(lamp)
                    self.assertAlmostEqual(lamp["x"], float(ctl_x0 + 105), delta=14.0)

        self.assertGreaterEqual(
            len(non_latin_tested),
            3,
            f"Expected >=3 non-Latin locales to execute under macOS Vision OCR, got {non_latin_tested}",
        )

        # Verify real Chinese Bambu Studio icon-glued tab tokens (no space between icon glyph & CJK text)
        cat_zh = i18n.Catalog("Bambu Studio", "zh_CN", _CI_LOCALE_MATRIX["zh_CN"][1])
        im_zh = Image.new("RGB", (1920, 100), (26, 28, 32))
        ImageDraw.Draw(im_zh).rectangle((345, 32, 428, 70), fill=(57, 150, 60))
        glued_words = [
            ("②准备", (86.0, 41.0, 145.0, 59.0)),
            ("多 预览", (222.0, 41.0, 283.0, 63.0)),
            ("2G 设备", (357.0, 42.0, 416.0, 61.0)),
            ("目项目", (497.0, 42.0, 553.0, 61.0)),
            ("本校准", (634.0, 44.0, 689.0, 59.0)),
        ]
        st_zh = tabs.read(im_zh, glued_words, catalog=cat_zh)
        self.assertEqual(sorted(st_zh["tabs"]), sorted(tabs.NAMES))
        self.assertEqual(st_zh["selected"], "Device")

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_real_vision_ocr_multilingual_send_modals_across_languages(self):
        # Sweeps all script families supported by the host macOS Vision framework across BOTH narrow
        # (1280x800) and desktop (1920x964) window sizes — CI-portable on GitHub Actions `macos-latest`.
        non_latin_tested = []
        for lang, (script, strings) in _CI_LOCALE_MATRIX.items():
            cat = i18n.Catalog("Bambu Connect", lang, dict(strings, **{
                "Auto Bed Leveling": strings["Bed leveling"],
                "Bed type": "Bed type", "Time": "Time", "Weight": "Weight",
            }))
            if not cat.vision_info.get("supported"):
                with self.assertRaises(bsapp.GuiError):
                    cat.require_vision_support()
                continue
            if script != "latin" and not _vision_script_installed(strings["Send to print"], cat.vision_languages, script):
                continue
            if script != "latin":
                non_latin_tested.append(lang)
            for win_size, tl_on, bl_on in (((1280, 800), True, False), ((1920, 964), False, True)):
                with self.subTest(lang=lang, win_size=win_size):
                    im, _ = _render_connect_send_modal(
                        win_size=win_size, slots=("A2", "A4"),
                        timelapse_on=tl_on, bed_level_on=bl_on,
                        cjk=(script in ("cjk", "ja")), script=script,
                        labels={
                            "title": strings["Send to print"],
                            "timelapse": strings["Timelapse"],
                            "bed_level": strings["Bed leveling"],
                            "on": strings["On"],
                            "off": strings["Off"],
                            "cancel": strings["Cancel"],
                            "send": strings["Send"],
                        },
                    )
                    st = bambu_connect.read_send_modal(im, catalog=cat)
                    self.assertEqual(st["printer"], "Bambu Labs P1S")
                    self.assertEqual(st["mapping"], ["A2", "A4"])
                    self.assertEqual(st["timelapse"], "on" if tl_on else "off")
                    self.assertEqual(st["bed_leveling"], "on" if bl_on else "off")
                    self.assertIsNotNone(st["cancel_xy"])
                    self.assertIsNotNone(st["send_xy"])

        self.assertGreaterEqual(
            len(non_latin_tested),
            3,
            f"Expected >=3 non-Latin locales to execute under macOS Vision OCR, got {non_latin_tested}",
        )

    def test_m7_catalog_variants_and_ams_dialog_titles_across_non_english_locales(self):
        """M7 killer (P0-6): Catalog.variants translates extras AND Device._open_slot_dialog resolves AMS Materials Setting."""
        locale_titles = {
            "de": "AMS Material Einstellung",
            "zh_CN": "材料设置",
            "ja": "AMS素材設定",
            "th": "การตั้งค่าวัสดุ AMS",
        }
        for lang, localized_title in locale_titles.items():
            with self.subTest(lang=lang):
                cat = i18n.Catalog("Bambu Studio", lang, {"AMS Materials Setting": localized_title})
                # Primary msgid OR extra arg MUST resolve localized title
                self.assertIn(localized_title, cat.variants("AMS Materials Setting", "Materials Setting"))
                self.assertIn(localized_title, cat.variants("Materials Setting", "AMS Materials Setting"))
                titles = cat.dialog_titles("AMS Materials Setting", "", "Materials Setting")
                self.assertEqual(titles[0], localized_title)
                self.assertIn("AMS Materials Setting", titles)
                self.assertIn("Materials Setting", titles)

                # Verify Device._open_slot_dialog passes localized title to self.dialog()
                d = object.__new__(device.Device)
                d._catalog = cat
                d.pid = 123
                d.wid = 456
                seen_dialog_args = []
                d.show_device_tab = lambda: d
                d.read_ams = lambda: {"slots": [{"id": 0, "slot": "A1", "xy": (100.0, 200.0), "exists": True}]}
                d.dialog = lambda arg, timeout=5.0: (seen_dialog_args.append(arg), {"id": 9, "x": 0, "y": 0, "w": 437, "h": 484})[1]
                with mock.patch.object(device.bsapp, "Foreground"), \
                     mock.patch.object(device.bsapp, "click"), \
                     mock.patch.object(device.time, "sleep"):
                    d._open_slot_dialog("A1")
                self.assertEqual(len(seen_dialog_args), 1)
                self.assertIn(localized_title, seen_dialog_args[0])

    def test_p0_4_printer_names_match_and_verify_fail_closed_on_unreadable(self):
        """P0-4: Explicit printer_name MUST fail closed when observed printer is None or empty."""
        self.assertTrue(device.printer_names_match(None, None))
        self.assertTrue(device.printer_names_match("", None))
        self.assertFalse(device.printer_names_match("P1S", None))
        self.assertFalse(device.printer_names_match("P1S", ""))
        self.assertFalse(device.printer_names_match("Workshop P1S", "   "))
        # Unicode custom printer names preserve non-ASCII identity
        self.assertTrue(device.printer_names_match("客厅P1S", "客厅P1S"))
        self.assertFalse(device.printer_names_match("客厅P1S", "卧室P1S"))
        self.assertFalse(device.printer_names_match("客厅P1S", None))

        d = object.__new__(device.Device)
        d._catalog = i18n.Catalog("Bambu Studio", "en", {})
        d.words = []  # OCR missed printer sidebar completely
        with self.assertRaises(bsapp.GuiError) as ctx:
            d.verify_selected_printer("Workshop P1S", expected_model="P1S")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_p0_5_printjob_read_send_dialog_has_no_blind_pixel_fallback(self):
        """P0-5: read_send_dialog returns None toggles when OCR misses them instead of blind 1920x964 coords."""
        fake_im = Image.new("RGB", (700, 692), (34, 36, 40))
        with mock.patch.object(printjob, "_ocr_window", return_value=(fake_im, [])), \
             mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
             mock.patch.object(ocr_ui, "ocr_crop", return_value=[]):
            st = printjob.read_send_dialog({"id": 1})
        self.assertIsNone(st["timelapse"])
        self.assertIsNone(st["bed_leveling"])
        self.assertIsNone(st["toggle_xy"]["timelapse"])
        self.assertIsNone(st["toggle_xy"]["bed_leveling"])
        self.assertEqual(st["chip_xy"], [])

    def test_p0_7_connection_icon_works_on_custom_and_unicode_printer_names(self):
        """P0-7: Device.connection_icon anchors to selected_printer_box(), not hardcoded 'Bambu Lab'."""
        for pname, lang, extra_chrome in (
            ("Workshop P1S", "en", [("Status", (30.0, 65.0, 80.0, 80.0))]),
            ("客厅P1S", "zh_CN", [("设备状态", (30.0, 65.0, 90.0, 80.0))]),
        ):
            with self.subTest(printer=pname, lang=lang):
                im_on = Image.new("RGB", (320, 220), (32, 34, 38))
                ImageDraw.Draw(im_on).rectangle((146, 94, 166, 108), fill=(51, 184, 100))
                d = object.__new__(device.Device)
                d._catalog = i18n.Catalog("Bambu Studio", lang, {"Status": "设备状态"} if lang == "zh_CN" else {})
                d.im = im_on
                d.words = extra_chrome + [(pname, (24.0, 92.0, 136.0, 110.0))]
                self.assertEqual(d.selected_printer_name(), pname)
                icon_on = d.connection_icon()
                self.assertIsNotNone(icon_on)
                self.assertTrue(icon_on["green"])
                self.assertFalse(d.printer_offline())

                # 1-bar weak Wi-Fi (only 3 green dot pixels, 0 orange) MUST still count as online
                im_weak = Image.new("RGB", (320, 220), (32, 34, 38))
                for dx in range(3):
                    im_weak.putpixel((152 + dx, 101), (69, 177, 70))
                d.im = im_weak
                icon_weak = d.connection_icon()
                self.assertIsNotNone(icon_weak)
                self.assertEqual(icon_weak["green_px"], 3)
                self.assertTrue(icon_weak["green"])
                self.assertFalse(d.printer_offline())

                # All-gray disconnected icon (0 green, 0 orange) MUST fail closed as offline
                im_gray = Image.new("RGB", (320, 220), (32, 34, 38))
                ImageDraw.Draw(im_gray).rectangle((146, 94, 166, 108), fill=(110, 114, 120))
                d.im = im_gray
                icon_gray = d.connection_icon()
                self.assertIsNotNone(icon_gray)
                self.assertFalse(icon_gray["green"])
                self.assertTrue(d.printer_offline())

                # Offline orange icon right of custom name MUST trigger printer_offline() == True
                im_off = Image.new("RGB", (320, 220), (32, 34, 38))
                ImageDraw.Draw(im_off).rectangle((146, 94, 166, 108), fill=(235, 110, 30))
                d.im = im_off
                icon_off = d.connection_icon()
                self.assertIsNotNone(icon_off)
                self.assertFalse(icon_off["green"])
                self.assertTrue(icon_off["orange"])
                self.assertTrue(d.printer_offline())

                # Mixed strong green + 1 stray warm anti-aliasing pixel MUST stay online (fixes o == 0 asymmetry)
                im_stray = Image.new("RGB", (320, 220), (32, 34, 38))
                ImageDraw.Draw(im_stray).rectangle((146, 94, 160, 104), fill=(51, 184, 100))
                im_stray.putpixel((164, 101), (235, 110, 30))
                d.im = im_stray
                icon_stray = d.connection_icon()
                self.assertIsNotNone(icon_stray)
                self.assertGreaterEqual(icon_stray["green_px"], 20)
                self.assertEqual(icon_stray["orange_px"], 1)
                self.assertTrue(icon_stray["green"])
                self.assertFalse(icon_stray["orange"])
                self.assertFalse(d.printer_offline())

                # Mixed tiny green fringe (3px) + strong orange warning (>=200px) MUST fail closed offline (kills M9)
                im_m9 = Image.new("RGB", (320, 220), (32, 34, 38))
                ImageDraw.Draw(im_m9).rectangle((146, 94, 166, 108), fill=(235, 110, 30))
                for dx in range(3):
                    im_m9.putpixel((170 + dx, 101), (69, 177, 70))
                d.im = im_m9
                icon_m9 = d.connection_icon()
                self.assertIsNotNone(icon_m9)
                self.assertEqual(icon_m9["green_px"], 3)
                self.assertGreaterEqual(icon_m9["orange_px"], 200)
                self.assertFalse(icon_m9["green"])
                self.assertTrue(icon_m9["orange"])
                self.assertTrue(d.printer_offline())

    def test_retina_native_im_used_by_ocr_crop_without_blur_downscale(self):
        """Retina OCR fix: ocr_crop crops directly from im.info['native_im'] and maps boxes back to point-space."""
        native = Image.new("RGB", (400, 200), (10, 20, 30))
        point_im = native.resize((200, 100), Image.Resampling.LANCZOS)
        point_im.info["native_im"] = native
        point_im.info["retina_scale"] = 2.0

        seen_sizes = []
        def _fake_ocr(crop_im, scale=1, languages=None):
            seen_sizes.append(crop_im.size)
            # Hit covering central half of the crop
            return [("OK", (crop_im.width * 0.25, crop_im.height * 0.25, crop_im.width * 0.75, crop_im.height * 0.75))]

        with mock.patch.object(ocr_ui, "call_ocr", side_effect=_fake_ocr):
            hits = ocr_ui.ocr_crop(point_im, (50, 20, 150, 70), scale=2)
        # 100x50 point box on 2x native image -> crisp 200x100 native crop (zero downscale/re-upscale)
        self.assertEqual(seen_sizes, [(200, 100)])
        self.assertEqual(len(hits), 1)
        t, (x0, y0, x1, y1) = hits[0]
        self.assertEqual(t, "OK")
        self.assertAlmostEqual(x0, 75.0, delta=0.5)
        self.assertAlmostEqual(y0, 32.5, delta=0.5)
        self.assertAlmostEqual(x1, 125.0, delta=0.5)
        self.assertAlmostEqual(y1, 57.5, delta=0.5)

    def test_synthetic_asar_parsing_bounds_and_multiple_resources_blocks(self):
        """CI-portable .asar tests: valid multi-block resources, oversized json_size, and oversized asset rejection."""
        def _make_asar(root_dir, meta_dict, payload_bytes, override_json_size=None):
            asar_dir = os.path.join(root_dir, "Contents", "Resources")
            os.makedirs(asar_dir, exist_ok=True)
            meta_bytes = json.dumps(meta_dict).encode("utf-8")
            jlen = len(meta_bytes)
            pad = (4 - (jlen % 4)) % 4
            hdr_pickle = 8 + jlen + pad
            hdr = struct.pack("<IIII", 4, hdr_pickle, hdr_pickle - 4, override_json_size if override_json_size is not None else jlen)
            with open(os.path.join(asar_dir, "app.asar"), "wb") as fh:
                fh.write(hdr + meta_bytes + (b"\x00" * pad) + payload_bytes)

        with tempfile.TemporaryDirectory() as td:
            # 1) Valid .asar with a decoy `resources:{foo:1}` BEFORE the real i18next `resources:{...}`
            js_src = (
                'const decoy={resources:{foo:1}},'
                'kSend="发送",'
                'enT={"Send to print":"Send to print","Send":"Send"},'
                'zhT={"Send to print":"发送打印","Send":kSend},'
                'cfg={resources:{en:{translation:enT},zh:{translation:zhT}}};'
            ).encode("utf-8")
            app_ok = os.path.join(td, "OkConnect.app")
            meta_ok = {"files": {".vite": {"files": {"renderer": {"files": {"main_window": {"files": {
                "assets": {"files": {"index-abc123.js": {"offset": "0", "size": len(js_src)}}}
            }}}}}}}}
            _make_asar(app_ok, meta_ok, js_src)
            bundles = i18n._load_connect_asar_bundles(app_path=app_ok)
            self.assertEqual(bundles["en"]["Send"], "Send")
            self.assertEqual(bundles["zh"]["Send"], "发送")
            self.assertEqual(bundles["zh"]["Send to print"], "发送打印")

            # 2) Oversized json_size (>16MB) rejected cleanly without OOM/read
            app_bad_hdr = os.path.join(td, "BadHdr.app")
            _make_asar(app_bad_hdr, {"files": {}}, b"", override_json_size=32 * 1024 * 1024)
            self.assertEqual(i18n._load_connect_asar_bundles(app_path=app_bad_hdr), {})

            # 3) Negative or oversized (>32MB) asset size rejected cleanly
            app_bad_asset = os.path.join(td, "BadAsset.app")
            meta_bad = {"files": {".vite": {"files": {"renderer": {"files": {"main_window": {"files": {
                "assets": {"files": {"index-bad.js": {"offset": "0", "size": 64 * 1024 * 1024}}}
            }}}}}}}}
            _make_asar(app_bad_asset, meta_bad, b"x" * 16)
            self.assertEqual(i18n._load_connect_asar_bundles(app_path=app_bad_asset), {})

    def test_strip_accents_preserves_hangul_and_thai_and_suffix_re_tightening(self):
        """Script safety: _strip_accents never corrupts Korean Hangul or Thai tones; suffix_re rejects 4-char CJK/Thai compounds."""
        self.assertEqual(i18n._strip_accents("Gerät Contrôle Chuẩn bị"), "Gerat Controle Chuan bi")
        self.assertEqual(i18n._strip_accents("장치"), "장치")
        self.assertEqual(i18n._strip_accents("출력 작업 보내기"), "출력 작업 보내기")
        self.assertEqual(i18n._strip_accents("ส่ง"), "ส่ง")
        self.assertNotEqual(i18n._strip_accents("ส่ง"), "สง")
        self.assertEqual(i18n._strip_accents("ใช่"), "ใช่")
        self.assertNotEqual(i18n._strip_accents("ใช่"), "ใช")

        cat_zh = i18n.Catalog("Bambu Studio", "zh_CN", {"Prepare": "准备", "Project": "项目", "Calibration": "校准"})
        pat_prep = re.compile(cat_zh.suffix_re("Prepare"))
        self.assertTrue(pat_prep.search("准备"))
        self.assertTrue(pat_prep.search("②准备"))
        self.assertFalse(pat_prep.search("重新准备"))
        self.assertTrue(re.search(cat_zh.suffix_re("Project"), "目项目"))
        self.assertTrue(re.search(cat_zh.suffix_re("Calibration"), "本校准"))

        cat_th = i18n.Catalog("Bambu Studio", "th", {"Send": "ส่ง"})
        pat_send_th = re.compile(cat_th.suffix_re("Send"))
        self.assertTrue(pat_send_th.search("ส่ง"))
        self.assertTrue(pat_send_th.search("①ส่ง"))
        self.assertFalse(pat_send_th.search("รับส่ง"))

    def test_m9_bambu_connect_upload_errors_open_modal_timeout_and_plate2_xml(self):
        """M9 killer: localized upload errors, 120s still-open modal fail-closed, strict cloud start, and plate_num=2 XML patch."""
        import zipfile

        # 1) Localized upload error regex matches English + Chinese/German/Japanese/Korean/Thai errors
        for msg in (
            "Upload failed: network error",
            "发送失败，请重试",
            "Drucker offline",
            "Verbindung Fehler",
            "送信エラー",
            "전송 실패",
        ):
            self.assertIsNotNone(bambu_connect._UPLOAD_ERROR_RE.search(msg), f"missed error text: {msg!r}")

        # 2) stage_with_thumbnail(..., plate_num=2) patches plate 2 XML block, NOT plate 1
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "multi.gcode.3mf")
            ms_xml = (
                "<config>\n"
                "  <plate>\n"
                '    <metadata key="plater_id" value="1"/>\n'
                '    <metadata key="thumbnail_file" value="Metadata/plate_1.png"/>\n'
                "  </plate>\n"
                "  <plate>\n"
                '    <metadata key="plater_id" value="2"/>\n'
                "  </plate>\n"
                "</config>\n"
            )
            with zipfile.ZipFile(src, "w") as zf:
                zf.writestr("Metadata/model_settings.config", ms_xml)
                zf.writestr("Metadata/plate_1.png", b"\x89PNG\r\n\x1a\n")
                zf.writestr("Metadata/plate_no_light_2.png", b"\x89PNG\r\n\x1a\n")
                zf.writestr("Metadata/plate_2.gcode", b"; generated by OrcaSlicer\nG0 X0\n")
            staged, sdir, _ = bambu_connect.stage_with_thumbnail(src, plate_num=2)
            try:
                with zipfile.ZipFile(staged, "r") as zf:
                    self.assertIn("Metadata/plate_2.png", zf.namelist())
                    patched = zf.read("Metadata/model_settings.config").decode("utf-8")
                blocks = bambu_connect._PLATE_BLOCK_RE.findall(patched)
                self.assertEqual(len(blocks), 2)
                self.assertIn("Metadata/plate_1.png", blocks[0])
                self.assertNotIn("Metadata/plate_2.png", blocks[0])
                self.assertIn("Metadata/plate_2.png", blocks[1])
            finally:
                import shutil
                shutil.rmtree(sdir, ignore_errors=True)

        # 3) _confirm_cloud_started rejects unrelated concurrent job when layers is None
        with mock.patch.object(bambu_connect.cloud, "read_for_printer", return_value={
            "state": "PREPARE", "subtask_name": "totally_other_job", "layer_num": 0, "total_layers": 50,
        }), mock.patch.object(bambu_connect.time, "sleep"):
            with self.assertRaises(bsapp.GuiError):
                bambu_connect._confirm_cloud_started(
                    "my_part", "Plate 1", None,
                    {"state": "IDLE", "subtask_name": "old_job", "layer_num": 0, "total_layers": 0},
                    timeout=0.05,
                )

        # 4) M9 killer: if Send modal stays open past 120s, send() MUST raise GuiError and NEVER call _confirm_cloud_started!
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "part.gcode.3mf")
            with zipfile.ZipFile(src, "w") as zf:
                zf.writestr("Metadata/plate_1.gcode", b"; generated by OrcaSlicer\n; total layer number: 10\nG0 X0\n")
                zf.writestr("Metadata/plate_1.png", b"\x89PNG\r\n\x1a\n")
                zf.writestr("Metadata/model_settings.config", '<config><plate><metadata key="plater_id" value="1"/><metadata key="thumbnail_file" value="Metadata/plate_1.png"/></plate></config>')

            fake_im = Image.new("RGB", (1280, 800), (22, 25, 31))
            t_clock = [1000.0]
            def _fake_time():
                t_clock[0] += 5.0
                return t_clock[0]

            # Sequence of OCR responses: dismiss_stale -> import modal -> preview ready -> send modal open -> stays open past 120s
            ocr_seq = [
                [],  # _dismiss_stale_modals
                [("Import file", (400.0, 220.0, 520.0, 245.0)), ("Import Gcode 3MF", (620.0, 340.0, 790.0, 370.0))],
                [("Print", (1100.0, 120.0, 1170.0, 150.0)), ("Bed type: High Temp", (920.0, 220.0, 1120.0, 245.0))],
                [("Send to print", (300.0, 200.0, 440.0, 225.0)), ("Send", (880.0, 540.0, 940.0, 565.0))],
                [("Send to print", (300.0, 200.0, 440.0, 225.0)), ("Send", (880.0, 540.0, 940.0, 565.0))],
            ]
            def _fake_ocr(_im, languages=None):
                return ocr_seq.pop(0) if ocr_seq else [
                    ("Send to print", (300.0, 200.0, 440.0, 225.0)), ("Send", (880.0, 540.0, 940.0, 565.0)),
                ]

            fake_state = {
                "job": "part", "time": "10m", "weight_g": 4.2, "printer": "Bambu Labs P1S",
                "printer_xy": (350.0, 260.0), "modal_box": (260.0, 170.0, 980.0, 610.0),
                "mapping": ["A1"], "chip_xy": [(340.0, 360.0)],
                "toggle_xy": {"timelapse": {"on": (450.0, 480.0), "off": (500.0, 480.0)},
                              "bed_leveling": {"on": (780.0, 480.0), "off": (830.0, 480.0)}},
                "timelapse": "off", "bed_leveling": "on",
                "cancel_xy": (800.0, 550.0), "send_xy": (910.0, 550.0),
            }
            cat_en = i18n.Catalog("Bambu Connect", "en", {})
            with mock.patch.object(bambu_connect, "is_available", return_value=True), \
                 mock.patch.object(bambu_connect.cloud, "read_for_printer", return_value={"state": "IDLE", "subtask_name": "", "layer_num": 0, "total_layers": 0}), \
                 mock.patch.object(bambu_connect.cloud, "is_printer_explicitly_offline", return_value=False), \
                 mock.patch.object(bambu_connect.i18n, "connect", return_value=cat_en), \
                 mock.patch.object(bambu_connect.bsapp, "ensure_running", return_value=111), \
                 mock.patch.object(bambu_connect.bsapp, "check_frame", return_value=222), \
                 mock.patch.object(bambu_connect.bsapp, "Foreground"), \
                 mock.patch.object(bambu_connect.bsapp, "click"), \
                 mock.patch.object(bambu_connect.bsapp, "capture", return_value=fake_im), \
                 mock.patch.object(bambu_connect.bsapp, "save_shot", return_value="/tmp/shot.png"), \
                 mock.patch.object(bambu_connect.subprocess, "run"), \
                 mock.patch.object(bambu_connect.screen_status, "ocr", side_effect=_fake_ocr), \
                 mock.patch.object(bambu_connect, "read_send_modal", return_value=fake_state), \
                 mock.patch.object(bambu_connect, "_confirm_cloud_started") as m_confirm, \
                 mock.patch.object(bambu_connect.time, "sleep"), \
                 mock.patch.object(bambu_connect.time, "time", side_effect=_fake_time):
                with self.assertRaises(bsapp.GuiError) as ctx:
                    bambu_connect.send(src, dry_run=False, printer_name="Bambu Labs P1S", printer_model="P1S")
                self.assertIn("did not close", str(ctx.exception).lower())
                m_confirm.assert_not_called()

    def test_printjob_read_send_dialog_custom_printer_names_and_fail_closed(self):
        """read_send_dialog extracts custom/Unicode printer names from selector and fails closed when empty."""
        fake_im = Image.new("RGB", (700, 692), (34, 36, 40))

        # 1. Custom English printer name anchored to "Printer" label
        words_garage = [
            ("Send print job", (20.0, 12.0, 180.0, 32.0)),
            ("sample.gcode_Plate 1", (220.0, 95.0, 480.0, 115.0)),
            ("Printer", (30.0, 210.0, 95.0, 230.0)),
            ("Garage", (130.0, 208.0, 220.0, 232.0)),
        ]
        with mock.patch.object(printjob, "_ocr_window", return_value=(fake_im, words_garage)), \
             mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
             mock.patch.object(ocr_ui, "ocr_crop", return_value=[]):
            st = printjob.read_send_dialog({"id": 1})
            self.assertEqual(st["printer"], "Garage")
            self.assertTrue(device.printer_names_match("Garage", st["printer"]))
            self.assertFalse(device.printer_names_match("Workshop", st["printer"]))

        # 2. Custom CJK printer name ("客厅H2D") in localized Send dialog
        cat_zh = i18n.Catalog("Bambu Studio", "zh_CN", {"Printer": "打印机", "Send print job": "发送打印任务"})
        words_zh = [
            ("发送打印任务", (20.0, 12.0, 180.0, 32.0)),
            ("sample.gcode_Plate 1", (220.0, 95.0, 480.0, 115.0)),
            ("打印机", (30.0, 210.0, 95.0, 230.0)),
            ("客厅H2D", (130.0, 208.0, 230.0, 232.0)),
        ]
        with mock.patch.object(printjob, "_ocr_window", return_value=(fake_im, words_zh)), \
             mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
             mock.patch.object(ocr_ui, "ocr_crop", return_value=[]):
            st_zh = printjob.read_send_dialog({"id": 1}, catalog=cat_zh)
            self.assertEqual(st_zh["printer"], "客厅H2D")
            self.assertTrue(device.printer_names_match("客厅H2D", st_zh["printer"]))

        # 3. Empty/unreadable selector region still fails closed with None
        with mock.patch.object(printjob, "_ocr_window", return_value=(fake_im, [("Printer", (30.0, 210.0, 95.0, 230.0))])), \
             mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
             mock.patch.object(ocr_ui, "ocr_crop", return_value=[]):
            st_empty = printjob.read_send_dialog({"id": 1})
            self.assertIsNone(st_empty["printer"])
            self.assertFalse(device.printer_names_match("Garage", st_empty["printer"]))

        # 4. printjob.send(dry_run=True) accepts matching custom names ("Garage", "客厅H2D") and rejects mismatch
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.gcode.3mf")
            with open(src, "wb") as fh:
                fh.write(b"PK\x05\x06" + b"\x00" * 18)

            def _run_send(words, cat_obj, want_name):
                fake_dev = mock.MagicMock()
                fake_dev.pid = 111
                fake_dev.wid = 222
                fake_dev.im = fake_im
                fake_dev.words = []
                fake_dev._cat.return_value = cat_obj
                fake_dev.find.return_value = {"x": 500, "y": 50, "box": (460, 35, 540, 65)}
                fake_dev.dialog.side_effect = [{"id": 333, "x": 0, "y": 0, "w": 700, "h": 692}, None]
                fake_dev._find_in_window.return_value = (600, 640)
                with mock.patch.object(printjob.device, "Device", return_value=fake_dev), \
                     mock.patch.object(printjob.cloud, "read_for_printer", return_value=None), \
                     mock.patch.object(printjob.slicer, "plate_names", return_value={1: "Plate 1"}), \
                     mock.patch.object(printjob.slicer, "sliced_plates", return_value={1: 10}), \
                     mock.patch.object(printjob.slicer, "is_min_save", return_value=True), \
                     mock.patch.object(printjob, "open_file", return_value={"opened": src}), \
                     mock.patch.object(printjob, "_print_plate_enabled", return_value=True), \
                     mock.patch.object(printjob, "_ocr_window", return_value=(fake_im, words)), \
                     mock.patch.object(printjob, "_read_filament_chips", return_value=[]), \
                     mock.patch.object(ocr_ui, "ocr_crop", return_value=[]), \
                     mock.patch.object(ocr_ui, "find_binary_toggle", return_value={"state": "off", "on": (200, 520), "off": (240, 520)}), \
                     mock.patch.object(printjob.bsapp, "Foreground"), \
                     mock.patch.object(printjob.bsapp, "click"), \
                     mock.patch.object(printjob.bsapp, "key"), \
                     mock.patch.object(printjob.bsapp, "capture", return_value=fake_im), \
                     mock.patch.object(printjob.bsapp, "save_shot", return_value="/tmp/s.png"), \
                     mock.patch.object(printjob.time, "sleep"):
                    return printjob.send(
                        src, plate=1, mapping=[], timelapse=False, bed_leveling=False,
                        dry_run=True, pre_sliced=True, printer_name=want_name,
                    )

            cat_en = i18n.Catalog("Bambu Studio", "en", {})
            res_garage = _run_send(words_garage, cat_en, "Garage")
            self.assertTrue(res_garage["dry_run"])
            self.assertEqual(res_garage["dialog"]["printer"], "Garage")

            res_zh = _run_send(words_zh, cat_zh, "客厅H2D")
            self.assertTrue(res_zh["dry_run"])
            self.assertEqual(res_zh["dialog"]["printer"], "客厅H2D")

            with self.assertRaises(bsapp.GuiError) as ctx_mm:
                _run_send(words_garage, cat_en, "Workshop")
            self.assertEqual(ctx_mm.exception.exit_code, 4)

    def test_device_read_preserves_job_names_containing_min_or_layer(self):
        """Device.read() job_skip must NOT drop job names like 'Mini_box_Plate 1' or 'Multilayer_part'."""
        for job_name in ("Mini_box_Plate 1", "Multilayer_part"):
            with self.subTest(job=job_name):
                im = Image.new("RGB", (1200, 800), (30, 32, 36))
                d = object.__new__(device.Device)
                d._catalog = i18n.Catalog("Bambu Studio", "en", {})
                d.im = im
                d.words = [
                    ("Printing", (610.0, 110.0, 680.0, 128.0)),
                    (job_name, (610.0, 138.0, 820.0, 156.0)),
                    ("Layer: 12 / 40", (610.0, 165.0, 740.0, 182.0)),
                    ("- 25 min", (610.0, 190.0, 700.0, 206.0)),
                    ("42%", (750.0, 190.0, 790.0, 206.0)),
                ]
                fake_geom = {
                    "nozzle_region": (0, 0, 10, 10),
                    "bed_region": (0, 0, 10, 10),
                    "progress_region": (600, 100, 900, 250),
                    "speed_region": (0, 0, 10, 10),
                }
                with mock.patch.object(d, "printer_offline", return_value=False), \
                     mock.patch.object(d, "geom", return_value=fake_geom), \
                     mock.patch.object(d, "_read_temp_pair", return_value=(220.0, 220.0)), \
                     mock.patch.object(d, "icon_state", return_value="running"), \
                     mock.patch.object(d, "lamp_on", return_value=True), \
                     mock.patch.object(d, "read_ams", return_value=None):
                    st = d.read()
                self.assertEqual(st["subtask_name"], job_name)
                self.assertEqual(st["layer_num"], 12)
                self.assertEqual(st["total_layers"], 40)
                self.assertEqual(st["remaining_time"], 25)

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_studio_send_dialog_ocr_h2d_dual_nozzle_and_popup(self):
        """Real Vision OCR on Bambu Studio H2D dual-nozzle Send-Print dialog & multi-AMS+HT mapping popup."""
        im, cb_boxes = _render_studio_send_dialog(
            printer_name="Bambu Lab H2D",
            job_title="dual_enclosure.gcode_Plate 1",
            time_str="1h24m",
            weight_str="62.45g",
            nozzle_groups=[
                ("Nozzle L", ["A1", "B2"]),
                ("Nozzle R", ["HT1"]),
            ],
            timelapse_on=False,
            bed_level_on=True,
            extra_checkboxes=[
                ("Flow Dynamics Calibration", True),
                ("Vision Encoder", True),
            ],
        )
        cat_en = i18n.Catalog("Bambu Studio", "en", {})
        with mock.patch.object(printjob.bsapp, "capture", return_value=im):
            st = printjob.read_send_dialog({"id": 1}, catalog=cat_en)

        self.assertEqual(st["printer"], "Bambu Lab H2D")
        self.assertEqual(st["mapping"], ["A1", "B2", "HT1"])
        self.assertEqual(st["timelapse"], "off")
        self.assertEqual(st["bed_leveling"], "on")
        self.assertEqual(st["time"], "1h24m")
        self.assertAlmostEqual(st["weight_g"], 62.45, places=2)
        self.assertEqual(len(st["chip_xy"]), 3)

        # Verify real Vision OCR detects dual-nozzle labels & H2D-specific checkboxes cleanly
        words = screen_status.ocr(im, scale=2, languages=("en-US",))
        full_txt = " ".join(t for t, _ in words)
        for expected_tok in ("Nozzle L", "Nozzle R", "Flow Dynamics Calibration", "Auto Bed Leveling", "Vision Encoder"):
            self.assertIn(expected_tok, full_txt, f"Vision OCR missed {expected_tok!r} in H2D Send dialog: {full_txt}")
        for cb_name, (x0, y0, x1, y1) in cb_boxes.items():
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
            self.assertGreater(
                ocr_ui.green_score_around(im, (cx, cy), rx=10, ry=10), 20,
                f"checked H2D checkbox {cb_name!r} missing green accent",
            )

        # Verify H2D mapping popup resolves A1, B2, HT1, and Ext accurately via _find_popup_slot_in_image
        pop, exp_boxes = _render_studio_mapping_popup(
            rows=[
                ("AMS A", [
                    ("A1", "PLA", (70, 74, 82), (245, 245, 245)),
                    ("A2", "PLA", (70, 74, 82), (245, 245, 245)),
                    ("A3", "PETG", (70, 74, 82), (245, 245, 245)),
                    ("A4", "PLA", (70, 74, 82), (245, 245, 245)),
                ]),
                ("AMS B", [
                    ("B1", "PLA", (64, 72, 86), (245, 245, 245)),
                    ("B2", "PETG", (64, 72, 86), (245, 245, 245)),
                    ("B3", "ASA", (64, 72, 86), (245, 245, 245)),
                    ("B4", "PLA", (64, 72, 86), (245, 245, 245)),
                ]),
                ("AMS HT / External", [
                    ("HT1", "ABS", (88, 66, 56), (245, 245, 245)),
                    ("Ext", "TPU", (184, 102, 24), (250, 250, 250)),
                ]),
            ],
            size=(520, 320),
        )
        for slot in ("A1", "B2", "HT1", "Ext"):
            xy = printjob._find_popup_slot_in_image(pop, slot)
            self.assertIsNotNone(xy, f"H2D popup failed to locate {slot}")
            bx0, by0, bx1, by1 = exp_boxes[slot]
            self.assertTrue(
                bx0 <= xy[0] <= bx1 and by0 <= xy[1] <= by1,
                f"H2D popup slot {slot} coord {xy} outside box {exp_boxes[slot]}",
            )

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_studio_send_dialog_ocr_h3c_9slot_and_p3c_7slot_rack_no_r1_a1_confusion(self):
        """Real Vision OCR on 9-slot H3C & 7-slot P3C Send dialogs and R1..R9/Ext popup without R1/A1 confusion."""
        cat_en = i18n.Catalog("Bambu Studio", "en", {})

        # 1. 9-slot H3C Send-Print dialog (wrapped R1..R9 strip)
        r9_slots = tuple(f"R{i}" for i in range(1, 10))
        im_h3c, _ = _render_studio_send_dialog(
            printer_name="Bambu Lab H3C",
            job_title="nine_color_rack.gcode_Plate 1",
            time_str="2h15m",
            weight_str="118.60g",
            slots=r9_slots,
            timelapse_on=True,
            bed_level_on=True,
        )
        with mock.patch.object(printjob.bsapp, "capture", return_value=im_h3c):
            st_h3c = printjob.read_send_dialog({"id": 1}, catalog=cat_en)
        self.assertEqual(st_h3c["printer"], "Bambu Lab H3C")
        self.assertEqual(st_h3c["mapping"], list(r9_slots))
        self.assertEqual(st_h3c["timelapse"], "on")
        self.assertEqual(st_h3c["bed_leveling"], "on")

        # 2. 7-slot P3C Send-Print dialog (R1..R7 + Ext)
        r7_slots = tuple(f"R{i}" for i in range(1, 8)) + ("Ext",)
        im_p3c, _ = _render_studio_send_dialog(
            printer_name="Bambu Lab P3C",
            job_title="seven_color_rack.gcode_Plate 1",
            time_str="48m30s",
            weight_str="34.10g",
            slots=r7_slots,
            timelapse_on=False,
            bed_level_on=False,
        )
        with mock.patch.object(printjob.bsapp, "capture", return_value=im_p3c):
            st_p3c = printjob.read_send_dialog({"id": 1}, catalog=cat_en)
        self.assertEqual(st_p3c["printer"], "Bambu Lab P3C")
        self.assertEqual(st_p3c["mapping"], list(r7_slots))
        self.assertEqual(st_p3c["timelapse"], "off")
        self.assertEqual(st_p3c["bed_leveling"], "off")

        # 3. Coexisting AMS (A1..A4) + 9-slot Rack (R1..R9) + Ext popup: R1..R9 & Ext resolve with zero R1/A1 confusion!
        pop, exp_boxes = _render_studio_mapping_popup(
            rows=[
                ("AMS A", [
                    ("A1", "PLA", (72, 76, 84), (245, 245, 245)),
                    ("A2", "PLA", (72, 76, 84), (245, 245, 245)),
                    ("A3", "PLA", (72, 76, 84), (245, 245, 245)),
                    ("A4", "PLA", (72, 76, 84), (245, 245, 245)),
                ]),
                ("Rack R1-R5", [
                    ("R1", "PLA", (58, 78, 92), (245, 245, 245)),
                    ("R2", "PETG", (58, 78, 92), (245, 245, 245)),
                    ("R3", "ASA", (58, 78, 92), (245, 245, 245)),
                    ("R4", "ABS", (58, 78, 92), (245, 245, 245)),
                    ("R5", "PLA", (58, 78, 92), (245, 245, 245)),
                ]),
                ("Rack R6-R9 / External", [
                    ("R6", "PLA", (58, 78, 92), (245, 245, 245)),
                    ("R7", "PETG", (58, 78, 92), (245, 245, 245)),
                    ("R8", "PA", (58, 78, 92), (245, 245, 245)),
                    ("R9", "PLA", (58, 78, 92), (245, 245, 245)),
                    ("Ext", "TPU", (184, 102, 24), (250, 250, 250)),
                ]),
            ],
            size=(560, 320),
        )
        a1_xy = printjob._find_popup_slot_in_image(pop, "A1")
        self.assertIsNotNone(a1_xy, "failed to locate A1 in coexisting AMS+Rack popup")
        ax0, ay0, ax1, ay1 = exp_boxes["A1"]
        self.assertTrue(ax0 <= a1_xy[0] <= ax1 and ay0 <= a1_xy[1] <= ay1, f"A1 {a1_xy} outside {exp_boxes['A1']}")

        for slot in r9_slots + ("Ext",):
            xy = printjob._find_popup_slot_in_image(pop, slot)
            self.assertIsNotNone(xy, f"failed to locate rack slot {slot} in popup")
            bx0, by0, bx1, by1 = exp_boxes[slot]
            self.assertTrue(
                bx0 <= xy[0] <= bx1 and by0 <= xy[1] <= by1,
                f"slot {slot} coord {xy} outside box {exp_boxes[slot]}",
            )
            if slot == "R1":
                self.assertGreater(abs(xy[1] - a1_xy[1]), 50.0, f"R1 {xy} confused with A1 {a1_xy}")

    @unittest.skipIf(screen_status.Vision is None, "macOS Vision framework not available")
    def test_studio_send_dialog_ocr_a1_mini_ams_lite_and_options(self):
        """Real Vision OCR on A1 mini Send-Print dialog (AMS Lite A1..A4, Nozzle Clumping Detection, Auto Bed Leveling)."""
        im, cb_boxes = _render_studio_send_dialog(
            printer_name="Bambu Lab A1 mini",
            job_title="mini_bracket.gcode_Plate 1",
            time_str="28m15s",
            weight_str="14.20g",
            slots=("A1", "A2", "A3", "A4"),
            timelapse_on=True,
            bed_level_on=True,
            extra_checkboxes=[
                ("Nozzle Clumping Detection", True),
                ("Flow Dynamics Calibration", False),
            ],
        )
        cat_en = i18n.Catalog("Bambu Studio", "en", {})
        with mock.patch.object(printjob.bsapp, "capture", return_value=im):
            st = printjob.read_send_dialog({"id": 1}, catalog=cat_en)

        self.assertEqual(st["printer"], "Bambu Lab A1 mini")
        self.assertEqual(st["mapping"], ["A1", "A2", "A3", "A4"])
        self.assertEqual(st["timelapse"], "on")
        self.assertEqual(st["bed_leveling"], "on")
        self.assertEqual(st["time"], "28m15s")
        self.assertAlmostEqual(st["weight_g"], 14.20, places=2)

        words = screen_status.ocr(im, scale=2, languages=("en-US",))
        full_txt = " ".join(t for t, _ in words)
        self.assertIn("Nozzle Clumping Detection", full_txt)
        self.assertIn("Auto Bed Leveling", full_txt)

        # Checked vs unchecked checkbox green-accent separation
        clump_box = cb_boxes["Nozzle Clumping Detection"]
        flow_box = cb_boxes["Flow Dynamics Calibration"]
        self.assertGreater(
            ocr_ui.green_score_around(im, ((clump_box[0] + clump_box[2]) / 2.0, (clump_box[1] + clump_box[3]) / 2.0), rx=10, ry=10),
            20,
        )
        self.assertEqual(
            ocr_ui.green_score_around(im, ((flow_box[0] + flow_box[2]) / 2.0, (flow_box[1] + flow_box[3]) / 2.0), rx=10, ry=10),
            0,
        )

        # Verify AMS Lite popup locates A1..A4 and Ext cleanly
        pop, exp_boxes = _render_studio_mapping_popup(
            rows=[
                ("AMS Lite", [
                    ("A1", "PLA", (72, 76, 84), (245, 245, 245)),
                    ("A2", "PLA", (72, 76, 84), (245, 245, 245)),
                    ("A3", "PETG", (72, 76, 84), (245, 245, 245)),
                    ("A4", "PLA", (72, 76, 84), (245, 245, 245)),
                ]),
                ("External", [
                    ("Ext", "TPU", (184, 102, 24), (250, 250, 250)),
                ]),
            ],
            size=(480, 220),
        )
        for slot in ("A1", "A2", "A3", "A4", "Ext"):
            xy = printjob._find_popup_slot_in_image(pop, slot)
            self.assertIsNotNone(xy, f"A1 mini popup failed to locate {slot}")
            bx0, by0, bx1, by1 = exp_boxes[slot]
            self.assertTrue(bx0 <= xy[0] <= bx1 and by0 <= xy[1] <= by1)

    def test_multi_printer_device_tab_switches_before_offline_check_and_scopes_cloud(self):
        """Regression: when Studio is left on offline P1S and user targets online P3C,
        show_device_tab() must switch to P3C BEFORE checking printer_offline(), and cloud.read_for_printer()
        must scope legacy P1S cloud-status.json away from P3C."""
        # 1. Sidebar icon/chevron noise stripping + row matching
        self.assertEqual(device._strip_sidebar_printer_prefix("І > P3C"), "P3C")
        self.assertEqual(device._strip_sidebar_printer_prefix("EІ > P3C"), "P3C")
        self.assertEqual(device._strip_sidebar_printer_prefix("- > Bambu Labs P1S"), "Bambu Labs P1S")
        self.assertEqual(device._strip_sidebar_printer_prefix("Workshop P1S"), "Workshop P1S")
        self.assertTrue(device._printer_row_matches("P3C", "P3C Idle", expected_model="P3C"))
        self.assertTrue(device._printer_row_matches("P3C", "Bambu Lab P3C (Online)", expected_model="P3C"))
        self.assertFalse(device._printer_row_matches("P3C", "Bambu Labs P1S Offline", expected_model="P3C"))

        # 1b. Short printer name ("P3C") still finds the right-aligned green Wi-Fi icon at the sidebar's right edge
        short_d = object.__new__(device.Device)
        short_d._catalog = i18n.Catalog("Bambu Studio", "en", {})
        short_im = Image.new("RGB", (1400, 900), (30, 32, 36))
        for gx in range(195, 203):
            for gy in range(114, 118):
                short_im.putpixel((gx, gy), (0, 174, 66))
        short_d.im = short_im
        short_d.words = [
            ("І > P3C", (15.0, 108.0, 75.0, 124.0)),
            ("Camera", (250.0, 108.0, 305.0, 124.0)),
        ]
        self.assertEqual(short_d.selected_printer_name(), "P3C")
        short_ico = short_d.connection_icon()
        self.assertIsNotNone(short_ico)
        self.assertTrue(short_ico["green"])
        self.assertFalse(short_ico["orange"])

        # 2. show_device_tab switches from offline P1S -> online P3C before checking printer_offline()
        d = object.__new__(device.Device)
        d._catalog = i18n.Catalog("Bambu Studio", "en", {})
        d.pid = 111
        d.wid = 222
        d.im = Image.new("RGB", (1400, 900), (30, 32, 36))
        d.words = [
            ("Failed to connect to the printer", (10.0, 68.0, 210.0, 84.0)),
            ("Bambu Labs P1S", (38.0, 110.0, 180.0, 128.0)),
            ("Control", (1020.0, 88.0, 1090.0, 108.0)),
        ]
        state = {"selected": "Bambu Labs P1S"}

        def _fake_refresh():
            if state["selected"] == "P3C":
                d.words = [
                    ("P3C", (38.0, 110.0, 95.0, 128.0)),
                    ("Control", (1020.0, 88.0, 1090.0, 108.0)),
                ]

        def _fake_click(x, y, origin=None):
            if origin == (240, 100):
                state["selected"] = "P3C"

        with mock.patch.object(device.tabs, "ensure"), \
             mock.patch.object(d, "refresh", side_effect=_fake_refresh), \
             mock.patch.object(d, "_find_printer_in_list", return_value=((90.0, 45.0), (240, 100))), \
             mock.patch.object(d, "connection_icon", side_effect=lambda: {"green": state["selected"] == "P3C", "orange": state["selected"] != "P3C", "green_px": 15 if state["selected"] == "P3C" else 0, "orange_px": 0 if state["selected"] == "P3C" else 13, "box": (185, 111, 225, 127)}), \
             mock.patch.object(device.bsapp, "Foreground"), \
             mock.patch.object(device.bsapp, "click", side_effect=_fake_click), \
             mock.patch.object(device.time, "sleep"):
            d.show_device_tab(need_printer=True, printer_name="P3C", printer_model="P3C")
            self.assertEqual(d.selected_printer_name(), "P3C")

        # 3. cloud.read_for_printer() scopes cloud-status.json by serial -> printers.json (matches_printer deleted)
        from gui import cloud as gui_cloud
        self.assertFalse(hasattr(gui_cloud, "matches_printer"))
        with tempfile.TemporaryDirectory() as td:
            printers_cfg = os.path.join(td, "printers.json")
            with open(printers_cfg, "w", encoding="utf-8") as fh:
                json.dump({
                    "printers": [
                        {"id": "p1s-default", "name": "P1S", "model": "P1S", "serial": "SER_P1S"},
                        {"id": "p3c", "name": "P3C", "model": "P3C", "serial": "SER_P3C"},
                    ]
                }, fh)
            fake_raw = {"connected": True, "at": 9999999999.0, "print": {"dev_id": "SER_P1S", "gcode_state": "IDLE"}}
            with mock.patch.object(gui_cloud, "_printers_config_path", return_value=printers_cfg), \
                 mock.patch.object(gui_cloud.status_store, "read_status_json", return_value=fake_raw), \
                 mock.patch.object(gui_cloud.status_store, "read_raw_status", return_value=fake_raw):
                self.assertIsNotNone(gui_cloud.read_for_printer(None, None, now=9999999999.0))
                self.assertIsNotNone(gui_cloud.read_for_printer("P1S", "P1S", now=9999999999.0))
                self.assertIsNone(gui_cloud.read_for_printer("P3C", "P3C", now=9999999999.0))

    def test_vortek_popup_slot_grid_7slot_p3c_and_9slot_h3c(self):
        """M7 killer: _find_vortek_popup_slot maps even slots to top row L->R and odd slots to bottom row L->R."""
        def _footer_box(cx, cy):
            return (cx - 24.0, cy - 10.0, cx + 24.0, cy + 10.0)

        # 1. P3C 7-slot Vortek popup (top row: A2, A4, A6; bottom row: A1, A3, A5, A7) — scrambled OCR word order
        im_p3c = Image.new("RGB", (600, 360), (40, 40, 42))
        words_p3c = [
            ("0.4 mm", _footer_box(430.0, 140.0)),   # A6 (top row, right)
            ("Cutter", _footer_box(520.0, 300.0)),   # A7 (bottom row, rightmost)
            ("0.4 mm", _footer_box(150.0, 140.0)),   # A2 (top row, left)
            ("0.4 mm", _footer_box(240.0, 300.0)),   # A3 (bottom row, 2nd)
            ("0.4 mm", _footer_box(290.0, 140.0)),   # A4 (top row, mid)
            ("0.4 mm", _footer_box(100.0, 300.0)),   # A1 (bottom row, leftmost)
            ("0.4 mm", _footer_box(380.0, 300.0)),   # A5 (bottom row, 3rd)
            ("PLA", (10.0, 10.0, 45.0, 28.0)),       # non-footer noise ignored
        ]
        expected_p3c = {
            "A2": (135.0, 72.0),
            "A4": (275.0, 72.0),
            "A6": (415.0, 72.0),
            "A1": (85.0, 232.0),
            "A3": (225.0, 232.0),
            "A5": (365.0, 232.0),
            "A7": (505.0, 232.0),
        }
        for slot, exp_xy in expected_p3c.items():
            got = ocr_ui._find_vortek_popup_slot(im_p3c, slot, words_p3c)
            self.assertEqual(got, exp_xy, f"P3C slot {slot} resolved to {got}, expected {exp_xy}")
        # Verify strict row separation and left-to-right ordering
        even_p3c = [ocr_ui._find_vortek_popup_slot(im_p3c, s, words_p3c) for s in ("A2", "A4", "A6")]
        odd_p3c = [ocr_ui._find_vortek_popup_slot(im_p3c, s, words_p3c) for s in ("A1", "A3", "A5", "A7")]
        self.assertTrue(all(pt[1] < im_p3c.height * 0.52 for pt in even_p3c))
        self.assertTrue(all(pt[1] > even_p3c[0][1] for pt in odd_p3c))
        self.assertEqual([pt[0] for pt in even_p3c], sorted(pt[0] for pt in even_p3c))
        self.assertEqual([pt[0] for pt in odd_p3c], sorted(pt[0] for pt in odd_p3c))
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_p3c, "A8", words_p3c))
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_p3c, "A9", words_p3c))

        # 2. H3C 9-slot Vortek popup (top row: A2, A4, A6, A8; bottom row: A1, A3, A5, A7, A9)
        im_h3c = Image.new("RGB", (760, 360), (40, 40, 42))
        words_h3c = [
            ("0.4 mm", _footer_box(570.0, 140.0)),   # A8
            ("0.4 mm", _footer_box(380.0, 300.0)),   # A5
            ("0.4 mm", _footer_box(290.0, 140.0)),   # A4
            ("0.4 mm", _footer_box(660.0, 300.0)),   # A9
            ("0.4 mm", _footer_box(150.0, 140.0)),   # A2
            ("0.4 mm", _footer_box(100.0, 300.0)),   # A1
            ("0.4 mm", _footer_box(430.0, 140.0)),   # A6
            ("0.4 mm", _footer_box(520.0, 300.0)),   # A7
            ("Cutter", _footer_box(240.0, 300.0)),   # A3
        ]
        expected_h3c = {
            "A2": (135.0, 72.0),
            "A4": (275.0, 72.0),
            "A6": (415.0, 72.0),
            "A8": (555.0, 72.0),
            "A1": (85.0, 232.0),
            "A3": (225.0, 232.0),
            "A5": (365.0, 232.0),
            "A7": (505.0, 232.0),
            "A9": (645.0, 232.0),
        }
        for slot, exp_xy in expected_h3c.items():
            self.assertEqual(ocr_ui._find_vortek_popup_slot(im_h3c, slot, words_h3c), exp_xy)
            # R-prefixed Vortek slots follow identical grid mapping
            self.assertEqual(ocr_ui._find_vortek_popup_slot(im_h3c, "R" + slot[1:], words_h3c), exp_xy)
        even_h3c = [ocr_ui._find_vortek_popup_slot(im_h3c, s, words_h3c) for s in ("A2", "A4", "A6", "A8")]
        odd_h3c = [ocr_ui._find_vortek_popup_slot(im_h3c, s, words_h3c) for s in ("A1", "A3", "A5", "A7", "A9")]
        self.assertEqual([pt[0] for pt in even_h3c], sorted(pt[0] for pt in even_h3c))
        self.assertEqual([pt[0] for pt in odd_h3c], sorted(pt[0] for pt in odd_h3c))
        self.assertTrue(all(pt[1] < odd_h3c[0][1] for pt in even_h3c))

        # 3. Guard rails: too few footers or small popup image returns None
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_p3c, "A1", words_p3c[:4]))
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(Image.new("RGB", (200, 200)), "A1", words_p3c))

    def test_vortek_popup_bottom_half_region_gap_fail_closed_and_native_card_crop(self):
        """P1-5: Vortek 7/9-slot popup works in bottom-half / region-scoped captures, fails closed on missing
        footer gaps, avoids +32/+35 heuristic on small sub-regions, and _vortek_card_chips uses native_im."""
        def _footer_box(cx, cy):
            return (cx - 24.0, cy - 10.0, cx + 24.0, cy + 10.0)

        # (a) Full-window 1920x964 capture with 7-slot P3C popup in bottom half (all y > 0.52 * 964 = 501.3)
        im_full = Image.new("RGB", (1920, 964), (30, 32, 36))
        p3c_region = (500, 520, 1180, 920)
        words_p3c_bot = [
            ("0.4 mm", _footer_box(650.0, 660.0)),   # A2
            ("0.4 mm", _footer_box(790.0, 660.0)),   # A4
            ("0.4 mm", _footer_box(930.0, 660.0)),   # A6
            ("0.4 mm", _footer_box(600.0, 820.0)),   # A1
            ("0.4 mm", _footer_box(740.0, 820.0)),   # A3
            ("0.4 mm", _footer_box(880.0, 820.0)),   # A5
            ("Cutter", _footer_box(1020.0, 820.0)),  # A7
        ]
        # Both full-window (region=None) and region-scoped calls locate all 7 slots accurately
        for reg in (None, p3c_region):
            self.assertEqual(ocr_ui._find_vortek_popup_slot(im_full, "A2", words_p3c_bot, region=reg), (635.0, 592.0))
            self.assertEqual(ocr_ui._find_vortek_popup_slot(im_full, "A3", words_p3c_bot, region=reg), (725.0, 752.0))
            self.assertEqual(ocr_ui._find_vortek_popup_slot(im_full, "R7", words_p3c_bot, region=reg), (1005.0, 752.0))

        # 9-slot H3C in bottom half with compact row pitch (dy=100 -> proportional y_off=42.5, not hardcoded 68)
        h3c_region = (400, 540, 1240, 920)
        words_h3c_bot = [
            ("0.4 mm", _footer_box(550.0, 660.0)),   # A2
            ("0.4 mm", _footer_box(690.0, 660.0)),   # A4
            ("0.4 mm", _footer_box(830.0, 660.0)),   # A6
            ("0.4 mm", _footer_box(970.0, 660.0)),   # A8
            ("0.4 mm", _footer_box(500.0, 760.0)),   # A1
            ("0.4 mm", _footer_box(640.0, 760.0)),   # A3
            ("0.4 mm", _footer_box(780.0, 760.0)),   # A5
            ("0.4 mm", _footer_box(920.0, 760.0)),   # A7
            ("Cutter", _footer_box(1060.0, 760.0)),  # A9
        ]
        self.assertEqual(
            ocr_ui._find_vortek_popup_slot(im_full, "R9", words_h3c_bot, region=h3c_region),
            (1045.0, 717.5),
        )
        self.assertEqual(
            ocr_ui._find_vortek_popup_slot(im_full, "A4", words_h3c_bot, region=h3c_region),
            (675.0, 617.5),
        )

        # (b) Missing 1 footer gap (e.g., A3 dropped from P3C or A5 dropped from H3C) MUST fail closed -> None!
        words_p3c_missing_a3 = [w for w in words_p3c_bot if abs(ocr_ui.box_center(w[1])[0] - 740.0) > 1.0]
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "A3", words_p3c_missing_a3, region=p3c_region))
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "A5", words_p3c_missing_a3, region=p3c_region))
        words_h3c_missing_a5 = [w for w in words_h3c_bot if abs(ocr_ui.box_center(w[1])[0] - 780.0) > 1.0]
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "R5", words_h3c_missing_a5, region=h3c_region))
        # R8-3: Dropping leftmost bottom footer (A1) leaves uniform 3/3 on P3C or 4/4 on H3C -> MUST fail closed!
        words_p3c_missing_a1 = [w for w in words_p3c_bot if abs(ocr_ui.box_center(w[1])[0] - 600.0) > 1.0]
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "A1", words_p3c_missing_a1, region=p3c_region))
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "R3", words_p3c_missing_a1, region=p3c_region))
        words_h3c_missing_a1 = [w for w in words_h3c_bot if abs(ocr_ui.box_center(w[1])[0] - 500.0) > 1.0]
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "A1", words_h3c_missing_a1, region=h3c_region))
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "R3", words_h3c_missing_a1, region=h3c_region))
        # Missing top footer causing row imbalance (len(top)=2, len(bot)=4) -> fail closed
        words_p3c_missing_a4 = [w for w in words_p3c_bot if abs(ocr_ui.box_center(w[1])[0] - 790.0) > 1.0]
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "A4", words_p3c_missing_a4, region=p3c_region))
        # Single-row footers (max_y - min_y < 40) -> fail closed
        single_row = [("0.4 mm", _footer_box(500.0 + i * 140.0, 700.0)) for i in range(6)]
        self.assertIsNone(ocr_ui._find_vortek_popup_slot(im_full, "A1", single_row, region=p3c_region))

        # (b2) R8-1: extract_slot_chips(include_bare=True) distinguishes explicit prefixed tags vs bare Vortek digits
        strip_im = Image.new("RGB", (600, 200), (30, 32, 36))
        with mock.patch.object(ocr_ui, "ocr_crop", return_value=[("A1", (80.0, 90.0, 110.0, 110.0))]):
            prefixed_chips = ocr_ui.extract_slot_chips(strip_im, (0, 0, 600, 200), scales=(1,), include_bare=True)
        self.assertEqual(len(prefixed_chips), 1)
        self.assertEqual(prefixed_chips[0][0], "A1")
        self.assertFalse(prefixed_chips[0][2])

        with mock.patch.object(ocr_ui, "ocr_crop", return_value=[("1", (80.0, 90.0, 98.0, 110.0))]):
            bare_chips = ocr_ui.extract_slot_chips(strip_im, (0, 0, 600, 200), scales=(1,), include_bare=True)
        self.assertEqual(len(bare_chips), 1)
        self.assertEqual(bare_chips[0][0], "A1")
        self.assertTrue(bare_chips[0][2])

        # (c) find_popup_slot passes region to _find_vortek_popup_slot AND avoids +32/+35 shift on small sub-regions
        with mock.patch.object(ocr_ui, "ocr_crop", return_value=[("3", (580.0, 620.0, 596.0, 636.0))]):
            sub_xy = ocr_ui.find_popup_slot(im_full, "A3", region=(500, 550, 900, 850), scales=(1,))
            self.assertEqual(sub_xy, (588.0, 628.0), "sub-region bare digit must not get full-window +32/+35 shift")

        # (d) _vortek_card_chips crops from native_im when attached while keeping logical click coordinates
        logical_im = Image.new("RGB", (400, 200), (20, 20, 20))
        native_im = Image.new("RGB", (800, 400), (90, 95, 100))
        logical_im.info["native_im"] = native_im
        seen_crop_sizes = []

        def _fake_card_ocr(padded, scale=1, languages=None):
            seen_crop_sizes.append((padded.size, padded.getpixel((0, 0))))
            return [("3", (10.0, 10.0, 20.0, 20.0))]

        card_words = [
            ("PLA", (40.0, 20.0, 80.0, 36.0)),
            ("0.4 Std", (35.0, 86.0, 95.0, 102.0)),
        ]
        with mock.patch.object(ocr_ui, "call_ocr", side_effect=_fake_card_ocr):
            chips = ocr_ui._vortek_card_chips(logical_im, card_words, (0, 0, 400, 200))
        self.assertEqual(len(chips), 1)
        self.assertEqual(chips[0][0], "A3")
        # Logical click_xy stays in 400x200 space, while crop came from 2x native_im (RGB 90,95,100)
        self.assertAlmostEqual(chips[0][1][0], 52.0, delta=0.5)
        self.assertAlmostEqual(chips[0][1][1], 57.0, delta=0.5)
        self.assertEqual(seen_crop_sizes[0][1], (90, 95, 100))

    def test_localized_printer_row_status_suffix_stripping(self):
        """P1-5: _strip_row_status strips common non-English unparenthesized status suffixes cleanly."""
        cases = (
            ("Workshop P3C 空闲", "Workshop P3C"),
            ("Workshop P3C 离线", "Workshop P3C"),
            ("Workshop P3C 打印中", "Workshop P3C"),
            ("Workshop P3C 暂停", "Workshop P3C"),
            ("Workshop P3C Leerlauf", "Workshop P3C"),
            ("Workshop P3C Inactif", "Workshop P3C"),
            ("Workshop P3C Inactivo", "Workshop P3C"),
            ("Workshop P3C 待機中", "Workshop P3C"),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(device._strip_row_status(raw), expected)
                self.assertTrue(
                    device._printer_row_matches("Workshop P3C", raw, expected_model="P3C", strict_custom=True),
                    f"Failed to match localized status row {raw!r}",
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
