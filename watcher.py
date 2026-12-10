#!/usr/bin/env python3
"""Watch Virginia Tech Timetable sections and alert your phone when a seat opens.

Usage: python3 watcher.py [check|status|loop [seconds]|test-alert]
  check       (default; what GitHub Actions runs) one pass, alert on closed -> open, save state.json
  status      one pass that only prints what the script sees; sends nothing, saves nothing
  loop [sec]  keep checking every [sec] seconds (default 30, minimum 15) until you press Ctrl+C.
              Meant for your own computer; remembers seats in state.local.json
  test-alert  send one test alert to confirm your phone notifications work

Configuration (environment variables; the workflow fills these in):
  CRNS          CRNs to watch, separated by commas/spaces        (required)
  VT_TERM       term code YYYYMM: 01=Spring 06=Summer 09=Fall    (default 202701)
  CAMPUSES      campus codes to search: 0=Blacksburg, 10=Virtual (default "0")
  NTFY_TOPIC    your private ntfy.sh topic: free push alerts to the ntfy phone app
  PHONE, TEXTBELT_KEY   optional paid SMS through textbelt.com
  WATCHER_DEBUG set to 1 to print a snippet of VT's reply when a CRN isn't found
"""
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

TIMETABLE_URL = "https://selfservice.banner.vt.edu/ssb/HZSKVTSC.P_ProcRequest"
STATE_FILE = Path("state.json")
LOCAL_STATE_FILE = Path(os.environ.get("STATE_FILE") or "state.local.json")
USER_AGENT = "vt-seat-watcher/1.0 (personal course-registration helper)"

TERM = os.environ.get("VT_TERM") or "202701"
CAMPUSES = [c.strip() for c in (os.environ.get("CAMPUSES") or "0").split(",") if c.strip()]
CRNS = list(dict.fromkeys(re.findall(r"\d{5}", os.environ.get("CRNS", ""))))


# ---------------------------------------------------------------- HTTP

class _FollowPostRedirects(urllib.request.HTTPRedirectHandler):
    """urllib won't re-send a POST after a 307/308 redirect; do it ourselves."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if code in (307, 308):
            return urllib.request.Request(newurl, data=req.data, headers=dict(req.headers),
                                          method=req.get_method())
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_FollowPostRedirects)


def http_post(url, fields, headers=None, tries=3):
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT, **(headers or {})})
    for attempt in range(tries):
        try:
            with _opener.open(req, timeout=30) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(2 * (attempt + 1))


# ---------------------------------------------------------------- Timetable

class RowParser(HTMLParser):
    """Collects every <tr> as a list of cell texts (copes with nested tables)."""

    def __init__(self):
        super().__init__()
        self.rows, self._stack = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._stack.append([])
        elif tag in ("td", "th") and self._stack:
            self._stack[-1].append("")

    def handle_endtag(self, tag):
        if tag == "tr" and self._stack:
            self.rows.append([" ".join(cell.split()) for cell in self._stack.pop()])

    def handle_data(self, data):
        if self._stack and self._stack[-1]:
            self._stack[-1][-1] += data


def find_section(html, crn):
    parser = RowParser()
    parser.feed(html)
    for row in parser.rows:
        if row and re.match(rf"{crn}(?!\d)", row[0]):
            return row
    # Layout surprise: fall back to "the CRN appears on the page".
    return [crn] if re.search(rf"(?<!\d){crn}(?!\d)", html) else None


def query(crn, campus, open_only):
    """Return the CRN's table row, or None. open_only=True returns it only if seats remain."""
    html = http_post(TIMETABLE_URL, {
        "CAMPUS": campus, "TERMYEAR": TERM, "CORE_CODE": "AR%", "subj_code": "%",
        "SCHDTYPE": "%", "CRSE_NUMBER": "", "crn": crn,
        "open_only": "on" if open_only else "", "sess_code": "%",
    })
    if "THERE IS AN ERROR WITH YOUR REQUEST" in html:
        raise RuntimeError("timetable rejected the request (check VT_TERM / CAMPUSES)")
    if "NO SECTIONS FOUND" in html.upper() or "problem with your request" in html:
        return None
    row = find_section(html, crn)
    if row is None and os.environ.get("WATCHER_DEBUG"):
        text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
        print(f"[debug] {crn} campus={campus} open_only={open_only}: got {len(html)} bytes: {text[:400]}")
    return row


def locate(crn):
    for campus in CAMPUSES:
        row = query(crn, campus, open_only=False)
        if row:
            return campus, row
    return None


def label_of(row):
    return " ".join(row[1:3])[:50] or "section"


# ---------------------------------------------------------------- Notifications
# Each sender returns True (sent), False (failed) or None (not configured).

