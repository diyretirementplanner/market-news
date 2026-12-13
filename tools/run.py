#!/usr/bin/env python3
"""Market archive: daily headline collection, weekly snapshots, static site build.

Usage:
  python tools/run.py daily            # collect headlines; on Saturdays also snapshot the week; then build
  python tools/run.py snapshot 2026-12-11   # (re)build the snapshot for the week ending that Friday
  python tools/run.py build            # regenerate docs/ from data/
Standard library only. Optional: GEMINI_API_KEY (+ GEMINI_MODEL) for AI-written weekly summaries.
"""
import csv, io, json, os, sys, html
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA, DOCS = ROOT / "data", ROOT / "docs"
CFG = json.loads((ROOT / "config.json").read_text())
UA = {"User-Agent": "market-archive/1.0 (personal project)"}
esc = html.escape


def get(url, headers=None, data=None, timeout=30):
    req = urllib.request.Request(url, data=data, headers={**UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def last_friday(d):
    return d - timedelta(days=(d.weekday() - 4) % 7)


# ---------- headlines ----------
def parse_date(s):
    s = (s or "").strip()
    if not s:
        return None
    try:
        dt = parsedate_to_datetime(s)
    except Exception:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_feed(raw, source):
    out = []
    for it in ET.fromstring(raw).iter():
        if it.tag.split("}")[-1] not in ("item", "entry"):
            continue
        f = {"title": "", "link": "", "date": ""}
        for c in it:
            n = c.tag.split("}")[-1]
            if n == "title":
                f["title"] = (c.text or "").strip()
            elif n == "link":
                f["link"] = (c.text or "").strip() or c.get("href", "")
            elif n in ("pubDate", "published", "updated", "date") and not f["date"]:
                f["date"] = c.text or ""
        dt = parse_date(f["date"])
        if f["title"] and f["link"] and dt:
            out.append({"t": f["title"], "u": f["link"], "s": source, "d": dt.isoformat()})
    return out


def score(title, weight):
    t = title.lower()
    return weight + sum(w for k, w in CFG["keywords"].items() if k in t)


def pool_path(month):
    return DATA / "pool" / f"{month}.jsonl"


def read_pool(month):
    p = pool_path(month)
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


def collect():
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=CFG["keep_days"])
    seen = {i["u"] for m in {now.strftime("%Y-%m"), (now - timedelta(days=31)).strftime("%Y-%m")} for i in read_pool(m)}
    new = []
    for f in CFG["feeds"]:
        try:
            for i in parse_feed(get(f["url"]), f["name"]):
                if datetime.fromisoformat(i["d"]) >= cutoff and i["u"] not in seen:
                    i["k"] = score(i["t"], f["weight"])
                    seen.add(i["u"])
                    new.append(i)
        except Exception as e:
            print(f"feed failed: {f['name']}: {e}", file=sys.stderr)
    for i in new:
        p = pool_path(i["d"][:7])
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a") as fh:
            fh.write(json.dumps(i) + "\n")
    print(f"collected {len(new)} new headlines")


# ---------- markets ----------
def fred(series, start, end):
    key = os.environ.get("FRED_API_KEY")
    if key:
        url = ("https://api.stlouisfed.org/fred/series/observations?"
               f"series_id={series}&api_key={key}&file_type=json"
               f"&observation_start={start}&observation_end={end}")
        obs = json.loads(get(url, timeout=15))["observations"]
        rows = [[o["date"], o["value"]] for o in obs]
    else:
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd={start}&coed={end}"
        rows = list(csv.reader(io.StringIO(get(url, timeout=15).decode())))[1:]
    out = []
    for r in rows:
        try:
            out.append((date.fromisoformat(r[0]), float(r[1])))
        except (ValueError, IndexError):
            pass
    return out


def market_snapshot(friday):
    res = {}
    for m in CFG["markets"]:
        try:
            vals = fred(m["fred"], (friday - timedelta(days=21)).isoformat(), friday.isoformat())
            close = [v for d, v in vals if d <= friday]
            prev = [v for d, v in vals if d <= friday - timedelta(days=7)]
            if close and prev:
                res[m["id"]] = {"label": m["label"], "kind": m["kind"], "close": close[-1], "prev": prev[-1]}
        except Exception as e:
            print(f"market failed: {m['id']}: {e}", file=sys.stderr)
    return res


# ---------- weekly snapshot ----------
def ai_summary(items, markets):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return ""
    model = os.environ.get("GEMINI_MODEL") or CFG["gemini_model"]
    nums = "\n".join(f"{m['label']}: {m['close']:.2f} (prior week {m['prev']:.2f})" for m in markets.values())
    heads = "\n".join(f"- {i['t']} ({i['s']})" for i in items)
    prompt = ("Write a neutral two-paragraph recap (under 150 words) of this past week in financial markets. "
              "Use ONLY the numbers and headlines below. Do not invent facts, figures or causes.\n\n"
              f"MARKETS\n{nums}\n\nHEADLINES\n{heads}")
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode()
    try:
        raw = get(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                  headers={"Content-Type": "application/json", "x-goog-api-key": key}, data=body, timeout=60)
        return json.loads(raw)["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:
        print(f"AI summary failed: {e}", file=sys.stderr)
        return ""


def snapshot(friday, force=False):
    out = DATA / "weeks" / f"{friday.isoformat()}.json"
    if out.exists() and not force:
        print("snapshot exists, skipping")
        return
    start = datetime.combine(friday - timedelta(days=6), datetime.min.time(), timezone.utc)
    end = start + timedelta(days=7)
    pool = [i for m in {start.strftime("%Y-%m"), end.strftime("%Y-%m")} for i in read_pool(m)]
    pool = [i for i in pool if start <= datetime.fromisoformat(i["d"]) < end]
    pool.sort(key=lambda i: (-i["k"], i["d"]))
    top, seen = [], set()
    for i in pool:
        key = i["t"].lower()[:60]
        if key not in seen:
            seen.add(key)
            top.append(i)
    top = top[: CFG["top_n"]]
    markets = market_snapshot(friday)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"week_ending": friday.isoformat(), "markets": markets,
                               "summary": ai_summary(top, markets), "headlines": top}, indent=1))
    print(f"wrote {out}")


