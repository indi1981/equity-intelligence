
"""
Equity Intelligence V12 — SEC/XBRL backend
Usage:
  pip install fastapi uvicorn requests
  set SEC_USER_AGENT="Your Name your@email.com"
  uvicorn equity_backend_sec:app --reload --port 8000

The backend deliberately keeps SEC calls server-side because data.sec.gov does not support CORS.
It resolves ticker -> CIK -> submissions -> recent filings -> companyfacts -> normalized metrics.
No market-data or consensus estimates are fabricated here.
"""

import os, re, math, json, bisect, time, hmac
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass
from datetime import datetime, timezone, date, timedelta
from typing import Any, Dict, List, Optional
import requests
from io import BytesIO
from fastapi import FastAPI, HTTPException, UploadFile, File, Header, Body
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

APP = FastAPI(title="Equity Intelligence SEC Engine", version="12.0")
app = APP
APP.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

UA = os.getenv("SEC_USER_AGENT", "Equity Intelligence (guets2000@hotmail.com)")
HEADERS = {"User-Agent": UA, "Accept-Encoding": "gzip, deflate"}
TIMEOUT = 30
SEC_MIN_REQUEST_INTERVAL = 0.15

TICKER_URL = "https://www.sec.gov/files/company_tickers.json"
SUB_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

STANDARD_TAGS = {
    "revenue":["RevenueFromContractWithCustomerExcludingAssessedTax","Revenues","SalesRevenueNet","RevenueFromContractWithCustomerIncludingAssessedTax","Revenue"],
    "cost_of_revenue":["CostOfRevenue","CostOfGoodsAndServicesSold","CostOfGoodsSold","CostOfSales"],
    "gross_profit":["GrossProfit"],
    "operating_income":["OperatingIncomeLoss","ProfitLossFromOperatingActivities"],
    "net_income":["NetIncomeLoss","ProfitLossAttributableToOwnersOfParent","ProfitLoss"],
    "cfo":["NetCashProvidedByUsedInOperatingActivities","NetCashProvidedByUsedInOperatingActivitiesContinuingOperations","CashFlowsFromUsedInOperatingActivities"],
    "capex":["PaymentsToAcquirePropertyPlantAndEquipment","PaymentsToAcquireProductiveAssets","PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"],
    "da":["DepreciationDepletionAndAmortization","DepreciationAmortizationAndAccretionNet","DepreciationAndAmortization"],
    "rpo":["RevenueRemainingPerformanceObligation"],
    "rpo_current":["RevenueRemainingPerformanceObligationExpectedToBeRecognizedInNextTwelveMonths"]
}
CASH_TAGS = ["CashAndCashEquivalentsAtCarryingValue","CashAndCashEquivalents","CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"]
BALANCE_TAGS = CASH_TAGS + ["Assets","StockholdersEquity","StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest","Equity",
    "DebtCurrent","ShortTermBorrowings","CommercialPaper","LongTermDebtCurrent","LongTermDebtAndCapitalLeaseObligationsCurrent",
    "LongTermDebtNoncurrent","LongTermDebtAndCapitalLeaseObligations","NoncurrentBorrowings","LongTermDebt"]

def sec_get(url):
    import time
    for attempt in range(4):
        if attempt:
            time.sleep(min(2 ** (attempt - 1), 4))
        r=requests.get(url,headers=HEADERS,timeout=TIMEOUT)
        if r.status_code in (429, 503):
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()
    return r.json()

def to_float(v):
    try:
        return float(v)
    except Exception:
        return None

def find_concepts(facts, metric):
    out=[]
    taxonomy_order=["us-gaap","ifrs-full"]
    for tax in taxonomy_order:
        group=facts.get("facts",{}).get(tax,{})
        for tag in STANDARD_TAGS[metric]:
            if tag in group:
                out.append((tax,tag,group[tag]))
    return out

def quality_source(source_id, source_name, filing_url=None, accession=None):
    return dict(sourceId=source_id,source_name=source_name,filing_url=filing_url,accession=accession,
                retrieved_at=datetime.now(timezone.utc).isoformat())

# ───────────────────────── Moteur LTM V12 ─────────────────────────
# Règle n°1 : dans companyfacts, fy/fp décrivent le DOCUMENT déposé, pas la période du chiffre.
# Une période est donc identifiée uniquement par ses dates (start, end).
# Règle n°2 : à une date D, on n'utilise que les versions déposées (filed) au plus tard à D.
FORMS = {"10-K","10-Q","20-F","40-F","6-K","10-K/A","10-Q/A","20-F/A","40-F/A"}
FLOW_METRICS = ["revenue","cost_of_revenue","gross_profit","operating_income","net_income","cfo","capex","da"]

def _d(s): return date.fromisoformat(s[:10])
def _days(a, b): return (_d(b) - _d(a)).days

def reporting_currency(facts):
    for tax in ("us-gaap","ifrs-full"):
        group = facts.get("facts",{}).get(tax,{})
        for tag in STANDARD_TAGS["net_income"] + STANDARD_TAGS["revenue"]:
            units = group.get(tag,{}).get("units",{})
            if "USD" in units: return "USD"
            if units: return next(iter(units))
    return None

def extract_versions(facts, tags, unit="USD", instant=False):
    """{(start, end): [versions]} ; prio = rang du tag dans la liste (0 = préféré)."""
    out = {}
    for tax in ("dei","us-gaap","ifrs-full"):
        group = facts.get("facts",{}).get(tax,{})
        for prio, tag in enumerate(tags):
            for x in group.get(tag,{}).get("units",{}).get(unit,[]):
                v = to_float(x.get("val")); end = x.get("end"); start = x.get("start")
                if v is None or not end or not x.get("filed") or x.get("form") not in FORMS: continue
                if instant != (start is None): continue
                out.setdefault((start,end),[]).append({"value":v,"start":start,"end":end,"filed":x["filed"],
                    "form":x.get("form"),"accn":x.get("accn"),"tag":tag,"taxonomy":tax,"unit":unit,"prio":prio})
    return out

def snapshot(versions, asof):
    """Meilleure version connue à la date asof : tag prioritaire, puis dépôt le plus récent."""
    out = {}
    for key, rows in versions.items():
        known = [r for r in rows if r["filed"] <= asof]
        if known:
            out[key] = max(known, key=lambda r:(-r["prio"], r["filed"]))
    return out

