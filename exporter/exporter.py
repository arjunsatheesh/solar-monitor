import os, json, time, threading, statistics
from datetime import datetime, timedelta, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
import requests, urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ENVOY = os.environ["ENVOY_URL"]
TOKEN = os.environ["ENVOY_TOKEN"]
INTERVAL = int(os.environ.get("POLL_INTERVAL", 30))
PORT = int(os.environ.get("PORT", 9877))
CAP_W = int(os.environ.get("CAP_W", 480))              # inverter AC limit
NEAR_CAP_W = float(os.environ.get("NEAR_CAP_W", 479))  # "at cap" threshold

NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")          # empty = alerts off
DAY_START = int(os.environ.get("DAY_START", 9))        # IST hour, daylight checks start
DAY_END = int(os.environ.get("DAY_END", 15))           # IST hour, daylight checks end
ZERO_W = float(os.environ.get("ZERO_W", 50))           # output below this counts as zero
ZERO_MINUTES = int(os.environ.get("ZERO_MINUTES", 15))
FAIL_POLLS = int(os.environ.get("FAIL_POLLS", 5))      # failed polls in a row before alerting

HIST = "/app/history.json"
PEAKS = "/app/peaks.json"
CAP_FILE = "/app/capstats.json"
DAILY = "/app/daily.json"
ARRAYS_FILE = "/app/arrays.json"
HEALTH_THRESHOLD = 0.15   # flag a panel more than 15% below the median
MIN_SYSTEM_W = 500        # only judge panels when the system is producing
STALE_SECONDS = int(os.environ.get("STALE_MIN", 30)) * 60   # no report for this long = offline
REPORT_MINUTES = 5        # inverters report about every 5 minutes
IST = timezone(timedelta(hours=5, minutes=30))

latest = {"fetched_at": 0, "tilesSumW": 0,
          "wattsNow": 0, "wattHoursToday": 0,
          "wattHoursSevenDays": 0, "wattHoursLifetime": 0,
          "capW": CAP_W, "nearCapW": NEAR_CAP_W,
          "inverters": [], "arrays": {}, "ok": 0}
lock = threading.Lock()

# Only the poll thread touches alert_state, so it needs no lock.
alert_state = {"panel": {}, "zero_since": None, "zero_alerted": False,
               "fails": 0, "env_down": False, "low_count": {}, "low_flag": {}}

def fetch(path):
    r = requests.get(f"{ENVOY}{path}",
                     headers={"Authorization": f"Bearer {TOKEN}"},
                     verify=False, timeout=10)
    r.raise_for_status()
    return r.json()

def fmt_ist(ts):
    if not ts:
        return "never"
    return datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M")

def is_daylight(ts):
    return DAY_START <= datetime.fromtimestamp(ts, IST).hour < DAY_END

def notify(title, message, priority="default", tags="bell"):
    # Title must be plain ASCII (HTTP headers). Message can be any text.
    print(f"ALERT {title}: {message}", flush=True)
    if not NTFY_TOPIC:
        return
    try:
        requests.post(f"{NTFY_SERVER}/{NTFY_TOPIC}",
                      data=message.encode("utf-8"),
                      headers={"Title": title, "Priority": priority, "Tags": tags},
                      timeout=5)
    except Exception as e:
        print("ntfy send failed:", e, flush=True)