# ---------- site build ----------
CSS = """:root{--bg:#f7f6f2;--card:#fff;--ink:#1c1c1a;--mute:#6b6a64;--line:#e4e2da;--up:#1a7f4b;--down:#b3321f;--acc:#24456e}
@media (prefers-color-scheme:dark){:root{--bg:#141413;--card:#1e1e1c;--ink:#ecebe6;--mute:#9b9a92;--line:#33332f;--up:#4cc38a;--down:#f0715c;--acc:#8fb4e8}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 Georgia,serif}
main{max-width:860px;margin:0 auto;padding:24px 18px 48px}h1{font-size:1.9rem;margin:.2em 0}
h2{font:700 .8rem system-ui,sans-serif;letter-spacing:.12em;text-transform:uppercase;color:var(--mute);margin:2rem 0 .7rem}
nav{font:.9rem system-ui,sans-serif}nav a{margin-right:14px}a{color:var(--acc)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 16px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font:.9rem system-ui,sans-serif;background:var(--card);border:1px solid var(--line)}
th,td{padding:8px 12px;text-align:left;border-bottom:1px solid var(--line);white-space:nowrap}th{color:var(--mute);font-size:.75rem;text-transform:uppercase}
.up{color:var(--up)}.down{color:var(--down)}.src{font:.8rem system-ui,sans-serif;color:var(--mute)}li{margin:.4rem 0}"""


def shell(title, body, base=""):
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title><style>{CSS}</style></head><body><main>'
            f'<nav><a href="{base}index.html">Latest</a><a href="{base}archive.html">Archive</a></nav>{body}'
            f'<p class="src">Headlines link to their original publishers. Market data: FRED. Not investment advice.</p></main></body></html>')


def chg(m, start, end):
    if m["kind"] == "yield":
        v = (end - start) * 100
        return v, f"{v:+.0f} bp"
    v = (end / start - 1) * 100 if start else 0
    return v, f"{v:+.2f}%"


def fmt(m, v):
    return f"{v:.2f}%" if m["kind"] == "yield" else f"{v:,.2f}"


def agg(weeks):
    """Combine consecutive weeks: start = first week's prior close, end = last week's close."""
    out = {}
    for mid in {k for w in weeks for k in w["markets"]}:
        ws = [w["markets"][mid] for w in weeks if mid in w["markets"]]
        out[mid] = {**ws[0], "prev": ws[0]["prev"], "close": ws[-1]["close"]}
    return out


def market_table(markets, label="Change"):
    rows = ""
    for m in markets.values():
        v, s = chg(m, m["prev"], m["close"])
        rows += f'<tr><td>{esc(m["label"])}</td><td>{fmt(m, m["close"])}</td><td class="{"up" if v >= 0 else "down"}">{s}</td></tr>'
    return f'<div class="scroll"><table><tr><th>Market</th><th>Close</th><th>{label}</th></tr>{rows}</table></div>'


def headline_list(items, n=None):
    li = "".join(f'<li><a href="{esc(i["u"])}">{esc(i["t"])}</a> <span class="src">{esc(i["s"])} · {i["d"][:10]}</span></li>' for i in items[:n])
    return f"<ul>{li}</ul>"


def top_items(weeks, n):
    items = sorted((i for w in weeks for i in w["headlines"]), key=lambda i: (-i["k"], i["d"]))
    seen, out = set(), []
    for i in items:
        if i["t"].lower()[:60] not in seen:
            seen.add(i["t"].lower()[:60])
            out.append(i)
    return out[:n]


def paras(text):
    return "".join(f"<p>{esc(p)}</p>" for p in text.split("\n\n") if p.strip())