def quarters_from(snap):
    """Chiffres « Three Months Ended » : publiés directement, sinon dérivés des cumuls (6M-3M, 9M-6M, 12M-9M)."""
    quarters, by_start = {}, {}
    for (start,end), r in snap.items():
        days = _days(start,end)
        by_start.setdefault(start,[]).append(r)
        if 70 <= days <= 125:
            old = quarters.get(end)
            if old is None or r["filed"] > old["filed"]:
                quarters[end] = {**r,"days":days,"method":"3M publié (Three Months Ended)"}
    for start, rows in by_start.items():
        rows.sort(key=lambda r:r["end"])
        for prev, cur in zip(rows, rows[1:]):
            gap = _days(prev["end"],cur["end"])
            if 70 <= gap <= 125 and cur["end"] not in quarters:
                quarters[cur["end"]] = {**cur,"value":cur["value"]-prev["value"],"days":gap,
                    "start":(_d(prev["end"])+timedelta(days=1)).isoformat(),
                    "filed":max(cur["filed"],prev["filed"]),"method":"3M dérivé (cumul − cumul précédent)"}
    # Q4 = exercice − 3 trimestres, quand aucun cumul 9M n'est publié
    for (start,end), a in snap.items():
        if not 340 <= _days(start,end) <= 385 or end in quarters: continue
        inside = sorted((q for e,q in quarters.items() if start < e < end and q["start"] >= start), key=lambda q:q["end"])
        if len(inside) == 3 and 70 <= _days(inside[-1]["end"],end) <= 125:
            quarters[end] = {**a,"value":a["value"]-sum(q["value"] for q in inside),"days":_days(inside[-1]["end"],end),
                "start":(_d(inside[-1]["end"])+timedelta(days=1)).isoformat(),
                "filed":max([a["filed"]]+[q["filed"] for q in inside]),"method":"3M dérivé (FY − Q1 − Q2 − Q3)"}
    return quarters

def annuals_from(snap):
    out = {}
    for (start,end), r in snap.items():
        if 340 <= _days(start,end) <= 385:
            if end not in out or r["filed"] > out[end]["filed"]:
                out[end] = {**r,"days":_days(start,end)}
    return out

def ltm_at(quarters, annuals, end):
    """12 mois se terminant à `end` : exercice publié, sinon 4 trimestres strictement consécutifs."""
    if end in annuals:
        return {"value":annuals[end]["value"],"basis":"FY_12M","method":"Exercice publié (Twelve Months Ended)"}
    ends = sorted(e for e in quarters if e <= end)[-4:]
    if len(ends) != 4 or ends[-1] != end: return None
    if any(not 70 <= _days(a,b) <= 125 for a,b in zip(ends,ends[1:])): return None
    return {"value":sum(quarters[e]["value"] for e in ends),"basis":"LTM_4Q","method":"Somme de 4 × Three Months Ended"}

class Model:
    def __init__(self, facts):
        self.facts = facts
        self.currency = reporting_currency(facts)
        self.flows = {m:extract_versions(facts, STANDARD_TAGS[m]) for m in FLOW_METRICS}
        self.inst = {t:extract_versions(facts,[t],instant=True) for t in BALANCE_TAGS}
        self.shares = [
            ("actions en circulation (page de garde)", extract_versions(facts,["EntityCommonStockSharesOutstanding"],"shares",True)),
            ("actions en circulation (bilan)", extract_versions(facts,["CommonStockSharesOutstanding"],"shares",True)),
        ]
        self.diluted = extract_versions(facts,["WeightedAverageNumberOfDilutedSharesOutstanding",
                                               "AdjustedWeightedAverageShares"],"shares")
        self.filing_dates = sorted({r["filed"] for vs in self.flows.values() for rows in vs.values() for r in rows})

    def state(self, asof):
        q, a = {}, {}
        for m in FLOW_METRICS:
            s = snapshot(self.flows[m], asof)
            q[m], a[m] = quarters_from(s), annuals_from(s)
        ref = max((e for m in ("net_income","revenue") for e in list(q[m])+list(a[m])), default=None)
        ltm = {}
        if ref:
            for m in FLOW_METRICS:
                x = ltm_at(q[m], a[m], ref)
                if x: ltm[m] = x
            if "gross_profit" not in ltm and {"revenue","cost_of_revenue"} <= ltm.keys():
                ltm["gross_profit"] = {**ltm["revenue"],"value":ltm["revenue"]["value"]-ltm["cost_of_revenue"]["value"]}
        return {"q":q,"a":a,"end":ref,"ltm":{k:v["value"] for k,v in ltm.items()},"meta":ltm}

    def balance(self, asof):
        snaps = {t:{e:r for (_,e),r in snapshot(v,asof).items()} for t,v in self.inst.items()}
        cash_rows = {}
        for t in reversed(CASH_TAGS): cash_rows.update(snaps[t])
        if not cash_rows: return {"end":None,"cash":None,"debt":None}
        end = max(cash_rows)
        def first(*tags):
            for t in tags:
                if end in snaps[t]: return snaps[t][end]["value"]
            return None
        current = first("DebtCurrent")
        if current is None:
            parts = [first("ShortTermBorrowings","CommercialPaper"),
                     first("LongTermDebtCurrent","LongTermDebtAndCapitalLeaseObligationsCurrent")]
            current = sum(p for p in parts if p is not None) if any(p is not None for p in parts) else None
        noncurrent = first("LongTermDebtNoncurrent","LongTermDebtAndCapitalLeaseObligations","NoncurrentBorrowings")
        if noncurrent is None:
            total = first("LongTermDebt")
            if total is not None:
                noncurrent = total - (first("LongTermDebtCurrent") or 0)
        debt = None if current is None and noncurrent is None else (current or 0)+(noncurrent or 0)
        return {"end":end,"cash":cash_rows[end]["value"],"debt":debt}

    def share_count(self, asof, factor, annual_filer=False):
        """Nombre d'actions connu à asof, exprimé dans la base de split des cours actuels."""
        limit = 460 if annual_filer else 200
        def latest(vs):
            rows = [r for r in snapshot(vs,asof).values() if r["end"] <= asof and r["value"] > 0]
            if not rows: return None
            r = max(rows, key=lambda r:(r["end"], r["filed"], -_days(r["start"],r["end"]) if r["start"] else 0))
            if _days(r["end"],asof) > limit: return None
            return r["value"]*factor(r["filed"])
        diluted = latest(self.diluted)
        for label, vs in self.shares:
            n = latest(vs)
            # garde-fou sociétés multi-classes : une seule classe publiée = chiffre très inférieur au dilué
            if n and (not diluted or 0.7 <= n/diluted <= 1.4): return n, label
        return (diluted, "moyenne diluée (proxy)") if diluted else (None, None)