def check_alerts(panels, prod_w, now):
    # Panel offline / back online. "idle" means the system is not producing,
    # so those panels are skipped and no night-time alerts fire.
    for p in panels:
        s = p["serial"]
        if p["status"] == "idle":
            continue
        now_offline = p["status"] == "offline"
        was_offline = alert_state["panel"].get(s)
        label = f"{s} ({p['array'] or 'no array'})"
        if was_offline is not None and was_offline != now_offline:
            if now_offline:
                notify("Panel offline",
                       f"{label} has not reported for {STALE_SECONDS // 60}+ min. "
                       f"Last seen {fmt_ist(p['lastReport'])} IST.",
                       "high", "warning")
            else:
                notify("Panel back online",
                       f"{label} is reporting again at {p['watts']} W.",
                       "default", "white_check_mark")
        alert_state["panel"][s] = now_offline

    # Zero output during daylight only.
    low = prod_w < ZERO_W
    if low and is_daylight(now):
        if alert_state["zero_since"] is None:
            alert_state["zero_since"] = now
        if (not alert_state["zero_alerted"]
                and now - alert_state["zero_since"] >= ZERO_MINUTES * 60):
            notify("Zero output",
                   f"System output has been under {ZERO_W:.0f} W for "
                   f"{ZERO_MINUTES}+ min during daylight.",
                   "high", "warning")
            alert_state["zero_alerted"] = True
    else:
        if alert_state["zero_alerted"] and not low:
            notify("Output resumed",
                   f"System output is back at {prod_w:.0f} W.",
                   "default", "white_check_mark")
        alert_state["zero_since"] = None
        alert_state["zero_alerted"] = False

def load_arrays():
    # arrays.json maps array names to lists of serials, e.g.
    # {"Array 1": ["SERIAL", ...], "Array 2": [...]}
    try:
        with open(ARRAYS_FILE) as f:
            groups = json.load(f)
    except Exception:
        return {}
    return {s: name for name, serials in groups.items() for s in serials}

def load_peaks():
    try:
        with open(PEAKS) as f:
            return json.load(f)
    except Exception:
        return {}

def update_peaks(inv, peaks):
    # Track each panel's peak value and the time of its most recent
    # report at that value. Updates when a new peak is set, and again
    # each time the panel reports at its peak.
    changed = False
    for i in inv:
        s = i.get("serialNumber", "")
        w = i.get("lastReportWatts", 0)
        mx = max(i.get("maxReportWatts", 0), i.get("lastReportWatts", 0))
        ts = i.get("lastReportDate", 0)
        known = peaks.get(s, {"w": 0, "at": None})
        if mx > known["w"]:
            peaks[s] = {"w": mx, "at": ts if w >= mx else None}
            changed = True
        elif mx == known["w"] and w >= mx and ts != known["at"]:
            peaks[s] = {"w": mx, "at": ts}
            changed = True
    if changed:
        with open(PEAKS, "w") as f:
            json.dump(peaks, f)
    return peaks

def load_cap():
    try:
        with open(CAP_FILE) as f:
            return json.load(f)
    except Exception:
        return {"date": "", "panels": {}}

def update_cap(inv, cap):
    # Count minutes at or near the cap, once per new report, reset each day.
    today = time.strftime("%Y-%m-%d")
    if cap.get("date") != today:
        cap = {"date": today, "panels": {}}
    for i in inv:
        s = i.get("serialNumber", "")
        w = i.get("lastReportWatts", 0)
        ts = i.get("lastReportDate", 0)
        p = cap["panels"].setdefault(s, {"minutes": 0, "last": 0})
        if ts > p["last"]:
            if w >= NEAR_CAP_W:
                p["minutes"] += REPORT_MINUTES
            p["last"] = ts
    with open(CAP_FILE, "w") as f:
        json.dump(cap, f)
    return cap

def build_state(prod, inv, peaks):
    now = time.time()
    names = load_arrays()
    sys_w = prod.get("wattsNow", 0)

    fresh = [i.get("lastReportWatts", 0) for i in inv
             if now - i.get("lastReportDate", 0) <= STALE_SECONDS]
    median = statistics.median(fresh) if fresh else 0

    panels = []
    for i in inv:
        serial = i.get("serialNumber", "")
        w = i.get("lastReportWatts", 0)
        last = i.get("lastReportDate", 0)
        if sys_w < MIN_SYSTEM_W:
            status = "idle"
        elif now - last > STALE_SECONDS:
            status = "offline"
        elif median > 0 and w < median * (1 - HEALTH_THRESHOLD):
            status = "low"
        else:
            status = "ok"
        panels.append({
            "serial": serial,
            "watts": w,
            "maxWatts": max(i.get("maxReportWatts", 0), peaks.get(serial, {}).get("w", 0)),
            "peakAt": peaks.get(serial, {}).get("at"),
            "lastReport": last,
            "status": status,
            "array": names.get(serial, ""),
        })

    arrays = {}
    for p in panels:
        key = p["array"] or "All panels"
        a = arrays.setdefault(key, {"watts": 0, "panels": 0, "flagged": 0})
        a["watts"] += p["watts"]
        a["panels"] += 1
        if p["status"] in ("low", "offline"):
            a["flagged"] += 1
    return panels, arrays

