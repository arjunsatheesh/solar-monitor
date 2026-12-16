#!/usr/bin/env python3
"""
Validation suite for the solar monitoring stack (exporter + dashboard).

Run on the server (or anywhere that can reach it):
    python3 validate_solar_dashboard.py \
        --exporter http://192.168.0.186:9877 \
        --dashboard http://192.168.0.186:8002/ \
        [--html ~/docker/envoy-dashboard/html/index.html] \
        [--energylog ~/docker/envoy-exporter/energylog.json]  (optional, if readable)

Exit code 0 = no failures (warnings allowed), 1 = at least one failure.

NOTE: JSON field names are taken from the handoff summary. Where a field is
not found the check reports SKIP rather than failing, so you can adjust the
PATHS table below to the real keys in /json, /history, /energyday.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field

# ---- Known system facts (from handoff) -------------------------------------
PANEL_COUNT = 10
PANEL_RATED_W = 480          # IQ8P nameplate per panel
PANEL_PEAK_MAX_W = 490       # reported peaks above this are suspicious
AC_CAP_W = 4800              # 10 x 480 W
SLOT_SECONDS = 300           # 5-minute curve slots
GAP_LIMIT_S = 150            # bak27 ignores gaps longer than this
BALANCE_TOL_W = 150          # tolerance for solar + import - export = house
NIGHT_NOISE_W = 5            # 1 W at night is meter noise
METER_VS_ENVOY_TOL = 0.05    # 5 % tolerance for daily totals

# Candidate key paths; first hit wins. Adjust to the real JSON.
PATHS = {
    "solar_w":      ["solar_w", "solar.now_w", "flow.solar_w"],
    "house_w":      ["house_w", "house.now_w", "flow.house_w"],
    "import_w":     ["import_w", "grid.import_w", "flow.import_w"],
    "export_w":     ["export_w", "grid.export_w", "flow.export_w"],
    "today_kwh":    ["today_kwh", "today.kwh", "totals.today_kwh"],
    "seven_day_kwh": ["seven_day_kwh", "totals.seven_day_kwh", "last7_kwh"],
    "lifetime_kwh": ["lifetime_kwh", "totals.lifetime_kwh"],
    "meter_today_kwh": ["meter_today_kwh", "meter.today_kwh"],
    "panels":       ["panels"],
    "curve":        ["curve"],
}


# ---- Helpers ----------------------------------------------------------------
@dataclass
class Report:
    passes: int = 0
    warns: list = field(default_factory=list)
    fails: list = field(default_factory=list)
    skips: list = field(default_factory=list)

    def ok(self, _msg):
        self.passes += 1

    def warn(self, msg):
        self.warns.append(msg)

    def fail(self, msg):
        self.fails.append(msg)

    def skip(self, msg):
        self.skips.append(msg)


def fetch(url: str, timeout: float = 10.0):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        body = r.read().decode("utf-8", errors="replace")
        ctype = r.headers.get("Content-Type", "")
        return body, ctype


def fetch_json(url: str):
    body, _ = fetch(url)
    return json.loads(body)


def dig(obj, dotted: str):
    cur = obj
    for part in dotted.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def first(obj, key: str):
    for p in PATHS.get(key, [key]):
        v = dig(obj, p)
        if v is not None:
            return v
    return None


def is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


# ---- Exporter checks --------------------------------------------------------
def check_live(d: dict, r: Report):
    """Checks on /json (the 'Right now' and totals payload)."""
    solar = first(d, "solar_w")
    house = first(d, "house_w")
    imp = first(d, "import_w")
    exp = first(d, "export_w")

    for name, v in [("solar", solar), ("house", house), ("import", imp), ("export", exp)]:
        if v is None:
            r.skip(f"live: '{name}' not found in /json")
        elif not is_num(v):
            r.fail(f"live: '{name}' is not numeric: {v!r}")
        elif v < -NIGHT_NOISE_W:
            r.fail(f"live: '{name}' is negative ({v} W)")
        else:
            r.ok(f"live: '{name}' numeric and non-negative")

    # Power sanity: solar cannot exceed AC cap by more than rounding
    if is_num(solar):
        if solar > AC_CAP_W * 1.02:
            r.fail(f"live: solar {solar} W exceeds AC cap {AC_CAP_W} W")
        else:
            r.ok("live: solar within AC cap")

    # Balance: solar + import - export ~= house
    if all(is_num(x) for x in (solar, house, imp, exp)):
        implied_house = solar + imp - exp
        diff = implied_house - house
        if abs(diff) > BALANCE_TOL_W:
            r.fail(
                f"live: meters do not balance: solar+import-export={implied_house:.0f} W "
                f"vs house={house:.0f} W (diff {diff:+.0f} W)"
            )
        else:
            r.ok("live: meters balance within tolerance")

    # Night noise: at night solar should be ~0
    if is_num(solar) and 0 < solar < 20 and is_num(house):
        r.warn(f"live: small solar reading {solar} W (noise or dusk?)")

    # Totals must be non-negative and 7-day >= today (when both present)
    today = first(d, "today_kwh")
    seven = first(d, "seven_day_kwh")
    life = first(d, "lifetime_kwh")
    for name, v in [("today", today), ("7-day", seven), ("lifetime", life)]:
        if v is None:
            r.skip(f"totals: '{name}' not found")
        elif not is_num(v):
            r.fail(f"totals: '{name}' not numeric: {v!r}")
        elif v < 0:
            r.fail(f"totals: '{name}' negative ({v})")
        else:
            r.ok(f"totals: '{name}' numeric and non-negative")

    if all(is_num(x) for x in (today, seven)) and seven + 1e-6 < today:
        r.fail(f"totals: 7-day ({seven}) is less than today ({today})")
    elif all(is_num(x) for x in (today, seven)):
        r.ok("totals: 7-day >= today")

    # Envoy zero-glitch signature from 14 Dec: today=0 and lifetime=0 together
    if today == 0 and life == 0:
        r.fail("totals: today and lifetime both 0 (Envoy glitch signature)")
    if today == 0 and is_num(solar) and solar > 500:
        r.fail("totals: today=0 while solar is producing >500 W (Envoy counter stale)")


def check_panels(d: dict, r: Report):
    panels = first(d, "panels")
    if not isinstance(panels, list) or not panels:
        r.skip("panels: list not found in /json")
        return
    if len(panels) != PANEL_COUNT:
        r.fail(f"panels: expected {PANEL_COUNT}, got {len(panels)}")
    else:
        r.ok(f"panels: count is {PANEL_COUNT}")

    for p in panels:
        pid = p.get("serial") or p.get("id") or "?"
        peak = p.get("peak_w")
        cur = p.get("power_w", p.get("watts"))
        if is_num(peak):
            if peak > PANEL_PEAK_MAX_W:
                r.fail(f"panel {pid}: peak {peak} W above {PANEL_PEAK_MAX_W} W")
            if is_num(cur) and cur > peak + 1:
                r.fail(f"panel {pid}: current {cur} W above recorded peak {peak} W")
        if is_num(cur) and cur > PANEL_RATED_W * 1.05:
            r.warn(f"panel {pid}: current {cur} W above rated {PANEL_RATED_W} W")
        status = str(p.get("status", "")).lower()
        if status and status not in ("normal", "producing", "online", "ok", "idle", "night"):
            r.warn(f"panel {pid}: unusual status '{status}'")
    r.ok("panels: per-panel peak and rating checks ran")


def check_curve(d: dict, r: Report):
    """Checks the 5-minute curve in /energyday or energylog."""
    curve = first(d, "curve")
    if not isinstance(curve, dict):
        r.skip("curve: not found")
        return
    slots = sorted(int(k) for k in curve.keys() if str(k).lstrip("-").isdigit())
    if not slots:
        r.skip("curve: no numeric slots")
        return

    # Slot indices: 0..287 for a day, 5-min each
    if slots[0] < 0 or slots[-1] > 287:
        r.fail(f"curve: slot index out of range 0..287: {slots[0]}..{slots[-1]}")
    else:
        r.ok("curve: slot indices within 0..287")

    bad_neg = 0
    for s in slots:
        row = curve[str(s)]
        for key in ("imp", "exp", "sol", "house"):
            v = row.get(key) if isinstance(row, dict) else None
            if v is None:
                continue
            if not is_num(v):
                r.fail(f"curve slot {s}: '{key}' not numeric")
            elif v < -NIGHT_NOISE_W:
                bad_neg += 1
    if bad_neg:
        r.fail(f"curve: {bad_neg} negative values across slots")
    else:
        r.ok("curve: no negative slot values")

    # Units: slot values should be watts or Wh; flag if an obviously huge value
    # appears (curve units were uncertain on 12 Dec).
    big = [s for s in slots if isinstance(curve[str(s)], dict)
           and any(is_num(curve[str(s)].get(k)) and curve[str(s)].get(k) > 50000
                   for k in ("imp", "exp", "sol", "house"))]
    if big:
        r.warn(f"curve: values > 50 kW in slots {big[:5]} (check W vs Wh units)")

    # Consistency: a slot with sol > 0 at night (before 05:00 or after 19:00 IST)
    # Slot s covers (s*5) minutes of server local (UTC). Server is UTC, so
    # IST = UTC + 5:30. Night in IST ~ 19:00 to 05:00.
    night_slots_utc = [s for s in slots
                       if not (int(0) <= ((s * 5 + 330) % 1440) // 60 < 19 and
                               ((s * 5 + 330) % 1440) // 60 >= 5)]
    night_sol = [s for s in night_slots_utc
                 if isinstance(curve[str(s)], dict)
                 and is_num(curve[str(s)].get("sol")) and curve[str(s)]["sol"] > NIGHT_NOISE_W * 10]
    if night_sol:
        r.fail(f"curve: solar > {NIGHT_NOISE_W*10} W at night in slots {night_sol[:5]}")
    else:
        r.ok("curve: no solar output at night (IST)")

    # Balance per slot where all four values exist
    unbalanced = []
    for s in slots:
        row = curve[str(s)]
        if not isinstance(row, dict):
            continue
        vals = [row.get(k) for k in ("imp", "exp", "sol", "house")]
        if all(is_num(v) for v in vals):
            imp, exp, sol, house = vals
            if abs((sol + imp - exp) - house) > BALANCE_TOL_W:
                unbalanced.append(s)
    if unbalanced:
        r.warn(f"curve: {len(unbalanced)} slots do not balance (first {unbalanced[:5]})")
    else:
        r.ok("curve: all populated slots balance within tolerance")


def check_totals_vs_meter(d: dict, r: Report):
    envoy = first(d, "today_kwh")
    meter = first(d, "meter_today_kwh")
    if not is_num(envoy) or not is_num(meter):
        r.skip("totals vs meter: meter_today_kwh not exposed")
        return
    if envoy == 0 and meter > 0.5:
        r.fail(f"totals vs meter: Envoy says 0 kWh, meter says {meter:.2f} kWh")
        return
    if envoy > 0:
        rel = abs(meter - envoy) / envoy
        if rel > METER_VS_ENVOY_TOL:
            r.warn(f"totals vs meter: differ by {rel*100:.1f}% (envoy {envoy}, meter {meter})")
        else:
            r.ok("totals vs meter: within 5 %")


def check_monotone_lifetime(d: dict, prev_life: float | None, r: Report):
    life = first(d, "lifetime_kwh")
    if prev_life is None or not is_num(life):
        r.skip("lifetime monotonicity: no previous sample")
        return
    if life < prev_life - 0.01:
        r.fail(f"lifetime dropped from {prev_life} to {life} kWh (bak29 should prevent)")
    else:
        r.ok("lifetime: non-decreasing since last sample")


def check_history(h, r: Report):
    if not isinstance(h, (list, dict)):
        r.skip("history: not parseable")
        return
    days = h if isinstance(h, list) else h.get("days", [])
    if not days:
        r.skip("history: no days")
        return
    prev_date = None
    for row in days:
        if not isinstance(row, dict):
            continue
        date = row.get("date")
        for key in ("sol_kwh", "imp_kwh", "exp_kwh", "house_kwh", "production_kwh"):
            v = row.get(key)
            if v is not None and (not is_num(v) or v < 0):
                r.fail(f"history {date}: '{key}' invalid ({v})")
        if prev_date and date and date <= prev_date:
            r.fail(f"history: dates not strictly increasing near {date}")
        prev_date = date or prev_date
    r.ok("history: values numeric, non-negative, dates ordered")


# ---- Dashboard HTML checks --------------------------------------------------
REQUIRED_STRINGS = [
    "Grid Net Use",
    "Meters balance",
    "Net", "Import", "Export", "House",
    "Day", "Week", "Month", "Year",
    "Right now", "Today", "Last 7 days", "Lifetime",
]

BAD_STRINGS = ["NaN", "undefined", "null", "Infinity", "[object Object]"]


def check_html_static(html: str, r: Report):
    for s in REQUIRED_STRINGS:
        if s not in html:
            r.warn(f"html: label '{s}' not found in page")
        else:
            r.ok(f"html: label '{s}' present")

    # Leftover placeholders in rendered JS strings
    for s in BAD_STRINGS:
        if re.search(r"[\"'>]\s*" + re.escape(s) + r"\s*[\"'<]", html):
            r.warn(f"html: literal '{s}' appears in a string/markup")

    # Anchor functions used in onclick/addEventListener must be defined
    called = set(re.findall(r"onclick=\"(\w+)\(", html))
    defined = set(re.findall(r"function\s+(\w+)\s*\(", html))
    defined |= set(re.findall(r"(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?\(", html))
    missing = sorted(c for c in called if c not in defined)
    if missing:
        r.fail(f"html: onclick handlers with no function definition: {missing}")
    else:
        r.ok("html: all onclick handlers are defined")

    # Colour rules: Import red, Export green (bak22)
    if re.search(r"import[^;]{0,80}(red|#d|#e|#f)", html, re.I):
        r.ok("html: import colour set (red family, heuristic)")
    else:
        r.warn("html: could not confirm Import = red (bak22 unconfirmed)")
    if re.search(r"export[^;]{0,80}(green|#0|#1|#2|#3)", html, re.I):
        r.ok("html: export colour set (green family, heuristic)")
    else:
        r.warn("html: could not confirm Export = green (bak22 unconfirmed)")


def check_html_rendered(url: str, r: Report):
    """Optional: load the page in headless Chromium and look for errors/NaN text."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        r.skip("rendered: playwright not installed; skipping browser checks")
        return
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        console_errors = []
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: console_errors.append(str(e)))
        page.goto(url, wait_until="networkidle", timeout=20000)
        text = page.inner_text("body")
        browser.close()
    if console_errors:
        r.fail(f"rendered: console errors: {console_errors[:3]}")
    else:
        r.ok("rendered: no console errors")
    for s in BAD_STRINGS:
        if s in text:
            r.fail(f"rendered: page text contains '{s}'")
    if "NaN" not in text and "undefined" not in text:
        r.ok("rendered: no NaN/undefined in visible text")