def multiples_from(price, shares, ltm, bal):
    cap = price*shares if price and shares else None
    ev = cap+bal["debt"]-bal["cash"] if cap and bal["debt"] is not None and bal["cash"] is not None else None
    fcf = ltm["cfo"]-abs(ltm["capex"]) if "cfo" in ltm and "capex" in ltm else None
    ebitda = ltm["operating_income"]+ltm["da"] if "operating_income" in ltm and "da" in ltm else None
    div = lambda a,b: a/b if a is not None and b is not None and b > 0 else None
    return cap, ev, {"p_e":div(cap,ltm.get("net_income")), "p_fcf":div(cap,fcf), "p_ocf":div(cap,ltm.get("cfo")),
                     "ev_ebit":div(ev,ltm.get("operating_income")), "ev_ebitda":div(ev,ebitda)}

def split_factor_fn(prices):
    """facteur(date) = cours brut / cours ajusté des splits, à la dernière séance connue."""
    days = [p["date"] for p in prices]
    def factor(day):
        if not days: return 1.0
        i = max(bisect.bisect_right(days,day)-1, 0)
        p = prices[i]
        f = (p.get("raw") or p["close"])/p["close"]
        return 1.0 if abs(f-1) < 0.02 else round(f,3)
    return factor

def calculate_daily_multiples(prices, model):
    if model.currency != "USD": return []
    factor = split_factor_fn(prices)
    cache, out = {}, []
    for p in prices:
        day, price = p["date"], p["close"]
        i = bisect.bisect_right(model.filing_dates, day)
        if not i: continue
        key = model.filing_dates[i-1]
        if key not in cache: cache[key] = (model.state(key), model.balance(key))
        st, bal = cache[key]
        if not st["end"]: continue
        meta = st["meta"].get("net_income") or st["meta"].get("revenue")
        annual_filer = not st["q"]["net_income"]
        stale = _days(st["end"],day) > (500 if annual_filer else 200)
        shares, src = model.share_count(day, factor, annual_filer)
        cap, ev, mult = multiples_from(price, shares, {} if stale else st["ltm"], bal)
        out.append({"date":day,"price":price,"market_cap":cap,"enterprise_value":ev,"multiples":mult,
                    "ltm_end":None if stale else st["end"],"ltm_basis":meta["basis"] if meta and not stale else None,
                    "balance_end":bal["end"],"share_source":src})
    return out

def fiscal_label(end, fy_ends):
    """(exercice, trimestre) déduits des dates de clôture annuelle."""
    e = _d(end)
    later = [_d(x) for x in fy_ends if _d(x) >= e-timedelta(days=10)]
    if later: fye = min(later)
    elif fy_ends:
        fye = _d(max(fy_ends))
        while fye < e-timedelta(days=10): fye += timedelta(days=365)
    else: fye = date(e.year,12,31)
    q = 4-round(max((fye-e).days,0)/91.3)
    return fye.year, f"Q{min(max(q,1),4)}"

def year_before(end, ends):
    """Clôture située environ un an avant `end` (tolère les calendriers 52/53 semaines)."""
    c = [x for x in ends if 345 <= _days(x,end) <= 385]
    return min(c, key=lambda x:abs(_days(x,end)-365)) if c else None

def add_margins(r):
    rev = r.get("revenue")
    if r.get("capex") is not None: r["capex"] = abs(r["capex"])
    if r.get("cfo") is not None and r.get("capex") is not None: r["fcf"] = r["cfo"]-r["capex"]
    if r.get("gross_profit") is None and rev is not None and r.get("cost_of_revenue") is not None:
        r["gross_profit"] = rev-r["cost_of_revenue"]
    if rev and rev > 0:
        for name, src in (("gross_margin","gross_profit"),("operating_margin","operating_income"),
                          ("net_margin","net_income"),("fcf_margin","fcf"),("cfo_margin","cfo")):
            r[name] = r[src]/rev if r.get(src) is not None else None
    if r.get("fcf") is not None and (r.get("net_income") or 0) > 0:
        r["fcf_conversion"] = r["fcf"]/r["net_income"]
    return r

def build_quarterly(model, st):
    q = st["q"]; fy_ends = list(st["a"]["revenue"]) or list(st["a"]["net_income"])
    ends = sorted(set(q["revenue"]) | set(q["net_income"]))
    eps = {}
    for (start,end), r in snapshot(extract_versions(model.facts,["EarningsPerShareDiluted"],"USD/shares"),"9999").items():
        if 70 <= _days(start,end) <= 125: eps[end] = r["value"]
    rows = []
    for end in ends:
        fy, label = fiscal_label(end, fy_ends)
        r = {"fy":fy,"quarter":label,"period_end":end,"provenance":{}}
        for m in FLOW_METRICS:
            x = q[m].get(end)
            if x:
                r[m] = x["value"]; r.setdefault("period_start",x["start"])
                r["provenance"][m] = {k:x[k] for k in ("method","filed","form","tag","days","unit")}
        if end in eps: r["eps_diluted"] = eps[end]
        rows.append(add_margins(r))
    by_end = {r["period_end"]:r for r in rows}
    for i, r in enumerate(rows):
        prior = year_before(r["period_end"], by_end)
        if prior and by_end[prior].get("revenue") and r.get("revenue") is not None:
            r["revenue_yoy"] = r["revenue"]/by_end[prior]["revenue"]-1
        if i and rows[i-1].get("revenue") and r.get("revenue") is not None and 70 <= _days(rows[i-1]["period_end"],r["period_end"]) <= 125:
            r["revenue_qoq"] = r["revenue"]/rows[i-1]["revenue"]-1
    return rows