def load_hist():
    try:
        with open(HIST) as f:
            return json.load(f)
    except Exception:
        return []

def update_history(lifetime):
    now = int(time.time())
    h = load_hist()
    if lifetime <= 0:
        return h              # ignore zero readings during restarts
    if h and lifetime < h[-1][1]:
        h = []                # counter went backwards: Envoy reset, start over
    if not h or now - h[-1][0] >= 3600:
        h.append([now, lifetime])
        h = [e for e in h if now - e[0] <= 8 * 86400]
    with open(HIST, "w") as f:
        json.dump(h, f)
    return h

def seven_day_wh(h, lifetime):
    if not h:
        return 0
    cutoff = time.time() - 7 * 86400
    past = [e for e in h if e[0] <= cutoff]
    base = past[-1][1] if past else 0
    return max(0, lifetime - base)

def load_daily():
    try:
        with open(DAILY) as f:
            return json.load(f)
    except Exception:
        return {}

def today_wh(lifetime):
    # Today's energy = lifetime now minus lifetime at the start of today (IST).
    # Lifetime survives power cuts, unlike the Envoy's daily counter.
    if lifetime <= 0:
        return 0
    today = datetime.now(IST).strftime("%Y-%m-%d")
    d = load_daily()
    if d.get("date") != today or lifetime < d.get("base", 0):
        d = {"date": today, "base": lifetime}
        with open(DAILY, "w") as f:
            json.dump(d, f)
    return max(0, lifetime - d["base"])

DAYLOG = "/app/daylog.json"

def load_daylog():
    try:
        with open(DAYLOG) as f:
            return json.load(f)
    except Exception:
        return {}

def record_day(lifetime, watts_now, ts):
    # One record per IST day: energy so far, peak output and its time,
    # plus a 5-minute power curve (kept for the last 14 days).
    if lifetime <= 0:
        return
    dt = datetime.fromtimestamp(ts, IST)
    day = dt.strftime("%Y-%m-%d")
    slot = (dt.hour * 60 + dt.minute) // 5
    log = load_daylog()
    rec = log.get(day, {"wh": 0, "peakW": 0, "peakAt": None})
    rec["wh"] = today_wh(lifetime)
    if watts_now > rec.get("peakW", 0):
        rec["peakW"] = watts_now
        rec["peakAt"] = ts
    rec.setdefault("curve", {})[str(slot)] = watts_now
    cutoff = (dt - timedelta(days=14)).strftime("%Y-%m-%d")
    for k in log:
        if k < cutoff and "curve" in log[k]:
            del log[k]["curve"]
    log[day] = rec
    with open(DAYLOG, "w") as f:
        json.dump(log, f)

LOW_PCT = float(os.environ.get("LOW_PCT", 0.85))
LOW_POLLS = int(os.environ.get("LOW_POLLS", 3))
LOW_MIN_SYSTEM_W = float(os.environ.get("LOW_MIN_SYSTEM_W", 2000))
SUMMARY_HOUR = int(os.environ.get("SUMMARY_HOUR", 18))
SUMMARY_MIN = int(os.environ.get("SUMMARY_MIN", 30))
SUMMARY_FILE = "/app/summary.json"
START_W = float(os.environ.get("START_W", 50))
EVENTS_FILE = "/app/events.json"

