#!/usr/bin/env python3
"""Fetch every site in a tier, extract readable text, and record what changed.

Writes:
  snapshots/<slug>.txt   current extracted text (committed, so git holds history)
  data/status.json       last check time, last error, consecutive failure count
  data/events.jsonl      append-only log of changes and failures
  data/run.json          just this run's events, for the notifier

Usage: python scripts/check.py --tier hourly
"""

import argparse
import datetime as dt
import difflib
import json
import pathlib
import re
import sys
import time

import requests
import urllib3
import yaml
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

ROOT = pathlib.Path(__file__).resolve().parent.parent
SNAP = ROOT / "snapshots"
DATA = ROOT / "data"

DEVANAGARI = re.compile(r"[\u0900-\u097F]")

# Text that means the fetch was blocked, not that the page changed.
BLOCK_MARKERS = [
    "access denied", "403 forbidden", "request blocked", "are you a robot",
    "enable javascript to continue", "your connection is not private",
    "site is under maintenance", "service unavailable",
]


def now():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def load_config():
    with open(ROOT / "watchlist.yaml", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    return cfg.get("defaults", {}), cfg["sites"]


def candidate_urls(url):
    """The URL as given, then the other scheme -- only worth trying when the
    first failure was DNS or TLS. A timeout means the host is unreachable, and
    retrying on port 80 just burns another 45 seconds."""
    yield url
    if url.startswith("https://"):
        yield "http://" + url[8:]
    elif url.startswith("http://"):
        yield "https://" + url[7:]


RETRY_OTHER_SCHEME = (requests.exceptions.SSLError, requests.exceptions.ConnectionError)


def browser_headers(site, d):
    """Headers a real Chrome sends. Several .gov.in hosts 403 anything else."""
    return {
        "User-Agent": site.get("user_agent", d["user_agent"]),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                  "image/webp,*/*;q=0.8",
        "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8,hi;q=0.7",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Upgrade-Insecure-Requests": "1",
        "Connection": "keep-alive",
    }


def fetch_http(site, d):
    headers = browser_headers(site, d)
    verify = site.get("verify_tls", True)
    timeout = site.get("timeout", d["timeout"])
    first_error = None

    for i, url in enumerate(candidate_urls(site["url"])):
        for attempt in range(site.get("retries", d.get("retries", 2)) + 1):
            try:
                r = requests.get(url, headers=headers, timeout=timeout,
                                 verify=verify, allow_redirects=True)
                r.raise_for_status()
                # PIB and several NIC hosts send a wrong charset header while the
                # document declares utf-8. Believe the document.
                declared = re.search(rb'encoding=["\']([\w-]+)["\']', r.content[:200])
                if declared:
                    r.encoding = declared.group(1).decode("ascii", "ignore")
                elif not r.encoding or r.encoding.lower() in ("iso-8859-1", "latin-1"):
                    r.encoding = r.apparent_encoding or "utf-8"
                if i:
                    print(f"         (reached via {url})")
                return r.text
            except requests.exceptions.SSLError as exc:
                first_error = first_error or exc
                if verify:
                    verify = False          # broken chain: drop verification once
                    continue
                break
            except requests.exceptions.Timeout as exc:
                first_error = first_error or exc
                break                        # unreachable, not a scheme problem
            except Exception as exc:  # noqa: BLE001
                first_error = first_error or exc
                time.sleep(2 * (attempt + 1))
        if not isinstance(first_error, RETRY_OTHER_SCHEME):
            break
    raise first_error


DT_FIXED = {"draw": "1", "start": "0", "search[value]": "",
            "search[regex]": "false", "order[0][column]": "0",
            "order[0][dir]": "desc"}


def fetch_datatable(site, d):
    """Server-side DataTables endpoints: the page ships an empty table and the
    rows arrive as JSON. The page is fetched first, for the session cookie and
    the CSRF token, then the endpoint is called with the full parameter set
    DataTables sends -- Laravel answers 500 to a short form."""
    cfg = site["datatable"]
    page_url = cfg.get("page", site["url"])
    endpoint = cfg.get("endpoint", page_url)
    columns = cfg["columns"]
    timeout = site.get("timeout", d["timeout"])
    verify = site.get("verify_tls", True)

    with requests.Session() as sess:
        sess.headers.update(browser_headers(site, d))
        page = sess.get(page_url, timeout=timeout, verify=verify)
        page.raise_for_status()
        found = re.search(r'name="_token"[^>]*value="([^"]+)"', page.text)
        token = found.group(1) if found else ""

        params = dict(DT_FIXED)
        params["length"] = str(cfg.get("length", 25))
        for i, name in enumerate(columns):
            params["columns[%d][data]" % i] = name
            params["columns[%d][name]" % i] = name
            params["columns[%d][searchable]" % i] = "true"
            params["columns[%d][orderable]" % i] = "true"
            params["columns[%d][search][value]" % i] = ""
            params["columns[%d][search][regex]" % i] = "false"
        params.update(cfg.get("extra", {}))
        params["_token"] = token

        headers = {"X-Requested-With": "XMLHttpRequest",
                   "Accept": "application/json, */*",
                   "Referer": page_url, "X-CSRF-TOKEN": token}
        if cfg.get("method", "GET").upper() == "POST":
            r = sess.post(endpoint, data=params, headers=headers,
                          timeout=timeout, verify=verify)
        else:
            r = sess.get(endpoint, params=params, headers=headers,
                         timeout=timeout, verify=verify)
        r.raise_for_status()
        return r.text


def extract_datatable(payload, site, d):
    """One JSON row becomes one line, built from the named fields in order."""
    import html as _html
    rows = json.loads(payload).get("data") or []
    fields = site["datatable"]["fields"]
    join = site.get("item_join", " \u00b7 ")
    drop = [re.compile(p) for p in site.get("exclude", [])]
    empties = {"", "none", "null", "not applicable", "-"}

    lines, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        parts = []
        for f in fields:
            raw = row.get(f)
            if raw is None:
                continue
            text = _html.unescape(re.sub(r"<[^>]+>", " ", str(raw)))
            text = re.sub(r"\s+", " ", text).strip()
            if text.lower() not in empties:
                parts.append(text)
        if not parts:
            continue
        line = join.join(parts)
        if any(p.search(line) for p in drop):
            continue
        if line not in seen:
            seen.add(line)
            lines.append(line)
    return "\n".join(lines)


def _hidden_fields(html):
    """Every hidden input on the page -- __VIEWSTATE and friends. An ASP.NET
    postback is rejected unless they are all echoed back."""
    soup = BeautifulSoup(html, "html.parser")
    out = {}
    for inp in soup.select('input[type="hidden"]'):
        name = inp.get("name")
        if name:
            out[name] = inp.get("value", "")
    return out


def fetch_http_paged(site, d):
    """ASP.NET GridView listings whose pager is a postback, not a link.

    Page 1 by GET, then one POST per further page, and every page's HTML is
    returned joined together so extract() sees all the rows at once. The
    session matters: these hosts hand out a cookie on the first request and
    serve an empty page without it."""
    cfg = site["paginate"]
    control = cfg["control"]
    max_pages = int(cfg.get("pages", 5))
    url = site["url"]
    timeout = site.get("timeout", d["timeout"])
    verify = site.get("verify_tls", True)

    with requests.Session() as sess:
        sess.headers.update(browser_headers(site, d))
        for pre in site.get("preload", []):
            sess.get(pre, timeout=timeout, verify=verify)

        pages = []
        ref = site.get("referer", site.get("preload", [url])[0])
        for n in range(1, max_pages + 1):
            if n == 1:
                r = sess.get(url, headers={"Referer": ref},
                             timeout=timeout, verify=verify)
            else:
                if f"Page${n}" not in pages[-1]:
                    break
                fields = _hidden_fields(pages[-1])
                fields["__EVENTTARGET"] = control
                fields["__EVENTARGUMENT"] = f"Page${n}"
                r = sess.post(url, data=fields, headers={"Referer": url},
                              timeout=timeout, verify=verify)
            r.raise_for_status()
            if not r.encoding or r.encoding.lower() in ("iso-8859-1", "latin-1"):
                r.encoding = r.apparent_encoding or "utf-8"
            pages.append(r.text)
        return "\n".join(pages)


# Removes the obvious tells an automated browser leaves behind. Akamai's bot
# manager checks these before serving the page.
STEALTH = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-GB','en-US','en','hi']});
Object.defineProperty(navigator, 'plugins', {get: () => [1,2,3,4,5]});
window.chrome = {runtime: {}, app: {}, loadTimes: function(){}, csi: function(){}};
const q = window.navigator.permissions.query;
window.navigator.permissions.query = (p) => (
  p.name === 'notifications'
    ? Promise.resolve({state: Notification.permission})
    : q(p));
"""


def fetch_browser(site, d):
    from playwright.sync_api import sync_playwright

    timeout = site.get("timeout", d["timeout"]) * 1000
    with sync_playwright() as p:
        launch = {
            "headless": site.get("headless", d.get("headless", True)),
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--disable-features=IsolateOrigins,site-per-process",
                "--no-sandbox",
            ],
        }
        channel = site.get("browser_channel", d.get("browser_channel"))
        if channel:
            launch["channel"] = channel
        try:
            browser = p.chromium.launch(**launch)
        except Exception:  # noqa: BLE001 - fall back if that channel is absent
            launch.pop("channel", None)
            browser = p.chromium.launch(**launch)

        ctx = browser.new_context(
            user_agent=site.get("user_agent", d["user_agent"]),
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            viewport={"width": 1440, "height": 900},
            device_scale_factor=2,
            ignore_https_errors=not site.get("verify_tls", True),
            extra_http_headers={
                "Accept-Language": "en-GB,en-US;q=0.9,en;q=0.8",
                "Upgrade-Insecure-Requests": "1",
            },
        )
        ctx.add_init_script(STEALTH)
        page = ctx.new_page()
        try:
            # Some sites (PIB) keep language and section in the session and
            # ignore query parameters. Visit a page that sets the session the
            # way we want it, then request the target with those cookies.
            for url in site.get("preload", []):
                page.goto(url, timeout=timeout, wait_until="domcontentloaded")
                page.wait_for_timeout(2500)

            if site.get("format") == "feed":
                # Fetch XML through the context so cookies carry, but without
                # the browser's XML viewer wrapping it in HTML.
                resp = ctx.request.get(site["url"], timeout=timeout)
                return resp.text()

            page.goto(site["url"], timeout=timeout,
                      wait_until=site.get("wait_for", "domcontentloaded"))
            if site.get("wait_selector"):
                page.wait_for_selector(site["wait_selector"], timeout=25000)
            else:
                page.wait_for_timeout(site.get("settle_ms", 6000))
            html = page.content()
            if "access denied" in html.lower() or "errors.edgesuite.net" in html.lower():
                page.wait_for_timeout(4000)
                page.reload(wait_until="domcontentloaded")
                page.wait_for_timeout(site.get("settle_ms", 6000))
                html = page.content()
        finally:
            browser.close()
    return html


ITEM_RE = re.compile(r"<(item|entry)\b.*?</\1>", re.S | re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
LINK_RE = re.compile(r"<link[^>]*?href=[\"'](.*?)[\"']|<link[^>]*>(.*?)</link>", re.S | re.I)
TAG_RE = re.compile(r"<[^>]+>")


def _unescape(s):
    import html as _h
    return _h.unescape(_h.unescape(TAG_RE.sub("", s))).strip()


def extract_feed(xml, site, d):
    """Titles from an RSS/Atom feed, one per line, each with its link.

    Parsed with regular expressions rather than a DOM: the HTML parser treats
    <link> as a void element and silently drops every URL, and lxml is not
    guaranteed to be installed.
    """
    lines = []
    for m in ITEM_RE.finditer(xml):
        block = m.group(0)
        tm = TITLE_RE.search(block)
        title = " ".join(_unescape(tm.group(1)).split()) if tm else ""
        if not title:
            continue
        if site.get("ignore_devanagari") and DEVANAGARI.search(title):
            continue
        lines.append(title)
        if site.get("feed_links", True):
            lm = LINK_RE.search(block)
            href = _unescape((lm.group(1) or lm.group(2) or "")) if lm else ""
            if href.startswith("http"):
                lines.append(f"    {href}")
    return "\n".join(lines)


def extract_items(html, site, d):
    """One listing row becomes one line, instead of get_text() breaking every
    cell onto its own line. item_fields picks the columns worth keeping, by
    position, so a row number that shifts as items age cannot look like news."""
    soup = BeautifulSoup(html, "html.parser")
    cell_sel = site.get("item_cells", "td")
    fields = site.get("item_fields")
    join = site.get("item_join", " \u00b7 ")
    min_cells = int(site.get("item_min_cells", 2))
    drop = [re.compile(p) for p in site.get("exclude", [])]
    empties = {"", "-", "not applicable", "n/a", "nil"}

    lines, seen = [], set()
    for row in soup.select(site["item_selector"]):
        cells = row.select(cell_sel)
        if len(cells) < min_cells:
            continue                      # header row, pager row, spacer
        wanted = fields if fields is not None else range(len(cells))
        parts = []
        for i in wanted:
            if i >= len(cells):
                continue
            t = re.sub(r"\s+", " ", cells[i].get_text(" ")).strip()
            if t.lower() not in empties:
                parts.append(t)
        if not parts:
            continue
        line = join.join(parts)
        if any(p.search(line) for p in drop):
            continue
        if line not in seen:
            seen.add(line)
            lines.append(line)
    return "\n".join(lines)


def extract(html, site, d):
    if site.get("format") == "feed":
        return extract_feed(html, site, d)
    if site.get("datatable"):
        return extract_datatable(html, site, d)
    if site.get("item_selector"):
        return extract_items(html, site, d)
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe", "svg", "head"]):
        tag.decompose()

    node = soup
    if site.get("selector"):
        picked = soup.select(site["selector"])
        if picked:
            node = BeautifulSoup("".join(str(p) for p in picked), "html.parser")

    text = node.get_text("\n")
    rules = list(site["strip"]) if site.get("strip") else \
        list(d.get("strip", [])) + list(site.get("strip_extra", []))
    patterns = [re.compile(p) for p in rules]
    drop_hindi = site.get("ignore_devanagari", False)

    lines = []
    for raw in text.splitlines():
        line = re.sub(r"[ \t\u00a0\u200b\u200c\u200d\ufeff]+", " ", raw).strip()
        if not line:
            continue
        if any(p.match(line) for p in patterns):
            continue
        if drop_hindi and DEVANAGARI.search(line):
            continue
        lines.append(line)

    # Collapse consecutive duplicates (menus repeated in mobile + desktop nav).
    out = [l for i, l in enumerate(lines) if i == 0 or l != lines[i - 1]]
    return "\n".join(out)


def looks_blocked(text, previous, floor):
    low = text.lower()
    for m in BLOCK_MARKERS:
        if m in low:
            # Say which marker fired and show the opening of the page, so the
            # digest is diagnostic rather than just discouraging.
            head = " ".join(text.split())[:180]
            return f"block marker {m!r} | page began: {head!r}"
    if len(text) < floor:
        return f"only {len(text)} chars extracted (floor {floor})"
    if previous and len(text) < len(previous) * 0.35:
        return f"content shrank {len(previous)} -> {len(text)} chars"
    return None


def diff_summary(old, new, context_lines=40):
    added = [l for l in new.splitlines() if l not in set(old.splitlines())]
    removed = [l for l in old.splitlines() if l not in set(new.splitlines())]
    udiff = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(), lineterm="", n=1))[2:]
    return {
        "added": len(added),
        "removed": len(removed),
        "sample_added": added[:context_lines],
        "sample_removed": removed[:context_lines],
        "diff": "\n".join(udiff[:400]),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", required=True)
    ap.add_argument("--only", help="comma-separated slugs, for testing")
    args = ap.parse_args()

    d, sites = load_config()
    SNAP.mkdir(exist_ok=True)
    DATA.mkdir(exist_ok=True)

    status_path = DATA / "status.json"
    status = json.loads(status_path.read_text()) if status_path.exists() else {}

    wanted = set(args.only.split(",")) if args.only else None
    events = []

    for site in sites:
        if site.get("tier", "daily") != args.tier:
            continue
        if wanted and site["slug"] not in wanted:
            continue

        slug = site["slug"]
        snap_file = SNAP / f"{slug}.txt"
        previous = snap_file.read_text(encoding="utf-8") if snap_file.exists() else ""
        st = status.setdefault(slug, {})
        st["name"] = site.get("name", slug)
        st["url"] = site["url"]
        st["notes"] = site.get("notes", "")
        st["tier"] = site.get("tier", "daily")
        st["checked_url"] = site.get("checked", False)
        st["last_check"] = now()

        try:
            if site.get("datatable"):
                fetcher = fetch_datatable
            elif site.get("paginate"):
                fetcher = fetch_http_paged
            elif site.get("render") == "browser":
                fetcher = fetch_browser
            else:
                fetcher = fetch_http
            html = fetcher(site, d)
            text = extract(html, site, d)
        except Exception as exc:  # noqa: BLE001
            st["state"] = "error"
            st["error"] = f"{type(exc).__name__}: {exc}"[:300]
            st["fails"] = st.get("fails", 0) + 1
            events.append({"ts": now(), "slug": slug, "name": st["name"],
                           "url": site["url"], "type": "error", "detail": st["error"]})
            print(f"[error]  {slug}: {st['error']}")
            continue

        problem = looks_blocked(text, previous, site.get("min_chars", d["min_chars"]))
        if problem:
            # Do NOT overwrite a good snapshot with a block page.
            st["state"] = "error"
            st["error"] = problem
            st["fails"] = st.get("fails", 0) + 1
            events.append({"ts": now(), "slug": slug, "name": st["name"],
                           "url": site["url"], "type": "error", "detail": problem})
            print(f"[suspect] {slug}: {problem}")
            continue

        st["error"] = ""
        st["fails"] = 0
        st["chars"] = len(text)

        if not previous:
            snap_file.write_text(text, encoding="utf-8")
            st["state"] = "baseline"
            print(f"[new]    {slug}: baseline saved ({len(text)} chars)")
            continue

        if text == previous:
            st["state"] = "unchanged"
            print(f"[same]   {slug}")
            continue

        summary = diff_summary(previous, text)
        snap_file.write_text(text, encoding="utf-8")
        st["state"] = "changed"
        st["last_change"] = now()
        events.append({"ts": now(), "slug": slug, "name": st["name"],
                       "url": site["url"], "notes": site.get("notes", ""),
                       "type": "change", **summary})
        print(f"[CHANGE] {slug}: +{summary['added']} -{summary['removed']}")

    status_path.write_text(json.dumps(status, indent=2, sort_keys=True))
    (DATA / "run.json").write_text(json.dumps(events, indent=2))
    with open(DATA / "events.jsonl", "a", encoding="utf-8") as fh:
        for e in events:
            fh.write(json.dumps(e) + "\n")

    changes = sum(1 for e in events if e["type"] == "change")
    print(f"\n{changes} change(s), {len(events) - changes} problem(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
