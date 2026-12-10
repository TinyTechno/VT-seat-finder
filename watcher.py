 #!/usr/bin/env python3
"""Watch Virginia Tech Timetable sections and alert your phone when a seat opens.

Usage: python3 watcher.py [check|status|test-alert]
  check     (default) look at every CRN, notify on closed -> open, save state.json
  status    print what the script sees for each CRN; sends nothing, saves nothing
  test-alert  send one test notification to confirm your phone alerts work

Configuration (environment variables; the workflow fills these in):
  CRNS          CRNs to watch, separated by commas/spaces        (required)
  VT_TERM       term code YYYYMM: 01=Spring 06=Summer 09=Fall    (default 202701)
  CAMPUSES      campus codes to search: 0=Blacksburg, 10=Virtual (default "0")
  NTFY_TOPIC    your private ntfy.sh topic: free push alerts to the ntfy phone app
  PHONE, TEXTBELT_KEY   optional paid SMS through textbelt.com
"""
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

TIMETABLE_URL = "https://apps.es.vt.edu/ssb/HZSKVTSC.P_ProcRequest"
STATE_FILE = Path("state.json")
USER_AGENT = "vt-seat-watcher/1.0 (personal course-registration helper)"

TERM = os.environ.get("VT_TERM") or "202701"
CAMPUSES = [c.strip() for c in (os.environ.get("CAMPUSES") or "0").split(",") if c.strip()]
CRNS = list(dict.fromkeys(re.findall(r"\d{5}", os.environ.get("CRNS", ""))))


# ---------------------------------------------------------------- HTTP

def http_post(url, fields, headers=None, tries=3):
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": USER_AGENT, **(headers or {})})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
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
    return find_section(html, crn)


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

def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------- Main

def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "check"
    if mode == "test-alert":
        sys.exit(0 if notify("Test: your VT seat watcher can reach you.") else 1)
    if not CRNS:
        sys.exit("Set the CRNS repository variable, e.g. 17767, 12345")

    verbose = mode == "status"      # keep scheduled-run logs free of course details
    state, failures, open_count = load_state(), 0, 0

    for crn in CRNS:
        entry = state.setdefault(crn, {})
        try:
            if "campus" not in entry:
                found = locate(crn)
                if not found:
                    entry["missing"] = entry.get("missing", 0) + 1
                    print(f"{crn}: not found for term {TERM}, campuses {CAMPUSES}" if verbose
                          else f"a CRN was not found (miss #{entry['missing']})")
                    if mode == "check" and entry["missing"] == 3:
                        notify(f"VT seat watcher: CRN {crn} not found for term {TERM}. "
                               "Check the CRN and VT_TERM.")
                    continue
                entry.update(campus=found[0], label=label_of(found[1]))
                entry.pop("missing", None)
            is_open = query(crn, entry["campus"], open_only=True) is not None
        except Exception as exc:
            print(f"lookup failed ({exc}); will retry next run")
            continue

        open_count += is_open
        if verbose:
            print(f"{crn} {entry['label']}: {'OPEN' if is_open else 'full'} (campus {entry['campus']})")
        if mode == "check":
            if is_open and entry.get("open") is not True:
                if notify(f"VT seat open: {entry['label']} (CRN {crn}). Add it in Hokie SPA now."):
                    entry["open"] = True      # only mark as announced once the alert really went out
                else:
                    failures += 1
            elif not is_open:
                entry["open"] = False
        time.sleep(1.5)                       # be polite to the registrar's server

    if mode == "check":
        save_state(state)
    print(f"checked {len(CRNS)} CRN(s); {open_count} open")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
