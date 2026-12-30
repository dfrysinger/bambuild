#!/usr/bin/env python3
"""Scalable 5-Tier Slicer Settings & Printer Delivery Verification CLI.

Usage examples:
  # Fast headless verification (Tiers 1 + 2 + 3) across all installed slicers:
  PYTHONPATH=. python scripts/verify_slicer_matrix.py --engine all --tier 1,2,3

  # Include Tier 4 visual WebGL contact sheet + Tier 5 ephemeral virtual printer E2E:
  PYTHONPATH=. python scripts/verify_slicer_matrix.py --engine all --tier 1,2,3,4,5

  # Target a single feature or setting prefix in ~2 seconds:
  PYTHONPATH=. python scripts/verify_slicer_matrix.py --engine orca_slicer --tier 2,3 --filter zaa_

  # Hardware dry-run (verifies Bambu Studio / Bambu Connect OCR without printing):
  PYTHONPATH=. python scripts/verify_slicer_matrix.py --engine all --tier 5 --printer p1s-default

  # Hardware live E2E (explicit opt-in; cancels immediately before extrusion + cools to 0C):
  PYTHONPATH=. python scripts/verify_slicer_matrix.py --engine orca_slicer --tier 5 --printer p1s-default --hardware-live
"""
import argparse
import json
import os
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from bambu_core import slicer_engines  # noqa: E402
from scripts.slicer_verify import fixtures, tiers  # noqa: E402


def _parse_tiers(raw):
    out = set()
    for part in str(raw or "1,2,3").split(","):
        p = part.strip()
        if p.isdigit():
            out.add(int(p))
    return sorted(out)


