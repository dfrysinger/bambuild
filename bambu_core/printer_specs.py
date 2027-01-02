"""Canonical Bambu Lab printer specifications, bed geometry, thermal safety, and AMS slot math.

Zero-dependency stdlib leaf module (SSOT) shared across `workspace/`, `gui/`,
`cloud/`, and `gcode_inspect/`.
"""
import ipaddress
import re
import urllib.parse

DEFAULT_BED_MM = (256.0, 256.0)
DEFAULT_EXCLUDE_MM = (0.0, 0.0, 18.0, 28.0)  # (x0, y0, x1, y1) front-left cutter zone
BUSY_STATES = frozenset({"RUNNING", "PREPARE", "PAUSE", "PAUSED", "SLICING"})

_RFC1918_NETS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)
_URL_CRED_RE = re.compile(r"((?:rtsps?|https?)://[^:@/\s]+:)([^@/\s]+)(@)", re.I)
_BEARER_TOKEN_RE = re.compile(r"(Bearer\s+)[^\s\"']+", re.I)


def is_rfc1918_lan_ipv4(host):
    """Return True ONLY for strict RFC1918 private LAN IPv4 addresses (10/8, 172.16/12, 192.168/16).

    Rejects link-local/IMDS (169.254.0.0/16), broadcast (255.255.255.255), loopback (127/8),
    unspecified (0.0.0.0), multicast (224/4), reserved, CGNAT, and public IPs.
    """
    if not host or isinstance(host, bool):
        return False
    try:
        addr = ipaddress.IPv4Address(str(host).strip())
    except ValueError:
        return False
    if (
        not addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
        or addr == ipaddress.IPv4Address("255.255.255.255")
    ):
        return False
    return any(addr in net for net in _RFC1918_NETS)


def redact_credentials(text, secret=None):
    """Redact embedded RTSP(S)/HTTP(S) URL credentials, Bearer tokens, and raw/URL-encoded secrets."""
    s = str(text or "")
    s = _URL_CRED_RE.sub(r"\1<REDACTED>\3", s)
    s = _BEARER_TOKEN_RE.sub(r"\1<REDACTED>", s)
    if secret:
        raw = str(secret)
        enc = urllib.parse.quote(raw, safe="")
        if raw:
            s = s.replace(raw, "<REDACTED>")
        if enc and enc != raw:
            s = s.replace(enc, "<REDACTED>")
    return s


def resolve_exclude_mm(val, default=DEFAULT_EXCLUDE_MM):
    """Normalize a printer's `exclude_mm` rect without falling into Python's `[]` truthiness trap.

    - `val is None` -> return `tuple(default)` (4 floats).
    - empty sequence (`[]` / `()`) -> explicit NO exclusion zone `(0.0, 0.0, 0.0, 0.0)`.
    - sequence with >= 4 numbers -> `(float(v0), float(v1), float(v2), float(v3))`.
    """
    if val is None:
        if default is None:
            return (0.0, 0.0, 0.0, 0.0)
        return tuple(float(v) for v in default[:4])
    if isinstance(val, (list, tuple)):
        if len(val) == 0:
            return (0.0, 0.0, 0.0, 0.0)
        if len(val) >= 4:
            return (float(val[0]), float(val[1]), float(val[2]), float(val[3]))
    return (0.0, 0.0, 0.0, 0.0)


def plate_stride_x(bed_mm=DEFAULT_BED_MM):
    """Bambu Studio multi-plate horizontal stride (`bed_w * 1.2`; 307.2 mm on 256 mm beds)."""
    bw = float(bed_mm[0]) if bed_mm and len(bed_mm) >= 1 else float(DEFAULT_BED_MM[0])
    return round(bw * 1.2, 6)


def plate_stride_xy(bed_mm=DEFAULT_BED_MM):
    """Bambu Studio multi-plate `(stride_x, stride_y)` (`bed_w * 1.2, bed_h * 1.2`)."""
    bw = float(bed_mm[0]) if bed_mm and len(bed_mm) >= 1 else float(DEFAULT_BED_MM[0])
    bh = float(bed_mm[1]) if bed_mm and len(bed_mm) >= 2 else bw
    return (round(bw * 1.2, 6), round(bh * 1.2, 6))


def bed_center_xy(bed_mm=DEFAULT_BED_MM):
    """Build-plate center `(bed_w / 2.0, bed_h / 2.0)` (`(128.0, 128.0)` on 256×256 beds)."""
    bw = float(bed_mm[0]) if bed_mm and len(bed_mm) >= 1 else float(DEFAULT_BED_MM[0])
    bh = float(bed_mm[1]) if bed_mm and len(bed_mm) >= 2 else bw
    return (bw / 2.0, bh / 2.0)


# Bambu Studio DevAmsType (low 4 bits of unit['info'] hex/int) and unit-ID ranges.
AMS_TYPE_NAMES = {
    0: "external",
    1: "ams",
    2: "ams_lite",
    3: "ams_2_pro",
    4: "ams_ht",
    5: "ams_lite_mixed",
    6: "ams_3h",   # H3C 9-slot rack AMS (unit_id=32)
    7: "ams_3p",   # P3C 7-slot rack AMS (unit_id=33)
}
AMS3H_UNIT_ID = 32
AMS3P_UNIT_ID = 33
AMS_HT_UNIT_IDS = range(128, 136)
RACK_SLOT_COUNTS = {6: 9, 7: 7}
AMS_DRYING_MAX_TEMP_C = {
    3: 65,  # AMS 2 Pro
    4: 85,  # AMS-HT
    6: 65,  # AMS 3H (H3C heated rack)
}
AMS_DRYING_ROTATES_TRAY = frozenset({3, 6})
AMS_DRYING_PRESETS = (
    {"id": "pla", "label": "PLA", "temp_c": 50, "duration_h": 8},
    {"id": "tpu", "label": "TPU", "temp_c": 55, "duration_h": 8},
    {"id": "petg", "label": "PETG", "temp_c": 65, "duration_h": 8},
    {"id": "abs", "label": "ABS / ASA", "temp_c": 75, "duration_h": 8},
    {"id": "pa", "label": "PA / PC", "temp_c": 80, "duration_h": 12},
)
_SLOT_LABEL_RE = re.compile(r"^(?:EXT|HT[1-8]|R[1-9]|A[1-9]|[B-D][1-4])$")
CANONICAL_AMS_SLOTS = (
    "A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8", "A9",
    "B1", "B2", "B3", "B4",
    "C1", "C2", "C3", "C4",
    "D1", "D2", "D3", "D4",
    "R1", "R2", "R3", "R4", "R5", "R6", "R7", "R8", "R9",
    "HT1", "HT2", "HT3", "HT4", "HT5", "HT6", "HT7", "HT8",
    "EXT",
)
_SAFE_CAM_ID_RE = re.compile(r"^[a-z0-9_-]{1,24}$")
CAMERA_LABELS = {
    "liveview": "Chamber",
    "nozzle": "Nozzle",
    "birdseye": "BirdsEye",
}

