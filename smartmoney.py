"""Smart money and official filings, for US stocks.

  1. Famous investors' holdings: each well-known fund's latest quarterly 13F filing on SEC EDGAR (Buffett's
     Berkshire, Ackman, Burry, Druckenmiller, …) — who holds the stock, how big it is in their portfolio, and
     what they did last quarter (new / added / trimmed / sold out).
  2. Congress trades: stock trades members of the US House disclosed (STOCK Act PTRs, House Clerk), last 120 days.
  3. Official company announcements: 8-K filings on SEC EDGAR in the last 30 days, with the serious ones
     (bankruptcy, restated accounts, delisting notice, debt default) raised as red flags.

The SEC and House Clerk readers come from github.com/Jakeschincariol/trader-skill (MIT licence,
vendor/trader_skill). Everything is cached in results/smartmoney.json so a run only fetches what's new.
SEC requires a User-Agent with a contact email: set the SEC_USER_AGENT secret ("Name email@example.com").
Without it the SEC parts are skipped; Congress trades still work.

Remember what this is and isn't: a 13F shows holdings at the END of a quarter, filed up to 45 days later; a
Congress disclosure arrives up to 45 days after the trade, with amounts as ranges. Useful signals, never news.
"""
import json
import os
import re
import tempfile
import time
from datetime import date, datetime, timedelta, timezone

import diag
from vendor.trader_skill import edgar13f as e13
from vendor.trader_skill import ptr

CACHE = "results/smartmoney.json"
CONGRESS_DAYS = 120
FILINGS_DAYS = 30
MAX_PTR_PDFS = 150         # House PDFs read per run (the rest next run)
MAX_DAILY_INDEX = 35       # SEC daily index files read per run

# Short display names (the 13F is filed by the firm; people know the person)
WHO = {"0001067983": "Berkshire (Buffett)", "0001336528": "Bill Ackman", "0001649339": "Michael Burry",
       "0001350694": "Bridgewater (Dalio)", "0001697748": "Cathie Wood (ARK)", "0001536411": "Stanley Druckenmiller",
       "0001656456": "David Tepper", "0001061768": "Seth Klarman", "0001040273": "Dan Loeb", "0001709323": "Li Lu",
       "0000921669": "Carl Icahn", "0001029160": "Soros Fund", "0001037389": "Renaissance (Simons)",
       "0001167483": "Tiger Global", "0001135730": "Coatue", "0001061165": "Lone Pine", "0001791786": "Elliott",
       "0001569205": "Terry Smith (Fundsmith)", "0001096343": "Markel (Gayner)", "0001166559": "Gates Foundation",
       "0001549575": "Mohnish Pabrai", "0001112520": "Akre Capital", "0000949509": "Howard Marks (Oaktree)"}
# Quant / very broad funds hold hundreds of stocks — a holding there says little, so they don't count as "conviction"
BROAD = {"0001037389", "0001350694", "0001029160"}

ITEMS = {
    "1.01": "Major agreement signed", "1.02": "Major agreement ended", "1.03": "Bankruptcy or receivership",
    "1.05": "Cybersecurity incident", "2.01": "Acquisition or sale completed", "2.02": "Earnings results",
    "2.03": "New debt", "2.04": "Debt default / acceleration", "2.05": "Restructuring / layoffs",
    "2.06": "Asset write-down", "3.01": "Delisting notice", "3.02": "Unregistered share sale",
    "3.03": "Shareholder rights changed", "4.01": "Auditor changed", "4.02": "Past financials no longer reliable",
    "5.01": "Change in control", "5.02": "Director or executive change", "5.03": "Bylaws changed",
    "5.07": "Shareholder vote results", "7.01": "Investor disclosure", "8.01": "Other events",
}
IMPORTANT = {"1.03", "1.05", "2.01", "2.04", "2.05", "2.06", "3.01", "4.01", "4.02", "5.01", "5.02"}
# 8-K items that are red flags (the screener's red-flag names)
RED = {"1.03": "Bankruptcy filing (SEC)", "4.02": "Restated financials (SEC)", "3.01": "Delisting notice (SEC)",
       "2.04": "Debt default (SEC)"}
SEVERE = set(RED.values())


def _load():
    try:
        return json.load(open(CACHE))
    except Exception:
        return {}


def _save(c):
    os.makedirs("results", exist_ok=True)
    with open(CACHE, "w") as f:
        json.dump(c, f, separators=(",", ":"), default=str)


def _ua():
    return e13.user_agent(os.environ.get("SEC_USER_AGENT"), config_path=None)


def _norm(t):
    return str(t).strip().upper().replace(".", "-").replace("/", "-") if t else None