def build_annual(st, cik):
    a = st["a"]; ends = sorted(set(a["revenue"]) | set(a["net_income"]))
    rows = []
    for end in ends[-11:]:
        r = {"year":str(_d(end).year),"period_end":end}
        for m in FLOW_METRICS:
            if end in a[m]: r[m] = a[m][end]["value"]
        x = a["revenue"].get(end) or a["net_income"].get(end)
        r["source"] = {**source_of(cik,x),"period_end":end,"form":x["form"],"tag":x["tag"]}
        rows.append(add_margins(r))
    for i, r in enumerate(rows):
        if i and rows[i-1].get("revenue") and r.get("revenue") is not None:
            r["revenue_yoy"] = r["revenue"]/rows[i-1]["revenue"]-1
    return list(reversed(rows))[:10]

def source_of(cik, x):
    acc = x.get("accn")
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc.replace('-','')}/" if acc else None
    return quality_source(f"sec:{cik}:{acc or ''}","SEC EDGAR",url,acc)

def period_label(start, end):
    if not start: return f"Bilan au {end}"
    days = _days(start,end)
    for lo,hi,name in ((70,125,"3M · Three Months Ended"),(150,220,"6M cumulés"),(240,310,"9M cumulés"),(340,385,"12M · Twelve Months Ended")):
        if lo <= days <= hi: return f"{name} {end}"
    return f"{days} jours au {end}"

TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY", "").strip()
VALUATION_FUNDAMENTALS_CACHE = {}

MARKET_CACHE_DIR=os.getenv("EQUITY_DATA_DIR", "/tmp/equity_intelligence_cache")
MARKET_CACHE_TTL_SECONDS=int(os.getenv("TWELVEDATA_CACHE_TTL_SECONDS", "72000"))

def _cache_path(symbol):
    os.makedirs(MARKET_CACHE_DIR,exist_ok=True)
    safe=re.sub(r"[^A-Z0-9._-]","_",symbol.upper())
    return os.path.join(MARKET_CACHE_DIR,f"twelve_{safe}_daily.json")

def _td_series(symbol, adjust):
    params={"symbol":symbol,"interval":"1day","outputsize":5000,"order":"ASC","adjust":adjust,"apikey":TWELVEDATA_API_KEY}
    r=requests.get("https://api.twelvedata.com/time_series",params=params,timeout=35)
    r.raise_for_status(); data=r.json()
    if data.get("status")=="error" or not isinstance(data.get("values"),list):
        raise RuntimeError(str(data.get("message") or data.get("code") or "Réponse Twelve Data invalide."))
    out={}
    for x in data["values"]:
        day=(x.get("datetime") or "")[:10]; close=to_float(x.get("close"))
        if day and close and close>0: out[day]=close
    return out

def twelve_daily_history(symbol, force_refresh=False):
    """Deux requêtes par ticker et par durée de cache : cours ajustés des splits et cours bruts."""
    if not TWELVEDATA_API_KEY:
        raise HTTPException(503,"TWELVEDATA_API_KEY n'est pas configurée dans Render.")
    path=_cache_path(symbol).replace(".json","_v12.json")
    cached=None
    try:
        with open(path,"r",encoding="utf-8") as f: cached=json.load(f)
    except Exception: pass
    fresh=cached and datetime.now(timezone.utc).timestamp()-cached.get("cached_epoch",0)<MARKET_CACHE_TTL_SECONDS
    if fresh and not force_refresh:
        return {**cached,"cache":"hit"}
    try:
        adj=_td_series(symbol,"splits"); warning=None
        try: raw=_td_series(symbol,"none")
        except Exception as exc:
            raw={}; warning=f"Cours non ajustés indisponibles ({exc}) : multiples antérieurs à un split non fiables."
        prices=[{"date":d,"close":c,"raw":raw.get(d,c)} for d,c in sorted(adj.items())]
        if not prices: raise RuntimeError("Aucun cours journalier retourné.")
        now=datetime.now(timezone.utc)
        payload={"prices":prices,"cached_at":now.isoformat(),"cached_epoch":now.timestamp(),"warning":warning}
        if raw:
            with open(path+".tmp","w",encoding="utf-8") as f: json.dump(payload,f,separators=(",",":"))
            os.replace(path+".tmp",path)
        return {**payload,"cache":"miss/refreshed"}
    except Exception as exc:
        if cached: return {**cached,"cache":"stale-fallback","warning":str(exc)}
        raise HTTPException(502,f"Twelve Data historique indisponible : {exc}")

def twelve_quote(symbol):
    """Optional Twelve Data quote. The API key stays server-side in Render env vars."""
    if not TWELVEDATA_API_KEY:
        return {"available":False,"provider":"Twelve Data","reason":"TWELVEDATA_API_KEY non configurée."}
    try:
        url="https://api.twelvedata.com/quote"
        r=requests.get(url,params={"symbol":symbol,"apikey":TWELVEDATA_API_KEY},timeout=15)
        r.raise_for_status()
        data=r.json()
        if data.get("status")=="error" or data.get("code"):
            return {"available":False,"provider":"Twelve Data","reason":data.get("message") or "Erreur Twelve Data."}
        price=to_float(data.get("close") or data.get("price"))
        prev=to_float(data.get("previous_close"))
        change=to_float(data.get("percent_change"))
        return {"available":price is not None,"provider":"Twelve Data","price":price,"previous_close":prev,"change_pct":change,
                "currency":data.get("currency"),"timestamp":data.get("timestamp"),"datetime":data.get("datetime"),"symbol":data.get("symbol")}
    except Exception as e:
        return {"available":False,"provider":"Twelve Data","reason":str(e)}


