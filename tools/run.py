#!/usr/bin/env python3
"""Market archive: daily headline collection, weekly snapshots, static site build.

Usage:
  python tools/run.py daily            # collect headlines; snapshot yesterday (+ retry last 2 days); on Saturdays also the week; build
  python tools/run.py day 2026-12-11        # (re)build one day's snapshot
  python tools/run.py snapshot 2026-12-11   # (re)build the weekly snapshot for the week ending that Friday
  python tools/run.py ahead 2026-12-14      # (re)build "The Week Ahead" for the week starting that Monday
  python tools/run.py eod                   # after the close: closing ETF prices + daily analysis for today
  python tools/run.py build            # regenerate docs/ from data/
Standard library only. Optional: GEMINI_API_KEY (+ GEMINI_MODEL) for AI-written weekly summaries.
"""
import csv, io, json, math, os, re, sys, time, html
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA, DOCS = ROOT / "data", ROOT / "docs"
CFG = json.loads((ROOT / "config.json").read_text())
DEFAULT_ETFS = [
    {"s": "SPY", "tracks": "S&P 500", "name": "SPDR S&P 500 ETF Trust", "tv": "AMEX:SPY"},
    {"s": "QQQ", "tracks": "Nasdaq-100", "name": "Invesco QQQ Trust", "tv": "NASDAQ:QQQ"},
    {"s": "DIA", "tracks": "Dow Jones Industrials", "name": "SPDR Dow Jones Industrial Average ETF", "tv": "AMEX:DIA"},
    {"s": "IWM", "tracks": "Small caps (Russell 2000)", "name": "iShares Russell 2000 ETF", "tv": "AMEX:IWM"},
    {"s": "GLD", "tracks": "Gold", "name": "SPDR Gold Shares", "tv": "AMEX:GLD"},
    {"s": "USO", "tracks": "Crude oil", "name": "United States Oil Fund", "tv": "AMEX:USO"},
    {"s": "TLT", "tracks": "Long-term Treasuries", "name": "iShares 20+ Year Treasury Bond ETF", "tv": "NASDAQ:TLT"},
]


def load_etfs():
    return CFG.get("etfs") or DEFAULT_ETFS


UA = {"User-Agent": "market-archive/1.0 (personal project)"}
try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:                      # fallback: fixed EST if tz data is missing
    ET = timezone(timedelta(hours=-5))


def et_today():
    return datetime.now(ET).date()


def et_range(d0, d1):
    """UTC start/end of the Eastern-time calendar days d0..d1 (inclusive)."""
    mid = datetime.min.time()
    return (datetime.combine(d0, mid, ET).astimezone(timezone.utc),
            datetime.combine(d1 + timedelta(days=1), mid, ET).astimezone(timezone.utc))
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
        rows = [[o["date"], o["value"]] for o in json.loads(get(url, timeout=15))["observations"]]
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


def fetch_day_markets(day):
    """Markets that have an observation exactly on `day` (so weekends/holidays come back empty)."""
    res, fails = {}, 0
    for m in CFG["markets"]:
        try:
            vals = fred(m["fred"], (day - timedelta(days=10)).isoformat(), day.isoformat())
            fails = 0
            if len(vals) >= 2 and vals[-1][0] == day:
                res[m["id"]] = {"label": m["label"], "kind": m["kind"], "close": vals[-1][1], "prev": vals[-2][1]}
        except Exception as e:
            print(f"market failed: {m['id']}: {e}", file=sys.stderr)
            fails += 1
            if fails >= 2:
                break
    return res


def market_snapshot(friday):
    res, fails = {}, 0
    for m in CFG["markets"]:
        try:
            vals = fred(m["fred"], (friday - timedelta(days=21)).isoformat(), friday.isoformat())
            close = [v for d, v in vals if d <= friday]
            prev = [v for d, v in vals if d <= friday - timedelta(days=7)]
            if close and prev:
                res[m["id"]] = {"label": m["label"], "kind": m["kind"], "close": close[-1], "prev": prev[-1]}
            fails = 0
        except Exception as e:
            print(f"market failed: {m['id']}: {e}", file=sys.stderr)
            fails += 1
            if fails >= 2:
                break
    return res


# ---------- weekly snapshot ----------
def gemini(prompt, as_json=False):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return ""
    model = os.environ.get("GEMINI_MODEL") or CFG["gemini_model"]
    payload = {"contents": [{"parts": [{"text": prompt}]}]}
    if as_json:
        payload["generationConfig"] = {"responseMimeType": "application/json"}
    body = json.dumps(payload).encode()
    try:
        raw = get(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                  headers={"Content-Type": "application/json", "x-goog-api-key": key}, data=body, timeout=60)
        return json.loads(raw)["candidates"][0]["content"]["parts"][0]["text"].strip()
    except Exception as e:
        print(f"AI summary failed: {e}", file=sys.stderr)
        return ""


RULES = "Use ONLY the numbers and text below. Do not invent facts, figures or causes. Neutral tone, plain prose, no headings or bullets."


def nums(markets, prev_label):
    return "\n".join(f"{m['label']}: {m['close']:.2f} ({prev_label} {m['prev']:.2f})" for m in markets.values())


def heads(items):
    return "\n".join(f"- {i['t']} ({i['s']})" for i in items)


def pick(pool, n):
    pool = sorted(pool, key=lambda i: (-i["k"], i["d"]))
    top, seen = [], set()
    for i in pool:
        key = i["t"].lower()[:60]
        if key not in seen:
            seen.add(key)
            top.append(i)
    return top[:n]


def pool_between(start, end):
    pool = [i for m in {start.strftime("%Y-%m"), end.strftime("%Y-%m")} for i in read_pool(m)]
    return [i for i in pool if start <= datetime.fromisoformat(i["d"]) < end]


def day_path(day):
    return DATA / "days" / f"{day.isoformat()}.json"


def load_days():
    d = DATA / "days"
    return sorted((json.loads(p.read_text()) for p in d.glob("*.json")), key=lambda r: r["date"]) if d.exists() else []


def parse_day(txt):
    if not txt:
        return "", None
    try:
        j = json.loads(re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.M).strip())
        t = int(j["tone"]) if j.get("tone") is not None else None
        return str(j.get("summary", "")).strip(), (t if t is not None and 0 <= t <= 100 else None)
    except Exception:
        return txt.strip(), None