def check_low(panels, prod_w, now):
    if not is_daylight(now) or prod_w < LOW_MIN_SYSTEM_W:
        alert_state["low_count"] = {}
        return
    groups = {}
    for p in panels:
        groups.setdefault(p["array"] or "", []).append(p)
    for grp in groups.values():
        for p in grp:
            s = p["serial"]
            peers = [q["watts"] for q in grp
                     if q["serial"] != s and q["status"] in ("ok", "low") and q["watts"] > 0]
            if len(peers) < 2:
                continue
            med = statistics.median(peers)
            is_low = p["status"] in ("ok", "low") and p["watts"] < med * LOW_PCT
            count = alert_state["low_count"].get(s, 0) + 1 if is_low else 0
            alert_state["low_count"][s] = count
            flagged = alert_state["low_flag"].get(s, False)
            label = f"{s} ({p['array'] or 'no phase'})"
            if count >= LOW_POLLS and not flagged:
                pct = int(100 * p["watts"] / med)
                notify("Panel running low",
                       f"{label} at {p['watts']} W, {pct}% of its phase peers (median {med:.0f} W).",
                       "default", "warning")
                alert_state["low_flag"][s] = True
            elif count == 0 and flagged:
                notify("Panel recovered",
                       f"{label} is back to {p['watts']} W, in line with its phase.",
                       "default", "white_check_mark")
                alert_state["low_flag"][s] = False

def check_summary(now):
    dt = datetime.fromtimestamp(now, IST)
    if (dt.hour, dt.minute) < (SUMMARY_HOUR, SUMMARY_MIN):
        return
    today = dt.strftime("%Y-%m-%d")
    try:
        with open(SUMMARY_FILE) as f:
            if json.load(f).get("date") == today:
                return
    except Exception:
        pass
    rec = load_daylog().get(today)
    if not rec or rec.get("wh", 0) <= 0:
        return
    cap = load_cap()
    capped = {}
    if cap.get("date") == today:
        capped = {s: v["minutes"] for s, v in cap.get("panels", {}).items()
                  if v.get("minutes", 0) > 0}
    flagged = [s for s, on in alert_state["low_flag"].items() if on]
    offline = [s for s, on in alert_state["panel"].items() if on]
    curve_w = list((rec.get("curve") or {}).values())
    peak_w = max([rec.get("peakW", 0)] + curve_w)
    if rec.get("peakAt"):
        peak_line = f"Peak: {peak_w} W at {fmt_ist(rec.get('peakAt'))}"
    else:
        peak_line = "Peak: not recorded (exporter started recording today)"
    total = len(cap.get("panels", {})) if cap.get("date") == today else 0
    n = len(capped)
    if n:
        avg = sum(capped.values()) / n
        cap_line = f"At cap: {n} of {total} panels, avg {avg:.0f} min each"
    else:
        cap_line = "At cap: none recorded"
    lines = [
        f"Energy: {rec['wh'] / 1000:.2f} kWh",
        peak_line,
        cap_line,
        "Low panels: " + (", ".join(flagged) if flagged else "none"),
        "Offline now: " + (", ".join(offline) if offline else "none"),
    ]
    try:
        er = load_energylog().get(today) or {}
        imp, exp = er.get("import", 0), er.get("export", 0)
        sol = er.get("solar", 0)
        if imp or exp:
            used = max(sol - exp, 0)
            selfc = f"{round(100 * used / sol)}%" if sol > 0 else "n/a"
            lines += [
                f"Grid: imported {imp / 1000:.2f} kWh, exported {exp / 1000:.2f} kWh",
                f"Net: {'import' if imp > exp else 'export'} {abs(imp - exp) / 1000:.2f} kWh",
                f"Self-consumption: {selfc} of solar used on site",
            ]
    except Exception:
        pass
    notify("Daily summary", "\n".join(lines), "default", "sunny")
    with open(SUMMARY_FILE, "w") as f:
        json.dump({"date": today}, f)

def load_events():
    try:
        with open(EVENTS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}

def check_production_events(prod_w, now):
    # Once per IST day: "started" when output first passes START_W,
    # "ended" when it falls back below START_W after having run.
    dt = datetime.fromtimestamp(now, IST)
    today = dt.strftime("%Y-%m-%d")
    ev = load_events()
    rec = ev.get(today, {})
    running = prod_w >= START_W
    if running and not rec.get("started"):
        rec["started"] = now
        notify("Production started",
               f"Output reached {prod_w:.0f} W at {dt.strftime('%H:%M')} IST.",
               "default", "sunrise")
    elif not running and rec.get("started") and not rec.get("ended"):
        rec["ended"] = now
        notify("Production ended",
               f"Output fell to {prod_w:.0f} W at {dt.strftime('%H:%M')} IST.",
               "default", "crescent_moon")
    if rec:
        ev[today] = rec
        with open(EVENTS_FILE, "w") as f:
            json.dump(ev, f)