def instant_metric_history(facts, metric):
    rows={}
    for tax,tag,meta in find_concepts(facts,metric):
        units=meta.get("units",{})
        unit="USD" if "USD" in units else next(iter(units),None)
        if not unit: continue
        for x in units.get(unit,[]):
            if x.get("form") not in ("10-K","10-Q","20-F","40-F"): continue
            if not x.get("end"): continue
            v=to_float(x.get("val"))
            if v is None: continue
            key=x["end"]
            old=rows.get(key)
            if old is None or (x.get("filed","") or "")>(old.get("filed","") or ""):
                rows[key]={"period_end":key,"value":v,"taxonomy":tax,"tag":tag,"form":x.get("form"),"filed":x.get("filed"),"unit":unit}
    return sorted(rows.values(),key=lambda z:z["period_end"])

COMPANY_CACHE = {}
COMPANY_CACHE_TTL = 6*3600

def load_company(symbol, refresh=False):
    hit=COMPANY_CACHE.get(symbol)
    if hit and not refresh and time.time()-hit["at"]<COMPANY_CACHE_TTL: return hit
    tickers=sec_get(TICKER_URL)
    rec=next((v for v in tickers.values() if v.get("ticker","").upper()==symbol),None)
    if not rec: raise HTTPException(404,"Ticker introuvable dans company_tickers.json (SEC)")
    cik=str(rec["cik_str"]).zfill(10)
    sub=sec_get(SUB_URL.format(cik=cik)); facts=sec_get(FACTS_URL.format(cik=cik))
    rpo={k:instant_metric_history(facts,k) for k in ("rpo","rpo_current")}
    entry={"at":time.time(),"cik":cik,"sub":sub,"model":Model(facts),"rpo":rpo}
    if len(COMPANY_CACHE)>=20: COMPANY_CACHE.pop(next(iter(COMPANY_CACHE)))  # mémoire Render limitée
    COMPANY_CACHE[symbol]=entry
    return entry