def ensure_day(day, force=False):
    """Create or complete a day's snapshot. Safe to call repeatedly; only fills what's missing."""
    p = day_path(day)
    if p.exists() and not force:
        rec = json.loads(p.read_text())
    else:
        start, end = et_range(day, day)
        rec = {"date": day.isoformat(), "markets": {}, "summary": "",
               "headlines": pick(pool_between(start, end), CFG.get("day_top_n", 8))}
    before = json.dumps(rec, sort_keys=True)
    weekday = day.weekday() < 5
    if weekday and not rec["markets"]:
        rec["markets"] = fetch_day_markets(day)
    if weekday and not rec["summary"] and rec["markets"] and rec["headlines"]:
        rec["summary"], tone = parse_day(gemini(
            "Respond with ONLY a JSON object with two keys. \"summary\": one short paragraph (under 90 words) recapping this day in "
            "financial markets. \"tone\": an integer 0-100 rating the overall tone of the headlines (0 = extremely fearful or "
            "pessimistic, 50 = neutral, 100 = extremely optimistic). " + RULES +
            f"\n\nMARKETS\n{nums(rec['markets'], 'previous close')}\n\nHEADLINES\n{heads(rec['headlines'])}", as_json=True))
        if tone is not None:
            rec["news_tone"] = tone
    if json.dumps(rec, sort_keys=True) != before or (not p.exists() and (rec["headlines"] or rec["markets"])):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(rec, indent=1))
        print(f"wrote {p}")


def snapshot(friday, force=False):
    out = DATA / "weeks" / f"{friday.isoformat()}.json"
    if out.exists() and not force:
        print("snapshot exists, skipping")
        return
    start, end = et_range(friday - timedelta(days=6), friday)
    top = pick(pool_between(start, end), CFG["top_n"])
    markets = market_snapshot(friday)
    dsum = [(r["date"], r["summary"]) for r in load_days()
            if friday - timedelta(days=6) <= date.fromisoformat(r["date"]) <= friday and r["summary"]]
    summary = ""
    if markets or top:
        src = ("DAILY SUMMARIES\n" + "\n".join(f"{d}: {t}" for d, t in dsum)) if dsum else f"HEADLINES\n{heads(top)}"
        summary = gemini("Write a neutral two-paragraph recap (under 150 words) of this past week in financial markets. " + RULES +
                         f"\n\nWEEKLY MARKET MOVES\n{nums(markets, 'prior week')}\n\n{src}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"week_ending": friday.isoformat(), "markets": markets,
                               "summary": summary, "headlines": top}, indent=1))
    print(f"wrote {out}")


# ---------- sentiment gauge (own index: 5 market indicators, percentile-scored vs trailing ~2 years) ----------
SENT_PATH = DATA / "sentiment.json"
SENT = {}
ZONES = [(0, 25, "#b3321f"), (25, 45, "#e07b39"), (45, 55, "#9a9a92"), (55, 75, "#7bb661"), (75, 100, "#1a7f4b")]


def label(s):
    return ("Extreme fear" if s < 25 else "Fear" if s < 45 else "Neutral" if s <= 55 else "Greed" if s <= 75 else "Extreme greed")


def load_sent():
    return json.loads(SENT_PATH.read_text()) if SENT_PATH.exists() else {}


def pct_rank(vals, i, win=504):
    if vals[i] is None:
        return None
    w = [v for v in vals[max(0, i - win + 1): i + 1] if v is not None]
    return 100 * sum(1 for v in w if v <= vals[i]) / len(w) if len(w) >= 120 else None


def compute_sentiment(ser):
    dates = [d for d, _ in ser["SP500"]]
    sp = [v for _, v in ser["SP500"]]

    def al(sid):
        m, last, out = dict(ser[sid]), None, []
        for d in dates:
            last = m.get(d, last)
            out.append(last)
        return out

    vix, hy, y = al("VIXCLS"), al("BAMLH0A0HYM2"), al("DGS10")
    n = len(sp)
    mom, strg, vol, junk, safe = ([None] * n for _ in range(5))
    for i in range(n):
        if i >= 124:
            mom[i] = sp[i] / (sum(sp[i - 124: i + 1]) / 125) - 1          # price vs 125-day average
        if i >= 251:
            w = sp[i - 251: i + 1]
            if max(w) > min(w):
                strg[i] = (sp[i] - min(w)) / (max(w) - min(w))               # position in 52-week range
        if i >= 49 and None not in vix[i - 49: i + 1]:
            vol[i] = -(vix[i] / (sum(vix[i - 49: i + 1]) / 50) - 1)          # VIX vs 50-day avg (inverted)
        if hy[i] is not None:
            junk[i] = -hy[i]                                                  # high-yield spread (inverted)
        if i >= 20 and y[i] is not None and y[i - 20] is not None:
            safe[i] = (sp[i] / sp[i - 20] - 1) + 8 * (y[i] - y[i - 20]) / 100   # 20-day stock return minus est. bond return
    comps = {"Market momentum": mom, "Price strength": strg, "Volatility": vol,
             "Junk bond demand": junk, "Safe haven demand": safe}
    out = {}
    for i, d in enumerate(dates):
        c = {k: round(r, 1) for k, v in comps.items() if (r := pct_rank(v, i)) is not None}
        if len(c) >= 3:
            out[d] = {"score": round(sum(c.values()) / len(c), 1), "c": c}
    return out


PRICES_PATH = DATA / "prices.json"
PRICES = {}


def load_prices():
    return json.loads(PRICES_PATH.read_text()) if PRICES_PATH.exists() else {}


def update_sentiment(end, wanted=(), backfill=None):
    need = ["SP500", "VIXCLS", "BAMLH0A0HYM2", "DGS10"]
    ser = {}
    for sid in need:
        try:
            ser[sid] = fred(sid, (end - timedelta(days=2700)).isoformat(), end.isoformat())
        except Exception as e:
            print(f"sentiment data failed: {sid}: {e}", file=sys.stderr)
            return
    for sid in {m["fred"] for m in CFG["markets"]} - set(need):      # extra series are only used for chart overlays
        try:
            ser[sid] = fred(sid, (end - timedelta(days=2700)).isoformat(), end.isoformat())
        except Exception as e:
            print(f"overlay data failed: {sid}: {e}", file=sys.stderr)
    lookup = {sid: dict(v) for sid, v in ser.items()}

    def at(sid, d):
        for k in range(6):
            v = lookup[sid].get(d - timedelta(days=k))
            if v is not None:
                return round(v, 2)

    def selected(d):
        return d in wanted or (backfill and d >= end - timedelta(days=backfill))

    store, px, n, npx = load_sent(), load_prices(), 0, 0
    for d, rec in compute_sentiment(ser).items():
        if not selected(d):
            continue
        if store.get(d.isoformat()) != rec:
            store[d.isoformat()] = rec
            n += 1
        row = {m["id"]: at(m["fred"], d) for m in CFG["markets"] if m["fred"] in lookup}
        row = {k: v for k, v in row.items() if v is not None}
        if row and px.get(d.isoformat()) != row:
            px[d.isoformat()] = row
            npx += 1
    for path, obj, cnt in ((SENT_PATH, store, n), (PRICES_PATH, px, npx)):
        if cnt:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(dict(sorted(obj.items())), separators=(",", ":")))
    print(f"sentiment: {n} entries added/updated; prices: {npx}")