def week_body(w):
    b = f'<h1>Week ending {w["week_ending"]}</h1>'
    if w["summary"]:
        b += f'<div class="card">{paras(w["summary"])}<p class="src">AI-generated from the headlines and data below.</p></div>'
    b += "<h2>Markets (week over week)</h2>" + market_table(w["markets"], "Week")
    return b + "<h2>Top headlines</h2>" + headline_list(w["headlines"])


def period_body(title, weeks, label, children_html=""):
    b = f"<h1>{esc(title)}</h1><p class=\"src\">{len(weeks)} weekly snapshots</p>"
    b += f"<h2>Markets ({label})</h2>" + market_table(agg(weeks), label) + children_html
    b += "<h2>Most-covered headlines</h2>" + headline_list(top_items(weeks, 10))
    sums = [(w["week_ending"], w["summary"]) for w in weeks if w["summary"]]
    if sums:
        b += "<h2>Weekly summaries</h2>" + "".join(f'<div class="card"><b>{d}</b>{paras(s)}</div><br>' for d, s in sums)
    return b


def write(path, text):
    path = DOCS / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def build():
    weeks = sorted((json.loads(p.read_text()) for p in (DATA / "weeks").glob("*.json")), key=lambda w: w["week_ending"]) \
        if (DATA / "weeks").exists() else []
    t = CFG["site_title"]
    if not weeks:
        write("index.html", shell(t, f"<h1>{esc(t)}</h1><p>No weekly snapshots yet.</p>"))
        write("archive.html", shell(t, "<h1>Archive</h1><p>Empty.</p>"))
        return
    for w in weeks:
        write(f"weeks/{w['week_ending']}.html", shell(f"Week ending {w['week_ending']}", week_body(w), "../"))
    write("index.html", shell(t, week_body(weeks[-1])))
    months, years = {}, {}
    for w in weeks:
        months.setdefault(w["week_ending"][:7], []).append(w)
        years.setdefault(w["week_ending"][:4], []).append(w)
    for ym, ws in months.items():
        d = datetime.strptime(ym, "%Y-%m").strftime("%B %Y")
        rows = "".join(f'<tr><td><a href="../weeks/{w["week_ending"]}.html">{w["week_ending"]}</a></td>' +
                       (lambda m: f'<td class="{"up" if chg(m, m["prev"], m["close"])[0] >= 0 else "down"}">{chg(m, m["prev"], m["close"])[1]}</td>' if m else "<td>–</td>")(w["markets"].get("sp500"))
                       + "</tr>" for w in ws)
        kids = f'<h2>Weeks</h2><div class="scroll"><table><tr><th>Week ending</th><th>S&amp;P 500</th></tr>{rows}</table></div>'
        write(f"months/{ym}.html", shell(d, period_body(f"{d} summary", ws, "Month", kids), "../"))
    for y, ws in years.items():
        ms = sorted({w["week_ending"][:7] for w in ws})
        rows = ""
        for ym in ms:
            mw = months[ym]
            sp = agg(mw).get("sp500")
            cell = "–" if not sp else f'<span class="{"up" if chg(sp, sp["prev"], sp["close"])[0] >= 0 else "down"}">{chg(sp, sp["prev"], sp["close"])[1]}</span>'
            tops = top_items(mw, 3)
            rows += (f'<tr><td><a href="../months/{ym}.html">{datetime.strptime(ym, "%Y-%m").strftime("%B")}</a></td><td>{cell}</td></tr>')
        kids = f'<h2>By month</h2><div class="scroll"><table><tr><th>Month</th><th>S&amp;P 500</th></tr>{rows}</table></div>'
        write(f"years/{y}.html", shell(f"{y} summary", period_body(f"{y} summary", ws, "Year", kids), "../"))
    arch = "<h1>Archive</h1><h2>Years</h2><ul>" + "".join(f'<li><a href="years/{y}.html">{y}</a></li>' for y in sorted(years, reverse=True)) + "</ul>"
    arch += "<h2>Months</h2><ul>" + "".join(f'<li><a href="months/{m}.html">{datetime.strptime(m, "%Y-%m").strftime("%B %Y")}</a></li>' for m in sorted(months, reverse=True)) + "</ul>"
    arch += "<h2>Weeks</h2><ul>" + "".join(f'<li><a href="weeks/{w["week_ending"]}.html">Week ending {w["week_ending"]}</a></li>' for w in reversed(weeks)) + "</ul>"
    write("archive.html", shell(f"{t} · Archive", arch))
    print(f"built {len(weeks)} weeks, {len(months)} months, {len(years)} years")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    if cmd == "daily":
        collect()
        today = datetime.now(timezone.utc).date()
        if today.weekday() == 5 or os.environ.get("FORCE_WEEKLY"):
            snapshot(last_friday(today))
        build()
    elif cmd == "snapshot":
        snapshot(date.fromisoformat(sys.argv[2]), force=True)
        build()
    else:
        build()