# Official Bambu Studio 02.09.x printer capability matrix
# (SSOT derived from BambuStudio.app Resources/profiles/BBL/machine/*.json & Resources/printers/*.json).
PRINTER_MODEL_CAPABILITIES = {
    "P1S": {"bed_mm": [256.0, 256.0], "max_z_mm": 250.0, "exclude_mm": [0.0, 0.0, 18.0, 28.0], "max_nozzle_temp_c": 300,
            "slicer_machine_name": "Bambu Lab P1S", "plate_family": "p_series",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "X1C", "filament_preset_tag": "P1S", "camera_protocol": "tls_jpeg",
            "max_bed_temp_c": 100, "enclosed": True, "chamber_sensor": False, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 1,
            "default_ams_slots": 4, "bed_leveling_mode": 1, "flow_calibration": False,
            "auto_flow_calibration": False, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
            "first_layer_inspect": False, "high_tempbed_calibration": False, "build_plate_marker_detect": False,
            "motor_noise_cali": False, "ai_monitoring": False, "timelapse_slow_down": False,
            "print_without_sd": False, "cameras": ["liveview"]},
    "P1P": {"bed_mm": [256.0, 256.0], "max_z_mm": 250.0, "exclude_mm": [0.0, 0.0, 18.0, 28.0], "max_nozzle_temp_c": 300,
            "slicer_machine_name": "Bambu Lab P1P", "plate_family": "p_series",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "P1P", "filament_preset_tag": "P1P", "camera_protocol": "tls_jpeg",
            "max_bed_temp_c": 100, "enclosed": False, "chamber_sensor": False, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 1,
            "default_ams_slots": 0, "bed_leveling_mode": 1, "flow_calibration": False,
            "auto_flow_calibration": False, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
            "first_layer_inspect": False, "high_tempbed_calibration": False, "build_plate_marker_detect": False,
            "motor_noise_cali": False, "ai_monitoring": False, "timelapse_slow_down": False,
            "print_without_sd": False, "cameras": ["liveview"]},
    "P2S": {"bed_mm": [256.0, 256.0], "max_z_mm": 256.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 300,
            "slicer_machine_name": "Bambu Lab P2S", "plate_family": "p2s",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "P2S", "filament_preset_tag": "P2S", "camera_protocol": "rtsps",
            "max_bed_temp_c": 110, "enclosed": True, "chamber_sensor": True, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 1,
            "default_ams_slots": 4, "bed_leveling_mode": 2, "flow_calibration": True,
            "auto_flow_calibration": True, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
            "first_layer_inspect": False, "high_tempbed_calibration": True, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview", "nozzle"]},
    "X1": {"bed_mm": [256.0, 256.0], "max_z_mm": 250.0, "exclude_mm": [0.0, 0.0, 18.0, 28.0], "max_nozzle_temp_c": 300,
           "slicer_machine_name": "Bambu Lab X1", "plate_family": "p_series",
           "default_wipe_tower_pos": "0.644x0.977",
           "process_preset_tag": "X1C", "filament_preset_tag": "X1", "camera_protocol": "rtsps",
           "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 1,
           "default_ams_slots": 4, "bed_leveling_mode": 1, "flow_calibration": True,
           "auto_flow_calibration": False, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
           "first_layer_inspect": True, "high_tempbed_calibration": False, "build_plate_marker_detect": False,
           "motor_noise_cali": False, "ai_monitoring": False, "timelapse_slow_down": False,
           "print_without_sd": True, "cameras": ["liveview"]},
    "X1C": {"bed_mm": [256.0, 256.0], "max_z_mm": 250.0, "exclude_mm": [0.0, 0.0, 18.0, 28.0], "max_nozzle_temp_c": 300,
            "slicer_machine_name": "Bambu Lab X1 Carbon", "plate_family": "p_series",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "X1C", "filament_preset_tag": "X1C", "camera_protocol": "rtsps",
            "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 1,
            "default_ams_slots": 4, "bed_leveling_mode": 1, "flow_calibration": True,
            "auto_flow_calibration": False, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
            "first_layer_inspect": True, "high_tempbed_calibration": False, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview"]},
    "X1E": {"bed_mm": [256.0, 256.0], "max_z_mm": 250.0, "exclude_mm": [0.0, 0.0, 18.0, 28.0], "max_nozzle_temp_c": 320,
            "slicer_machine_name": "Bambu Lab X1E", "plate_family": "p_series",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "X1C", "filament_preset_tag": "X1C", "camera_protocol": "rtsps",
            "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": True, "chamber_temp_max_c": 60, "nozzle_count": 1,
            "default_ams_slots": 4, "bed_leveling_mode": 1, "flow_calibration": True,
            "auto_flow_calibration": False, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
            "first_layer_inspect": True, "high_tempbed_calibration": False, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview"]},
    "X2D": {"bed_mm": [256.0, 256.0], "max_z_mm": 261.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 300,
            "slicer_machine_name": "Bambu Lab X2D", "plate_family": "p_series",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "X2D", "filament_preset_tag": "X2D", "camera_protocol": "rtsps",
            "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": True, "chamber_temp_max_c": 65, "nozzle_count": 2,
            "default_ams_slots": 4, "bed_leveling_mode": 2, "flow_calibration": True,
            "auto_flow_calibration": True, "nozzle_offset_calibration": True, "multi_diameter_calibration": False,
            "first_layer_inspect": False, "high_tempbed_calibration": True, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview", "nozzle"]},
    "A1": {"bed_mm": [256.0, 256.0], "max_z_mm": 256.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 300,
           "slicer_machine_name": "Bambu Lab A1", "plate_family": "p_series",
           "default_wipe_tower_pos": "0.0x1.0",
           "process_preset_tag": "A1", "filament_preset_tag": "A1", "camera_protocol": "tls_jpeg",
           "max_bed_temp_c": 100, "enclosed": False, "chamber_sensor": False, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 1,
           "default_ams_slots": 4, "bed_leveling_mode": 1, "flow_calibration": True,
           "auto_flow_calibration": False, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
           "first_layer_inspect": False, "high_tempbed_calibration": False, "build_plate_marker_detect": False,
           "motor_noise_cali": True, "ai_monitoring": False, "timelapse_slow_down": True,
           "print_without_sd": False, "cameras": ["liveview"]},
    "A1_MINI": {"bed_mm": [180.0, 180.0], "max_z_mm": 180.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 300,
                "slicer_machine_name": "Bambu Lab A1 mini", "plate_family": "a1_mini",
                "default_wipe_tower_pos": "0.0x1.0",
                "process_preset_tag": "A1M", "filament_preset_tag": "A1M", "camera_protocol": "tls_jpeg",
                "max_bed_temp_c": 80, "enclosed": False, "chamber_sensor": False, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 1,
                "default_ams_slots": 4, "bed_leveling_mode": 1, "flow_calibration": True,
                "auto_flow_calibration": False, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
                "first_layer_inspect": False, "high_tempbed_calibration": False, "build_plate_marker_detect": False,
                "motor_noise_cali": True, "ai_monitoring": False, "timelapse_slow_down": True,
                "print_without_sd": False, "cameras": ["liveview"]},
    "A2L": {"bed_mm": [330.0, 320.0], "max_z_mm": 325.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 300,
            "slicer_machine_name": "Bambu Lab A2L", "plate_family": "h_series",
            "default_wipe_tower_pos": "0.0x1.0",
            "process_preset_tag": "A2L", "filament_preset_tag": "A2L", "camera_protocol": "tls_jpeg",
            "max_bed_temp_c": 80, "enclosed": False, "chamber_sensor": False, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 1,
            "default_ams_slots": 4, "bed_leveling_mode": 2, "flow_calibration": True,
            "auto_flow_calibration": True, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
            "first_layer_inspect": False, "high_tempbed_calibration": True, "build_plate_marker_detect": False,
            "motor_noise_cali": True, "ai_monitoring": False, "timelapse_slow_down": True,
            "print_without_sd": False, "cameras": ["liveview"]},
    "H2S": {"bed_mm": [340.0, 320.0], "max_z_mm": 340.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 350,
            "slicer_machine_name": "Bambu Lab H2S", "plate_family": "h_series",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "H2S", "filament_preset_tag": "H2S", "camera_protocol": "rtsps",
            "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": True, "chamber_temp_max_c": 65, "nozzle_count": 1,
            "default_ams_slots": 4, "bed_leveling_mode": 2, "flow_calibration": True,
            "auto_flow_calibration": True, "nozzle_offset_calibration": False, "multi_diameter_calibration": False,
            "first_layer_inspect": False, "high_tempbed_calibration": True, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview", "nozzle"]},
    "H2D": {"bed_mm": [350.0, 320.0], "max_z_mm": 325.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 350,
            "slicer_machine_name": "Bambu Lab H2D", "plate_family": "h_series",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "H2D", "filament_preset_tag": "H2D", "camera_protocol": "rtsps",
            "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": True, "chamber_temp_max_c": 65, "nozzle_count": 2,
            "default_ams_slots": 4, "bed_leveling_mode": 2, "flow_calibration": True,
            "auto_flow_calibration": True, "nozzle_offset_calibration": True, "multi_diameter_calibration": True,
            "first_layer_inspect": False, "high_tempbed_calibration": True, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview", "nozzle", "birdseye"]},
    "H2D_PRO": {"bed_mm": [350.0, 320.0], "max_z_mm": 325.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 350,
                "slicer_machine_name": "Bambu Lab H2D Pro", "plate_family": "h_series",
                "default_wipe_tower_pos": "0.644x0.977",
                "process_preset_tag": "H2DP", "filament_preset_tag": "H2DP", "camera_protocol": "rtsps",
                "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": True, "chamber_temp_max_c": 65, "nozzle_count": 2,
                "default_ams_slots": 4, "bed_leveling_mode": 2, "flow_calibration": True,
                "auto_flow_calibration": True, "nozzle_offset_calibration": True, "multi_diameter_calibration": True,
                "first_layer_inspect": False, "high_tempbed_calibration": True, "build_plate_marker_detect": True,
                "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
                "print_without_sd": True, "cameras": ["liveview", "nozzle", "birdseye"]},
    "H2C": {"bed_mm": [330.0, 320.0], "max_z_mm": 325.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 350,
            "slicer_machine_name": "Bambu Lab H2C", "plate_family": "h_series",
            "default_wipe_tower_pos": "0.644x0.977",
            "process_preset_tag": "H2C", "filament_preset_tag": "H2C", "camera_protocol": "rtsps",
            "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": True, "chamber_temp_max_c": 65, "nozzle_count": 2,
            "default_ams_slots": 4, "bed_leveling_mode": 2, "flow_calibration": True,
            "auto_flow_calibration": True, "nozzle_offset_calibration": True, "multi_diameter_calibration": False,
            "first_layer_inspect": False, "high_tempbed_calibration": True, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview", "nozzle", "birdseye"]},
    "P3C": {"bed_mm": [256.0, 256.0], "max_z_mm": 260.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 300,
            "slicer_machine_name": "Bambu Lab P3C", "plate_family": "p_series",
            "default_wipe_tower_pos": "1x0",
            "process_preset_tag": "P3C", "filament_preset_tag": "P3C", "camera_protocol": "rtsps",
            "max_bed_temp_c": 110, "enclosed": True, "chamber_sensor": True, "chamber_heater": False, "chamber_temp_max_c": 0, "nozzle_count": 7,
            "default_ams_slots": 7, "bed_leveling_mode": 2, "flow_calibration": True,
            "auto_flow_calibration": True, "nozzle_offset_calibration": True, "multi_diameter_calibration": True,
            "first_layer_inspect": False, "high_tempbed_calibration": False, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview", "birdseye"]},
    "H3C": {"bed_mm": [330.0, 320.0], "max_z_mm": 325.0, "exclude_mm": [0.0, 0.0, 0.0, 0.0], "max_nozzle_temp_c": 350,
            "slicer_machine_name": "Bambu Lab H3C", "plate_family": "h_series",
            "default_wipe_tower_pos": "1x0",
            "process_preset_tag": "H3C", "filament_preset_tag": "H3C", "camera_protocol": "rtsps",
            "max_bed_temp_c": 120, "enclosed": True, "chamber_sensor": True, "chamber_heater": True, "chamber_temp_max_c": 65, "nozzle_count": 9,
            "default_ams_slots": 9, "bed_leveling_mode": 2, "flow_calibration": True,
            "auto_flow_calibration": True, "nozzle_offset_calibration": True, "multi_diameter_calibration": True,
            "first_layer_inspect": False, "high_tempbed_calibration": False, "build_plate_marker_detect": True,
            "motor_noise_cali": False, "ai_monitoring": True, "timelapse_slow_down": False,
            "print_without_sd": True, "cameras": ["liveview", "nozzle", "birdseye"]},
}
PRINTER_SPECS = PRINTER_MODEL_CAPABILITIES
_MODEL_ID_ALIASES = {
    "C12": "P1S", "C11": "P1P", "N7": "P2S",
    "BL-P001": "X1C", "X1_CARBON": "X1C", "X1CARBON": "X1C",
    "BL-P002": "X1", "C13": "X1E", "N6": "X2D",
    "N2S": "A1", "N1": "A1_MINI", "A1MINI": "A1_MINI", "N9": "A2L",
    "O1S": "H2S", "O1D": "H2D", "O1E": "H2D_PRO", "H2DPRO": "H2D_PRO",
    "O1C": "H2C", "O1C2": "H2C", "N11": "P3C", "N10": "H3C",
}
_CANONICAL_MODEL_TO_ID = {}
for _mid, _mcanon in _MODEL_ID_ALIASES.items():
    if _mcanon not in _CANONICAL_MODEL_TO_ID and "_" not in _mid and not _mid.endswith("CARBON") and not _mid.endswith("MINI") and not _mid.endswith("PRO"):
        _CANONICAL_MODEL_TO_ID[_mcanon] = _mid
_OPEN_FRAME_MODELS = frozenset({"P1P", "A1", "A1_MINI", "A2L"})


def printer_model_id_for_model(model):
    """Return canonical Bambu Studio `printer_model_id` (e.g. 'C12' for P1S, 'BL-P001' for X1C)."""
    canon = normalize_printer_model(model) or "P1S"
    return _CANONICAL_MODEL_TO_ID.get(canon, "C12")


def printer_is_enclosed(model):
    """Return True if the printer model has an enclosed chamber (suitable for heatbed filament drying)."""
    canon = normalize_printer_model(model)
    spec = PRINTER_SPECS.get(canon) if canon else None
    return bool(spec and spec.get("enclosed", False))


def normalize_printer_model(model):
    """Normalize a Bambu printer model string, preset name, or model_id into a canonical PRINTER_SPECS key."""
    if not model:
        return ""
    s = re.sub(r"^[^A-Z0-9]+", "", str(model).strip().upper())
    s = re.sub(r"^BAMBU\s+LABS?\s+", "", s)
    s = re.sub(r"\s+\d+(?:\.\d+)?\s+NOZZLE.*$", "", s)
    s = re.sub(r"[^A-Z0-9_-]+", "_", s).strip("_")
    if not s:
        return ""
    return _MODEL_ID_ALIASES.get(s) or _MODEL_ID_ALIASES.get(s.replace("_", "")) or s


def resolve_printer_model(*raw_names, default="P1S"):
    """Return the first candidate model/code that normalizes to a canonical PRINTER_SPECS key."""
    for raw in raw_names:
        norm = normalize_printer_model(raw)
        if norm and norm in PRINTER_SPECS:
            return norm
    return default


def slicer_machine_name_for_model(model):
    """Return Bambu Studio bundled machine preset prefix (e.g. 'Bambu Lab A1 mini') for a printer model, or None."""
    key = normalize_printer_model(model)
    spec = PRINTER_SPECS.get(key)
    return spec["slicer_machine_name"] if spec else None


def plate_family_for_model(model):
    """Return canonical 3D build-plate silhouette family ('a1_mini'|'p_series'|'p2s'|'h_series')."""
    return printer_capabilities_for_model(model).get("plate_family") or "p_series"


def process_preset_tag_for_model(model):
    """Return Bambu Studio process preset '@BBL <TAG>' suffix for a printer model, or None."""
    key = normalize_printer_model(model)
    spec = PRINTER_SPECS.get(key)
    return spec.get("process_preset_tag") if spec else None


def filament_preset_tag_for_model(model):
    """Return Bambu Studio filament preset '@BBL <TAG>' suffix for a printer model, or None."""
    key = normalize_printer_model(model)
    spec = PRINTER_SPECS.get(key)
    return spec.get("filament_preset_tag") if spec else None


def camera_protocol_for_model(model):
    """Return LAN live-view camera protocol for a printer model: 'tls_jpeg' (:6000) or 'rtsps' (:322)."""
    key = normalize_printer_model(model)
    spec = PRINTER_SPECS.get(key)
    return (spec.get("camera_protocol") if spec else None) or "tls_jpeg"


def _opt_temp_float(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def is_printer_thermally_safe(temps, spec=None, safe_nozzle_c=50.0, safe_chamber_c=60.0):
    """Return (is_safe, reason) for cutting mains power.

    Fail-closed across all hotends (left/right/multi-nozzle temps & active targets)
    and active chamber heating, while remaining backwards-compatible with single-nozzle
    P1S status dicts that only report ``{"nozzle": 32.0, "bed": 25.0}``.
    """
    if not isinstance(temps, dict):
        return False, "Waiting for temperature telemetry"

    cool_noz = float(safe_nozzle_c)
    cool_chm = float(safe_chamber_c)

    noz = _opt_temp_float(temps.get("nozzle"))
    if noz is None:
        return False, "Waiting for nozzle < %d°C (now ?°C)" % int(cool_noz)
    if noz >= cool_noz:
        return False, "Waiting for nozzle < %d°C (now %.0f°C)" % (int(cool_noz), noz)

    noz_tgt = _opt_temp_float(temps.get("nozzle_target"))
    if noz_tgt is not None and noz_tgt > 0.0:
        return False, "Nozzle heater active (target %.0f°C)" % noz_tgt

    noz_r = _opt_temp_float(temps.get("nozzle_right"))
    if noz_r is not None and noz_r >= cool_noz:
        return False, "Waiting for right nozzle < %d°C (now %.0f°C)" % (int(cool_noz), noz_r)

    noz_r_tgt = _opt_temp_float(temps.get("nozzle_right_target"))
    if noz_r_tgt is not None and noz_r_tgt > 0.0:
        return False, "Right nozzle heater active (target %.0f°C)" % noz_r_tgt

    extra_nozzles = temps.get("nozzle_temps")
    if isinstance(extra_nozzles, dict):
        extra_iter = extra_nozzles.values()
    elif isinstance(extra_nozzles, (list, tuple)):
        extra_iter = extra_nozzles
    else:
        extra_iter = ()
    for item in extra_iter:
        tval = _opt_temp_float(item)
        if tval is not None and tval >= cool_noz:
            return False, "Waiting for nozzle < %d°C (now %.0f°C)" % (int(cool_noz), tval)

    chm_tgt = _opt_temp_float(temps.get("chamber_target"))
    if chm_tgt is not None and chm_tgt > 0.0:
        return False, "Chamber heater active (target %.0f°C)" % chm_tgt

    has_chamber_heater = None
    if isinstance(spec, dict):
        caps = spec.get("capabilities") if isinstance(spec.get("capabilities"), dict) else spec
        if "chamber_heater" in caps:
            has_chamber_heater = bool(caps.get("chamber_heater"))
        elif spec.get("model"):
            has_chamber_heater = bool(printer_capabilities_for_model(spec.get("model")).get("chamber_heater"))

    chm = _opt_temp_float(temps.get("chamber"))
    if chm is not None and chm >= cool_chm and (has_chamber_heater is None or has_chamber_heater):
        return False, "Waiting for chamber < %d°C (now %.0f°C)" % (int(cool_chm), chm)

    return True, ""


def printer_capabilities_for_model(model):
    """Return canonical bed/thermal/nozzle/calibration/camera defaults for a Bambu model name or model_id."""
    key = normalize_printer_model(model or "P1S")
    caps = dict(PRINTER_MODEL_CAPABILITIES.get(key, PRINTER_MODEL_CAPABILITIES["P1S"]))
    caps["cameras"] = list(caps.get("cameras") or ["liveview"])
    return caps


def sanitize_camera_id(cam):
    if not cam:
        return None
    s = str(cam).strip().lower()
    return s if _SAFE_CAM_ID_RE.fullmatch(s) else None


def printer_cameras(printer, status=None):
    """Return canonical list of available camera angle IDs for a printer (including custom configured cameras)."""
    raw = (status or {}).get("cameras") if isinstance(status, dict) else None
    if not raw:
        raw = ((printer or {}).get("capabilities") or {}).get("cameras")
    if not raw:
        raw = printer_capabilities_for_model((printer or {}).get("model")).get("cameras")
    out = []
    for c in raw or ("liveview",):
        cid = sanitize_camera_id(c)
        if cid and cid not in out:
            out.append(cid)
    cfg_cams = (printer or {}).get("cameras")
    if isinstance(cfg_cams, dict):
        for k in cfg_cams.keys():
            cid = sanitize_camera_id(k)
            if cid and cid not in out:
                out.append(cid)
    return out or ["liveview"]


def camera_labels_for_printer(printer, status=None):
    """Return safe `{cam_id: display_label}` map for a printer's cameras (no URLs or secrets)."""
    cfg_cams = (printer or {}).get("cameras") if isinstance((printer or {}).get("cameras"), dict) else {}
    labels = {}
    for cid in printer_cameras(printer, status=status):
        entry = cfg_cams.get(cid)
        custom_lbl = str(entry.get("label") or "").strip() if isinstance(entry, dict) else ""
        labels[cid] = custom_lbl or CAMERA_LABELS.get(cid) or cid.replace("_", " ").replace("-", " ").title()
    return labels


def parse_ams_type(unit):
    """Decode Bambu DevAmsType int from a unit dict's `info` (low 4 bits) or canonical `id`."""
    info = unit.get("info") if isinstance(unit, dict) else None
    if isinstance(info, int) and not isinstance(info, bool):
        code = info & 0xF
        if code in AMS_TYPE_NAMES:
            return code
    elif isinstance(info, str) and info.strip():
        try:
            code = int(info.strip(), 16) & 0xF
            if code in AMS_TYPE_NAMES:
                return code
        except ValueError:
            pass
    try:
        uid = int(unit.get("id"))
    except (AttributeError, TypeError, ValueError):
        return 1
    if uid == AMS3H_UNIT_ID:
        return 6
    if uid == AMS3P_UNIT_ID:
        return 7
    if uid in AMS_HT_UNIT_IDS:
        return 4
    return 1


def ams_unit_max_dry_temp_c(unit):
    """Return max active drying temperature in C for an AMS unit (0 if unit has no active dryer)."""
    atype = parse_ams_type(unit)
    return int(AMS_DRYING_MAX_TEMP_C.get(atype, 0))


def ams_unit_supports_drying(unit):
    """Return True if an AMS unit has built-in active filament drying (AMS 2 Pro, AMS-HT, AMS 3H)."""
    return ams_unit_max_dry_temp_c(unit) > 0


def ams_unit_is_rack(unit):
    """Return True if an AMS unit is a multi-hotend rack AMS (H3C AMS 3H or P3C AMS 3P)."""
    return parse_ams_type(unit) in (6, 7)


def ams_unit_is_manual_assist(unit):
    """Return True if an AMS unit uses manual feed/retract assist (P3C AMS 3P)."""
    return parse_ams_type(unit) == 7


def _ams_topology(ams_units=None):
    """Inspect a list of raw AMS unit dicts -> (has_regular_unit0, has_multi_4slot, rack_unit_id, rack_type)."""
    has_regular_unit0 = False
    has_multi_4slot = False
    rack_unit_id = None
    rack_type = None
    for u in (ams_units or ()):
        if not isinstance(u, dict):
            continue
        try:
            uid = int(u.get("id") or 0)
        except (TypeError, ValueError):
            continue
        atype = parse_ams_type(u)
        if atype in (6, 7) or uid in (AMS3H_UNIT_ID, AMS3P_UNIT_ID):
            if rack_unit_id is None:
                rack_unit_id = uid
                rack_type = atype if atype in (6, 7) else (6 if uid == AMS3H_UNIT_ID else 7)
        elif uid == 0:
            has_regular_unit0 = True
        elif 1 <= uid <= 3:
            has_multi_4slot = True
    return has_regular_unit0, has_multi_4slot, rack_unit_id, rack_type


def format_ams_slot(unit_id, tray_id, ams_type=None, has_regular_unit0=False):
    """Format canonical slot label across 4-slot multi-AMS (A1..D4), AMS-HT (HT1..HT8),
    P3C 7-slot AMS 3P (A1..A7 / R1..R7), H3C 9-slot AMS 3H (A1..A9 / R1..R9), and EXT."""
    uid = int(unit_id)
    tid = int(tray_id)
    if uid == 254 or tid == 254 or ams_type == 0:
        return "EXT"
    atype = ams_type if ams_type is not None else parse_ams_type({"id": uid})
    if atype == 4 or uid in AMS_HT_UNIT_IDS:
        ht_idx = (uid - 127) if uid >= 128 else (uid + 1)
        return "HT%d" % ht_idx
    if atype in (6, 7) or uid in (AMS3H_UNIT_ID, AMS3P_UNIT_ID):
        prefix = "R" if has_regular_unit0 else "A"
        return "%s%d" % (prefix, tid + 1)
    if 0 <= uid <= 3:
        return "%s%d" % (chr(ord("A") + uid), tid + 1)
    return "U%d-%d" % (uid, tid + 1)


def parse_ams_slot(slot, ams_units=None):
    """Parse canonical slot label ('A1'..'D4', 'A1'..'A9', 'R1'..'R9', 'HT1'..'HT8', 'EXT') -> (unit_id, tray_id).

    Guarantees zero collision between standalone rack slots (A5..A9 -> rack_unit_id) and
    multi-AMS units (B1..D4 -> units 1..3), and maps coexisting rack slots (R1..R9 -> rack_unit_id).
    """
    su = str(slot or "").strip().upper()
    if su == "EXT":
        return (254, 0)
    if not _SLOT_LABEL_RE.fullmatch(su):
        raise ValueError("invalid AMS slot label: %r" % slot)
    if su.startswith("HT"):
        return (127 + int(su[2:]), 0)
    has_regular_unit0, _, rack_uid, _ = _ams_topology(ams_units)
    letter, num = su[0], int(su[1:])
    if letter == "R":
        return (rack_uid if rack_uid is not None else AMS3H_UNIT_ID, num - 1)
    if letter in ("B", "C", "D"):
        return (ord(letter) - ord("A"), num - 1)
    # letter == "A"
    if num >= 5:
        return (rack_uid if rack_uid is not None else AMS3H_UNIT_ID, num - 1)
    if rack_uid is not None and not has_regular_unit0:
        return (rack_uid, num - 1)
    return (0, num - 1)


def format_tray_now(tray_now, ams_units=None):
    """Format Bambu `tray_now` integer or label into canonical slot label using live unit topology."""
    if tray_now is None:
        return None
    if isinstance(tray_now, str):
        su = tray_now.strip().upper()
        if _SLOT_LABEL_RE.fullmatch(su):
            return su
    try:
        tn = int(tray_now)
    except (TypeError, ValueError):
        return None
    if tn == 254:
        return "EXT"
    if tn == 255 or tn < 0:
        return None
    has_regular_unit0, has_multi_4slot, rack_uid, rack_type = _ams_topology(ams_units)
    if tn in AMS_HT_UNIT_IDS:
        return format_ams_slot(tn, 0, ams_type=4)
    if tn >= 256:
        uid = tn >> 8
        tid = tn & 0xFF
        return format_ams_slot(uid, tid, has_regular_unit0=has_regular_unit0)
    if 0 <= tn < 16:
        if rack_uid is not None and not has_regular_unit0 and not has_multi_4slot:
            max_rack = RACK_SLOT_COUNTS.get(rack_type, 9)
            if tn < max_rack:
                return format_ams_slot(rack_uid, tn, ams_type=rack_type, has_regular_unit0=False)
        uid, tid = divmod(tn, 4)
        return format_ams_slot(uid, tid)
    return None


def normalize_bsgui_slot(slot):
    """Normalize UI/API slot names ('EXT' -> 'Ext', 'A1'..'D4', 'A1'..'A9', 'R1'..'R9', 'HT1'..'HT8') for gui/printjob.py."""
    s = str(slot or "").strip()
    su = s.upper()
    if su == "EXT":
        return "Ext"
    if _SLOT_LABEL_RE.fullmatch(su):
        return su
    raise ValueError("invalid printer mapping slot: %r" % slot)


def slot_to_gateway_index(slot, ams_units=None):
    """Map slot label ('A1'..'A4' -> 0..3, 'B1'..'D4' -> 4..15, standalone rack 'A5'..'A9' -> 4..8,
    coexisting rack 'R1'..'R9' -> (rack_uid << 8) | tid, 'HT1'..'HT8' -> 128..135, 'EXT' -> 254)
    for printer_gateway /api/v1/queue."""
    su = str(slot or "").strip().upper()
    if su == "EXT":
        return 254
    try:
        uid, tid = parse_ams_slot(su, ams_units=ams_units)
    except ValueError:
        return 254
    if uid == 254:
        return 254
    if uid in AMS_HT_UNIT_IDS:
        return uid
    if 0 <= uid <= 3:
        return uid * 4 + tid
    if uid in (AMS3H_UNIT_ID, AMS3P_UNIT_ID):
        has_regular_unit0, has_multi_4slot, _, _ = _ams_topology(ams_units)
        if su.startswith("R") or has_regular_unit0 or has_multi_4slot:
            return (uid << 8) | tid
        return tid
    return 254


def canonical_bambu_model(text):
    """Return canonical PRINTER_SPECS key if `text` is a recognized Bambu model label, else None."""
    if not text:
        return None
    s = str(text).strip()
    if any(ord(ch) > 127 for ch in s):
        return None
    key = normalize_printer_model(s)
    return key if key in PRINTER_SPECS else None


def norm_printer_label(text):
    """Normalize a printer display label for case/punctuation-insensitive equality checks."""
    return re.sub(r"[\W_]+", " ", str(text or "").strip().lower(), flags=re.UNICODE).strip()


def printer_names_match(expected_name, observed_name, expected_model=None, strict_custom=False):
    """True when `expected_name` is omitted, or `observed_name` is readable and matches `expected_name` / `expected_model`.

    Fails closed (returns False) whenever `expected_name` is non-empty and `observed_name` is None/empty/unreadable.
    When `strict_custom=True` and `expected_name` is a custom user-assigned name (not itself a canonical
    Bambu model label), requires exact normalized name equality so two same-model printers (e.g.
    "Workshop P3C" vs "Garage P3C") cannot falsely match a bare model label "P3C".
    """
    exp_raw = str(expected_name or "").strip()
    if not exp_raw:
        return True
    obs_raw = str(observed_name or "").strip()
    if not obs_raw:
        return False
    exp_norm = norm_printer_label(exp_raw)
    if not exp_norm:
        return obs_raw.lower() == exp_raw.lower()
    obs_norm = norm_printer_label(obs_raw)
    if not obs_norm:
        return False
    if exp_norm == obs_norm:
        return True

    exp_is_canonical = canonical_bambu_model(expected_name) is not None
    if strict_custom and not exp_is_canonical:
        return False

    exp_model = canonical_bambu_model(expected_model) or canonical_bambu_model(expected_name)
    obs_model = canonical_bambu_model(observed_name)

    if obs_model is not None:
        if exp_model is not None:
            return exp_model == obs_model
        return False

    return False


# ==================== CALIBRATION OPTIONS SSOT ====================
# Single declarative source of truth for every calibration option across all
# printer models. Adding a new calibration setting here automatically enables
# capability-gated defaults, validation, per-printer persistence, REST API
# exposure, and schema-driven UI rendering + summary formatting.

CALIBRATION_TRI_MODES = ("auto", "on", "off")

CALIBRATION_OPTION_SPECS = (
    {
        "key": "bed_leveling",
        "mode_key": "bed_leveling_mode",
        "cap_key": None,  # always supported on every printer
        "mode_cap_key": "bed_leveling_mode",
        "mode_cap_min": 2,
        "default_bool": True,
        "default_mode": "auto",
        "title": "Auto Bed Leveling",
        "mode_title": "Bed Leveling",
        "subtitle": "Mesh probe before print",
        "mode_subtitle": "Auto / On / Off",
        "short_label": "Bed",
        "solo_on_label": "Bed Level",
        "solo_auto_label": "Bed Auto",
        "in_summary": True,
    },
    {
        "key": "flow_calibration",
        "mode_key": "flow_calibration_mode",
        "cap_key": "flow_calibration",
        "mode_cap_key": "auto_flow_calibration",
        "mode_cap_min": 1,
        "default_bool": False,
        "default_mode": "auto",
        "title": "Flow Calibration",
        "mode_title": "Flow Dynamics",
        "subtitle": "Auto K-factor check",
        "mode_subtitle": "Auto K-factor",
        "short_label": "Flow",
        "solo_on_label": "Flow",
        "solo_auto_label": "Flow",
        "in_summary": True,
    },
    {
        "key": "nozzle_offset_calibration",
        "mode_key": "nozzle_offset_calibration_mode",
        "cap_key": "nozzle_offset_calibration",
        "mode_cap_key": "nozzle_offset_calibration",
        "mode_cap_min": 1,
        "default_bool": True,
        "default_mode": "auto",
        "title": "Nozzle Offset Calibration",
        "mode_title": "Nozzle Offset Calibration",
        "subtitle": "Align multi-nozzle / Swaptek toolheads",
        "mode_subtitle": "Auto / On / Off",
        "short_label": "Offset",
        "solo_on_label": "Offset",
        "solo_auto_label": "Offset Auto",
        "in_summary": True,
    },
    {
        "key": "first_layer_inspect",
        "cap_key": "first_layer_inspect",
        "default_bool": True,
        "title": "First Layer Inspection",
        "subtitle": "LiDAR scan after layer 1",
        "short_label": "LiDAR",
        "in_summary": True,
    },
    {
        "key": "high_tempbed_calibration",
        "cap_key": "high_tempbed_calibration",
        "default_bool": False,
        "title": "High-Temp Bed Calibration",
        "subtitle": "Thermal bed mesh for high-temp materials",
        "short_label": "Hi-Temp",
        "in_summary": True,
    },
    {
        "key": "multi_diameter_calibration",
        "cap_key": "multi_diameter_calibration",
        "default_bool": False,
        "title": "Multi-Diameter Calibration",
        "subtitle": "Calibrate mixed nozzle diameters",
        "short_label": "Multi-Ø",
        "in_summary": True,
    },
    {
        "key": "build_plate_marker_detect",
        "cap_key": "build_plate_marker_detect",
        "default_bool": True,
        "title": "Build Plate Detection",
        "subtitle": "Verify plate type before printing",
        "short_label": "Plate",
        "in_summary": False,
    },
    {
        "key": "motor_noise_cali",
        "cap_key": "motor_noise_cali",
        "default_bool": False,
        "title": "Motor Noise Cancellation",
        "subtitle": "Active stepper acoustic calibration",
        "short_label": "Noise",
        "in_summary": True,
    },
)


def _cap_supports_tri_mode(caps, spec):
    mode_key = spec.get("mode_key")
    mode_cap_key = spec.get("mode_cap_key")
    if not mode_key or not mode_cap_key:
        return False
    raw = caps.get(mode_cap_key)
    if isinstance(raw, bool):
        return raw and int(spec.get("mode_cap_min", 1)) <= 1
    if isinstance(raw, (int, float)):
        return raw >= spec.get("mode_cap_min", 1)
    return False


def _coerce_calib_bool(val):
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return None


def _coerce_calib_tri_mode(val):
    if isinstance(val, str):
        low = val.strip().lower()
        if low in CALIBRATION_TRI_MODES:
            return low
    return None


def supported_calibration_schema(caps=None):
    """Return ordered, JSON-serializable calibration option descriptors supported by `caps`."""
    c = caps if isinstance(caps, dict) else {}
    schema = []
    for spec in CALIBRATION_OPTION_SPECS:
        cap_key = spec.get("cap_key")
        if cap_key is not None and not bool(c.get(cap_key)):
            continue
        if _cap_supports_tri_mode(c, spec):
            schema.append({
                "key": spec["mode_key"],
                "bool_key": spec["key"],
                "kind": "tri_mode",
                "choices": list(CALIBRATION_TRI_MODES),
                "default": spec["default_mode"],
                "title": spec.get("mode_title") or spec["title"],
                "subtitle": spec.get("mode_subtitle") or spec["subtitle"],
                "short_label": spec["short_label"],
                "solo_on_label": spec.get("solo_on_label") or spec["short_label"],
                "solo_auto_label": spec.get("solo_auto_label") or ("%s Auto" % spec["short_label"]),
                "in_summary": bool(spec.get("in_summary", True)),
            })
        else:
            schema.append({
                "key": spec["key"],
                "bool_key": spec["key"],
                "kind": "bool",
                "default": bool(spec["default_bool"]),
                "title": spec["title"],
                "subtitle": spec["subtitle"],
                "short_label": spec["short_label"],
                "solo_on_label": spec.get("solo_on_label") or spec["short_label"],
                "in_summary": bool(spec.get("in_summary", True)),
            })
    return schema


def default_calibration_for_capabilities(caps=None):
    """Return capability-gated default calibration values (with synced bool/mode pairs)."""
    out = {}
    for item in supported_calibration_schema(caps):
        if item["kind"] == "tri_mode":
            mode = item["default"]
            out[item["key"]] = mode
            out[item["bool_key"]] = mode != "off"
        else:
            out[item["key"]] = bool(item["default"])
    return out


def extract_calibration_patch(raw, caps=None, *, base=None, strict=True):
    """Validate and extract only supported calibration updates from `raw` for `caps`.

    Unsupported keys are ignored (never clobbering or polluting other printers).
    When `strict=True`, invalid values for supported keys raise `ValueError`.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("calibration settings must be a JSON object")
        return {}

    eff_base = default_calibration_for_capabilities(caps)
    if isinstance(base, dict):
        for k, v in base.items():
            eff_base[k] = v

    updates = {}
    for item in supported_calibration_schema(caps):
        if item["kind"] == "tri_mode":
            mkey = item["key"]
            bkey = item["bool_key"]
            if mkey in raw:
                mode = _coerce_calib_tri_mode(raw[mkey])
                if mode is None:
                    if strict:
                        raise ValueError("%s must be one of %s" % (mkey, ", ".join(CALIBRATION_TRI_MODES)))
                    continue
                updates[mkey] = mode
                updates[bkey] = mode != "off"
            elif bkey in raw:
                bval = _coerce_calib_bool(raw[bkey])
                if bval is None:
                    if strict:
                        raise ValueError("%s must be a boolean" % bkey)
                    continue
                if not bval:
                    mode = "off"
                else:
                    prev_mode = _coerce_calib_tri_mode(eff_base.get(mkey))
                    mode = prev_mode if (prev_mode and prev_mode != "off") else item["default"]
                updates[mkey] = mode
                updates[bkey] = bool(bval)
        else:
            key = item["key"]
            if key in raw:
                bval = _coerce_calib_bool(raw[key])
                if bval is None:
                    if strict:
                        raise ValueError("%s must be a boolean" % key)
                    continue
                updates[key] = bval
    return updates


def normalize_calibration_for_capabilities(raw=None, caps=None, *, base=None):
    """Return a clean, capability-gated calibration dict overlaying `base` and `raw` onto defaults."""
    out = default_calibration_for_capabilities(caps)
    if isinstance(base, dict):
        out.update(extract_calibration_patch(base, caps, base=out, strict=False))
    if isinstance(raw, dict):
        out.update(extract_calibration_patch(raw, caps, base=out, strict=False))
    return out


def validate_calibration_for_print(raw=None, caps=None, printer_name="printer"):
    """Validate print-time calibration options strictly against printer capabilities and return normalized dict."""
    c = caps if isinstance(caps, dict) else {}
    if raw is not None and not isinstance(raw, dict):
        raise ValueError("calibration settings must be a JSON object")
    if isinstance(raw, dict):
        if not c.get("flow_calibration"):
            if "flow_calibration" in raw and raw.get("flow_calibration") is not None:
                if _coerce_calib_bool(raw.get("flow_calibration")) is not False:
                    raise ValueError("flow_calibration is not supported on %s" % printer_name)
            if "flow_calibration_mode" in raw and raw.get("flow_calibration_mode") is not None:
                if _coerce_calib_tri_mode(raw.get("flow_calibration_mode")) != "off":
                    raise ValueError("flow_calibration is not supported on %s" % printer_name)
        updates = extract_calibration_patch(raw, c, strict=True)
        out = default_calibration_for_capabilities(c)
        out.update(updates)
        return out
    return default_calibration_for_capabilities(c)


def calib_to_lan_payload(calib=None, *, bed_leveling=True):
    """Translate a normalized calibration dict into Bambu LAN MQTT `project_file` fields.

    Single source of truth shared by `cloud/lan_printer.py` and tests so LAN dispatches never
    silently hardcode `flow_cali: False` / `vibration_cali: False` / `layer_inspect: False`.
    """
    c = calib if isinstance(calib, dict) else {}

    def _mode_bool(mkey, bkey, default=False):
        if mkey and mkey in c and c.get(mkey) is not None:
            m = _coerce_calib_tri_mode(c.get(mkey))
            if m is not None:
                return m != "off"
        if bkey in c and c.get(bkey) is not None:
            b = _coerce_calib_bool(c.get(bkey))
            if b is not None:
                return b
        return bool(default)

    out = {
        "bed_leveling": _mode_bool("bed_leveling_mode", "bed_leveling", default=bed_leveling),
        "flow_cali": _mode_bool("flow_calibration_mode", "flow_calibration", default=False),
        "vibration_cali": _mode_bool(None, "motor_noise_cali", default=False),
        "layer_inspect": _mode_bool(None, "first_layer_inspect", default=False),
    }
    if "nozzle_offset_calibration_mode" in c or "nozzle_offset_calibration" in c:
        out["nozzle_offset_cali"] = _mode_bool(
            "nozzle_offset_calibration_mode", "nozzle_offset_calibration", default=False,
        )
    if "high_tempbed_calibration" in c:
        out["high_tempbed_cali"] = _mode_bool(None, "high_tempbed_calibration", default=False)
    if "multi_diameter_calibration" in c:
        out["multi_diameter_cali"] = _mode_bool(None, "multi_diameter_calibration", default=False)
    if "build_plate_marker_detect" in c:
        out["build_plate_marker_detect"] = _mode_bool(None, "build_plate_marker_detect", default=True)
    return out


def calib_to_studio_targets(calib=None, *, bed_leveling=True):
    """Map a normalized calibration dict into desired Send-dialog toggle states (`auto`/`on`/`off`).

    Preserves tri-mode `"auto"` whenever present so `bsgui` never clobbers Studio's `Auto`
    to `On`. Callers fall back `"auto"` -> `"on"` only when a printer's dialog renders a
    2-state `[On | Off]` control.
    """
    c = calib if isinstance(calib, dict) else {}
    targets = {}
    for spec in CALIBRATION_OPTION_SPECS:
        bkey = spec["key"]
        mkey = spec.get("mode_key")
        if mkey and mkey in c and c.get(mkey) is not None:
            mode = _coerce_calib_tri_mode(c.get(mkey))
            if mode is not None:
                targets[bkey] = mode
                continue
        if bkey in c and c.get(bkey) is not None:
            bval = _coerce_calib_bool(c.get(bkey))
            if bval is not None:
                targets[bkey] = "on" if bval else "off"
    if "bed_leveling" not in targets:
        targets["bed_leveling"] = "on" if bed_leveling else "off"
    return targets