def pt(s, r):
    a = math.pi * (1 - s / 100)
    return 100 + r * math.cos(a), 100 - r * math.sin(a)


def gauge_svg(score):
    arcs = ""
    for a, b, c in ZONES:
        (x1, y1), (x2, y2) = pt(a, 80), pt(b, 80)
        arcs += f'<path d="M{x1:.1f} {y1:.1f} A80 80 0 0 1 {x2:.1f} {y2:.1f}" stroke="{c}" stroke-width="14" fill="none"/>'
    nx, ny = pt(score, 62)
    return (f'<svg viewBox="0 0 200 122" width="260" role="img" aria-label="Sentiment {score:.0f} of 100, {label(score)}">{arcs}'
            f'<line x1="100" y1="100" x2="{nx:.1f}" y2="{ny:.1f}" stroke="currentColor" stroke-width="3" stroke-linecap="round"/>'
            f'<circle cx="100" cy="100" r="5" fill="currentColor"/>'
            f'<text x="100" y="120" text-anchor="middle" font-size="18" font-weight="700" fill="currentColor" font-family="system-ui,sans-serif">{score:.0f}</text></svg>')


def sentiment_block(day, rec=None, title="Market sentiment"):
    s = SENT.get(day)
    if not s:
        return ""
    rows = "".join(f"<tr><td>{esc(k)}</td><td>{v:.0f}</td><td>{label(v)}</td></tr>" for k, v in s["c"].items())
    tone = ""
    if rec and rec.get("news_tone") is not None:
        tone = f'<p class="src">AI news tone (from headlines, experimental): <b>{rec["news_tone"]}/100</b> · {label(rec["news_tone"])}</p>'
    return (f'<h2>{esc(title)}</h2><div class="card" style="text-align:center">' + gauge_svg(s["score"]) +
            f'<div><b>{label(s["score"])}</b></div></div><div class="scroll"><table><tr><th>Indicator</th><th>Score</th><th>Reading</th></tr>{rows}</table></div>' +
            tone + '<p class="src">Our own gauge (not CNN’s): each indicator is ranked against the past ~2 years, '
            '0 = extreme fear, 100 = extreme greed, then averaged.</p>')


SPARK_JS = r"""
(function(){
const P=__DATA__, Z=__ZONES__, M=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const box=document.getElementById('sc'), tip=document.getElementById('sctip');
const W=720,H=300,L=34,R=58,T=12,B=30; const st={range:90,on:new Set(P.def)};
const lab=v=>v<25?'Extreme fear':v<45?'Fear':v<=55?'Neutral':v<=75?'Greed':'Extreme greed';
const fmtD=d=>new Date(d+'T12:00:00Z').toLocaleDateString(undefined,{weekday:'short',month:'short',day:'numeric',year:'numeric',timeZone:'UTC'});
const raw=(id,v)=>P.kinds[id]==='yield'?v.toFixed(2)+'%':v.toLocaleString(undefined,{maximumFractionDigits:2});
const chg=(id,v,b)=>P.kinds[id]==='yield'?(((v-b)*100>=0?'+':'')+((v-b)*100).toFixed(0)+' bp'):((v>=b?'+':'')+((v/b-1)*100).toFixed(1)+'%');
function draw(){
  const N=P.d.length, n=Math.min(st.range,N), o=N-n, dates=P.d.slice(o), iw=W-L-R;
  const x=i=>L+(n<2?0:i*iw/(n-1)), ys=v=>T+(100-v)*(H-T-B)/100, ph=H-T-B;
  const sent=st.on.has('sent'), sel=P.ids.filter(id=>st.on.has(id));
  const single=!sent&&sel.length===1, multi=!sent&&sel.length>1;   // no sentiment: one market gets its own scale, several get none
  const base={}, ser={}; let lo=Infinity, hi=-Infinity;
  sel.forEach(id=>{const a=P.m[id].slice(o), b=a.find(v=>v!=null); base[id]=b;
    ser[id]=a.map(v=>(v==null||!b)?null:(single?v:v/b*100)); ser[id].forEach(v=>{if(v!=null){lo=Math.min(lo,v);hi=Math.max(hi,v);}});});
  const hasM=isFinite(lo); if(hasM){const pad=(hi-lo)*.08||1; lo-=pad; hi+=pad;}
  const yr=v=>T+(hi-v)/(hi-lo)*ph;
  let s='';
  if(sent){Z.forEach(z=>{s+='<rect x="'+L+'" y="'+ys(z[1])+'" width="'+iw+'" height="'+(ys(z[0])-ys(z[1]))+'" fill="'+z[2]+'" opacity=".14"/>'});
    [0,25,50,75,100].forEach(v=>{s+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+ys(v)+'" y2="'+ys(v)+'" stroke="var(--line)"/><text x="'+(L-6)+'" y="'+(ys(v)+4)+'" text-anchor="end" font-size="11" fill="var(--mute)">'+v+'</text>'});}
  if(hasM){
    const cap=t=>'<text x="'+(W-4)+'" y="'+(T-2)+'" font-size="9" fill="var(--mute)" text-anchor="end">'+t+'</text>';
    if(multi){s+=cap('rebased to range start (no scale)');}
    else{const id1=sel[0], yl=single&&P.kinds[id1]==='yield', rg=hi-lo;
      const dec=single?(yl?2:(rg<10?2:rg<100?1:0)):(rg<10?1:0);
      for(let k=0;k<5;k++){const v=lo+k*rg/4; if(!sent) s+='<line x1="'+L+'" x2="'+(W-R)+'" y1="'+yr(v)+'" y2="'+yr(v)+'" stroke="var(--line)"/>';
        s+='<text x="'+(W-R+6)+'" y="'+(yr(v)+4)+'" font-size="11" fill="var(--mute)">'+v.toLocaleString(undefined,{minimumFractionDigits:dec,maximumFractionDigits:dec})+(yl?'%':'')+'</text>';}
      s+=cap(single?P.labels[id1]:'rebased to 100');}}
  if(!sent&&!hasM) s+='<text x="'+W/2+'" y="'+H/2+'" text-anchor="middle" fill="var(--mute)" font-size="13">Select a series above</text>';
  const cand=[];
  dates.forEach((dt,i)=>{const m=dt.slice(0,7); if(i===0||m!==dates[i-1].slice(0,7)){
    const mo=+m.slice(5)-1, lbl=M[mo]+((mo===0||i===0)?" '"+m.slice(2,4):'');
    s+='<line x1="'+x(i)+'" x2="'+x(i)+'" y1="'+T+'" y2="'+(H-B)+'" stroke="var(--line)" stroke-dasharray="2 3"/>';
    const w=lbl.length*6.4, a=i===0?'start':'middle', l=a==='start'?x(i):x(i)-w/2;
    cand.push({x:x(i),lbl,a,l,r:l+w,jan:mo===0});}});
  const keep=[];   // drop labels that would overlap; a January label (with the year) wins over a neighbour
  cand.forEach(c=>{const p=keep[keep.length-1];
    if(!p||c.l>p.r+6) keep.push(c);
    else if(c.jan&&!p.jan){keep.pop(); const q=keep[keep.length-1]; if(!q||c.l>q.r+6) keep.push(c); else keep.push(p);}});
  keep.forEach(c=>{s+='<text x="'+c.x+'" y="'+(H-10)+'" font-size="11" fill="var(--mute)" text-anchor="'+c.a+'">'+c.lbl+'</text>';});
  const path=(arr,f)=>{let d='',pen=false;arr.forEach((v,i)=>{if(v==null){pen=false;return;}d+=(pen?'L':'M')+x(i).toFixed(1)+','+f(v).toFixed(1);pen=true;});return d;};
  sel.forEach(id=>{s+='<path d="'+path(ser[id],yr)+'" fill="none" stroke="'+P.colors[id]+'" stroke-width="1.6" stroke-linejoin="round"/>';});
  if(sent){s+='<path d="'+path(P.s.slice(o),ys)+'" fill="none" stroke="var(--acc)" stroke-width="2.4" stroke-linejoin="round"/>';}
  s+='<line id="scx" y1="'+T+'" y2="'+(H-B)+'" stroke="var(--ink)" stroke-opacity=".5" visibility="hidden"/>';
  box.innerHTML='<svg viewBox="0 0 '+W+' '+H+'" width="100%" style="touch-action:pan-y;display:block" role="img" aria-label="Sentiment history chart">'+s+'</svg>';
  const svg=box.firstChild, cx=svg.querySelector('#scx');
  function move(e){const r=svg.getBoundingClientRect(), px=(e.clientX-r.left)*W/r.width;
    const i=Math.max(0,Math.min(n-1,Math.round((px-L)/iw*(n-1))));
    cx.setAttribute('x1',x(i));cx.setAttribute('x2',x(i));cx.setAttribute('visibility','visible');
    let h='<b>'+fmtD(dates[i])+'</b>';
    if(sent){const v=P.s[o+i];h+='<br><span style="color:var(--acc)">&#9632;</span> Sentiment '+Math.round(v)+' &middot; '+lab(v);}
    sel.forEach(id=>{const v=P.m[id][o+i]; if(v!=null&&base[id]) h+='<br><span style="color:'+P.colors[id]+'">&#9632;</span> '+P.labels[id]+' '+raw(id,v)+' ('+chg(id,v,base[id])+')';});
    tip.innerHTML=h;tip.style.display='block';
    const bx=box.getBoundingClientRect(), tx=e.clientX-bx.left, tw=tip.offsetWidth;
    tip.style.left=Math.min(Math.max(tx-tw/2,0),bx.width-tw)+'px';}
  function out(){cx.setAttribute('visibility','hidden');tip.style.display='none';}
  svg.addEventListener('pointermove',move);svg.addEventListener('pointerdown',move);svg.addEventListener('pointerleave',out);
}
document.querySelectorAll('#scbtn button').forEach(b=>b.addEventListener('click',()=>{st.range=+b.dataset.n;
  document.querySelectorAll('#scbtn button').forEach(x=>x.setAttribute('aria-pressed',x===b));draw();}));
document.querySelectorAll('#scchk input').forEach(c=>c.addEventListener('change',()=>{if(c.checked)st.on.add(c.dataset.id);else st.on.delete(c.dataset.id);draw();}));
draw();
})();
"""