def get_energy():
    # Live energy flow from the CTs. Sign convention: grid negative = export.
    # House load = solar + grid, so the three should balance on every poll.
    rd = fetch("/ivp/meters/readings")
    cons = fetch("/ivp/meters/reports/consumption")
    grid = fetch("/ivp/meters/gridReading")
    prod_m = rd[0] if rd else {}
    cr = next((c for c in cons if c.get("reportType") == "total-consumption"), cons[0] if cons else {})
    lines = cr.get("lines", [])
    cum = cr.get("cumulative", {})
    solar_ch = prod_m.get("channels", [])
    grid_ch = grid[0].get("channels", []) if grid else []

    phases = []
    grid_total = 0.0
    for i, name in enumerate(["L1", "L2", "L3"]):
        s = solar_ch[i].get("activePower", 0) if i < len(solar_ch) else 0
        h = lines[i].get("actPower", 0) if i < len(lines) else 0
        g = grid_ch[i].get("activePower", 0) if i < len(grid_ch) else 0
        grid_total += g
        phases.append({"phase": name, "solar": round(s), "house": round(h), "grid": round(g)})

    solar = prod_m.get("activePower", 0)
    house = cum.get("actPower", 0)
    err = house - (solar + grid_total)
    imp = max(0.0, grid_total)
    exp = max(0.0, -grid_total)
    return {
        "solar": round(solar),
        "house": round(house),
        "grid": round(grid_total),
        "selfCons": round(100 * (solar - exp) / solar) if solar > 0 else None,
        "selfSuff": round(100 * (house - imp) / house) if house > 0 else None,
        "balanced": abs(err) <= max(50, 0.05 * house),
        "balanceErr": round(err),
        "phases": phases,
    }

ENERGYLOG = "/app/energylog.json"
_last_energy_ts = None

def load_energylog():
    try:
        with open(ENERGYLOG) as f:
            return json.load(f)
    except Exception:
        return {}