def build_company(symbol, refresh=False):
    c=load_company(symbol,refresh); cik=c["cik"]; sub=c["sub"]; model=c["model"]
    recent=sub.get("filings",{}).get("recent",{})
    filings=[]
    for i,form in enumerate(recent.get("form",[])):
        if form not in ("10-K","10-Q","20-F","40-F","6-K"): continue
        acc=recent["accessionNumber"][i]; doc=recent["primaryDocument"][i]
        src=source_of(cik,{"accn":acc}); src["filing_url"]=(src["filing_url"] or "")+doc
        filings.append({"filing_date":recent["filingDate"][i],"form":form,"period":recent["reportDate"][i],"primary_document":doc,**src})
        if len(filings)>=20: break

    today=date.today().isoformat()
    st=model.state(today); bal=model.balance(today)
    quarterly=build_quarterly(model,st); hist=build_annual(st,cik)
    end=st["end"]
    ltm=add_margins({**st["ltm"]}) if end else {}
    warnings=[]
    if end:
        meta=st["meta"].get("revenue") or st["meta"].get("net_income") or {}
        ltm.update({"end":end,"basis":meta.get("basis"),"label":f"Twelve Months Ended {end}","method":meta.get("method")})
        ends=set(st["q"]["revenue"])|set(st["a"]["revenue"])
        prior=year_before(end,ends)
        if prior:
            x=ltm_at(st["q"]["revenue"],st["a"]["revenue"],prior)
            if x and x["value"] and ltm.get("revenue") is not None: ltm["revenue_yoy"]=ltm["revenue"]/x["value"]-1
        if "operating_income" in ltm and "da" in ltm: ltm["ebitda"]=ltm["operating_income"]+ltm["da"]

    # Valorisation actuelle : mêmes formules que l'historique
    market=twelve_quote(symbol)
    factor=lambda d:1.0
    try:
        series=twelve_daily_history(symbol); factor=split_factor_fn(series["prices"])
    except HTTPException as e:
        warnings.append(f"Historique des cours indisponible, splits non vérifiés : {e.detail}")
    annual_filer=not st["q"]["net_income"]
    shares,share_src=model.share_count(today,factor,annual_filer)
    if model.currency!="USD":
        warnings.append(f"Comptes publiés en {model.currency} : multiples désactivés (cours en USD).")
    if any(f["form"]=="20-F" for f in filings):
        warnings.append("Déposant 20-F : vérifier la parité ADR / action ordinaire avant d'utiliser les multiples.")
    if market.get("available") and market.get("price") and model.currency=="USD" and market.get("currency") in (None,"USD"):
        cap,ev,mult=multiples_from(market["price"],shares,st["ltm"],bal)
        market.update({"market_cap_estimated":cap,"enterprise_value_estimated":ev,"pe_ltm":mult["p_e"],"p_fcf":mult["p_fcf"],
            "p_ocf":mult["p_ocf"],"ev_ebit":mult["ev_ebit"],"ev_ebitda":mult["ev_ebitda"],"share_source":share_src,
            "valuation_method":"Capitalisation = cours × actions SEC ; flux sur 12 mois (LTM) ; dette et trésorerie au dernier bilan."})

    # Ratios LTM
    end_src=source_of(cik,(st["q"]["net_income"].get(end) or st["a"]["net_income"].get(end) or {})) if end else source_of(cik,{})
    ratios={}
    def ratio(name,val,method):
        if val is not None: ratios[name]={"value":val,"method":method,**end_src}
    for name,label in (("gross_margin","Marge brute / CA"),("operating_margin","Résultat opérationnel / CA"),
                       ("net_margin","Résultat net / CA"),("fcf_margin","(CFO − Capex) / CA"),("cfo_margin","CFO / CA")):
        ratio(name,ltm.get(name),f"{label} · LTM au {end}")
    def inst(tags,at):
        for t in tags:
            rows={e:r for (_,e),r in snapshot(model.inst[t],today).items()}
            if at in rows: return rows[at]["value"]
        return None
    eq_tags=["StockholdersEquity","StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest","Equity"]
    equity=inst(eq_tags,bal["end"]); assets=inst(["Assets"],bal["end"])
    ni=ltm.get("net_income"); oi=ltm.get("operating_income"); fcf=ltm.get("fcf")
    if equity and equity>0 and ni is not None:
        all_eq={e for t in eq_tags for (_,e) in model.inst[t]}
        prior=year_before(bal["end"],all_eq); prev=inst(eq_tags,prior) if prior else None
        ratio("roe",ni/((equity+prev)/2 if prev and prev>0 else equity),"Résultat net LTM / capitaux propres moyens")
    if bal["debt"] is not None and equity is not None:
        invested=equity+bal["debt"]-bal["cash"]
        if invested>0 and oi is not None: ratio("roic",oi/invested,"EBIT LTM avant impôt / (capitaux propres + dette − trésorerie)")
        if assets: ratio("debt_to_assets",bal["debt"]/assets,"Dette financière / actifs")
        if fcf and fcf>0: ratio("net_debt_to_fcf",(bal["debt"]-bal["cash"])/fcf,"(Dette − trésorerie) / FCF LTM (en années)")

    # KPI normalisés : flux = LTM, stocks = dernier bilan
    metrics={}
    def metric(name,val,period,method):
        if val is not None: metrics[name]={"value":val,"period":period,"method":method,"canonical_metric":name,"kind":"money",**end_src}
    for k in ("revenue","gross_profit","operating_income","net_income","cfo","capex","da","fcf","ebitda"):
        metric(k,ltm.get(k),f"LTM 12M au {end}",ltm.get("method"))
    for k,v in (("cash",bal["cash"]),("debt",bal["debt"]),("equity",equity),("assets",assets)):
        metric(k,v,f"Bilan au {bal['end']}","Dernier bilan publié")

    # Faits XBRL bruts avec la durée réelle de chaque chiffre
    facts_rows=[]
    for m in FLOW_METRICS:
        rows=sorted(snapshot(model.flows[m],today).values(),key=lambda r:(r["end"],r["start"]),reverse=True)[:8]
        for r in rows:
            facts_rows.append({**r,**source_of(cik,r),"canonical_metric":m,"period_end":r["end"],"period":period_label(r["start"],r["end"])})

    diluted_row=max(snapshot(model.diluted,today).values(),key=lambda r:(r["end"],r["filed"]),default=None)
    diluted=diluted_row["value"]*factor(diluted_row["filed"]) if diluted_row else None
    per=lambda v: v/diluted if v is not None and diluted else None
    investor={"quarterly_count":len(quarterly),"latest_period":end,"revenue_ltm":ltm.get("revenue"),"operating_income_ltm":oi,
              "fcf_ltm":fcf,"ocf_ltm":ltm.get("cfo"),"ebitda_ltm":ltm.get("ebitda"),"diluted_shares":diluted,
              "annual_eps":per(ni),"fcf_per_share":per(fcf),"ocf_per_share":per(ltm.get("cfo"))}

    hrpo=c["rpo"]
    backlog={"rpo":(hrpo["rpo"] or [None])[-1],"current_rpo":(hrpo["rpo_current"] or [None])[-1],
             "history":hrpo["rpo"][-12:],"current_history":hrpo["rpo_current"][-12:],
             "definition":"RPO publié en XBRL. Ce n'est pas nécessairement le backlog commercial total."}

    inf={"label":"Neutre / mixte","reason":"Pas assez de trimestres comparables."}
    if quarterly:
        cur=quarterly[-1]; by_end={q["period_end"]:q for q in quarterly}
        p=by_end.get(year_before(cur["period_end"],by_end) or "")
        if p and None not in (cur.get("revenue_yoy"),cur.get("gross_margin"),p.get("gross_margin"),cur.get("fcf")) and p.get("fcf"):
            rg=cur["revenue_yoy"]; mg=cur["gross_margin"]-p["gross_margin"]; fg=(cur["fcf"]-p["fcf"])/abs(p["fcf"])
            label="Inflexion positive" if rg>0 and mg>0 and fg>0 else "Inflexion négative" if mg<0 and fg<0 else "Mixte"
            inf={"label":label,"reason":f"Trimestre vs même trimestre N-1 : CA {rg*100:+.1f} %, marge brute {mg*100:+.1f} pt, FCF {fg*100:+.1f} %."}
    signals={"inflection":inf}
    def sig(k,name,reason):
        if name in ratios: signals[k]={"label":f"{ratios[name]['value']*100:.1f} %","reason":reason}
    sig("margin","operating_margin","Marge opérationnelle LTM."); sig("cash","fcf_margin","Marge FCF LTM.")
    sig("balance","debt_to_assets","Dette financière / actifs.")
    if ltm.get("revenue_yoy") is not None: signals["growth"]={"label":f"{ltm['revenue_yoy']*100:+.1f} %","reason":"CA LTM vs LTM un an plus tôt."}
    signals["capital"]={"label":"À analyser","reason":"Dilution, SBC et rachats : à documenter dans le dossier."}
    required=["revenue","operating_income","cfo","capex","assets","cash","equity"]
    quality=round(100*sum(k in metrics for k in required)/len(required))
    signals["evidence"]={"label":f"{quality} %","reason":"Couverture des familles SEC/XBRL requises."}
    components={"Evidence":{"score":quality,"reason":"Couverture des données primaires."},"Growth":{"score":50,"reason":"Valeur neutre : à juger dans le dossier."},
                "Margins":{"score":50,"reason":"Valeur neutre : tendance et pairs à analyser."},"Balance":{"score":50,"reason":"Valeur neutre : échéances et leases à analyser."}}
    total=round(sum(v["score"] for v in components.values())/len(components))

    audit=[{"id":f"metric:{n}","metric":n,"value":v["value"],"method":f"{v['period']} · {v.get('method') or ''}","source_name":v["source_name"],"filing_url":v["filing_url"],"retrieved_at":v["retrieved_at"]} for n,v in metrics.items()]
    audit+=[{"id":f"ratio:{n}","metric":n,"value":v["value"],"formula":v["method"],"source_name":v["source_name"],"filing_url":v["filing_url"],"retrieved_at":v["retrieved_at"]} for n,v in ratios.items()]

    return {"company":{"ticker":symbol,"name":sub.get("name"),"cik":cik,"exchange":(sub.get("exchanges") or [None])[0],
                       "jurisdiction":sub.get("stateOfIncorporation"),"currency":model.currency,"form_family":"SEC/US","taxonomy":"XBRL"},
            "filings":filings,"facts":facts_rows,"metrics":metrics,"ratios":ratios,"history":hist,"quarterly":quarterly[-40:],"investor":investor,
            "ltm":ltm,"signals":signals,"market":market,"backlog":backlog,"warnings":warnings,"quality":{"score":quality,"required":required},
            "score":{"total":total,"components":components,"interpretation":"Score partiel, ce n'est pas une recommandation."},"audit":audit}