COLORS = ["#e07b39", "#8e5bd1", "#1a9e8f", "#c2397a", "#b8921a", "#3b8ed0", "#d9534f"]


def spark(max_points=1300):
    items = sorted(SENT.items())[-max_points:]
    if len(items) < 3:
        return ""
    dates = [d for d, _ in items]
    m, labels, kinds, colors = {}, {}, {}, {}
    for k, mk in enumerate(CFG["markets"]):
        arr, last = [], None
        for d in dates:
            v = PRICES.get(d, {}).get(mk["id"])
            last = v if v is not None else last                      # carry the last known value over gaps
            arr.append(last)
        if any(v is not None for v in arr):
            m[mk["id"]] = arr
            labels[mk["id"]], kinds[mk["id"]], colors[mk["id"]] = mk["label"], mk["kind"], COLORS[k % len(COLORS)]
    ids = list(m)
    P = {"d": dates, "s": [v["score"] for _, v in items], "m": m, "ids": ids, "labels": labels, "kinds": kinds,
         "colors": colors, "def": ["sent"] + (["sp500"] if "sp500" in m else [])}
    ranges, btn = ((90, "90D"), (180, "6M"), (252, "1Y"), (756, "3Y")), ""
    for k, (n, t) in enumerate(ranges):
        if k == 0 or len(items) > ranges[k - 1][0] * 1.15:      # only offer a range that shows more than the previous one
            btn += f'<button data-n="{n}" aria-pressed="{"true" if n == 90 else "false"}">{t}</button>'
    chk = ('<label><input type="checkbox" data-id="sent" checked><i style="background:var(--acc)"></i>Sentiment</label>' +
           "".join(f'<label><input type="checkbox" data-id="{i}"{" checked" if i in P["def"] else ""}><i style="background:{colors[i]}"></i>{esc(labels[i])}</label>' for i in ids))
    note = ("Tick markets to overlay them (right axis, rebased to 100 at the start of the range). " if ids else
            "Market overlays appear after the next backfill. ")
    return ('<h2>Sentiment history</h2><div class="card" style="position:relative">'
            f'<div id="scbtn" class="btns">{btn}</div><div id="scchk" class="chk">{chk}</div>'
            '<div id="sc" style="position:relative"></div><div id="sctip" class="tip"></div>'
            '<noscript><p class="src">Enable JavaScript to see the interactive chart.</p></noscript>'
            f'<p class="src">Hover or tap for daily values. {note}Shaded bands: extreme fear (0–25), fear, neutral (45–55), greed, extreme greed (75–100).</p></div>'
            f'<script>{SPARK_JS.replace("__DATA__", json.dumps(P, separators=(",", ":"))).replace("__ZONES__", json.dumps([[a, b, c] for a, b, c in ZONES]))}</script>')


def sent_line(start, end):
    v = [x["score"] for d, x in SENT.items() if start <= date.fromisoformat(d) <= end]
    if not v:
        return ""
    a = sum(v) / len(v)
    return f'<p class="src">Average market sentiment: <b>{a:.0f} ({label(a)})</b> · range {min(v):.0f}–{max(v):.0f} · {len(v)} trading days</p>'


