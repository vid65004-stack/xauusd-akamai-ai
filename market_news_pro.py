"""
Additive Live Global Market News Newswire (/api/market_news_pro) for AKAMAI AI SIGNAL.
- Fetches real-world global macro, central bank, geopolitics & gold headlines from public RSS feeds.
- Scores impact (MOVER / MEDIUM / LOW), category, and asset biases (Gold, USD, S&P 500, etc.).
- Batch-translates headlines to Khmer and writes concise 'ហេតុអ្វី៖' market explanations via Gemini (cached).
"""
import datetime
import email.utils
import hashlib
import json
import os
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from flask import Blueprint, jsonify, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_FILE = os.path.join(BASE_DIR, "market_news_pro_cache.json")
TZ_ICT = datetime.timezone(datetime.timedelta(hours=7))
_nlock = threading.Lock()
_MEM_CACHE = {"ts": 0, "items": []}

RSS_FEEDS = [
    ("Yahoo Finance", "https://feeds.finance.yahoo.com/rss/2.0/headline?s=GC=F,DX-Y.NYB,%5EGSPC,CL=F&region=US&lang=en-US"),
    ("CNBC Economy", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
    ("CNBC Markets", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("FXStreet News", "https://www.fxstreet.com/rss/news"),
]


def _load_trans_cache():
    if not os.path.exists(CACHE_FILE):
        return {}
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_trans_cache(cache):
    try:
        # Keep most recent 400 translations
        keys = list(cache.keys())[-400:]
        trimmed = {k: cache[k] for k in keys}
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(trimmed, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


def _parse_pub_ts(raw_dt):
    if not raw_dt:
        return time.time()
    try:
        dt = email.utils.parsedate_to_datetime(raw_dt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return time.time()


def _fmt_ict_and_ago(ts):
    dt = datetime.datetime.fromtimestamp(ts, tz=TZ_ICT)
    diff = max(0, int(time.time() - ts))
    if diff < 60:
        ago = f"{diff}s ago"
    elif diff < 3600:
        ago = f"{diff // 60}m ago"
    elif diff < 86400:
        h = diff // 3600
        ago = f"{h} hour ago" if h == 1 else f"{h} hours ago"
    else:
        d = diff // 86400
        ago = f"{d}d ago"
    return f"{dt.strftime('%d %b • %H:%M')} ICT • {ago}"


def _classify_item(title, desc):
    txt = f"{title} {desc}".lower()

    # Category
    if any(k in txt for k in ["fed", "fomc", "powell", "warsh", "boj", "ecb", "boe", "central bank", "rate hike", "rate cut", "interest rate", "benchmark rate"]):
        cat = "CENTRAL BANK"
    elif any(k in txt for k in ["iran", "israel", "russia", "ukraine", "china", "tariff", "sanction", "strike", "war", "trump", "geopolit", "missile", "ceasefire"]):
        cat = "GEOPOLITICS"
    elif any(k in txt for k in ["gold", "xau", "oil", "crude", "brent", "wti", "silver", "commodity", "opec"]):
        cat = "COMMODITIES"
    elif any(k in txt for k in ["cpi", "inflation", "pce", "nfp", "payroll", "jobs", "unemployment", "gdp", "treasury", "yield", "pmi", "retail sales", "dollar", "dxy"]):
        cat = "MACRO"
    else:
        cat = "EQUITIES"

    # Impact level
    mover_kw = ["fed", "fomc", "cpi", "pce", "nfp", "payroll", "rate", "boj", "ecb", "gold", "iran", "strike", "tariff", "war", "powell", "warsh", "inflation", "treasury"]
    med_kw = ["gdp", "pmi", "retail", "dollar", "oil", "crude", "nasdaq", "s&p", "nvidia", "jobs", "yield", "china"]
    if any(k in txt for k in mover_kw):
        impact = "MOVER"
    elif any(k in txt for k in med_kw):
        impact = "MEDIUM"
    else:
        impact = "LOW"

    # Directional bias heuristics
    hawkish = any(k in txt for k in ["hawkish", "rate hike", "lift", "hike", "higher for longer", "inflation too high", "hotter", "beat", "stronger jobs"])
    dovish = any(k in txt for k in ["dovish", "rate cut", "cut rates", "cooler", "soft", "miss", "slowdown", "recession"])
    risk_off = any(k in txt for k in ["strike", "war", "attack", "tariff", "sanction", "conflict", "tension", "probe", "subpoena", "selloff"])

    badges = []
    if hawkish:
        badges.append({"label": "HAWKISH - RATES UP", "tone": "warn"})
        badges.append({"label": "USD ▲ bullish", "tone": "bull"})
        badges.append({"label": "Gold ▼ bearish", "tone": "bear"})
        badges.append({"label": "S&P 500 ▼ bearish", "tone": "bear"})
    elif risk_off:
        badges.append({"label": "RISK-OFF - SAFE-HAVEN BID", "tone": "warn"})
        badges.append({"label": "Gold ▲ bullish", "tone": "bull"})
        badges.append({"label": "USD ▲ bullish", "tone": "bull"})
        badges.append({"label": "S&P 500 ▼ bearish", "tone": "bear"})
    elif dovish:
        badges.append({"label": "DOVISH - RATES DOWN", "tone": "info"})
        badges.append({"label": "Gold ▲ bullish", "tone": "bull"})
        badges.append({"label": "USD ▼ bearish", "tone": "bear"})
        badges.append({"label": "S&P 500 ▲ bullish", "tone": "bull"})
    else:
        badges.append({"label": "USD — neutral", "tone": "neut"})
        badges.append({"label": "Gold — neutral", "tone": "neut"})
        badges.append({"label": "S&P 500 — neutral", "tone": "neut"})

    return cat, impact, badges


def _fallback_kh_reason(cat, badges):
    tone = badges[0]["label"] if badges else ""
    if "HAWKISH" in tone:
        return "គោលនយោបាយរឹតបន្តឹងអត្រាការប្រាក់ជួយជំរុញ USD និងផលចំណេញប័ណ្ណភាគហ៊ុនរដ្ឋអាមេរិក ដែលដាក់សម្ពាធលើតម្លៃមាស និងភាគហ៊ុន។"
    if "RISK-OFF" in tone:
        return "ភាពតានតឹងភូមិសាស្ត្រនយោបាយ ឬហានិភ័យទីផ្សារជំរុញឱ្យវិនិយោគិនរត់រកទ្រព្យសុវត្ថិភាព ដូចជាមាស (Gold) និង USD។"
    if "DOVISH" in tone:
        return "សញ្ញាបន្ធូរបន្ថយអត្រាការប្រាក់ធ្វើឱ្យ USD ចុះខ្សោយ និងជួយគាំទ្រដល់តម្លៃមាស និងទីផ្សារភាគហ៊ុន។"
    if cat == "COMMODITIES":
        return "ព័ត៌មានទាក់ទងនឹងទំនិញយុទ្ធសាស្ត្រអាចបង្កឱ្យមានការប្រែប្រួលតម្លៃមាស និងប្រេងឆៅក្នុងរយៈពេលខ្លី។"
    return "វិនិយោគិនកំពុងតាមដានផលប៉ះពាល់ជាក់ស្តែងនៃព័ត៌មាននេះលើទិសដៅ USD និងតម្លៃមាស។"


def _batch_translate_gemini(items_to_trans, gemini_key):
    if not items_to_trans or not gemini_key:
        return {}
    prompt_lines = []
    for idx, it in enumerate(items_to_trans):
        prompt_lines.append(f'{idx}: {it["title"]}')
    prompt = (
        "Translate each financial news headline into natural, professional Khmer, and write a 1-sentence Khmer market impact explanation ('why' for Gold/USD/Stocks).\n"
        "Return ONLY valid JSON array of objects: [{\"idx\": 0, \"title_km\": \"...\", \"why_km\": \"...\"}, ...]\n\n"
        + "\n".join(prompt_lines)
    )
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
    payload = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 2048},
    }).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
        m = re.search(r"\[.*\]", text, re.DOTALL)
        if not m:
            return {}
        arr = json.loads(m.group(0))
        out = {}
        for row in arr:
            i = int(row.get("idx", -1))
            if 0 <= i < len(items_to_trans):
                out[items_to_trans[i]["id"]] = {
                    "title_km": str(row.get("title_km") or "").strip(),
                    "why_km": str(row.get("why_km") or "").strip(),
                }
        return out
    except Exception:
        return {}


def _fetch_rss_items():
    raw = []
    seen_titles = set()
    for src_name, url in RSS_FEEDS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; AkamaiSignalDesk/1.0)"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                xml_bytes = resp.read()
            root = ET.fromstring(xml_bytes)
            for item in root.findall(".//item")[:12]:
                title = (item.findtext("title") or "").strip()
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                desc = re.sub(r"<[^>]+>", "", (item.findtext("description") or "")).strip()
                if not title:
                    continue
                norm = re.sub(r"\W+", "", title.lower())[:60]
                if norm in seen_titles:
                    continue
                seen_titles.add(norm)
                ts = _parse_pub_ts(pub)
                hid = hashlib.md5((link or title).encode("utf-8")).hexdigest()[:12]
                cat, impact, badges = _classify_item(title, desc)
                raw.append({
                    "id": hid,
                    "source": src_name,
                    "title": title,
                    "link": link,
                    "ts": ts,
                    "time_str": _fmt_ict_and_ago(ts),
                    "category": cat,
                    "impact": impact,
                    "badges": badges,
                })
        except Exception:
            continue

    raw.sort(key=lambda x: x["ts"], reverse=True)
    return raw[:24]