def _write_markdown_summary(report, out_path):
    lines = [
        "# BamBuild Slicer Verification Report",
        "",
        "- Generated: `%s`" % report["generated_at"],
        "- Printer Model: `%s`" % report["printer_model"],
        "- Tiers: `%s`" % ",".join(str(t) for t in report["tiers"]),
        "- Overall: **%s**" % ("PASS" if report["ok"] else "FAIL"),
        "",
    ]
    for eid, er in report["engines"].items():
        lines.append("## Engine: `%s` (%s %s)" % (eid, er["engine_name"], er.get("engine_version") or ""))
        lines.append("")
        t1 = er.get("tier1")
        if t1:
            lines.append("- **Tier 1 (Plumbing):** %s — %d/%d passed, %d coerced, %d failed, %d skipped (scope cascade: %s)" % (
                "PASS" if t1["ok"] else "FAIL",
                t1.get("passed", 0), t1.get("tested", 0), t1.get("coerced_or_clamped", 0),
                t1.get("failed", 0), t1.get("skipped", 0),
                "PASS" if (t1.get("scope_cascade") or {}).get("ok") else "FAIL",
            ))
            if t1.get("unknown_features"):
                lines.append("  - Unmapped `; FEATURE:` labels: `%s`" % json.dumps(t1["unknown_features"]))
            for f in (t1.get("failures") or [])[:10]:
                lines.append("  - FAIL `%s`: %s" % (f.get("key"), f.get("error")))
        t2 = er.get("tier2")
        if t2:
            lines.append("- **Tier 2 (G-code Effects):** %s — %d/%d passed, %d failed, %d unsupported" % (
                "PASS" if t2["ok"] else "FAIL", t2.get("passed", 0), t2.get("tested", 0), t2.get("failed", 0), t2.get("skipped", 0),
            ))
            if t2.get("unknown_features"):
                lines.append("  - Unmapped `; FEATURE:` labels: `%s`" % json.dumps(t2["unknown_features"]))
            for r in (t2.get("results") or []):
                if not r["ok"]:
                    lines.append("  - FAIL `%s` (`%s`): %s" % (r["id"], r["key"], r.get("detail")))
        t3 = er.get("tier3")
        if t3:
            lines.append("- **Tier 3 (Parser & 3D Buffer Fidelity):** %s — %d/%d passed, %d failed" % (
                "PASS" if t3["ok"] else "FAIL", t3.get("passed", 0), t3.get("tested", 0), t3.get("failed", 0),
            ))
            for r in (t3.get("results") or []):
                if not r["ok"]:
                    lines.append("  - FAIL `%s`: %s" % (r["id"], ", ".join(r.get("errors") or [])))
        t4 = er.get("tier4")
        if t4:
            lines.append("- **Tier 4 (Visual WebGL Archetypes):** %s — %d/%d passed (%s)" % (
                "PASS" if t4["ok"] else "FAIL", t4.get("passed", 0), t4.get("tested", 0), t4.get("gallery_html") or t4.get("error") or "",
            ))
        t5 = er.get("tier5")
        if t5:
            lines.append("- **Tier 5 (Printer Delivery E2E):** %s — mode=`%s` path=`%s` accepted=`%s` final=`%s`" % (
                "PASS" if t5["ok"] else "FAIL", t5.get("mode"), t5.get("expected_path") or "lan_ftps_mqtt",
                t5.get("accepted"), t5.get("final_state") or t5.get("error") or "",
            ))
        lines.append("")
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--engine", default="all", help="Engine ID (`bambu_studio`, `orca_slicer`, custom fork ID, or `all`)")
    ap.add_argument("--tier", default="1,2,3", help="Comma-separated tiers to run (1,2,3,4,5)")
    ap.add_argument("--printer-model", default="P1S", help="Target Bambu printer model for slicing (default: P1S)")
    ap.add_argument("--printer", default=None, help="Printer ID for Tier 5 E2E (omit for ephemeral virtual LAN printer)")
    ap.add_argument("--hardware-live", action="store_true", help="Tier 5 opt-in: send live to physical printer and cancel before extrusion")
    ap.add_argument("--allow-power-on", action="store_true", help="Tier 5 opt-in: power on offline smart plug before testing")
    ap.add_argument("--restore-power", action="store_true", help="Tier 5 opt-in: turn smart plug back off if this test powered it on")
    ap.add_argument("--filter", default=None, help="Substring filter for setting keys / contract IDs")
    ap.add_argument("--batch-size", type=int, default=24, help="Settings per Tier 1 batch (default: 24)")
    ap.add_argument("--workers", type=int, default=3, help="Parallel slice worker threads (default: 3)")
    ap.add_argument("--no-cache", action="store_true", help="Ignore content-addressed slice cache")
    ap.add_argument("--out", default=None, help="Output directory for report.json / report.md / visual gallery")
    a = ap.parse_args()

    want_tiers = _parse_tiers(a.tier)
    avail = slicer_engines.list_slicer_engines(include_unavailable=False)
    if a.engine == "all":
        engines = avail
    else:
        engines = [slicer_engines.get_slicer_engine(a.engine)]

    out_dir = os.path.abspath(a.out or os.path.join(os.path.expanduser("~"), ".cache", "bambuild", "verify-reports", "latest"))
    os.makedirs(out_dir, exist_ok=True)
    fix_map = fixtures.ensure_fixtures()

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "printer_model": a.printer_model,
        "tiers": want_tiers,
        "ok": True,
        "engines": {},
    }

    for eng in engines:
        eid = eng["id"]
        er = {
            "engine_id": eid,
            "engine_name": eng.get("name") or eid,
            "engine_version": eng.get("version"),
            "family": eng.get("family"),
            "ok": True,
        }
        if 1 in want_tiers:
            t1 = tiers.run_tier1_plumbing(
                eng, fix_map,
                printer_model=a.printer_model,
                batch_size=a.batch_size,
                key_filter=a.filter,
                use_cache=not a.no_cache,
                max_workers=a.workers,
            )
            er["tier1"] = t1
            er["ok"] = er["ok"] and bool(t1["ok"])

        t2 = None
        if any(t in want_tiers for t in (2, 3, 4)):
            t2 = tiers.run_tier2_gcode_effects(
                eng, fix_map,
                printer_model=a.printer_model,
                key_filter=a.filter,
                use_cache=not a.no_cache,
                max_workers=a.workers,
            )
            if 2 in want_tiers:
                er["tier2"] = t2
                er["ok"] = er["ok"] and bool(t2["ok"])

        if 3 in want_tiers and t2 is not None:
            t3 = tiers.run_tier3_buffer_fidelity(t2, repo_root=REPO_ROOT)
            er["tier3"] = t3
            er["ok"] = er["ok"] and bool(t3["ok"])

        if 4 in want_tiers and t2 is not None:
            t4 = tiers.run_tier4_visual_archetypes(t2, out_dir, engine_id=eid, repo_root=REPO_ROOT)
            er["tier4"] = t4
            er["ok"] = er["ok"] and bool(t4["ok"])

        if 5 in want_tiers:
            # Slice a clean cube artifact for Tier 5 delivery verification
            sl = tiers.slice_cached(
                fix_map["cube_20mm"], eng,
                printer_model=a.printer_model,
                use_cache=not a.no_cache,
            )
            if not sl["ok"]:
                t5 = {"tier": 5, "ok": False, "error": "Tier 5 cube slice failed: %s" % sl.get("error")}
            else:
                t5 = tiers.run_tier5_printer_delivery(
                    eng,
                    sl["path"],
                    printer_id=a.printer,
                    printer_model=a.printer_model,
                    hardware_live=a.hardware_live,
                    allow_power_on=a.allow_power_on,
                    restore_power=a.restore_power,
                )
            er["tier5"] = t5
            er["ok"] = er["ok"] and bool(t5["ok"])

        report["engines"][eid] = er
        report["ok"] = report["ok"] and er["ok"]

    json_path = os.path.join(out_dir, "report.json")
    md_path = os.path.join(out_dir, "report.md")
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, default=str)
    _write_markdown_summary(report, md_path)

    print(json.dumps({
        "ok": report["ok"],
        "report_json": json_path,
        "report_md": md_path,
        "summary": {
            eid: {
                k: ({sk: sv for sk, sv in v.items() if sk in ("ok", "tested", "passed", "failed", "skipped", "coerced_or_clamped", "mode", "accepted", "unknown_features", "error")})
                for k, v in er.items()
                if k.startswith("tier")
            }
            for eid, er in report["engines"].items()
        },
    }, indent=2))
    sys.exit(0 if report["ok"] else 1)


if __name__ == "__main__":
    main()