# ---------- The Week Ahead (Sundays) ----------
KEY_RELEASES = ["employment situation", "consumer price index", "producer price index", "gross domestic product",
                "personal income and outlays", "retail sales", "advance monthly sales", "industrial production",
                "housing starts", "new residential", "unemployment insurance weekly claims", "fomc", "job openings",
                "existing home sales", "consumer sentiment", "durable goods", "employment cost", "beige book"]


def fred_calendar(start, end):
    """Key scheduled US data releases from the FRED release calendar (needs FRED_API_KEY)."""
    key = os.environ.get("FRED_API_KEY")
    if not key:
        return []
    url = ("https://api.stlouisfed.org/fred/releases/dates?"
           f"api_key={key}&file_type=json&realtime_start={start.isoformat()}&realtime_end={end.isoformat()}"
           "&include_release_dates_with_no_data=true&order_by=release_date&sort_order=asc&limit=1000")
    try:
        rows = json.loads(get(url, timeout=20)).get("release_dates", [])
    except Exception as e:
        print(f"release calendar failed: {e}", file=sys.stderr)
        return []
    words = [w.lower() for w in CFG.get("calendar_keywords", KEY_RELEASES)]
    out, seen = [], set()
    for r in rows:
        name, d = r.get("release_name", ""), r.get("date", "")
        if start.isoformat() <= d <= end.isoformat() and any(w in name.lower() for w in words) and (d, name) not in seen:
            seen.add((d, name))
            out.append({"date": d, "name": name})
    return out


def week_ahead(monday, force=False):
    out = DATA / "ahead" / f"{monday.isoformat()}.json"
    if out.exists() and not force:
        print("week ahead exists, skipping")
        return
    events = fred_calendar(monday, monday + timedelta(days=4))
    wd = DATA / "weeks"
    files = sorted(wd.glob("*.json")) if wd.exists() else []
    parts = []
    if files:
        w = json.loads(files[-1].read_text())
        if w["markets"]:
            parts.append("LAST WEEK'S MARKET MOVES\n" + nums(w["markets"], "prior week"))
        if w["summary"]:
            parts.append("LAST WEEK'S RECAP\n" + w["summary"])
        if w["headlines"]:
            parts.append("RECENT HEADLINES\n" + heads(w["headlines"][:10]))
    sent = load_sent()
    if sent:
        k = max(sent)
        parts.append(f"MARKET SENTIMENT GAUGE ({k}): {sent[k]['score']:.0f}/100, {label(sent[k]['score'])}")
    parts.append("SCHEDULED DATA RELEASES NEXT WEEK\n" + ("\n".join(f"- {e['date']}: {e['name']}" for e in events) if events else "(none supplied)"))
    summary = gemini("Write 'The Week Ahead', a neutral analysis (under 200 words, two short paragraphs) for the coming trading week: "
                     "the themes investors may be watching and, in general terms, why the scheduled releases matter. Do not predict prices "
                     "or outcomes. Mention a scheduled event only if it appears in the list below. " + RULES + "\n\n" + "\n\n".join(parts))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"week_start": monday.isoformat(), "events": events, "summary": summary}, indent=1))
    print(f"wrote {out}")


def tomorrow_preview(target, force=False):
    """Short preview of `target` (the next calendar day), written on Monday-Thursday runs."""
    out = DATA / "tomorrow" / f"{target.isoformat()}.json"
    if out.exists() and not force:
        print("tomorrow preview exists, skipping")
        return
    events = fred_calendar(target, target)
    days = load_days()
    parts = []
    recap = next((r for r in reversed(days) if r["summary"]), None)
    if recap:
        parts.append(f"MOST RECENT TRADING-DAY RECAP ({recap['date']})\n{recap['summary']}\n{nums(recap['markets'], 'previous close')}")
    latest = next((r for r in reversed(days) if r["headlines"]), None)
    if latest:
        parts.append("LATEST HEADLINES\n" + heads(latest["headlines"][:8]))
    sent = load_sent()
    if sent:
        k = max(sent)
        parts.append(f"MARKET SENTIMENT GAUGE ({k}): {sent[k]['score']:.0f}/100, {label(sent[k]['score'])}")
    parts.append(f"SCHEDULED DATA RELEASES ON {target.isoformat()}\n" + ("\n".join(f"- {e['name']}" for e in events) if events else "(none supplied)"))
    summary = gemini("Write 'Upcoming Tomorrow', a neutral preview (under 110 words, one short paragraph) of what investors may be watching "
                     f"on {target.strftime('%A, %B %d')}. Explain in general terms why any scheduled releases matter. Do not predict prices or "
                     "outcomes. Mention a scheduled event only if it appears in the list below. " + RULES + "\n\n" + "\n\n".join(parts))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"date": target.isoformat(), "events": events, "summary": summary}, indent=1))
    print(f"wrote {out}")


# ---------- today's page: "Market Today" (morning) and end-of-day update (after the close) ----------
def refresh_headlines(day):
    """Once a day is over, replace its headline list with the full day's."""
    p = day_path(day)
    if not p.exists():
        return
    rec = json.loads(p.read_text())
    start, end = et_range(day, day)
    hl = pick(pool_between(start, end), CFG.get("day_top_n", 8))
    if hl and hl != rec["headlines"]:
        rec["headlines"] = hl
        p.write_text(json.dumps(rec, indent=1))
        print(f"refreshed headlines for {day}")


def attach_market_today(rec, day):
    """Re-use the outlook written the day before: Week Ahead on Mondays, Upcoming Tomorrow on Tuesday-Friday."""
    if rec.get("market_today") or day.weekday() > 4:
        return
    src, kind = ((DATA / "ahead" / f"{day.isoformat()}.json", "ahead") if day.weekday() == 0
                 else (DATA / "tomorrow" / f"{day.isoformat()}.json", "tomorrow"))
    if src.exists():
        j = json.loads(src.read_text())
        events = [e for e in j["events"] if e.get("date", day.isoformat()) == day.isoformat()]
        rec["market_today"] = {"summary": j["summary"], "events": events, "source": kind}


def ensure_today(day):
    p = day_path(day)
    if p.exists():
        rec = json.loads(p.read_text())
    else:
        start, end = et_range(day, day)
        rec = {"date": day.isoformat(), "markets": {}, "summary": "",
               "headlines": pick(pool_between(start, end), CFG.get("day_top_n", 8))}
    before = json.dumps(rec, sort_keys=True)
    attach_market_today(rec, day)
    if not p.exists() or json.dumps(rec, sort_keys=True) != before:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(rec, indent=1))
        print(f"wrote {p}")