def _today():
    return datetime.now(timezone.utc).date()


# ---------------------------------------------------------------- 1. famous investors (13F)
def _filers():
    return json.load(open(os.path.join(os.path.dirname(e13.__file__), "filers.json")))["filers"]


def _holdings(fetcher, cik, index, overrides, before=None):
    meta, rows, _ = e13.load_quarter(fetcher, cik, before=before)
    pos, total = e13.build(meta, rows, index, overrides)
    return meta, pos


def superinvestors(c):
    """Refreshes c["f13"][cik] when a fund files a new 13F. Returns a status note."""
    ua = _ua()
    if not ua:
        return "skipped — add the SEC_USER_AGENT secret"
    f = e13.Fetcher(ua=ua, pause=0.15)
    cache = c.setdefault("f13", {})
    today = _today().isoformat()
    index = overrides = None
    new = checked = 0
    for filer in _filers():
        cik = e13.cik10(filer["cik"])
        ent = cache.get(cik, {})
        if ent.get("checked") == today:
            continue
        try:
            chosen, _ = e13.pick_filing(e13.list_filings(f.get_json(e13.SUBMISSIONS % cik)))
            checked += 1
            if ent.get("accession") == chosen["accession"]:
                ent["checked"] = today
                cache[cik] = ent
                continue
            if index is None:
                index = e13.ticker_index(f)
                overrides = e13.load_overrides([e13.CLASSES])
            meta, pos = _holdings(f, cik, index, overrides)
            try:
                _, prior = _holdings(f, cik, index, overrides, before=meta["period"])
            except Exception:
                prior = []
            changes = {}
            for d in e13.diff(pos, prior):
                if d["put_call"] or not d.get("ticker"):
                    continue
                changes.setdefault(_norm(d["ticker"]), (d["status"], d["change_pct"]))
            hold = {}
            for p in pos:
                if not e13.is_stock(p) or not p.get("ticker"):
                    continue
                t = _norm(p["ticker"])
                h = hold.setdefault(t, [0.0, 0.0])
                h[0] += p["pct_of_13f"]
                h[1] += p["value"]
            ranked = sorted(hold, key=lambda t: -hold[t][1])
            cache[cik] = {"checked": today, "accession": meta["accession"], "period": meta["period"],
                          "filed": meta["filed"], "n": len(hold),
                          "hold": {t: [round(hold[t][0], 2), ranked.index(t) + 1, *(changes.get(t) or ("", None))]
                                   for t in hold},
                          "sold": sorted({t for t, (s, _) in changes.items() if s == "SOLD OUT"})}
            new += 1
        except Exception as e:
            diag.sample("smartmoney", "errors", f"13F {filer.get('name')}: {str(e)[:150]}")
            if "403" in str(e):
                break
    return f"{checked} funds checked, {new} new filings read"


def by_ticker_13f(c, tickers):
    out = {}
    for cik, ent in (c.get("f13") or {}).items():
        who = WHO.get(cik, cik)
        for t in tickers:
            h = (ent.get("hold") or {}).get(t)
            if h:
                out.setdefault(t, []).append({"who": who, "pct": h[0], "rank": h[1], "status": h[2] or "",
                                              "chg": h[3], "period": ent.get("period"), "filed": ent.get("filed"),
                                              "broad": cik in BROAD})
            elif t in (ent.get("sold") or []):
                out.setdefault(t, []).append({"who": who, "pct": 0, "rank": None, "status": "SOLD OUT", "chg": -100,
                                              "period": ent.get("period"), "filed": ent.get("filed"),
                                              "broad": cik in BROAD})
    for t in out:
        out[t].sort(key=lambda x: (x["status"] == "SOLD OUT", x["broad"], -(x["pct"] or 0)))
    return out