# ---- Driver -----------------------------------------------------------------
def print_report(r: Report):
    print(f"\nPASS: {r.passes}   WARN: {len(r.warns)}   FAIL: {len(r.fails)}   SKIP: {len(r.skips)}")
    for m in r.fails:
        print(f"  FAIL  {m}")
    for m in r.warns:
        print(f"  WARN  {m}")
    for m in r.skips:
        print(f"  SKIP  {m}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exporter", default="http://localhost:9877")
    ap.add_argument("--dashboard", default="http://localhost:8002/")
    ap.add_argument("--html", help="path to index.html for static checks")
    ap.add_argument("--prev-lifetime", type=float, help="lifetime kWh from the previous run")
    ap.add_argument("--rendered", action="store_true", help="run headless browser checks")
    args = ap.parse_args()

    r = Report()

    # Exporter
    try:
        live = fetch_json(args.exporter.rstrip("/") + "/json")
        check_live(live, r)
        check_panels(live, r)
        check_totals_vs_meter(live, r)
        check_monotone_lifetime(live, args.prev_lifetime, r)
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        r.fail(f"exporter /json unreachable or invalid: {e}")

    try:
        energyday = fetch_json(args.exporter.rstrip("/") + "/energyday")
        check_curve(energyday, r)
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        r.skip(f"exporter /energyday: {e}")

    try:
        history = fetch_json(args.exporter.rstrip("/") + "/history")
        check_history(history, r)
    except (urllib.error.URLError, json.JSONDecodeError) as e:
        r.skip(f"exporter /history: {e}")

    # Dashboard
    if args.html:
        with open(args.html, encoding="utf-8") as f:
            check_html_static(f.read(), r)
    else:
        try:
            html, _ = fetch(args.dashboard)
            check_html_static(html, r)
        except urllib.error.URLError as e:
            r.fail(f"dashboard unreachable: {e}")

    if args.rendered:
        check_html_rendered(args.dashboard, r)

    print_report(r)
    sys.exit(1 if r.fails else 0)


if __name__ == "__main__":
    main()