def eod_quotes(day):
    """Closing ETF quotes from Alpha Vantage (free key: 25 calls/day, 5/min). Returns [] if today's close isn't published yet."""
    key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if not key:
        print("ALPHAVANTAGE_API_KEY not set; skipping closing prices", file=sys.stderr)
        return []
    out = []
    for k, e in enumerate(load_etfs()):
        if k:
            time.sleep(13)                     # stay under 5 calls per minute
        try:
            raw = json.loads(get(f"https://www.alphavantage.co/query?function=GLOBAL_QUOTE&symbol={e['s']}&apikey={key}", timeout=20))
            q = raw.get("Global Quote") or {}
            if q.get("07. latest trading day") != day.isoformat():
                print(f"{e['s']}: close for {day} not available yet ({str(raw)[:100]})", file=sys.stderr)
                if k == 0:
                    return []                   # first symbol not updated: stop and save quota for the next attempt
                continue
            out.append({"s": e["s"], "tracks": e["tracks"], "name": e["name"], "price": float(q["05. price"]),
                        "chg": float(q["09. change"]), "pct": float(q["10. change percent"].rstrip("%")),
                        "prev": float(q["08. previous close"])})
        except Exception as ex:
            print(f"closing quote failed: {e['s']}: {ex}", file=sys.stderr)
            if k == 0:
                return []
    return out