def _num_cell(value):
    """Parse numeric cells and human-entered strings such as '2,61 B' or '666 M'."""
    if value is None or isinstance(value, bool):
        return None, None
    if isinstance(value, (int, float)):
        return float(value), None
    if not isinstance(value, str):
        return None, None
    raw=value.strip()
    if not raw:
        return None, None
    if raw.startswith("="):
        m=re.search(r",\s*(-?\d+(?:\.\d+)?)\s*\)\s*$", raw)
        return (float(m.group(1)), None) if m else (None, None)
    pct=raw.endswith("%")
    raw=raw.replace("%","").replace("\u00a0"," ").strip()
    suffix=None
    m=re.search(r"\s*(B|Bn|Md|Milliard|M|Mn|Million)\s*$",raw,re.I)
    if m:
        suffix=m.group(1).lower()
        raw=raw[:m.start()].strip()
    raw=raw.replace(" ","")
    if "," in raw and "." in raw:
        if raw.rfind(",")>raw.rfind("."): raw=raw.replace(".","").replace(",",".")
        else: raw=raw.replace(",","")
    elif "," in raw: raw=raw.replace(",",".")
    try:
        v=float(raw)
        if pct: v/=100
        return v,suffix
    except Exception:
        return None,suffix

def _formula_ticker(cell_value):
    if not isinstance(cell_value,str): return None
    m=re.search(r'GOOGLEFINANCE\(\s*""([^"]+)""',cell_value,re.I)
    return m.group(1).strip().upper().split(":")[-1] if m else None

def _row_label(ws,row):
    return str(ws.cell(row,2).value or "").strip().lower()

def _money_billions(value, suffix, label, revenue_b=None):
    if value is None: return None
    if suffix in ("m","mn","million"): return value/1000.0
    if suffix in ("b","bn","md","milliard"): return value
    if "milliard" in label or "billion" in label: return value
    if "revenue" in label: return value
    if revenue_b and abs(value)>max(10.0,revenue_b*10): return value/1000.0
    return value

def parse_forecast_workbook(file_bytes, filename):
    try:
        import openpyxl
        wb=openpyxl.load_workbook(BytesIO(file_bytes),data_only=True,read_only=False)
        wbf=openpyxl.load_workbook(BytesIO(file_bytes),data_only=False,read_only=False)
    except Exception as e:
        raise HTTPException(400,f"Fichier Excel illisible : {e}")
    companies={}
    skipped=[]
    for ws in wb.worksheets:
        if str(ws["B11"].value or "").strip().lower() not in ("years","year","années","annees"):
            continue
        ticker=_formula_ticker(wbf[ws.title]["C5"].value)
        if not ticker:
            skipped.append(ws.title); continue
        # repli : classeur sans valeurs mises en cache (formules jamais calculées)
        for row in wbf[ws.title].iter_rows():
            for f in row:
                if ws[f.coordinate].value is None and isinstance(f.value,str) and f.value.startswith("="):
                    ws[f.coordinate].value=f.value
        years=[]
        for c in range(3,10):
            y,_=_num_cell(ws.cell(11,c).value)
            if y is not None: years.append((c,int(y)))
        if not years: continue
        revenue_label=_row_label(ws,12)
        revenue_b={}
        for c,y in years:
            v,suffix=_num_cell(ws.cell(12,c).value)
            revenue_b[y]=_money_billions(v,suffix,revenue_label) if v is not None else None
        forecasts=[]
        for idx,(c,y) in enumerate(years):
            rv=revenue_b.get(y)
            def rawrow(r): return _num_cell(ws.cell(r,c).value)[0]
            rev_growth=rawrow(13)
            if rev_growth is None and idx>0:
                prior=revenue_b.get(years[idx-1][1])
                if prior not in (None,0) and rv is not None: rev_growth=rv/prior-1
            metric15_label=_row_label(ws,15)
            raw_15,suf15=_num_cell(ws.cell(15,c).value)
            metric15=_money_billions(raw_15,suf15,metric15_label,rv) if raw_15 is not None else None
            eps=rawrow(20); pe_low=rawrow(21); pe_high=rawrow(22); cfps=rawrow(23)
            ni_margin=rawrow(18); fcf_margin=rawrow(19); ebit_margin=rawrow(14)
            # Some margin cells were entered as 25 (General format) rather than 0.25 (percentage format).
            def norm_margin(v):
                return (v/100.0 if v is not None and abs(v)>1 else v)
            ni_margin=norm_margin(ni_margin); fcf_margin=norm_margin(fcf_margin); ebit_margin=norm_margin(ebit_margin)
            eps_growth=None
            if idx>0:
                prev_eps=forecasts[-1].get("eps")
                if eps is not None and prev_eps not in (None,0): eps_growth=eps/prev_eps-1
            forecasts.append({
                "year":y,"revenue_bn":rv,"revenue_growth":rev_growth,
                "profit_metric_label":ws.cell(15,2).value or "EBIT/EBITDA",
                "profit_metric_bn":metric15,"profit_margin":ebit_margin,
                "net_income_margin":ni_margin,"fcf_margin":fcf_margin,
                "eps":eps,"eps_growth":eps_growth,"pe_low":pe_low,"pe_high":pe_high,
                "cash_flow_per_share":cfps,
                "share_price_low_eps":eps*pe_low if eps is not None and pe_low is not None else None,
                "share_price_high_eps":eps*pe_high if eps is not None and pe_high is not None else None,
                "share_price_low_cashflow":cfps*pe_low if cfps is not None and pe_low is not None else None,
                "share_price_high_cashflow":cfps*pe_high if cfps is not None and pe_high is not None else None
            })
        target,_=_num_cell(ws["C4"].value)
        company_name=ws["C1"].value or ws.title
        actuals=[]
        for c in range(6,10):
            yr,_=_num_cell(ws.cell(4,c).value)
            if yr is not None:
                actuals.append({"year":int(yr),"price":_num_cell(ws.cell(5,c).value)[0],
                    "pe":_num_cell(ws.cell(6,c).value)[0],"market_cap":_num_cell(ws.cell(7,c).value)[0],
                    "eps":_num_cell(ws.cell(8,c).value)[0]})
        companies[ticker]={"ticker":ticker,"name":str(company_name),"sheet":ws.title,"target_price":target,
            "target_label":ws["B4"].value,"price_label":ws["B5"].value,
            "profit_metric_label":ws["B15"].value,"revenue_label":ws["B12"].value,
            "forecasts":forecasts,"actuals":actuals,
            "source":{"type":"user_workbook","filename":filename,"sheet":ws.title,
                      "imported_at":datetime.now(timezone.utc).isoformat()}}
    if not companies:
        raise HTTPException(400,"Aucun onglet société reconnu. Attendu : B11='Years' et un ticker GoogleFinance en C5.")
    return {"ok":True,"filename":filename,"companies":companies,"company_count":len(companies),
        "skipped_sheets":skipped,
        "storage":"Le fichier n'est pas conservé sur le serveur ; le navigateur conserve les prévisions importées localement."}