def send_textbelt(msg):
    phone, key = os.environ.get("PHONE"), os.environ.get("TEXTBELT_KEY")
    if not (phone and key):
        return None
    try:
        res = json.loads(http_post("https://textbelt.com/text",
                                   {"phone": phone, "message": msg, "key": key}))
    except Exception as exc:
        print(f"textbelt error: {exc}")
        return False
    print("textbelt:", "sent" if res.get("success") else res.get("error", "failed"),
          "| texts left:", res.get("quotaRemaining"))
    return bool(res.get("success"))


def send_ntfy(msg):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return None
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{urllib.parse.quote(topic)}", data=msg.encode(),
            headers={"User-Agent": USER_AGENT, "Title": "VT seat open", "Priority": "high",
                     "Click": "https://hokiespa.vt.edu"})   # tapping the alert opens Hokie SPA
        urllib.request.urlopen(req, timeout=30).close()
        return True
    except Exception as exc:
        print(f"ntfy error: {exc}")
        return False


def notify(msg):
    results = [r for r in (send_textbelt(msg), send_ntfy(msg)) if r is not None]
    if not results:
        print("No notifier configured (set the NTFY_TOPIC secret).")
        return False
    return any(results)


# ---------------------------------------------------------------- State

def load_state(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state, path):
    path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------- Main

def check_all(state, notify_on, verbose):
    """One pass over every CRN. Returns (results, failures); results = [(crn, label, is_open)]."""
    results, failures = [], 0
    for crn in CRNS:
        entry = state.setdefault(crn, {})
        try:
            if "campus" not in entry:
                found = locate(crn)
                if not found:
                    entry["missing"] = entry.get("missing", 0) + 1
                    print(f"{crn}: not found for term {TERM}, campuses {CAMPUSES}" if verbose
                          else f"a CRN was not found (miss #{entry['missing']})")
                    if notify_on and entry["missing"] == 3:
                        notify(f"VT seat watcher: CRN {crn} not found for term {TERM}. "
                               "Check the CRN and VT_TERM.")
                    continue
                entry.update(campus=found[0], label=label_of(found[1]))
                entry.pop("missing", None)
            is_open = query(crn, entry["campus"], open_only=True) is not None
        except Exception as exc:
            print(f"lookup failed ({exc}); will retry next pass")
            continue

        results.append((crn, entry["label"], is_open))
        if notify_on:
            if is_open and entry.get("open") is not True:
                if notify(f"VT seat open: {entry['label']} (CRN {crn}). Add it in Hokie SPA now."):
                    entry["open"] = True      # only mark as announced once the alert really went out
                else:
                    failures += 1
            elif not is_open:
                entry["open"] = False
        time.sleep(1.5)                       # be polite to the registrar's server
    return results, failures


def run_loop(interval):
    state = load_state(LOCAL_STATE_FILE)
    print(f"Watching {len(CRNS)} CRN(s) for term {TERM} every {interval}s. Press Ctrl+C to stop.")
    try:
        while True:
            results, failures = check_all(state, notify_on=True, verbose=True)
            save_state(state, LOCAL_STATE_FILE)
            line = " | ".join(f"{crn} {'OPEN' if is_open else 'full'}" for crn, _, is_open in results)
            note = f"  (!) {failures} alert(s) failed, will retry" if failures else ""
            print(f"[{time.strftime('%H:%M:%S')}] {line or 'no results'}{note}", flush=True)
            time.sleep(interval + random.uniform(0, 3))
    except KeyboardInterrupt:
        print("\nStopped.")


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    if mode == "test-alert":
        sys.exit(0 if notify("Test: your VT seat watcher can reach you.") else 1)
    if mode not in ("check", "status", "loop"):
        sys.exit("Usage: python3 watcher.py [check|status|loop [seconds]|test-alert]")
    if not CRNS:
        sys.exit("Set the CRNS variable, e.g. 17767, 12345")

    if mode == "loop":
        try:
            interval = int(sys.argv[2]) if len(sys.argv) > 2 else 30
        except ValueError:
            sys.exit("Usage: python3 watcher.py loop [seconds]")
        run_loop(max(15, interval))
        return

    state = load_state(STATE_FILE)
    results, failures = check_all(state, notify_on=(mode == "check"), verbose=(mode == "status"))
    if mode == "status":                      # scheduled-run logs stay free of course details
        for crn, label, is_open in results:
            print(f"{crn} {label}: {'OPEN' if is_open else 'full'} (campus {state[crn]['campus']})")
    else:
        save_state(state, STATE_FILE)
    print(f"checked {len(CRNS)} CRN(s); {sum(is_open for _, _, is_open in results)} open")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