def eod_run(force=False, now=None):
    now = now or datetime.now(ET)
    day = now.date()
    if not force and (day.weekday() > 4 or now.hour < 16):
        print("not a weekday after the close; skipping")
        return
    p = day_path(day)
    if p.exists():
        rec = json.loads(p.read_text())
        if rec.get("etfs") and rec["summary"]:
            print("end-of-day update already done")
            return
    collect()
    ensure_today(day)
    rec = json.loads(p.read_text())
    etfs = rec.get("etfs") or eod_quotes(day)
    if not etfs:
        print("no closing prices yet; will retry on the next run")
        return
    start, end = et_range(day, day)
    rec["headlines"] = pick(pool_between(start, end), CFG.get("day_top_n", 8)) or rec["headlines"]
    rec["etfs"] = etfs
    if not rec["summary"]:
        lines = "\n".join(f"{q['s']} ({q['tracks']}): {q['price']:.2f}, {q['pct']:+.2f}% on the day" for q in etfs)
        rec["summary"], tone = parse_day(gemini(
            "Respond with ONLY a JSON object with two keys. \"summary\": one short paragraph (under 110 words) recapping today's US market "
            "session. \"tone\": an integer 0-100 rating the overall tone of the headlines (0 = extremely fearful or pessimistic, 50 = neutral, "
            "100 = extremely optimistic). " + RULES +
            f"\n\nETF CLOSING PRICES (funds that track each market)\n{lines}\n\nHEADLINES\n{heads(rec['headlines'])}", as_json=True))
        if tone is not None:
            rec["news_tone"] = tone
    p.write_text(json.dumps(rec, indent=1))
    print(f"wrote end-of-day update for {day}")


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
.btns{display:flex;gap:6px;margin-bottom:8px}.btns button{font:600 .8rem system-ui,sans-serif;padding:4px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--ink);cursor:pointer}.btns button[aria-pressed=true]{background:var(--acc);color:var(--card)}.tip{display:none;position:absolute;top:4px;min-width:150px;white-space:nowrap;pointer-events:none;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:6px 8px;font:.8rem system-ui,sans-serif;z-index:2;margin-top:34px}.etfs{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}.etf{background:var(--card);border:1px solid var(--line);border-left:5px solid var(--line);border-radius:10px;padding:10px 12px;font-family:system-ui,sans-serif}.etf.pos{border-left-color:var(--up)}.etf.neg{border-left-color:var(--down)}.etf-top{display:flex;justify-content:space-between;align-items:center}.etf-top b{font-size:1.15rem}.badge{font-size:.62rem;font-weight:700;letter-spacing:.08em;padding:2px 6px;border-radius:4px;background:var(--acc);color:var(--card)}.etf-track{font-weight:600;font-size:.85rem}.etf-px{font-size:1.35rem;font-weight:700;margin:2px 0}.etf-chg{font-size:.85rem;font-weight:600}.pos .etf-chg{color:var(--up)}.neg .etf-chg{color:var(--down)}.etf-name{font-size:.7rem;color:var(--mute);margin-top:4px}.chk{display:flex;flex-wrap:wrap;gap:6px 14px;margin:6px 0 8px;font:.82rem system-ui,sans-serif}.chk label{display:flex;align-items:center;gap:5px;cursor:pointer}.chk i{width:14px;height:3px;display:inline-block;border-radius:2px}.up{color:var(--up)}.down{color:var(--down)}.src{font:.8rem system-ui,sans-serif;color:var(--mute)}li{margin:.4rem 0}"""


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


def nice(d):
    return datetime.strptime(d, "%Y-%m-%d").strftime("%A, %B %d, %Y").replace(" 0", " ")


def short(d):
    return datetime.strptime(d, "%Y-%m-%d").strftime("%a %b %d").replace(" 0", " ")


def ahead_card(a, link=""):
    ws = datetime.strptime(a["week_start"], "%Y-%m-%d").strftime("%B %d, %Y").replace(" 0", " ")
    head = f'<a href="{link}"><b>Week of {ws}</b></a>' if link else f"<b>Week of {ws}</b>"
    b = f'<div class="card">{head}{paras(a["summary"]) if a["summary"] else "<p>No analysis available.</p>"}'
    if a["events"]:
        b += "<ul>" + "".join(f'<li>{short(e["date"])}: {esc(e["name"])}</li>' for e in a["events"]) + "</ul>"
    return b + '<p class="src">AI-generated from last week’s data and the FRED release calendar. Not a forecast or investment advice.</p></div>'


def tomorrow_card(a, link=""):
    head = f'<a href="{link}"><b>{nice(a["date"])}</b></a>' if link else f'<b>{nice(a["date"])}</b>'
    b = f'<div class="card">{head}{paras(a["summary"]) if a["summary"] else "<p>No analysis available.</p>"}'
    if a["events"]:
        b += "<ul>" + "".join(f'<li>{esc(e["name"])}</li>' for e in a["events"]) + "</ul>"
    return b + '<p class="src">AI-generated from the latest data and the FRED release calendar. Not a forecast or investment advice.</p></div>'


def week_body(w, days=(), prefix=""):
    fri = date.fromisoformat(w["week_ending"])
    b = f'<h1>Week ending {w["week_ending"]}</h1>'
    if w["summary"]:
        b += f'<div class="card">{paras(w["summary"])}<p class="src">AI-generated from the daily summaries and data below.</p></div>'
    b += sent_line(fri - timedelta(days=6), fri)
    b += "<h2>Markets (week over week)</h2>" + market_table(w["markets"], "Week")
    b += "<h2>Top headlines</h2>" + headline_list(w["headlines"])
    if days:
        b += "<h2>Day by day</h2>" + "".join(
            f'<div class="card"><a href="{prefix}days/{d["date"]}.html"><b>{nice(d["date"])}</b></a>{paras(d["summary"])}</div><br>'
            for d in days)
    return b


WIDGET_JS = r"""
(function(){
const theme=matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light';
function add(id,src,cfg){const box=document.getElementById(id); if(!box)return;
  const w=document.createElement('div'); w.className='tradingview-widget-container__widget'; box.appendChild(w);
  const s=document.createElement('script'); s.src='https://s3.tradingview.com/external-embedding/'+src; s.async=true;
  s.text=JSON.stringify(Object.assign({colorTheme:theme,isTransparent:true,locale:'en'},cfg)); box.appendChild(s);}
add('tvtape','embed-widget-ticker-tape.js',{symbols:__TAPE__,showSymbolLogo:false,displayMode:'adaptive'});
add('tvover','embed-widget-market-overview.js',{dateRange:'1D',showChart:false,width:'100%',height:380,showSymbolLogo:false,tabs:[{title:'ETFs',symbols:__OVER__,originalTitle:'ETFs'}]});
})();
"""


def widgets_block():
    etfs = load_etfs()
    tape = [{"proName": e.get("tv") or e["s"], "title": e["s"]} for e in etfs]
    over = [{"s": e.get("tv") or e["s"], "d": f'{e["tracks"]} ({e["s"]})'} for e in etfs]
    js = WIDGET_JS.replace("__TAPE__", json.dumps(tape)).replace("__OVER__", json.dumps(over))
    return ('<h2>Markets now · ETFs (delayed)</h2><div id="tvtape" class="tradingview-widget-container"></div>'
            '<div id="tvover" class="tradingview-widget-container" style="margin-top:10px;min-height:380px"></div>'
            '<p class="src">Delayed quotes from <a href="https://www.tradingview.com/" rel="noopener nofollow" target="_blank">TradingView</a> for '
            'exchange-traded funds (ETFs) that follow each market, so these are fund prices, not index levels. '
            'Replaced by closing prices after the market closes.</p>'
            f'<script>{js}</script>')


def etf_tiles(d):
    tiles = ""
    for q in d["etfs"]:
        up = q["pct"] >= 0
        tiles += (f'<div class="etf {"pos" if up else "neg"}"><div class="etf-top"><b>{esc(q["s"])}</b><span class="badge">ETF</span></div>'
                  f'<div class="etf-track">{esc(q["tracks"])}</div><div class="etf-px">${q["price"]:,.2f}</div>'
                  f'<div class="etf-chg">{"▲ +" if up else "▼ "}{q["pct"]:.2f}% ({q["chg"]:+.2f})</div><div class="etf-name">{esc(q["name"])}</div></div>')
    return (f'<h2>End-of-day ETF prices</h2><div class="etfs">{tiles}</div>'
            '<p class="src">Closing prices for exchange-traded funds (ETFs) that follow each market, so these are fund prices, not index levels. '
            'Data: Alpha Vantage.</p>')


def day_body(d):
    today = et_today().isoformat()
    b = f'<h1>{nice(d["date"])}</h1><p class="src">Covers midnight to midnight, Eastern time.</p>'
    mt = d.get("market_today")
    if mt:
        ev = "<ul>" + "".join(f'<li>{esc(e["name"])}</li>' for e in mt["events"]) + "</ul>" if mt["events"] else ""
        b += (f'<h2>Market Today</h2><div class="card">{paras(mt["summary"]) if mt["summary"] else "<p>No outlook available.</p>"}{ev}'
              '<p class="src">Written the day before, from the weekly outlook and the release calendar. AI-generated; not a forecast or investment advice.</p></div>')
    if d.get("etfs"):
        b += etf_tiles(d)
    elif d["date"] == today and date.fromisoformat(d["date"]).weekday() < 5:
        b += widgets_block()
    if d["summary"]:
        b += f'<h2>Daily analysis</h2><div class="card">{paras(d["summary"])}<p class="src">AI-generated from the closing prices and headlines on this page.</p></div>'
    b += sentiment_block(d["date"], d)
    if d["markets"]:
        b += "<h2>Markets (day over day)</h2>" + market_table(d["markets"], "Day")
    elif d["date"] == today:
        b += '<p class="src">Closing index, yield and commodity figures and the sentiment reading are added the next morning.</p>'
    else:
        b += '<p class="src">No market data for this day (weekend, holiday, or not yet published).</p>'
    return b + "<h2>Headlines</h2>" + (headline_list(d["headlines"]) if d["headlines"] else "<p>None collected yet.</p>")


def period_body(title, weeks, label_, children_html="", rng=None):
    b = f"<h1>{esc(title)}</h1><p class=\"src\">{len(weeks)} weekly snapshots</p>"
    if rng:
        b += sent_line(*rng)
    b += f"<h2>Markets ({label_})</h2>" + market_table(agg(weeks), label_) + children_html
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
    wd = DATA / "weeks"
    weeks = sorted((json.loads(p.read_text()) for p in wd.glob("*.json")), key=lambda w: w["week_ending"]) if wd.exists() else []
    days = load_days()
    SENT.clear()
    SENT.update(load_sent())
    PRICES.clear()
    PRICES.update(load_prices())
    t = CFG["site_title"]
    if not weeks and not days:
        write("index.html", shell(t, f"<h1>{esc(t)}</h1><p>No snapshots yet.</p>"))
        write("archive.html", shell(t, "<h1>Archive</h1><p>Empty.</p>"))
        return
    for d in days:
        write(f"days/{d['date']}.html", shell(nice(d["date"]), day_body(d), "../"))
    for w in weeks:
        fri = date.fromisoformat(w["week_ending"])
        wdays = [d for d in days if fri - timedelta(days=6) <= date.fromisoformat(d["date"]) <= fri and d["summary"]]
        write(f"weeks/{w['week_ending']}.html", shell(f"Week ending {w['week_ending']}", week_body(w, wdays, "../"), "../"))
    ad = DATA / "ahead"
    aheads = sorted((json.loads(p.read_text()) for p in ad.glob("*.json")), key=lambda a: a["week_start"]) if ad.exists() else []
    for a in aheads:
        write(f"ahead/{a['week_start']}.html", shell(f"The Week Ahead {a['week_start']}", f"<h1>The Week Ahead</h1>{ahead_card(a)}", "../"))
    td_ = DATA / "tomorrow"
    tomos = sorted((json.loads(p.read_text()) for p in td_.glob("*.json")), key=lambda a: a["date"]) if td_.exists() else []
    for a in tomos:
        write(f"tomorrow/{a['date']}.html", shell(f"Upcoming Tomorrow {a['date']}", f"<h1>Upcoming Tomorrow</h1>{tomorrow_card(a)}", "../"))
    if days:
        home = day_body(days[-1])
        if SENT and days[-1]["date"] not in SENT:
            k = max(SENT)
            home += sentiment_block(k, None, f"Market sentiment · latest reading, {short(k)}")
        home += spark()
    else:
        home = week_body(weeks[-1])
    if days and weeks:
        lw = weeks[-1]
        home += (f'<h2>Latest weekly recap</h2><div class="card"><a href="weeks/{lw["week_ending"]}.html"><b>Week ending {lw["week_ending"]}</b></a>'
                 f'{paras(lw["summary"])}</div>')
    if aheads:                      # shown Sunday through Friday of that week; the Saturday recap takes over
        ws, td = date.fromisoformat(aheads[-1]["week_start"]), et_today()
        if ws - timedelta(days=1) <= td < ws + timedelta(days=5):
            home += "<h2>The Week Ahead</h2>" + ahead_card(aheads[-1], f"ahead/{aheads[-1]['week_start']}.html")
    if tomos and date.fromisoformat(tomos[-1]["date"]) == et_today() + timedelta(days=1):    # Mon-Thu runs preview Tue-Fri
        home += "<h2>Upcoming Tomorrow</h2>" + tomorrow_card(tomos[-1], f"tomorrow/{tomos[-1]['date']}.html")
    write("index.html", shell(t, home))
    months, years = {}, {}
    for w in weeks:
        months.setdefault(w["week_ending"][:7], []).append(w)
        years.setdefault(w["week_ending"][:4], []).append(w)

    def pct_cell(m):
        if not m:
            return "<td>–</td>"
        v, s_ = chg(m, m["prev"], m["close"])
        return f'<td class="{"up" if v >= 0 else "down"}">{s_}</td>'

    for ym, ws in months.items():
        d = datetime.strptime(ym, "%Y-%m").strftime("%B %Y")
        rows = "".join(f'<tr><td><a href="../weeks/{w["week_ending"]}.html">{w["week_ending"]}</a></td>{pct_cell(w["markets"].get("sp500"))}</tr>' for w in ws)
        kids = f'<h2>Weeks</h2><div class="scroll"><table><tr><th>Week ending</th><th>S&amp;P 500</th></tr>{rows}</table></div>'
        write(f"months/{ym}.html", shell(d, period_body(f"{d} summary", ws, "Month", kids, (date.fromisoformat(ym + "-01"), (date.fromisoformat(ym + "-01") + timedelta(days=32)).replace(day=1) - timedelta(days=1))), "../"))
    for y, ws in years.items():
        rows = "".join(f'<tr><td><a href="../months/{ym}.html">{datetime.strptime(ym, "%Y-%m").strftime("%B")}</a></td>'
                       f'{pct_cell(agg(months[ym]).get("sp500"))}</tr>' for ym in sorted({w["week_ending"][:7] for w in ws}))
        kids = f'<h2>By month</h2><div class="scroll"><table><tr><th>Month</th><th>S&amp;P 500</th></tr>{rows}</table></div>'
        write(f"years/{y}.html", shell(f"{y} summary", period_body(f"{y} summary", ws, "Year", kids, (date(int(y), 1, 1), date(int(y), 12, 31))), "../"))
    arch = "<h1>Archive</h1><h2>Years</h2><ul>" + "".join(f'<li><a href="years/{y}.html">{y}</a></li>' for y in sorted(years, reverse=True)) + "</ul>"
    arch += "<h2>Months</h2><ul>" + "".join(f'<li><a href="months/{m}.html">{datetime.strptime(m, "%Y-%m").strftime("%B %Y")}</a></li>' for m in sorted(months, reverse=True)) + "</ul>"
    arch += "<h2>Weeks</h2><ul>" + "".join(f'<li><a href="weeks/{w["week_ending"]}.html">Week ending {w["week_ending"]}</a></li>' for w in reversed(weeks)) + "</ul>"
    if aheads:
        arch += "<h2>The Week Ahead</h2><ul>" + "".join(f'<li><a href="ahead/{a["week_start"]}.html">Week of {a["week_start"]}</a></li>' for a in reversed(aheads)) + "</ul>"
    if tomos:
        arch += (f"<h2>Upcoming Tomorrow</h2><details><summary>Show all ({len(tomos)})</summary><ul>" +
                 "".join(f'<li><a href="tomorrow/{a["date"]}.html">{nice(a["date"])}</a></li>' for a in reversed(tomos)) + "</ul></details>")
    bym = {}
    for d in days:
        bym.setdefault(d["date"][:7], []).append(d["date"])
    arch += "<h2>Days</h2>" + "".join(
        f'<details{" open" if i == 0 else ""}><summary>{datetime.strptime(m, "%Y-%m").strftime("%B %Y")} ({len(ds)})</summary><ul>'
        + "".join(f'<li><a href="days/{x}.html">{nice(x)}</a></li>' for x in reversed(ds)) + "</ul></details>"
        for i, (m, ds) in enumerate(sorted(bym.items(), reverse=True)))
    write("archive.html", shell(f"{t} · Archive", arch))
    print(f"built {len(days)} days, {len(weeks)} weeks, {len(months)} months, {len(years)} years")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    if cmd == "daily":
        collect()
        today = et_today()          # all day boundaries are Eastern time
        for back in (3, 2, 1):
            ensure_day(today - timedelta(days=back))
        for back in (2, 1):
            refresh_headlines(today - timedelta(days=back))
        yday = today - timedelta(days=1)
        update_sentiment(yday, wanted={yday - timedelta(days=k) for k in range(3)},
                         backfill=int(os.environ["BACKFILL_DAYS"]) if os.environ.get("BACKFILL_DAYS", "").isdigit() else None)
        if today.weekday() == 5 or os.environ.get("FORCE_WEEKLY"):
            snapshot(last_friday(today))
        if today.weekday() == 6 or os.environ.get("FORCE_AHEAD"):
            week_ahead(today + timedelta(days=7 - today.weekday()), force=bool(os.environ.get("FORCE_AHEAD")))
        if today.weekday() in (0, 1, 2, 3) or os.environ.get("FORCE_TOMORROW"):
            tomorrow_preview(today + timedelta(days=1), force=bool(os.environ.get("FORCE_TOMORROW")))
        ensure_today(today)             # today's page, with "Market Today" taken from yesterday's outlook
        build()
    elif cmd == "eod":
        eod_run(force=bool(os.environ.get("FORCE_EOD")))
        build()
    elif cmd == "ahead":
        week_ahead(date.fromisoformat(sys.argv[2]), force=True)
        build()
    elif cmd == "tomorrow":
        tomorrow_preview(date.fromisoformat(sys.argv[2]), force=True)
        build()
    elif cmd == "day":
        ensure_day(date.fromisoformat(sys.argv[2]), force=True)
        build()
    elif cmd == "snapshot":
        snapshot(date.fromisoformat(sys.argv[2]), force=True)
        build()
    else:
        build()