def record_energy(en, ts):
    # Integrate CT power over time into daily Wh. Each poll adds
    # power x elapsed time since the previous poll (capped to 10 min,
    # so an outage doesn't add a large block of energy).
    global _last_energy_ts
    if _last_energy_ts is None:
        _last_energy_ts = ts
        return
    gap = ts - _last_energy_ts
    dt_h = (gap if 0 < gap <= 150 else 0) / 3600
    _last_energy_ts = ts
    day = datetime.fromtimestamp(ts, IST).strftime("%Y-%m-%d")
    log = load_energylog()
    r = log.get(day, {"solar": 0.0, "house": 0.0, "import": 0.0, "export": 0.0})
    r["solar"] += max(en["solar"], 0) * dt_h
    r["house"] += max(en["house"], 0) * dt_h
    g = en["grid"]
    r["import"] += max(g, 0) * dt_h
    r["export"] += max(-g, 0) * dt_h
    slot = str((dt_hr := datetime.fromtimestamp(ts, IST)).hour * 12 + dt_hr.minute // 5)
    cv = r.setdefault("curve", {}).setdefault(slot, {"imp": 0.0, "exp": 0.0, "n": 0})
    cv["imp"] = max(g, 0)
    cv["exp"] = max(-g, 0)
    cv["sol"] = max(en["solar"], 0)
    cv["house"] = max(en["house"], 0)
    cv["n"] += 1
    log[day] = r
    cutoff = (datetime.fromtimestamp(ts, IST) - timedelta(days=400)).strftime("%Y-%m-%d")
    log = {k: v for k, v in log.items() if k >= cutoff}
    with open(ENERGYLOG, "w") as f:
        json.dump(log, f)

def energy_day_api():
    out = {}
    for k, r in load_energylog().items():
        out[k] = {
            "solar": round(r["solar"]),
            "house": round(r["house"]),
            "import": round(r["import"]),
            "export": round(r["export"]),
            "net": round(r["import"] - r["export"]),
            "curve": r.get("curve", {}),
        }
    return out

_last_lifetime = [0]


def poll_loop():
    while True:
        try:
            fetched_at = int(time.time())   # one timestamp for the whole snapshot
            prod = fetch("/api/v1/production")
            inv = fetch("/api/v1/production/inverters")
            peaks = update_peaks(inv, load_peaks())
            cap = update_cap(inv, load_cap())
            panels, arrays = build_state(prod, inv, peaks)
            for p in panels:
                p["capMinutes"] = cap["panels"].get(p["serial"], {}).get("minutes", 0)
            lifetime = prod.get("wattHoursLifetime", 0)
            if lifetime <= 0 and _last_lifetime[0]:
                lifetime = _last_lifetime[0]   # Envoy sent zeros; keep last good value
            elif lifetime > 0:
                _last_lifetime[0] = lifetime
            h = update_history(lifetime)
            record_day(lifetime, prod.get("wattsNow", 0), fetched_at)
            with lock:
                latest.update({
                    "fetched_at": fetched_at,
                    "tilesSumW": sum(p["watts"] for p in panels),
                    "wattsNow": prod.get("wattsNow", 0),
                    "wattHoursToday": today_wh(lifetime),
                    "wattHoursSevenDays": seven_day_wh(h, lifetime),
                    "wattHoursLifetime": lifetime,
                    "inverters": panels,
                    "arrays": arrays,
                    "ok": 1,
                })
            try:
                check_alerts(panels, prod.get("wattsNow", 0), fetched_at)
            except Exception as e:
                print("alert check failed:", e, flush=True)
            try:
                check_low(panels, prod.get("wattsNow", 0), fetched_at)
                check_summary(fetched_at)
                check_production_events(prod.get("wattsNow", 0), fetched_at)
            except Exception as e:
                print("low/summary check failed:", e, flush=True)
            try:
                en = get_energy()
                with lock:
                    latest["energy"] = en
                    record_energy(en, fetched_at)
                    if en.get("solar") is not None:
                        latest["wattsNowEnvoy"] = latest.get("wattsNow", 0)
                        latest["wattsNow"] = en["solar"]
            except Exception as e:
                print("energy fetch failed:", e, flush=True)
            if alert_state["env_down"]:
                notify("Envoy reachable", "Connection to the Envoy is back.",
                       "default", "white_check_mark")
                alert_state["env_down"] = False
            alert_state["fails"] = 0
        except Exception as e:
            print("poll failed:", e, flush=True)
            alert_state["fails"] += 1
            if alert_state["fails"] >= FAIL_POLLS and not alert_state["env_down"]:
                alert_state["env_down"] = True
                notify("Envoy unreachable",
                       f"No data from the Envoy for {alert_state['fails']} polls in a row. "
                       f"Last error: {str(e)[:200]}",
                       "high", "rotating_light")
            with lock:
                latest["ok"] = 0
        time.sleep(INTERVAL)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        with lock:
            data = dict(latest)
        if self.path == "/energyday":
            body = json.dumps(energy_day_api()).encode()
            ctype = "application/json"
        elif self.path == "/history":
            body = json.dumps(load_daylog()).encode()
            ctype = "application/json"
        elif self.path == "/json":
            body = json.dumps(data).encode()
            ctype = "application/json"
        elif self.path == "/metrics":
            lines = [
                "# TYPE envoy_watts_now gauge",
                f"envoy_watts_now {data['wattsNow']}",
                "# TYPE envoy_wh_today gauge",
                f"envoy_wh_today {data['wattHoursToday']}",
                "# TYPE envoy_wh_seven_days gauge",
                f"envoy_wh_seven_days {data['wattHoursSevenDays']}",
                "# TYPE envoy_wh_lifetime counter",
                f"envoy_wh_lifetime {data['wattHoursLifetime']}",
                "# TYPE envoy_up gauge",
                f"envoy_up {data['ok']}",
            ]
            body = ("\n".join(lines) + "\n").encode()
            ctype = "text/plain; version=0.0.4"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

threading.Thread(target=poll_loop, daemon=True).start()
HTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
