"""Per-printer calibration preference store persisted in ~/.bambuild/automation.json.

Every calibration option's name, type, valid values, default, and capability gate is
derived from `bambu_core.printer_specs.CALIBRATION_OPTION_SPECS` (SSOT). Each printer
keeps an isolated record under `automation.json["calibration"][printer_id]`, so
switching between printers with different capabilities can never clobber another
printer's saved or default calibration settings.
"""
import threading

from bambu_core import printer_specs
from workspace.auto_power import _load_automation_store, delete_automation_subkey, update_automation_store


class PrinterCalibrationStore:
    """Thread-safe per-printer calibration preferences backed by automation.json."""

    def __init__(self, printer_mgr, config_path=None):
        self._printer_mgr_ref = printer_mgr
        self.config_path = config_path
        self._lock = threading.RLock()
        self._overrides = {}
        self._load_all()

    @property
    def printer_mgr(self):
        ref = self._printer_mgr_ref
        return ref() if callable(ref) else ref

    def _load_all(self):
        store = _load_automation_store(self.config_path)
        cal_map = store.get("calibration") if isinstance(store.get("calibration"), dict) else {}
        with self._lock:
            for pid, raw in cal_map.items():
                if pid and isinstance(raw, dict):
                    self._overrides[str(pid)] = dict(raw)

    def _lookup_printer(self, printer_id):
        if not printer_id:
            return None
        pid = str(printer_id)
        pm = self.printer_mgr
        if pm is None:
            return None
        try:
            return pm.get(pid)
        except KeyError:
            return None

    @staticmethod
    def _capabilities_for_printer(pr):
        if not isinstance(pr, dict):
            return {}
        caps = pr.get("capabilities")
        if isinstance(caps, dict):
            return caps
        return printer_specs.printer_capabilities_for_model(pr.get("model"))

    def _effective_locked(self, pid, pr, caps):
        static_base = pr.get("calibration") if isinstance(pr, dict) and isinstance(pr.get("calibration"), dict) else None
        persisted = self._overrides.get(str(pid))
        return printer_specs.normalize_calibration_for_capabilities(
            persisted, caps, base=static_base,
        )

    def get_payload(self, printer_id, *, require_known=False):
        """Return `{"calib": {...}, "calib_schema": [...]}` for `printer_id`."""
        pr = self._lookup_printer(printer_id)
        if pr is None:
            if require_known:
                raise KeyError("Unknown printer: %s" % printer_id)
            caps = {}
            return {
                "calib": printer_specs.default_calibration_for_capabilities(caps),
                "calib_schema": printer_specs.supported_calibration_schema(caps),
            }
        pid = str(pr["id"])
        caps = self._capabilities_for_printer(pr)
        with self._lock:
            calib = self._effective_locked(pid, pr, caps)
        return {
            "calib": calib,
            "calib_schema": printer_specs.supported_calibration_schema(caps),
        }

    def get(self, printer_id, *, require_known=False):
        """Return effective capability-gated calibration dict for `printer_id`."""
        return self.get_payload(printer_id, require_known=require_known)["calib"]

    def configure(self, printer_id, patch, *, strict=True):
        """Validate, merge, and atomically persist calibration updates for `printer_id`."""
        pr = self._lookup_printer(printer_id)
        if pr is None:
            raise KeyError("Unknown printer: %s" % printer_id)
        pid = str(pr["id"])
        caps = self._capabilities_for_printer(pr)
        with self._lock:
            cur = self._effective_locked(pid, pr, caps)
            updates = printer_specs.extract_calibration_patch(
                patch, caps, base=cur, strict=strict,
            )
            if updates:
                stored = dict(self._overrides.get(pid) or {})
                stored.update(updates)
                # Keep persisted record clean: drop any keys not supported by this printer
                clean_stored = printer_specs.extract_calibration_patch(
                    stored, caps, base=cur, strict=False,
                )
                update_automation_store(
                    "calibration", dict(clean_stored),
                    path=self.config_path, subkey=pid,
                )
                self._overrides[pid] = clean_stored
            calib = self._effective_locked(pid, pr, caps)
        return {
            "calib": calib,
            "calib_schema": printer_specs.supported_calibration_schema(caps),
        }

    def prepare_for_print(self, printer_id, raw_calib=None):
        """Validate print-time calibration strictly and return effective calib without persisting to disk."""
        pr = self._lookup_printer(printer_id)
        if pr is None:
            raise KeyError("Unknown printer: %s" % printer_id)
        pid = str(pr["id"])
        caps = self._capabilities_for_printer(pr)
        printer_specs.validate_calibration_for_print(
            raw_calib, caps, printer_name=pr.get("name") or pid,
        )
        with self._lock:
            eff = self._effective_locked(pid, pr, caps)
            if isinstance(raw_calib, dict) and raw_calib:
                updates = printer_specs.extract_calibration_patch(
                    raw_calib, caps, base=eff, strict=True,
                )
                eff.update(updates)
        return eff

    def resolve_and_persist_for_print(self, printer_id, raw_calib=None):
        """Validate print-time calibration options, persist any provided overrides, and return effective calib."""
        eff = self.prepare_for_print(printer_id, raw_calib)
        if isinstance(raw_calib, dict) and raw_calib:
            return self.configure(printer_id, raw_calib, strict=True)["calib"]
        return eff

    def remove_printer_state(self, printer_id):
        """Drop in-memory and persisted calibration overrides for a deleted printer."""
        pid = str(printer_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._overrides.pop(pid, None)
        delete_automation_subkey("calibration", pid, path=self.config_path)