# ---------------------------------------------------------------- 2. Congress (House PTRs)
def congress(c):
    cc = c.setdefault("house", {"docs": {}})
    docs = cc.setdefault("docs", {})
    today = _today()
    since = (today - timedelta(days=CONGRESS_DAYS)).isoformat()
    years = {today.year} | ({today.year - 1} if today.month <= 5 else set())
    filings = []
    for y in sorted(years):
        try:
            filings += ptr.select(ptr.load_index(y), kind="P", since=since)
        except Exception as e:
            diag.sample("smartmoney", "errors", f"House index {y}: {str(e)[:150]}")
    todo = [r for r in filings if r["doc_id"] and r["doc_id"] not in docs][:MAX_PTR_PDFS]
    read = unreadable = 0
    with tempfile.TemporaryDirectory() as tmp:
        for r in todo:
            try:
                path = os.path.join(tmp, f"{r['doc_id']}.pdf")
                with open(path, "wb") as fh:
                    fh.write(ptr.download(r["url"]))
                text = ptr.pdf_to_text(path)
                rows = ptr.parse_ptr_text(text, filed=r["filed"])["rows"] if text else []
                if not rows:
                    unreadable += 1   # scanned / handwritten forms have no text to read
                docs[r["doc_id"]] = {"name": r["name"], "district": r["district"], "filed": r["filed"], "url": r["url"],
                                     "rows": [{"t": _norm(x.get("ticker")), "type": x.get("type"),
                                               "kind": x.get("asset_type"), "date": x.get("date"),
                                               "amount": x.get("amount"), "low": x.get("amount_low"),
                                               "owner": x.get("owner_name")} for x in rows if x.get("ticker")]}
                read += 1
            except Exception as e:
                diag.sample("smartmoney", "errors", f"PTR {r.get('doc_id')}: {str(e)[:120]}")
            time.sleep(0.3)
    cutoff = (today - timedelta(days=400)).isoformat()
    cc["docs"] = {k: v for k, v in docs.items() if (v.get("filed") or "") >= cutoff}
    return f"{len(filings)} disclosures in {CONGRESS_DAYS} days, {read} new read ({unreadable} scanned/unreadable)"


def by_ticker_congress(c, tickers):
    want, out = set(tickers), {}
    since = (_today() - timedelta(days=CONGRESS_DAYS)).isoformat()
    for doc_id, d in ((c.get("house") or {}).get("docs") or {}).items():
        for x in d.get("rows", []):
            t = x.get("t")
            if t in want and (x.get("date") or d.get("filed") or "") >= since and x.get("kind") in (None, "ST", "OP"):
                out.setdefault(t, []).append({"who": d["name"], "district": d.get("district"), "type": x["type"],
                                              "option": x.get("kind") == "OP", "date": x.get("date"),
                                              "filed": d.get("filed"), "amount": x.get("amount"), "low": x.get("low"),
                                              "owner": x.get("owner"), "url": d.get("url")})
    for t in out:
        out[t].sort(key=lambda x: x.get("date") or "", reverse=True)
    return out


# ---------------------------------------------------------------- 3. 8-K filings
DAILY = "https://www.sec.gov/Archives/edgar/daily-index/%d/QTR%d/form.%s.idx"
LINE = re.compile(r"^(8-K(?:/A)?)\s+(.+?)\s+(\d{1,10})\s+(\d{8}|\d{4}-\d{2}-\d{2})\s+(edgar/\S+)\s*$")