def get_live_market_news(gemini_key="", force_refresh=False):
    now = time.time()
    with _nlock:
        if not force_refresh and _MEM_CACHE["items"] and (now - _MEM_CACHE["ts"] < 180):
            # Recompute relative "ago" strings
            items = []
            for it in _MEM_CACHE["items"]:
                cp = dict(it)
                cp["time_str"] = _fmt_ict_and_ago(cp["ts"])
                items.append(cp)
            return items

    items = _fetch_rss_items()
    if not items:
        return _MEM_CACHE["items"]

    tcache = _load_trans_cache()
    missing = [it for it in items if it["id"] not in tcache]
    if missing and gemini_key:
        # Batch translate up to 14 newest untranslated headlines
        translated = _batch_translate_gemini(missing[:14], gemini_key)
        if translated:
            tcache.update(translated)
            _save_trans_cache(tcache)

    for it in items:
        tr = tcache.get(it["id"]) or {}
        it["title_km"] = tr.get("title_km") or it["title"]
        it["why_km"] = tr.get("why_km") or _fallback_kh_reason(it["category"], it["badges"])

    with _nlock:
        _MEM_CACHE["ts"] = time.time()
        _MEM_CACHE["items"] = items
    return items


def create_market_news_pro_blueprint(gemini_key=""):
    bp = Blueprint("market_news_pro", __name__)

    @bp.route("/api/market_news_pro")
    def api_market_news_pro():
        impact = (request.args.get("impact") or "ALL").strip().upper()
        force = request.args.get("refresh") == "1"
        items = get_live_market_news(gemini_key=gemini_key, force_refresh=force)
        if impact in ("MOVER", "MEDIUM", "LOW"):
            filtered = [it for it in items if it["impact"] == impact]
        else:
            filtered = items
        return jsonify({
            "ok": True,
            "impact": impact,
            "total": len(items),
            "items": filtered,
        })

    return bp