@APP.post("/api/forecasts/import")
async def import_forecasts(file: UploadFile = File(...)):
    filename=file.filename or "forecast.xlsx"
    if not filename.lower().endswith((".xlsx",".xlsm")):
        raise HTTPException(400,"Format attendu : .xlsx ou .xlsm")
    data=await file.read()
    if len(data)>15*1024*1024:
        raise HTTPException(413,"Fichier trop volumineux (maximum 15 Mo).")
    return parse_forecast_workbook(data,filename)


APP_ACCESS_TOKEN = os.getenv("APP_ACCESS_TOKEN","").strip()
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID","").strip()
GOOGLE_SA_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON","").strip()

def download_google_sheet(sheet_id):
    """Feuille privée : compte de service (recommandé). Sinon : partage « tous les utilisateurs disposant du lien »."""
    if GOOGLE_SA_JSON:
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        creds=service_account.Credentials.from_service_account_info(json.loads(GOOGLE_SA_JSON),scopes=["https://www.googleapis.com/auth/drive.readonly"])
        r=AuthorizedSession(creds).get(f"https://www.googleapis.com/drive/v3/files/{sheet_id}/export",
            params={"mimeType":"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},timeout=45)
    else:
        r=requests.get(f"https://docs.google.com/spreadsheets/d/{sheet_id}/export",params={"format":"xlsx"},timeout=45)
    if r.status_code!=200 or r.content[:2]!=b"PK":
        raise HTTPException(502,"Feuille inaccessible : vérifie le partage (compte de service ou lien en lecture).")
    return r.content

@APP.post("/api/forecasts/sheet")
def import_google_sheet(payload: dict = Body(default={}), x_app_token: str = Header(default="")):
    # Avec un compte de service, le serveur lit une feuille privée : un jeton est obligatoire.
    if GOOGLE_SA_JSON and not APP_ACCESS_TOKEN:
        raise HTTPException(503,"Définis APP_ACCESS_TOKEN dans Render avant d'utiliser le compte de service.")
    if APP_ACCESS_TOKEN and not hmac.compare_digest(x_app_token.encode(),APP_ACCESS_TOKEN.encode()):
        raise HTTPException(401,"Jeton d'accès incorrect.")
    url=str(payload.get("url") or "").strip()
    if url:
        m=re.search(r"/d/([A-Za-z0-9_-]{20,})",url) or re.fullmatch(r"([A-Za-z0-9_-]{20,})",url)
        if not m: raise HTTPException(400,"Lien Google Sheets non reconnu.")
        sheet_id=m.group(1)
    else:
        sheet_id=GOOGLE_SHEET_ID
    if not sheet_id: raise HTTPException(400,"Colle le lien de la feuille ou définis GOOGLE_SHEET_ID dans Render.")
    return parse_forecast_workbook(download_google_sheet(sheet_id),"Google Sheet CTO")

@APP.get("/api/valuation/history")
def valuation_history(symbol:str, refresh:bool=False):
    symbol=symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-]{1,12}",symbol): raise HTTPException(400,"Invalid symbol")
    c=load_company(symbol)
    market=twelve_daily_history(symbol,force_refresh=refresh)
    points=calculate_daily_multiples(market["prices"],c["model"])
    return {"ticker":symbol,"provider":"Twelve Data","points":points,"price_points":len(market["prices"]),"multiple_points":len(points),
            "cache":market.get("cache"),"cached_at":market.get("cached_at"),"warning":market.get("warning"),
            "method":"LTM = 12 mois publiés à la date (exercice ou 4 trimestres consécutifs). Actions SEC corrigées des splits.",
            "limitations":["Dividendes non ajoutés au cours. Spin-offs à contrôler.","Multiple vide si perte, donnée manquante ou comptes trop anciens.","XBRL disponible à partir de 2009-2011 environ."]}

@APP.get("/")
def home():
    return FileResponse(os.path.join(os.path.dirname(__file__), "index.html"))

@APP.get("/health")
def health():
    return {"ok":True,"service":"Equity Intelligence SEC Engine","version":"12","sec_user_agent_configured":bool(UA and "@" in UA),"twelve_data_configured":bool(TWELVEDATA_API_KEY),"forecast_import":"xlsx + Google Sheet","sheet_token_required":bool(APP_ACCESS_TOKEN),"retrieved_at":datetime.now(timezone.utc).isoformat()}

@APP.get("/health/sec")
def health_sec():
    try:
        data=sec_get(TICKER_URL)
        return {"ok":True,"sec_access":True,"ticker_count":len(data),"retrieved_at":datetime.now(timezone.utc).isoformat()}
    except Exception as e:
        return {"ok":False,"sec_access":False,"error":str(e),"retrieved_at":datetime.now(timezone.utc).isoformat()}

@APP.get("/api/company")
def company(symbol:str, refresh:bool=False):
    symbol=symbol.strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-]{1,12}",symbol):
        raise HTTPException(400,"Invalid symbol")
    try:
        return build_company(symbol,refresh)
    except HTTPException:
        raise
    except requests.HTTPError as e:
        raise HTTPException(502,f"SEC request failed: {e}")
    except Exception as e:
        raise HTTPException(500,str(e))