def filings(c, tickers):
    """8-Ks of our companies over the last FILINGS_DAYS: the SEC's daily index says who filed one; the company's
    submissions record gives the item numbers (what the filing is about)."""
    ua = _ua()
    if not ua:
        return "skipped — add the SEC_USER_AGENT secret"
    f = e13.Fetcher(ua=ua, pause=0.15)
    fc = c.setdefault("8k", {"days": {}, "filings": {}, "ciks": {}})
    if not fc.get("ciks") or fc.get("ciks_date", "") < (_today() - timedelta(days=7)).isoformat():
        try:
            data = f.get_json(e13.TICKERS_URL)
            fc["ciks"] = {_norm(v["ticker"]): str(v["cik_str"]) for v in data.values()}
            fc["ciks_date"] = _today().isoformat()
        except Exception as e:
            diag.sample("smartmoney", "errors", f"SEC ticker list: {str(e)[:150]}")
    ours = {fc["ciks"][t]: t for t in tickers if t in fc.get("ciks", {})}
    today = _today()
    days_done = fc.setdefault("days", {})
    wanted = [today - timedelta(days=i) for i in range(1, FILINGS_DAYS + 1)]
    wanted = [d for d in wanted if d.weekday() < 5 and days_done.get(d.isoformat()) != "ok"][:MAX_DAILY_INDEX]
    pending = {}
    for d in wanted:
        url = DAILY % (d.year, (d.month - 1) // 3 + 1, d.strftime("%Y%m%d"))
        try:
            text = f.get(url).decode("latin-1")
        except Exception as e:
            # no file = holiday / not posted yet (today's appears late evening US time)
            if "403" not in str(e) and (today - d).days > 4:
                days_done[d.isoformat()] = "none"   # holiday (a recent day's file may just not be posted yet)
            if "403" in str(e):
                diag.sample("smartmoney", "errors", f"SEC daily index refused (403): {str(e)[:120]}")
                break
            continue
        for line in text.splitlines():
            m = LINE.match(line)
            if m and m.group(3) in ours:
                acc = m.group(5).rsplit("/", 1)[-1].replace(".txt", "")
                if acc not in fc["filings"]:
                    pending.setdefault(m.group(3), []).append(acc)
        days_done[d.isoformat()] = "ok"
    got = 0
    for cik, accs in pending.items():
        try:
            rec = f.get_json(e13.SUBMISSIONS % e13.cik10(cik)).get("filings", {}).get("recent", {})
            for i, acc in enumerate(rec.get("accessionNumber", [])):
                if acc in accs:
                    items = [x.strip() for x in (rec.get("items", [""] * (i + 1))[i] or "").split(",") if x.strip()]
                    fc["filings"][acc] = {"t": ours[cik], "form": rec["form"][i], "date": rec["filingDate"][i],
                                          "items": [x for x in items if x != "9.01"],
                                          "url": e13.archive_url(cik, acc) + (rec.get("primaryDocument", [""] * (i + 1))[i] or "")}
                    got += 1
        except Exception as e:
            diag.sample("smartmoney", "errors", f"8-K {ours.get(cik)}: {str(e)[:120]}")
    cutoff = (today - timedelta(days=FILINGS_DAYS + 10)).isoformat()
    fc["filings"] = {k: v for k, v in fc["filings"].items() if v.get("date", "") >= cutoff}
    fc["days"] = {k: v for k, v in days_done.items() if k >= cutoff}
    return f"{len(wanted)} SEC daily indexes read, {got} new 8-Ks from our companies"


def by_ticker_8k(c, tickers):
    want, out = set(tickers), {}
    since = (_today() - timedelta(days=FILINGS_DAYS)).isoformat()
    for acc, x in ((c.get("8k") or {}).get("filings") or {}).items():
        if x["t"] in want and x.get("date", "") >= since:
            out.setdefault(x["t"], []).append({"date": x["date"], "form": x["form"], "url": x["url"],
                                               "items": [[i, ITEMS.get(i, "Item " + i)] for i in x["items"]],
                                               "important": bool(set(x["items"]) & IMPORTANT)})
    for t in out:
        out[t].sort(key=lambda x: x["date"], reverse=True)
    return out


def red_flags(eights):
    """Serious 8-K items in the last 30 days -> red-flag names."""
    flags = []
    for x in eights or []:
        for i, _ in x["items"]:
            if i in RED and RED[i] not in flags:
                flags.append(RED[i])
    return flags


# ---------------------------------------------------------------- all together
def build(df):
    """Adds df["smart"] (per-stock dict for the stock page) and df["sec_red"] (red flags from 8-Ks)."""
    import pandas as pd
    c = _load()
    tickers = [str(t) for t in df.index]
    notes = {}
    for name, fn in (("investors", lambda: superinvestors(c)), ("congress", lambda: congress(c)),
                     ("filings", lambda: filings(c, tickers))):
        try:
            notes[name] = fn()
        except Exception as e:
            notes[name] = f"failed: {str(e)[:120]}"
            diag.sample("smartmoney", "errors", f"{name}: {str(e)[:150]}")
        _save(c)
        print(f"smart money — {name}: {notes[name]}")
    inv, cg, ek = by_ticker_13f(c, tickers), by_ticker_congress(c, tickers), by_ticker_8k(c, tickers)
    smart, red = {}, {}
    for t in tickers:
        i, g, e = inv.get(t, []), cg.get(t, []), ek.get(t, [])
        if i or g or e:
            smart[t] = {"investors": i, "congress": g[:12], "filings": e[:10]}
        red[t] = red_flags(e)
    df["smart"] = pd.Series(smart, dtype=object).reindex(df.index)
    df["sec_red"] = pd.Series(red, dtype=object).reindex(df.index)
    held = {t: [x for x in inv.get(t, []) if x["status"] != "SOLD OUT"] for t in tickers}
    df["si_n"] = pd.Series({t: len([x for x in v if not x["broad"]]) for t, v in held.items()})
    df["si_who"] = pd.Series({t: [x["who"] for x in v if not x["broad"]][:3] for t, v in held.items()}, dtype=object)
    df["si_new"] = pd.Series({t: any(x["status"] in ("NEW", "ADDED") and not x["broad"] for x in v) for t, v in held.items()})
    buys = {t: sum(1 for x in cg.get(t, []) if x["type"] == "P") for t in tickers}
    sells = {t: sum(1 for x in cg.get(t, []) if str(x["type"]).startswith("S")) for t in tickers}
    df["cg_buy"], df["cg_sell"] = pd.Series(buys), pd.Series(sells)
    diag.put("smartmoney", **notes, with_investors=sum(1 for t in tickers if df.at[t, "si_n"] > 0),
             with_congress=len(cg), with_filings=len(ek), red_flags=sum(1 for v in red.values() if v))
