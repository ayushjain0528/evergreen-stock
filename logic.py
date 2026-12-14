"""Business rules. Stock is never stored: it is always the sum of the Moves ledger (void entries ignored)."""
import re
import json, os
import pandas as pd
from store import SCHEMA, new_id, stamp, today, hash_pin, check_hash, token_hash, new_token, now
from datetime import timedelta, date as _date

LOGIC_VERSION = "2026-12-14-e"
BUCKETS = ["good", "hold", "bgrade", "recycle", "scrap"]
BUCKET_NAME = {"good": "Good stock", "hold": "On hold (returns)", "bgrade": "B-grade", "recycle": "To recycle", "scrap": "Scrap"}
ROLES = ["admin", "supervisor", "operator", "loader", "sales"]
NAV = {
    "admin":      ["Stock", "Production", "Dispatch", "Orders", "Customers", "Map", "Inward", "Add Stock", "WhatsApp", "Returns", "Raw & Waste", "Count", "Transport", "Sprinkler loads", "Day book", "Prices", "Summary", "Reports", "Fix entries", "Admin"],
    "supervisor": ["Stock", "Production", "Dispatch", "Orders", "Customers", "Map", "Inward", "Add Stock", "WhatsApp", "Returns", "Raw & Waste", "Count", "Transport", "Sprinkler loads", "Day book", "Prices", "Summary", "Reports", "Fix entries"],
    "operator":   ["Stock", "Production", "Inward", "Add Stock", "Raw & Waste", "Count"],
    "loader":     ["Stock", "Dispatch", "Customers", "Inward", "Returns"],
    "sales":      ["Stock", "Orders", "Customers", "Returns"],
}
NAV_MAIN = ["Stock", "Production", "Dispatch", "Orders", "Customers", "Inward"]   # the rest sit under "More"
SESSION_DAYS = 365

def f(x, d=0.0):
    try: return float(x)
    except Exception: return d

def fmt(q):
    q = round(f(q), 3)
    return str(int(q)) if q == int(q) else ("%.3f" % q).rstrip("0").rstrip(".")

def money(v):
    """Indian digit grouping: 1,58,63,657"""
    n = int(round(f(v))); sg = "-" if n < 0 else ""; s = str(abs(n))
    if len(s) > 3: s = ",".join(filter(None, [(s[:-3][::-1].replace(",", ""))[::-1] and ",".join([s[:-3][max(0, i - 2):i] for i in range(len(s[:-3]), 0, -2)][::-1]), s[-3:]]))
    return "₹" + sg + s

# ---------- reading ----------
def pack_of(it):
    """Rolls in one bag for this item (0 = not sold in bags). Only for items counted in rolls. Taken from the Pack column, else from a spec such as '8rolls each'."""
    try:
        if str(it["unit"]).strip().lower() != "rolls": return 0.0
        p = f(it.get("pack") if hasattr(it, "get") else it["pack"])
        if p > 0: return p
        m = re.search(r"(\d+)\s*rolls?\s*each", "%s %s" % (it["item"], it["spec"]), re.I)
        return float(m.group(1)) if m else 0.0
    except Exception:
        return 0.0

def bags_text(qty, pack):
    """'23 bags + 5 rolls' for a quantity of rolls (empty if the item has no bag size or less than one bag)."""
    q = f(qty); p = f(pack)
    if p <= 0 or q < p - 1e-9: return ""
    n = int((q + 1e-9) // p); r = q - n * p
    return "%d bag%s" % (n, "" if n == 1 else "s") + ((" + %s roll%s" % (fmt(r), "" if abs(r - 1) < 1e-9 else "s")) if r > 1e-9 else "")

def set_item_pack(store, item_id, pack):
    it = next((x for x in store.rows("Items") if x["id"] == item_id), None)
    if not it: raise Problem("Item not found.")
    p = f(pack)
    if p < 0: raise Problem("Rolls per bag cannot be negative.")
    row = dict(it); row["pack"] = (round(p, 3) if p > 0 else ""); store.update("Items", it["_r"], row)

def items_df(rows, active_only=True):
    df = pd.DataFrame(rows, columns=SCHEMA["Items"] + ["_r"])
    for c in ("price", "min_level", "std_weight"): df[c] = df[c].map(f)
    df["subcategory"] = df["subcategory"].fillna("").astype(str).str.strip()
    df["pack"] = df.apply(lambda r: pack_of(r), axis=1)
    df["active"] = df["active"].astype(str).isin(["1", "True", "true", "1.0"])
    if active_only: df = df[df["active"]]
    df["name"] = (df["item"].str.strip() + " " + df["spec"].str.strip()).str.strip()
    df["label"] = df["brand"].str.strip() + " | " + df["name"] + "  [" + df["unit"] + "]"
    return df.reset_index(drop=True)

def moves_df(rows):
    df = pd.DataFrame(rows, columns=SCHEMA["Moves"] + ["_r"])
    df["qty"] = df["qty"].map(f)
    df["void"] = df["void"].astype(str).isin(["1", "True", "true", "1.0"])
    return df

def stock_table(items, moves):
    live = moves[~moves["void"]]
    p = live.pivot_table(index="item_id", columns="bucket", values="qty", aggfunc="sum", fill_value=0.0)
    for b in BUCKETS:
        if b not in p.columns: p[b] = 0.0
    p = p[BUCKETS]
    out = items.set_index("id").join(p).fillna({b: 0.0 for b in BUCKETS})
    listrate = out["price"] / out["pack"].where(out["pack"] > 0, 1.0)   # items sold in bags: the list price is per bag, stock is in rolls
    # average price actually sold this month (priced dispatch lines only); stock is valued at it, and at the list price when nothing was priced this month
    out["avg_m"] = 0.0
    try:
        mon = str(today())[:7]
        d = live[(live["type"] == "dispatch") & (live["bucket"] == "good") & (live["date"].astype(str).str[:7] == mon)].copy()
        d["pr"] = d["price"].map(f); d["q"] = -d["qty"]; d = d[(d["pr"] > 0) & (d["q"] > 0)]
        if len(d):
            d["v"] = d["q"] * d["pr"]; g = d.groupby("item_id")[["v", "q"]].sum(); avg = (g["v"] / g["q"]).round(2)
            out["avg_m"] = out.index.map(lambda i: float(avg.get(i, 0.0)))
    except Exception: pass
    out["rate"] = out["avg_m"].where(out["avg_m"] > 0, listrate)
    out["value"] = out["good"] * out["rate"]
    return out.reset_index().rename(columns={"index": "id"})

def list_values(rows, kind):
    return sorted({r["name"] for r in rows if r["kind"] == kind and str(r["active"]) in ("1", "True", "true", "1.0")}, key=str.lower)

def categories(items_rows, list_rows):
    order = ["ISI Pipe", "Non-ISI Pipe", "Microtube & Tubing", "Rain Pipe", "Filters", "Valves & Venturi", "Drippers & Emitters", "Sprinkler", "Raw Material"]
    have = {r["category"] for r in items_rows if r["category"]} | set(list_values(list_rows, "category"))
    return [c for c in order if c in have] + sorted(have - set(order))

# ---------- writing ----------
class Problem(Exception): pass

def _move(item_id, qty, bucket, typ, ref, user, date=None, **kw):
    return dict(id=new_id(), ts=stamp(), date=date or today(), item_id=item_id, qty=round(float(qty), 3), bucket=bucket, type=typ, ref=ref,
                party=kw.get("party", ""), vehicle=kw.get("vehicle", ""), machine=kw.get("machine", ""), shift=kw.get("shift", ""),
                note=kw.get("note", ""), user=user, void="", price=kw.get("price", ""))

def check_qty(q, allow_zero=False):
    q = f(q, -1)
    if q < 0 or (q == 0 and not allow_zero): raise Problem("Please enter a quantity greater than zero.")
    if q > 1_000_000: raise Problem("That quantity looks too large. Please check it.")
    return q

def already(store, ref):
    return any(m["ref"] == ref for m in store.rows("Moves")[-400:])

def good_now(store, item_id):
    tot = 0.0
    for m in store.rows("Moves"):
        if m["item_id"] == item_id and m["bucket"] == "good" and str(m["void"]) not in ("1", "True", "true"): tot += f(m["qty"])
    return tot

def add_production(store, user, item_id, qty, date, shift="", machine="", note="", ref="", party=""):
    q = check_qty(qty); ref = ref or new_id()
    if already(store, ref): return
    store.append("Moves", [_move(item_id, q, "good", "production", ref, user, date, shift=shift, machine=machine, note=note, party=" ".join(str(party or "").split()))])

def add_dispatch(store, user, lines, vehicle, party, date, note="", allow_negative=False, ref=""):
    """lines = [(item_id, qty)]"""
    if not lines: raise Problem("Add at least one item.")
    vehicle = " ".join(vehicle.upper().split())
    if not vehicle: raise Problem("Type the vehicle number.")
    ref = ref or new_id()
    if already(store, ref): return
    need = {}
    for iid, q in lines: need[iid] = need.get(iid, 0.0) + check_qty(q)
    if not allow_negative:
        for iid, q in need.items():
            have = good_now(store, iid)
            if q > have + 1e-9:
                nm = next((r for r in store.rows("Items") if r["id"] == iid), {})
                raise Problem("Not enough stock for %s %s: you have %s, trying to send %s. Fix the count in the Count tab first." % (nm.get("item", ""), nm.get("spec", ""), fmt(have), fmt(q)))
    store.append("Moves", [_move(i, -q, "good", "dispatch", ref, user, date, vehicle=vehicle.strip(), party=party.strip(), note=note) for i, q in need.items()])

def last_price(store, party, item_id):
    """Price per unit of the latest priced dispatch of this item to this customer (0 if none)."""
    best = ("", "", 0.0)
    for m in store.rows("Moves"):
        if m["type"] == "dispatch" and m["item_id"] == item_id and f(m.get("price")) > 0 and str(m["void"]) not in ("1", "True", "true", "1.0") and party_match(m["party"], party):
            best = max(best, (str(m["date"]), str(m["ts"]), f(m["price"])))
    return best[2]

def price_lines(store, d1, d2):
    """Priced dispatch lines in a date range: list of dict(party, item_id, qty, price, value, date)."""
    out = []
    for m in store.rows("Moves"):
        if m["type"] != "dispatch" or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good": continue
        if not (d1 <= str(m["date"]) <= d2): continue
        out.append(dict(party=" ".join(str(m["party"]).split()) or "(no customer)", item_id=m["item_id"], qty=-f(m["qty"]), price=f(m.get("price")), date=str(m["date"])))
    return out

def set_item_price(store, item_id, price):
    it = next((x for x in store.rows("Items") if x["id"] == item_id), None)
    if not it: raise Problem("Item not found.")
    p = f(price)
    if p < 0: raise Problem("Price cannot be negative.")
    row = dict(it); row["price"] = round(p, 2); store.update("Items", it["_r"], row)


def add_stock(store, user, item_id, qty, date, note="", ref=""):
    """Opening / extra stock: simply adds to good stock."""
    q = check_qty(qty); ref = ref or new_id()
    if already(store, ref): return
    store.append("Moves", [_move(item_id, q, "good", "opening", ref, user, date, note=note or "Stock added")])

def add_inward(store, user, item_id, qty, date, supplier="", bill="", note="", ref=""):
    """Purchased material / fittings received."""
    q = check_qty(qty); ref = ref or new_id()
    if already(store, ref): return
    n = " · ".join(x for x in [("Bill " + bill.strip()) if bill.strip() else "", note.strip()] if x)
    store.append("Moves", [_move(item_id, q, "good", "inward", ref, user, date, party=supplier.strip(), note=n)])

def import_opening(store, user, rows, date):
    """rows: dicts with id (optional), category, brand, item, spec, unit, qty, note. Adds opening stock; makes missing items.
    Everything is written in two saves (items, then stock) so it cannot stop half way, and loading the same file twice adds nothing."""
    key = lambda x: (str(x["category"]).strip().lower(), str(x["brand"]).strip().lower(), str(x["item"]).strip().lower(), str(x["spec"]).strip().lower())
    its = store.rows("Items"); by_id = {x["id"]: x for x in its}; by_key = {key(x): x for x in its}
    have = {m["ref"] for m in store.rows("Moves")}
    new_items = []; updates = {}; moves = []; seen = {}; made = 0
    for r in rows:
        q = f(r.get("qty"), 0)
        if q <= 0: continue
        rid = str(r.get("id", "") or "").strip(); it = by_id.get(rid) if rid else None
        if it is None: it = by_key.get(key(r))
        if it is None:
            if not str(r["category"]).strip() or not str(r["item"]).strip(): raise Problem("A line has no category or item name.")
            it = dict(id="I" + new_id()[:6], category=str(r["category"]).strip(), brand=str(r["brand"]).strip(), item=str(r["item"]).strip(), spec=str(r["spec"]).strip(),
                      unit=(str(r.get("unit") or "").strip() or "rolls"), kind="raw" if str(r["category"]).strip().lower().startswith("raw") else "finished",
                      price=0.0, min_level=0.0, std_weight=0, active=1, subcategory="")
            new_items.append(it); by_id[it["id"]] = it; by_key[key(it)] = it; made += 1
        else:
            chg = dict(updates.get(it["id"], it)); unit = str(r.get("unit") or "").strip()
            if str(chg["active"]) not in ("1", "True", "true", "1.0"): chg["active"] = 1
            if unit and unit != chg["unit"]: chg["unit"] = unit
            if chg != it and "_r" in it: updates[it["id"]] = chg
        seen[it["id"]] = seen.get(it["id"], 0) + 1
        ref = "open1-%s-%d" % (it["id"], seen[it["id"]])
        if ref in have: continue
        have.add(ref)
        moves.append(_move(it["id"], q, "good", "opening", ref, user, date, note=(str(r.get("note", "")).strip() or "Opening stock")))
    if new_items: store.append("Items", new_items)
    for iid, chg in updates.items(): store.update("Items", by_id[iid]["_r"], chg)
    if moves: store.append("Moves", moves)
    return made, len(moves)

def reset_all_stock(store, user):
    """Sets every item's good stock to zero by adding offsetting entries (nothing is deleted)."""
    t = stock_table(items_df(store.rows("Items"), False), moves_df(store.rows("Moves")))
    return add_counts(store, user, {r["id"]: 0 for _, r in t.iterrows() if abs(r["good"]) > 1e-9}, note="Stock reset to zero")

def add_return(store, user, item_id, qty, party, date, note="", ref=""):
    q = check_qty(qty); ref = ref or new_id()
    if already(store, ref): return
    store.append("Moves", [_move(item_id, q, "hold", "return", ref, user, date, party=party.strip(), note=note)])

def pending_returns(store):
    moves = store.rows("Moves"); res = {}
    for m in moves:
        if str(m["void"]) in ("1", "True", "true"): continue
        if m["type"] == "return": res.setdefault(m["id"], dict(m, left=0.0, _r=m["_r"]))["left"] += f(m["qty"])
    for m in moves:
        if str(m["void"]) in ("1", "True", "true"): continue
        if m["type"] == "return_decide" and m["bucket"] == "hold" and m["ref"] in res: res[m["ref"]]["left"] += f(m["qty"])
    return [r for r in res.values() if r["left"] > 1e-9]

def decide_return(store, user, ret_id, qty, dest, note=""):
    if dest not in ("good", "bgrade", "recycle", "scrap"): raise Problem("Choose what to do with it.")
    left = next((r for r in pending_returns(store) if r["id"] == ret_id), None)
    if not left: raise Problem("That return was already settled.")
    q = check_qty(qty)
    if q > left["left"] + 1e-9: raise Problem("Only %s is waiting on hold." % fmt(left["left"]))
    store.append("Moves", [_move(left["item_id"], -q, "hold", "return_decide", ret_id, user, note=note, party=left["party"]),
                           _move(left["item_id"], q, dest, "return_decide", ret_id, user, note=note, party=left["party"])])

def add_waste(store, user, item_id, qty, date, note="", ref=""):
    q = check_qty(qty); ref = ref or new_id()
    if already(store, ref): return
    store.append("Moves", [_move(item_id, -q, "good", "waste", ref, user, date, note=note), _move(item_id, q, "scrap", "waste", ref, user, date, note=note)])

def add_raw(store, user, item_id, qty, date, direction, note="", ref=""):
    q = check_qty(qty); ref = ref or new_id()
    if already(store, ref): return
    if direction == "out" and q > good_now(store, item_id) + 1e-9: raise Problem("Not enough raw material in stock for that.")
    store.append("Moves", [_move(item_id, q if direction == "in" else -q, "good", "raw_in" if direction == "in" else "raw_use", ref, user, date, note=note)])

def add_counts(store, user, counts, date=None, note="Stock count"):
    """counts = {item_id: counted_qty}; writes the difference vs the system as an adjustment."""
    st = {r["id"]: r for r in stock_table(items_df(store.rows("Items"), False), moves_df(store.rows("Moves"))).to_dict("records")}
    ref = new_id(); out = []
    for iid, c in counts.items():
        c = f(c, None) if c not in (None, "") else None
        if c is None: continue
        if c < 0 or c > 1_000_000: raise Problem("A counted quantity is not valid.")
        diff = round(c - st.get(iid, {}).get("good", 0.0), 3)
        if abs(diff) > 1e-9: out.append(_move(iid, diff, "good", "count", ref, user, date, note=note))
    if out: store.append("Moves", out)
    return len(out)

# ---------- stock count sheets (count on a date, match / difference per item, optional apply) ----------
def _as_day(x):
    """A day as YYYY-MM-DD from text, or from a Google Sheets date number (an entry edited by hand in the sheet can come back as a number such as 46349)."""
    x = str(x).strip()
    if re.match(r"^\d{4}-\d\d-\d\d", x): return x[:10]
    try:
        n = float(x)
        if 30000 < n < 80000: return (_date(1899, 12, 30) + timedelta(days=int(n))).isoformat()
    except Exception: pass
    return ""

def _mdate(m):
    return _as_day(m.get("date", "")) or _as_day(m.get("ts", "")) or "0000-00-00"

def stock_asof(moves_rows, day):
    """Good stock of every item at the end of a day (entries dated up to and including that day, cancelled ones left out)."""
    out = {}
    for m in moves_rows:
        if m["bucket"] != "good" or str(m["void"]) in ("1", "True", "true", "1.0") or _mdate(m) > day: continue
        out[m["item_id"]] = out.get(m["item_id"], 0.0) + f(m["qty"])
    return {k: round(v, 3) for k, v in out.items()}

def counts_load(store):
    """{count_id: {"name", "date", "rows": {item_id: latest row}}}; the newest saved row of an item wins, older ones stay as history."""
    res = {}
    for r in store.rows("Counts"):
        c = res.setdefault(r["count_id"], {"name": r["name"], "date": r["count_date"], "rows": {}, "ts": ""})
        c["rows"][r["item_id"]] = r; c["name"] = r["name"] or c["name"]; c["ts"] = max(c["ts"], str(r["ts"]))
    return res

def count_save(store, user, count_id, name, cdate, entries):
    """entries = {item_id: (app_qty, counted or None)}. counted None clears that item's line."""
    out = []; t = stamp()
    for iid, (app, c) in entries.items():
        if c is not None:
            c = f(c, None)
            if c is None or c < 0 or c > 1_000_000: raise Problem("A counted quantity is not valid.")
        status = "" if c is None else ("match" if abs(c - app) < 1e-9 else "diff")
        out.append(dict(count_id=count_id, name=name, count_date=cdate, item_id=iid, app_qty=round(app, 3), counted=("" if c is None else round(c, 3)), status=status, applied="", ts=t, user=user))
    if out: store.append("Counts", out)
    return len(out)

def count_apply(store, user, count_id):
    """Write the differences of a count into the stock (counted minus the app stock on the count day), once per item."""
    c = counts_load(store).get(count_id)
    if not c: raise Problem("Count not found.")
    ref = new_id(); mv = []; done = []
    for iid, r in c["rows"].items():
        if r["status"] != "diff" or str(r["applied"]) in ("1", "True", "true"): continue
        diff = round(f(r["counted"]) - f(r["app_qty"]), 3)
        if abs(diff) > 1e-9: mv.append(_move(iid, diff, "good", "count", ref, user, c["date"], note="Count '%s' as on %s" % (c["name"], c["date"]))); done.append(r)
    if not mv: return 0
    store.append("Moves", mv)
    t = stamp()
    store.append("Counts", [dict(r, applied="1", ts=t, user=user) for r in done])
    return len(mv)

def void_move_group(store, user, move_id):
    """Void an entry and everything saved with it."""
    rows = store.rows("Moves"); m = next((x for x in rows if x["id"] == move_id), None)
    if not m: raise Problem("Entry not found.")
    for x in rows:
        if x["ref"] == m["ref"] and x["type"] == m["type"] and str(x["void"]) not in ("1", "True", "true"):
            row = dict(x); row["void"] = "1"; row["note"] = (x["note"] + " [cancelled by %s]" % user).strip(); store.update("Moves", x["_r"], row)

def void_move(store, user, move_id):
    """Cancel one entry (nothing is deleted)."""
    m = next((x for x in store.rows("Moves") if x["id"] == move_id), None)
    if not m: raise Problem("Entry not found.")
    row = dict(m); row["void"] = "1"; row["note"] = (m["note"] + " [cancelled by %s]" % user).strip(); store.update("Moves", m["_r"], row)

def edit_move_qty(store, user, move_id, qty):
    """Correct the quantity of one entry; keeps its direction and records who changed it."""
    m = next((x for x in store.rows("Moves") if x["id"] == move_id), None)
    if not m or str(m["void"]) in ("1", "True", "true"): raise Problem("Entry not found.")
    if m["type"] not in ("production", "inward", "opening", "dispatch", "raw_in", "raw_use"): raise Problem("This kind of entry cannot be edited. Cancel it and enter it again.")
    q = check_qty(qty); old = f(m["qty"]); new = q if old >= 0 else -q
    if new < old and m["bucket"] == "good" and good_now(store, m["item_id"]) + (new - old) < -1e-9:
        raise Problem("That would make the stock go below zero.")
    row = dict(m); row["qty"] = round(new, 3); row["note"] = (m["note"] + " [edited %s -> %s by %s]" % (fmt(abs(old)), fmt(q), user)).strip(); store.update("Moves", m["_r"], row)

def edit_move_date(store, user, move_id, new_date):
    """Change the date of an entry; for a dispatch this moves the whole load (all lines saved together)."""
    m = next((x for x in store.rows("Moves") if x["id"] == move_id), None)
    if not m or str(m["void"]) in ("1", "True", "true"): raise Problem("Entry not found.")
    new_date = str(new_date)
    if new_date > today(): raise Problem("The date cannot be in the future.")
    group = [x for x in store.rows("Moves") if x["ref"] == m["ref"] and x["type"] == m["type"] and str(x["void"]) not in ("1", "True", "true")]
    for g in group:
        if g["date"] == new_date: continue
        row = dict(g); row["date"] = new_date; row["note"] = (g["note"] + " [date %s -> %s by %s]" % (g["date"], new_date, user)).strip(); store.update("Moves", g["_r"], row)
    return len(group)

FIXABLE = ("production", "inward", "opening", "dispatch", "raw_in", "raw_use", "waste")

def _is_void(m): return str(m["void"]) in ("1", "True", "true")

def _item_name(store, iid):
    r = next((x for x in store.rows("Items") if x["id"] == iid), None)
    return ("%s %s %s" % (r.get("brand", ""), r.get("item", ""), r.get("spec", ""))).strip() if r else iid

def edit_entry(store, user, move_id, item_id=None, qty=None, date=None, party=None, vehicle=None, shift=None, machine=None, note=None, whole_load=False, allow_negative=False):
    """Correct a wrong entry in place. Nothing is deleted: every change is written into the entry's note (who, what it was before).
    item and quantity change only this line. Customer, vehicle, date, shift, machine apply to the whole load (every line saved together) when whole_load is true."""
    rows = store.rows("Moves"); m = next((x for x in rows if x["id"] == move_id), None)
    if not m or _is_void(m): raise Problem("Entry not found.")
    if m["type"] not in FIXABLE: raise Problem("This kind of entry cannot be fixed here. Cancel it and enter it again.")
    if date is not None and str(date) > today(): raise Problem("The date cannot be in the future.")
    old_q = f(m["qty"]); sign = 1 if old_q >= 0 else -1
    new_item = item_id or m["item_id"]
    if item_id and not any(x["id"] == item_id for x in store.rows("Items")): raise Problem("Choose the item.")
    new_q = sign * check_qty(qty) if qty is not None else old_q
    if m["bucket"] == "good" and not allow_negative and (new_item != m["item_id"] or abs(new_q - old_q) > 1e-9):
        delta = {}
        delta[m["item_id"]] = delta.get(m["item_id"], 0.0) - old_q
        delta[new_item] = delta.get(new_item, 0.0) + new_q
        for iid, d in delta.items():
            if d < -1e-9 and good_now(store, iid) + d < -1e-9:
                raise Problem("That would make %s go below zero (it would be %s)." % (_item_name(store, iid), fmt(good_now(store, iid) + d)))
    group = [x for x in rows if x["ref"] == m["ref"] and x["type"] == m["type"] and not _is_void(x)] if whole_load else [m]
    n = 0
    for g in group:
        row = dict(g); ch = []
        if g["id"] == m["id"]:
            if new_item != g["item_id"]: ch.append("item %s -> %s" % (_item_name(store, g["item_id"]), _item_name(store, new_item))); row["item_id"] = new_item
            if abs(new_q - old_q) > 1e-9: ch.append("qty %s -> %s" % (fmt(abs(old_q)), fmt(abs(new_q)))); row["qty"] = round(new_q, 3)
        for key, val in (("date", date), ("party", party), ("vehicle", vehicle), ("shift", shift), ("machine", machine)):
            if val is None: continue
            val = " ".join(str(val).upper().split()) if key == "vehicle" else str(val).strip()
            if key == "vehicle" and not val and m["type"] == "dispatch": raise Problem("Type the vehicle number.")
            if val != str(g.get(key, "")):
                if key in ("party", "vehicle", "date", "shift", "machine") and g is not m and not whole_load: continue
                ch.append("%s %s -> %s" % (key, g.get(key, "") or "-", val or "-")); row[key] = val
        if note is not None and g["id"] == m["id"] and note.strip() != str(g["note"]).strip():
            row["note"] = note.strip(); ch.append("note changed")
        if ch:
            row["note"] = (str(row["note"]) + " [fixed by %s: %s]" % (user, "; ".join(ch))).strip(); store.update("Moves", g["_r"], row); n += 1
    return n

def move_entries_to_item(store, user, move_ids, new_item_id, allow_negative=False):
    """Put several wrongly booked lines on the right item (for example 330 MFQ booked on 330 Metal)."""
    n = 0
    for mid in move_ids: n += edit_entry(store, user, mid, item_id=new_item_id, allow_negative=allow_negative)
    return n

# ---------- tie dispatch to orders ----------
_GENERIC = {"traders", "agro", "enterprises", "solutions", "pipes", "agencies", "irrigation", "company", "stores", "marketing", "agri"}

def _tokens(s):
    return {t for t in "".join(c if c.isalnum() else " " for c in str(s).lower()).split() if len(t) >= 5 and t not in _GENERIC}

def party_match(a, b):
    na, nb = " ".join(str(a).lower().split()), " ".join(str(b).lower().split())
    if not na or not nb: return False
    return na == nb or bool(_tokens(a) & _tokens(b))

OWN_STOCK = "Own stock (safety)"

def all_parties(store):
    """One shared customer list for Orders, Dispatch and Returns: names from orders and dispatches, trimmed, no case-duplicates."""
    seen = {}
    names = [o["party"] for o in store.rows("Orders")] + [m["party"] for m in store.rows("Moves") if m["type"] in ("dispatch", "return", "return_decide")]
    for n in names:
        n = " ".join(str(n or "").split())
        if n and n != OWN_STOCK and n.lower() not in seen: seen[n.lower()] = n
    return sorted(seen.values(), key=str.lower)

def open_orders_for(store, party, item_ids=None):
    """Open orders of this customer (name need not be typed exactly the same) for the items being loaded, oldest first, with how much is still pending."""
    out = []
    for o in store.rows("Orders"):
        if o["status"] != "open" or (item_ids is not None and o["item_id"] not in item_ids) or not party_match(o["party"], party): continue
        pend = f(o["qty"]) - f(o.get("sent"))
        if pend > 1e-9: out.append(dict(o, pending=pend))
    return sorted(out, key=lambda r: (r["date"], r["ts"]))

def apply_dispatch_to_orders(store, ticked_ids, lines):
    """Count what was just loaded against the ticked orders (oldest first). An order is finished when everything ordered has been sent. Returns what was done."""
    left = {}
    for iid, q in lines: left[iid] = left.get(iid, 0.0) + q
    done = []
    for o in sorted([x for x in store.rows("Orders") if x["id"] in set(ticked_ids) and x["status"] == "open"], key=lambda r: (r["date"], r["ts"])):
        have = left.get(o["item_id"], 0.0)
        if have <= 1e-9: continue
        pend = f(o["qty"]) - f(o.get("sent")); take = min(pend, have)
        if take <= 1e-9: continue
        row = dict(o); row["sent"] = round(f(o.get("sent")) + take, 3)
        finished = row["sent"] >= f(o["qty"]) - 1e-9
        if finished: row["status"] = "done"
        store.update("Orders", o["_r"], row); left[o["item_id"]] = have - take
        done.append((o["party"], o["item_id"], take, finished))
    return done

def trip_of(ref): return (ref or "").split(".")[0]

def dispatch_load(store, ref):
    """One vehicle trip: every drop (customer) saved with the same trip id, for the slip."""
    trip = trip_of(ref)
    ms = [m for m in store.rows("Moves") if m["type"] == "dispatch" and trip_of(m["ref"]) == trip and str(m["void"]) not in ("1", "True", "true")]
    if not ms: return None
    its = {i["id"]: i for i in store.rows("Items")}
    drops = {}
    for m in ms:
        it = its.get(m["item_id"], {})
        drops.setdefault(m["party"], []).append(dict(brand=it.get("brand", ""), name=(it.get("item", "") + " " + it.get("spec", "")).strip(), unit=it.get("unit", ""), qty=-f(m["qty"]), bags=bags_text(-f(m["qty"]), pack_of(it)) if it else ""))
    m0 = ms[0]
    return dict(ref=trip, date=m0["date"], vehicle=m0["vehicle"], user=m0["user"], note=m0["note"], drops=list(drops.items()),
                party=", ".join(p for p in drops if p), lines=[l for v in drops.values() for l in v])

def join_trip(store, vehicle, day, trip_no):
    """Make every saved dispatch of this vehicle, day and trip one trip (one slip). Returns (trip id, next drop number) or None if nothing is saved yet."""
    v = "".join(str(vehicle).upper().split()); tn = str(trip_no or "").strip() or "1"
    rows = [m for m in store.rows("Moves") if m["type"] == "dispatch" and str(m["void"]) not in ("1", "True", "true", "1.0") and m["date"] == day
            and "".join(str(m["vehicle"]).upper().split()) == v and (str(m["shift"]).strip() or "1") == tn]
    if not rows: return None
    def kk(ref):
        s = str(ref).split(".")[1] if "." in str(ref) else "0"
        return int(s) if s.isdigit() else 0
    main = trip_of(rows[0]["ref"]); nxt = max(kk(m["ref"]) for m in rows if trip_of(m["ref"]) == main) + 1
    for other in dict.fromkeys(trip_of(m["ref"]) for m in rows):
        if other == main: continue
        part = [m for m in rows if trip_of(m["ref"]) == other]; base = nxt; hi = 0
        for m in part:
            hi = max(hi, kk(m["ref"])); row = dict(m); row["ref"] = "%s.%d" % (main, base + kk(m["ref"])); store.update("Moves", m["_r"], row)
        nxt = base + hi + 1
    return main, nxt

def trip_ref(store, vehicle, day, trip_no):
    """The slip reference (trip id + .0) of a vehicle's saved trip."""
    v = "".join(str(vehicle).upper().split()); tn = str(trip_no or "").strip() or "1"
    for m in store.rows("Moves"):
        if m["type"] == "dispatch" and str(m["void"]) not in ("1", "True", "true", "1.0") and m["date"] == day and "".join(str(m["vehicle"]).upper().split()) == v and (str(m["shift"]).strip() or "1") == tn:
            return trip_of(m["ref"]) + ".0"
    return ""

def add_dispatch_trip(store, user, drops, vehicle, date, note="", allow_negative=False, trip="", trip_no="", prices=None, join=False):
    """One vehicle, one or more customers. drops = [(party, [(item_id, qty)])]. All saved together or not at all. join=True: the vehicle already has this trip saved, so the new customers go into that same trip (one slip)."""
    drops = [(p, ls) for p, ls in drops if ls]
    if not drops: raise Problem("Add at least one item.")
    vehicle = " ".join(vehicle.upper().split())
    if not vehicle: raise Problem("Type the vehicle number.")
    trip = trip or new_id()
    if join:
        if any(str(m["id"]).startswith(trip + "j") for m in store.rows("Moves")[-400:]): return
    elif already(store, trip + ".0"): return
    need = {}
    for _, ls in drops:
        for iid, q in ls: need[iid] = need.get(iid, 0.0) + check_qty(q)
    if not allow_negative:
        for iid, q in need.items():
            have = good_now(store, iid)
            if q > have + 1e-9:
                nm = next((r for r in store.rows("Items") if r["id"] == iid), {})
                raise Problem("Not enough stock for %s %s: you have %s, trying to send %s in total. Fix the count in the Count tab first." % (nm.get("item", ""), nm.get("spec", ""), fmt(have), fmt(q)))
    rows = []; tid = trip; k0 = 0
    if join:
        jt = join_trip(store, vehicle, date, trip_no)
        if jt: tid, k0 = jt
    for k, (party, ls) in enumerate(drops):
        agg = {}
        for iid, q in ls: agg[iid] = agg.get(iid, 0.0) + q
        rows += [_move(i, -q, "good", "dispatch", "%s.%d" % (tid, k0 + k), user, date, vehicle=vehicle, party=party.strip(), note=note, shift=str(trip_no or ""),
                       price=(round(float((prices or {}).get((party, i), 0)), 2) or "")) for i, q in agg.items()]
    if join:
        for n, r in enumerate(rows): r["id"] = "%sj%d" % (trip, n)
    store.append("Moves", rows)

def add_order(store, user, party, item_id, qty, due, note=""):
    q = check_qty(qty)
    if not party.strip(): raise Problem("Enter the customer name.")
    store.append("Orders", [dict(id=new_id(), ts=stamp(), date=today(), due=due, party=party.strip(), item_id=item_id, qty=q, status="open", note=note, user=user, sent=0)])

def set_order_status(store, oid, status):
    o = next((x for x in store.rows("Orders") if x["id"] == oid), None)
    if o: row = dict(o); row["status"] = status; store.update("Orders", o["_r"], row)

def edit_order(store, user, order_id, item_id=None, qty=None, due=None, party=None, status=None, note=None):
    """Correct a saved order in place (item, quantity, due date, customer, status, note). The old values are written into the note with the person's name."""
    o = next((x for x in store.rows("Orders") if x["id"] == order_id), None)
    if not o: raise Problem("Order not found.")
    row = dict(o); ch = []
    if item_id and item_id != o["item_id"]:
        if not any(x["id"] == item_id for x in store.rows("Items")): raise Problem("Choose the item.")
        ch.append("item %s -> %s" % (_item_name(store, o["item_id"]), _item_name(store, item_id))); row["item_id"] = item_id
    if qty is not None:
        q = check_qty(qty)
        if abs(q - f(o["qty"])) > 1e-9:
            if q < f(o.get("sent")) - 1e-9: raise Problem("%s already sent against this order, so the quantity cannot be less than that." % fmt(f(o.get("sent"))))
            ch.append("qty %s -> %s" % (fmt(f(o["qty"])), fmt(q))); row["qty"] = q
    if due is not None and str(due) != str(o["due"]): ch.append("due %s -> %s" % (o["due"] or "-", due)); row["due"] = str(due)
    if party is not None:
        p = " ".join(str(party).split())
        if not p: raise Problem("Enter the customer name.")
        if p != " ".join(str(o["party"]).split()): ch.append("customer %s -> %s" % (o["party"], p)); row["party"] = p
    if status is not None and status != o["status"]: ch.append("status %s -> %s" % (o["status"], status)); row["status"] = status
    if note is not None and note.strip() != str(o["note"]).split(" [")[0].strip():
        row["note"] = note.strip(); ch.append("note changed")
    if not ch: return 0
    row["note"] = (str(row["note"]) + " [fixed by %s: %s]" % (user, "; ".join(ch))).strip(); store.update("Orders", o["_r"], row)
    return 1

def to_produce(store):
    items = items_df(store.rows("Items"), False); st = stock_table(items, moves_df(store.rows("Moves"))).set_index("id")
    need = {}; who = {}
    for o in store.rows("Orders"):
        if o["status"] == "open":
            p = max(0.0, f(o["qty"]) - f(o.get("sent")))
            if p <= 1e-9: continue
            need[o["item_id"]] = need.get(o["item_id"], 0.0) + p
            nm = " ".join(str(o["party"]).split()) or "(no customer)"
            who.setdefault(o["item_id"], {}); who[o["item_id"]][nm] = who[o["item_id"]].get(nm, 0.0) + p
    rows = []
    for iid, n in need.items():
        if iid not in st.index: continue
        have = st.loc[iid, "good"]
        cust = ", ".join("%s (%s)" % (k, fmt(v)) for k, v in sorted(who[iid].items(), key=lambda kv: -kv[1]))
        rows.append(dict(id=iid, category=st.loc[iid, "category"], item=st.loc[iid, "name"], brand=st.loc[iid, "brand"], unit=st.loc[iid, "unit"], customers=cust, ordered=n, in_stock=have, to_make=max(0.0, n - have)))
    return pd.DataFrame(rows, columns=["id", "category", "item", "brand", "unit", "customers", "ordered", "in_stock", "to_make"]).sort_values("to_make", ascending=False)

def order_flow(store):
    """First come, first served. Every open order line gets how much of it can go today from stock (ready) and how much still has to be made.
    Stock of an item is shared out to its open orders oldest first, so when a later order takes stock, the older order drops back to To produce by itself.
    Returns (lines, items) where each line is a dict(order_id, date, due, customer, category, item, unit, ordered, sent, pending, ready, to_make, stock)."""
    items = items_df(store.rows("Items"), False); st = stock_table(items, moves_df(store.rows("Moves"))).set_index("id"); it = items.set_index("id")
    left = {iid: max(0.0, float(st.loc[iid, "good"])) for iid in st.index}
    lines = []
    for o in sorted([x for x in store.rows("Orders") if x["status"] == "open"], key=lambda r: (str(r["date"]), str(r["ts"]))):
        party = " ".join(str(o["party"]).split()) or "(no customer)"
        if party == OWN_STOCK: continue
        pend = f(o["qty"]) - f(o.get("sent"))
        if pend <= 1e-9 or o["item_id"] not in it.index: continue
        have = left.get(o["item_id"], 0.0); ready = min(pend, have); left[o["item_id"]] = have - ready
        r = it.loc[o["item_id"]]
        lines.append(dict(order_id=o["id"], date=str(o["date"]), due=str(o["due"]), customer=party, category=r["category"], item=(r["brand"] + " " + r["name"]).strip(), unit=r["unit"],
                          ordered=f(o["qty"]), sent=f(o.get("sent")), pending=pend, ready=ready, to_make=pend - ready, item_id=o["item_id"]))
    return lines

def last_dispatch_date(store, party, item_id):
    best = ""
    for m in store.rows("Moves"):
        if m["type"] == "dispatch" and m["item_id"] == item_id and str(m["void"]) not in ("1", "True", "true", "1.0") and m["bucket"] == "good" and party_match(m["party"], party): best = max(best, str(m["date"]))
    return best

def completed_orders(store, days=30):
    """Orders finished (everything sent) in roughly the last N days, newest first."""
    items = items_df(store.rows("Items"), False).set_index("id"); out = []
    cut = (_date.fromisoformat(today()) - timedelta(days=days)).isoformat()
    for o in store.rows("Orders"):
        if o["status"] != "done": continue
        r = items.loc[o["item_id"]] if o["item_id"] in items.index else None
        ld = last_dispatch_date(store, o["party"], o["item_id"])
        if (ld or str(o["date"])) < cut: continue
        out.append(dict(customer=" ".join(str(o["party"]).split()), item=(r["brand"] + " " + r["name"]).strip() if r is not None else o["item_id"], unit=r["unit"] if r is not None else "",
                        ordered=f(o["qty"]), sent=f(o.get("sent")), ordered_on=str(o["date"]), done_on=ld))
    return sorted(out, key=lambda x: (x["done_on"], x["ordered_on"]), reverse=True)

def pending_orders(store, party=None):
    """Every open order with something still to send: customer, category, item, pending, needed-by and days left (negative = late)."""
    items = items_df(store.rows("Items"), False).set_index("id"); out = []
    for o in store.rows("Orders"):
        if o["status"] != "open": continue
        if party is not None and not party_match(o["party"], party): continue
        p = f(o["qty"]) - f(o.get("sent"))
        if p <= 1e-9: continue
        it = items.loc[o["item_id"]] if o["item_id"] in items.index else None
        try: left = (_date.fromisoformat(str(o["due"])) - _date.fromisoformat(today())).days
        except Exception: left = None
        out.append(dict(Customer=" ".join(str(o["party"]).split()) or "(no customer)", Category=it["category"] if it is not None else "", Item=(it["brand"] + " | " + it["name"]) if it is not None else o["item_id"],
                        Pending=p, Unit=it["unit"] if it is not None else "", Needed_by=str(o["due"]), Days_left=left))
    cols = ["Customer", "Category", "Item", "Pending", "Unit", "Needed_by", "Days_left"]
    return pd.DataFrame(out, columns=cols).sort_values(["Days_left", "Customer"], na_position="last") if out else pd.DataFrame(columns=cols)

def daily_summary(store, day=None):
    """Plain text of the day, ready to paste into WhatsApp."""
    day = day or today(); items = items_df(store.rows("Items"), False).set_index("id")
    made = {}; sent = {}
    for m in store.rows("Moves"):
        if m["date"] != day or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good": continue
        it = items.loc[m["item_id"]] if m["item_id"] in items.index else None
        nm = ("%s %s" % (it["brand"], it["name"]) if it is not None else m["item_id"]); un = it["unit"] if it is not None else ""
        if m["type"] == "production": made[(nm, un)] = made.get((nm, un), 0.0) + f(m["qty"])
        elif m["type"] == "dispatch":
            p = " ".join(str(m["party"]).split()) or "(no customer)"; sent.setdefault(p, {}); sent[p][(nm, un)] = sent[p].get((nm, un), 0.0) + abs(f(m["qty"]))
    t = ["Evergreen Stock summary, " + day, ""]
    t.append("MADE TODAY"); t += ["- %s %s %s" % (fmt(q), u, n) for (n, u), q in sorted(made.items())] or ["- nothing"]
    t += ["", "SENT TODAY"]
    for p, d in sorted(sent.items()): t.append(p); t += ["  - %s %s %s" % (fmt(q), u, n) for (n, u), q in sorted(d.items())]
    if not sent: t.append("- nothing")
    pend = pending_orders(store); t += ["", "PENDING ORDERS (%d lines)" % len(pend)]
    for c, g in pend.groupby("Customer"): t.append("%s: %s" % (c, "; ".join("%s %s %s" % (fmt(r.Pending), r.Unit, r.Item.split(" | ")[-1]) for r in g.itertuples())))
    return "\n".join(t)

# ---------- items / lists / users ----------
def add_item(store, category, brand, item, spec, unit, price=0.0, min_level=0.0):
    if not category.strip() or not item.strip(): raise Problem("Category and item name are needed.")
    dup = [r for r in store.rows("Items") if r["category"].lower() == category.strip().lower() and r["brand"].lower() == brand.strip().lower()
           and r["item"].lower() == item.strip().lower() and r["spec"].lower() == spec.strip().lower()]
    if dup: raise Problem("This item already exists.")
    store.append("Items", [dict(id="I" + new_id()[:6], category=category.strip(), brand=brand.strip(), item=item.strip(), spec=spec.strip(), unit=unit.strip() or "nos",
                                kind="raw" if category.strip().lower().startswith("raw") else "finished", price=price, min_level=min_level, std_weight=0, active=1, subcategory="")])

def edit_item(store, user, item_id, category=None, brand=None, item=None, spec=None, unit=None, active=None):
    """Rename / re-describe an item. Stock and history follow the item id, so nothing moves. Returns a short text of what changed ('' if nothing)."""
    rows = {r["id"]: r for r in store.rows("Items")}
    if item_id not in rows: raise Problem("That item was not found.")
    o = rows[item_id]; n = dict(o)
    for k, v in (("category", category), ("brand", brand), ("item", item), ("spec", spec), ("unit", unit)):
        if v is not None: n[k] = str(v).strip()
    if active is not None: n["active"] = 1 if active else 0
    if not n["category"] or not n["item"]: raise Problem("Category and item name are needed.")
    key = lambda r: (str(r["category"]).strip().lower(), str(r["brand"]).strip().lower(), str(r["item"]).strip().lower(), str(r["spec"]).strip().lower())
    if any(r["id"] != item_id and key(r) == key(n) for r in rows.values()): raise Problem("Another item already has exactly this category, brand, name and size.")
    ch = []
    for k in ("category", "brand", "item", "spec", "unit"):
        if str(o[k]).strip() != str(n[k]).strip(): ch.append("%s: %s -> %s" % (k, str(o[k]).strip() or "-", str(n[k]).strip() or "-"))
    if (str(o["active"]) in ("1", "True", "true", "1.0")) != bool(int(n["active"])): ch.append("active: %s -> %s" % (o["active"], n["active"]))
    if not ch: return ""
    n["kind"] = "raw" if str(n["category"]).lower().startswith("raw") else "finished"
    store.update("Items", o["_r"], n)
    return "; ".join(ch)

# ---------- weekly list for the factory, and customer history ----------
def weekly_list(items_rows, moves_rows, start, end):
    """Per item: opening, made, received, sent, other changes, closing, for start..end (dates 'YYYY-MM-DD'). Good stock only."""
    items = items_df(items_rows, False); mv = moves_df(moves_rows); mv = mv[(~mv["void"]) & (mv["bucket"] == "good")]
    def s(mask): return mv[mask].groupby("item_id")["qty"].sum()
    before = s(mv["date"] < start); within = (mv["date"] >= start) & (mv["date"] <= end)
    made = s(within & (mv["type"] == "production")); recv = s(within & (mv["type"] == "inward"))
    sent = -s(within & (mv["type"] == "dispatch")); other = s(within & ~mv["type"].isin(["production", "inward", "dispatch"]))
    upto = s(mv["date"] <= end)
    rows = []
    for _, it in items.iterrows():
        i = it["id"]; v = [float(x.get(i, 0.0)) for x in (before, made, recv, sent, other, upto)]
        if not any(abs(x) > 1e-9 for x in v): continue
        rows.append(dict(Category=it["category"], Brand=it["brand"], Item=it["name"], Unit=it["unit"], Opening=v[0], Made=v[1], Received=v[2], Sent=v[3], Other=v[4], Closing=v[5]))
    return pd.DataFrame(rows, columns=["Category", "Brand", "Item", "Unit", "Opening", "Made", "Received", "Sent", "Other", "Closing"])

def customer_history(items_rows, moves_rows, text, d1, d2):
    """Dispatch lines for customers whose name contains `text` (all customers if empty), between d1 and d2."""
    items = items_df(items_rows, False).set_index("id")
    t = " ".join((text or "").lower().split()); out = []
    for m in moves_rows:
        if m["type"] != "dispatch" or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good" or not (d1 <= m["date"] <= d2): continue
        p = " ".join(str(m["party"]).split())
        if t and t not in p.lower(): continue
        it = items.loc[m["item_id"]] if m["item_id"] in items.index else None
        out.append(dict(Date=m["date"], Customer=p or "(no customer named)", Vehicle=m["vehicle"], Item=(it["brand"] + " | " + it["name"]) if it is not None else m["item_id"], Qty=abs(f(m["qty"])), Unit=it["unit"] if it is not None else ""))
    return pd.DataFrame(out, columns=["Date", "Customer", "Vehicle", "Item", "Qty", "Unit"]).sort_values(["Customer", "Date"], ascending=[True, False]) if out else pd.DataFrame(columns=["Date", "Customer", "Vehicle", "Item", "Qty", "Unit"])

# ---------- Map: where our customers are ----------
# Town centres (approximate, good for a map pin, not for finding a shop). A customer whose name holds one of these words is placed there
# automatically. A town that is not here, or an exact shop spot, is set by hand on the Map screen.
TOWNS = {
    "sandur": (15.092, 76.549), "hiriyur": (13.944, 76.616), "jagalur": (14.516, 76.367), "challakere": (14.319, 76.654), "kottur": (14.814, 76.167),
    "kudligi": (14.901, 76.387), "kudili": (14.901, 76.387), "nelamangala": (13.095, 77.393), "mandya": (12.522, 76.895), "hassan": (13.007, 76.100),
    "hoskote": (13.070, 77.798), "channagiri": (14.025, 75.927), "gowribidanur": (13.606, 77.517), "gowribindanur": (13.606, 77.517), "gauribidanur": (13.606, 77.517),
    "gudibande": (13.674, 77.704), "shidlaghatta": (13.389, 77.862), "sidlaghatta": (13.389, 77.862), "chickballapur": (13.435, 77.727), "chickbellapur": (13.435, 77.727),
    "chikkaballapur": (13.435, 77.727), "bagepalli": (13.783, 77.796), "magadi": (12.957, 77.227), "sira": (13.741, 76.904), "bangarpete": (12.993, 78.178),
    "bangarpet": (12.993, 78.178), "gundlupete": (11.810, 76.686), "raichur": (16.212, 77.356), "malur": (13.005, 77.938), "ranebennur": (14.623, 75.621),
    "harpanhalli": (14.784, 75.991), "harapanahalli": (14.784, 75.991), "arsikere": (13.314, 76.257), "ramnagara": (12.720, 77.281), "ramanagara": (12.720, 77.281),
    "pandavpura": (12.495, 76.671), "pandavapura": (12.495, 76.671), "kolar": (13.136, 78.129), "tamaka": (13.150, 78.130), "vemgal": (13.100, 78.050),
    "chitradurga": (14.226, 76.400), "tumakuru": (13.340, 77.101), "tumkur": (13.340, 77.101), "bengaluru": (12.972, 77.595), "bangalore": (12.972, 77.595),
    "davangere": (14.464, 75.922), "shivamogga": (13.930, 75.568), "mysuru": (12.296, 76.639), "mysore": (12.296, 76.639), "ballari": (15.139, 76.921),
    "hospet": (15.269, 76.391), "chintamani": (13.400, 78.050), "srinivaspur": (13.337, 78.215), "mulbagal": (13.164, 78.392), "doddaballapur": (13.295, 77.537),
    "devanahalli": (13.248, 77.713), "hindupur": (13.828, 77.491), "anantapur": (14.682, 77.601), "pavagada": (14.100, 77.280), "madhugiri": (13.660, 77.210),
    "koratagere": (13.520, 77.240), "tiptur": (13.259, 76.477), "turuvekere": (13.163, 76.667), "krishnarajpet": (12.662, 76.490), "nagamangala": (12.819, 76.750),
    "maddur": (12.584, 77.045), "malavalli": (12.384, 77.063), "kunigal": (13.023, 77.027), "hosadurga": (13.800, 76.290), "holalkere": (14.040, 76.180),
    "molakalmuru": (14.720, 76.740), "harihar": (14.510, 75.800), "bagalkot": (16.181, 75.696), "tumakuru ": (13.340, 77.101),
}

def clean_place_key(s):
    return " ".join(str(s or "").lower().replace(",", " ").replace(".", " ").replace("-", " ").split())

def place_from_name(name):
    """(lat, lon, town) if the customer's name holds a known town, else None. The word nearest the end of the name wins, because a name ends with its town."""
    words = clean_place_key(name).split(); best = None
    for i, w in enumerate(words):
        if w in TOWNS: best = (TOWNS[w][0], TOWNS[w][1], w.title())
    return best

def _in_india(la, lo): return 6.0 <= la <= 37.5 and 68.0 <= lo <= 98.0

def parse_spot(text, resolve=True):
    """Find a map spot in what the person pasted: a Google Maps link, 'lat, lon', or a town name.
    Returns (lat, lon, how) or None. A short maps.app.goo.gl link is opened once to read the real address (needs internet; fails quietly)."""
    import re
    t = str(text or "").strip()
    if not t: return None
    def grab(x):
        for pat in (r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)", r"@(-?\d+\.\d+),\s*(-?\d+\.\d+)", r"[?&](?:q|ll|query|center)=(-?\d+\.\d+)(?:,|%2C)\s*(-?\d+\.\d+)", r"^\s*(-?\d+\.\d+)\s*[, ]\s*(-?\d+\.\d+)\s*$"):
            m = re.search(pat, x)
            if m and _in_india(float(m.group(1)), float(m.group(2))): return float(m.group(1)), float(m.group(2))
        return None
    g = grab(t)
    if g: return g[0], g[1], "pinned"
    if re.match(r"https?://", t) and resolve:
        try:
            import requests
            r = requests.get(t, allow_redirects=True, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            for x in [r.url] + [h.headers.get("Location", "") for h in r.history] + [r.text[:200000]]:
                g = grab(x)
                if g: return g[0], g[1], "pinned"
        except Exception: pass
        return None
    k = clean_place_key(t)
    if k in TOWNS: return TOWNS[k][0], TOWNS[k][1], "town"
    p = place_from_name(t)
    return (p[0], p[1], "town") if p else None

def places_load(store):
    """Saved spots: {customer key: dict(lat, lon, source, note)}. The newest row for a customer wins."""
    out = {}
    for r in store.rows("Places"):
        la, lo = f(r.get("lat"), None), f(r.get("lon"), None)
        if la is None or lo is None or str(r.get("source")) == "removed": continue
        out[" ".join(str(r["party"]).lower().split())] = dict(lat=la, lon=lo, source=r.get("source", ""), note=r.get("note", ""))
    return out

def place_set(store, user, party, lat, lon, source, note=""):
    party = " ".join(str(party).split()); key = party.lower()
    row = dict(party=party, lat=round(float(lat), 6), lon=round(float(lon), 6), source=source, note=note, ts=stamp(), user=user)
    old = next((r for r in store.rows("Places") if " ".join(str(r["party"]).lower().split()) == key), None)
    if old: store.update("Places", old["_r"], row)
    else: store.append("Places", [row])

def place_clear(store, user, party):
    old = next((r for r in store.rows("Places") if " ".join(str(r["party"]).lower().split()) == " ".join(str(party).lower().split())), None)
    if old: row = dict(old); row["source"] = "removed"; row["ts"] = stamp(); row["user"] = user; store.update("Places", old["_r"], row)

def map_points(store, d1, d2):
    """One point per customer that has a spot (saved by hand, or read from the town in its name), with what was sent in d1..d2.
    Returns (points, not_placed). A saved spot beats the town in the name. Quantities count rolls only."""
    items = items_df(store.rows("Items"), False).set_index("id"); saved = places_load(store); agg = {}
    for m in store.rows("Moves"):
        if m["type"] != "dispatch" or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good": continue
        p = " ".join(str(m["party"]).split())
        if not p or p.upper() in ("FARMER", "WALK IN", "EVERGREEN"): continue
        a = agg.setdefault(p.lower(), dict(name=p, rolls=0.0, trips=set(), last="", inrange=False))
        if m["date"] > a["last"]: a["last"] = m["date"]
        if d1 <= m["date"] <= d2:
            a["inrange"] = True; a["trips"].add(str(m["ref"]).split(".")[0])
            if m["item_id"] in items.index and str(items.loc[m["item_id"], "unit"]).startswith("roll"): a["rolls"] += abs(f(m["qty"]))
    for o in store.rows("Orders"):
        p = " ".join(str(o["party"]).split())
        if p and p != OWN_STOCK and p.lower() not in agg: agg[p.lower()] = dict(name=p, rolls=0.0, trips=set(), last="", inrange=False)
    pts, miss = [], []
    for k, a in agg.items():
        s = saved.get(k); pl = None
        if s: pl = (s["lat"], s["lon"], "set by you" if s["source"] == "pinned" else "town")
        else:
            n = place_from_name(a["name"])
            if n: pl = (n[0], n[1], "town in name")
        row = dict(name=a["name"], rolls=a["rolls"], trips=len(a["trips"]), last=a["last"], sent=a["inrange"])
        if pl: row.update(lat=pl[0], lon=pl[1], how=pl[2]); pts.append(row)
        else: miss.append(row)
    return sorted(pts, key=lambda r: -r["rolls"]), sorted(miss, key=lambda r: r["name"].lower())

def customer_ledger(items_rows, moves_rows, party, d1, d2):
    """Everything sent to ONE customer (exact name, ignoring capitals and spaces) between d1 and d2, with the price typed at dispatch.
    Returns a list of dict(date, vehicle, item, qty, unit, rate, amount); rate/amount are 0 when no price was typed."""
    items = items_df(items_rows, False).set_index("id"); key = " ".join(str(party).lower().split()); out = []
    for m in moves_rows:
        if m["type"] != "dispatch" or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good" or not (d1 <= m["date"] <= d2): continue
        if " ".join(str(m["party"]).lower().split()) != key: continue
        it = items.loc[m["item_id"]] if m["item_id"] in items.index else None
        q = abs(f(m["qty"])); pr = f(m.get("price"))
        out.append(dict(date=m["date"], vehicle=" ".join(str(m["vehicle"]).split()), item=((it["brand"] + " | " + it["name"]) if it is not None else m["item_id"]),
                        qty=q, unit=it["unit"] if it is not None else "", rate=pr, amount=round(q * pr, 2)))
    return sorted(out, key=lambda r: (r["date"], r["vehicle"], r["item"]))

def customer_ledger_rows(lines):
    """Table rows for the PDF: date, vehicle, item, qty, rate, amount, with a subtotal after each date and a grand total."""
    rows = []; day = None; dsum = 0.0; tot = 0.0; unpriced = 0
    def close():
        if day is not None and dsum: rows.append(("", "", "Total for " + day[8:] + "/" + day[5:7], "", "", money(dsum)))
    for r in lines:
        if r["date"] != day: close(); day = r["date"]; dsum = 0.0
        dsum += r["amount"]; tot += r["amount"]; unpriced += (r["rate"] <= 0)
        rows.append((r["date"][8:] + "/" + r["date"][5:7], r["vehicle"], r["item"], fmt(r["qty"]) + " " + r["unit"], (money(int(r["rate"])) + ("%.2f" % (r["rate"] - int(r["rate"])))[1:]) if r["rate"] > 0 else "-", money(r["amount"]) if r["rate"] > 0 else "-"))
    close(); rows.append(("", "", "GRAND TOTAL", "", "", money(tot)))
    return rows, tot, unpriced

def vehicle_trip_nos(moves_rows, vehicle, day):
    """Trip numbers already saved for this vehicle on this day (a blank counts as trip 1)."""
    v = "".join(str(vehicle).upper().split())
    return sorted({str(m["shift"]).strip() or "1" for m in moves_rows if m["type"] == "dispatch" and not (str(m["void"]) in ("1", "True", "true", "1.0")) and m["date"] == day and "".join(str(m["vehicle"]).upper().split()) == v})

def vehicle_days(moves_rows, text, d1, d2):
    """For each vehicle and date it dispatched: how many trips (saved trip number, blank = 1), how many customers and who. No items."""
    t = "".join((text or "").upper().split()); g = {}
    for m in moves_rows:
        if m["type"] != "dispatch" or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good" or not (d1 <= m["date"] <= d2): continue
        v = "".join(str(m["vehicle"]).upper().split())
        if t and t not in v: continue
        e = g.setdefault((v, m["date"]), dict(parties={}, trips=set()))
        p = " ".join(str(m["party"]).split()) or "(no customer named)"; e["parties"].setdefault(p.lower(), p); e["trips"].add(str(m["shift"]).strip() or "1")
    rows = [dict(Date=d, Vehicle=v, Trips=len(e["trips"]), Customers=len(e["parties"]), Names=", ".join(sorted(e["parties"].values()))) for (v, d), e in g.items()]
    cols = ["Date", "Vehicle", "Trips", "Customers", "Names"]
    return pd.DataFrame(rows, columns=cols).sort_values(["Vehicle", "Date"], ascending=[True, False]) if rows else pd.DataFrame(columns=cols)

def vehicle_sheet(moves_rows, upto=None):
    upto = upto or today(); month = upto[:7]
    df = vehicle_days(moves_rows, "", month + "-01", month + "-31").sort_values(["Date", "Vehicle"])
    rows = [["VEHICLE TRIPS " + month, "Updated " + stamp()], ["Date", "Vehicle", "Trips", "Customers", "Customer names"]]
    rows += [[r["Date"], r["Vehicle"], r["Trips"], r["Customers"], r["Names"]] for _, r in df.iterrows()]
    rows += [[], ["", "", "", "", ""]]
    summ = df.groupby("Vehicle").agg(days=("Date", "nunique"), trips=("Trips", "sum"), customers=("Customers", "sum")).reset_index()
    rows += [["TOTAL FOR THE MONTH", "Vehicle", "Days it went", "Trips", "Customers carried"]]
    rows += [["", r["Vehicle"], int(r["days"]), int(r["trips"]), int(r["customers"])] for _, r in summ.iterrows()]
    return "Vehicles %s" % month, rows

def add_list(store, kind, name):
    name = name.strip()
    if not name: raise Problem("Type a name first.")
    if any(r["kind"] == kind and r["name"].lower() == name.lower() for r in store.rows("Lists")): return
    store.append("Lists", [dict(kind=kind, name=name, active=1)])

# users
def users(store): return store.rows("Users")

def make_user(store, name, role, pin):
    name = name.strip()
    if not name: raise Problem("Enter a name.")
    if role not in ROLES: raise Problem("Choose a role.")
    if not pin.isdigit() or len(pin) < (6 if role == "admin" else 4): raise Problem("PIN must be %d or more digits." % (6 if role == "admin" else 4))
    if any(u["name"].lower() == name.lower() for u in users(store)): raise Problem("That name is already used.")
    salt = new_token()[:12]
    store.append("Users", [dict(name=name, role=role, salt=salt, pin_hash=hash_pin(pin, salt), active=1, fails=0, locked_until="", created=stamp())])

def set_pin(store, name, pin):
    u = next((x for x in users(store) if x["name"] == name), None)
    if not u: raise Problem("User not found.")
    if not pin.isdigit() or len(pin) < (6 if u["role"] == "admin" else 4): raise Problem("PIN must be %d or more digits." % (6 if u["role"] == "admin" else 4))
    row = dict(u); row["salt"] = new_token()[:12]; row["pin_hash"] = hash_pin(pin, row["salt"]); row["fails"] = 0; row["locked_until"] = ""
    store.update("Users", u["_r"], row)

def update_user(store, name, **ch):
    u = next((x for x in users(store) if x["name"] == name), None)
    if u: row = dict(u); row.update(ch); store.update("Users", u["_r"], row)

def login(store, name, pin, keep=True):
    u = next((x for x in users(store) if x["name"].lower() == name.strip().lower()), None)
    if not u or str(u["active"]) not in ("1", "True", "true"): raise Problem("Wrong name or PIN.")
    lk = u["locked_until"]
    if lk and lk > stamp(): raise Problem("Too many wrong tries. Try again in a few minutes.")
    if not check_hash(pin, u["salt"], u["pin_hash"]):
        row = dict(u); n = int(f(u["fails"])) + 1; row["fails"] = n
        if n >= 5: row["locked_until"] = (now() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S"); row["fails"] = 0
        store.update("Users", u["_r"], row); raise Problem("Wrong name or PIN.")
    if int(f(u["fails"])) or u["locked_until"]:
        row = dict(u); row["fails"] = 0; row["locked_until"] = ""; store.update("Users", u["_r"], row)
    return new_session(store, u["name"], u["role"] == "admin" and keep), u

def new_session(store, name, link_ok=False):
    """link_ok: an admin who ticked 'keep me signed in' gets a token starting 'r.', which the page address may carry (iPhone browsers drop the cookie)."""
    tok = ("r." if link_ok else "") + new_token()
    store.append("Sessions", [dict(token_hash=token_hash(tok), user=name, expires=(now() + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S"), created=stamp())])
    return tok

def user_from_token(store, tok):
    if not tok: return None
    h = token_hash(tok); s = next((x for x in reversed(store.rows("Sessions")) if x["token_hash"] == h), None)
    if not s or s["expires"] < stamp(): return None
    u = next((x for x in users(store) if x["name"] == s["user"]), None)
    if not u or str(u["active"]) not in ("1", "True", "true"): return None
    if s["expires"] < (now() + timedelta(days=SESSION_DAYS - 7)).strftime("%Y-%m-%d %H:%M:%S"):
        row = dict(s); row["expires"] = (now() + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S"); store.update("Sessions", s["_r"], row)
    return u

def end_session(store, tok):
    if not tok: return
    h = token_hash(tok); s = next((x for x in store.rows("Sessions") if x["token_hash"] == h), None)
    if s: row = dict(s); row["expires"] = "2000-01-01 00:00:00"; store.update("Sessions", s["_r"], row)

# ---------- seeding ----------
def seed_if_empty(store, sample=False):
    if store.rows("Items"): return False
    m = json.load(open(os.path.join(os.path.dirname(__file__), "seed", "master.json"), encoding="utf-8"))
    store.append("Items", [dict(id=x["id"], category=x["category"], brand=x["brand"], item=x["item"], spec=x["spec"], unit=x["unit"], kind=x["kind"],
                                price=x["price"], min_level=0, std_weight=x["std_weight"], active=x["active"]) for x in m])
    store.append("Lists", [dict(kind="category", name=c, active=1) for c in ["ISI Pipe", "Non-ISI Pipe", "Microtube & Tubing", "Rain Pipe", "Filters", "Valves & Venturi", "Drippers & Emitters", "Sprinkler", "Raw Material"]]
                 + [dict(kind="machine", name="Machine %d" % i, active=1) for i in range(1, 7)]
                 + [dict(kind="vehicle", name="Vehicle %d" % i, active=1) for i in range(1, 9)])
    if sample:
        ref = new_id()
        store.append("Moves", [_move(x["id"], x["sample_qty"], "good", "count", ref, "setup", note="SAMPLE count from Oct statement (trial only)")
                               for x in m if x.get("sample_qty") and x["active"]])
    return True


# ---------- Google Sheet register (same layout as the Excel: Opening / In / Out / Closing per day) ----------
def register(items_rows, moves_rows, upto=None):
    """Returns (tab_name, rows) for the current month. Only 'good' stock is shown, like the Excel."""
    import calendar
    from datetime import date as _d, datetime as _dt
    upto = upto or today(); y, m = int(upto[:4]), int(upto[5:7]); first = "%04d-%02d-01" % (y, m)
    days = ["%04d-%02d-%02d" % (y, m, d) for d in range(1, int(upto[8:10]) + 1)]
    items = items_df(items_rows, True); mv = moves_df(moves_rows); mv = mv[(~mv["void"]) & (mv["bucket"] == "good")]
    before = mv[mv["date"] < first].groupby("item_id")["qty"].sum()
    inn = mv[(mv["date"] >= first) & (mv["qty"] > 0)].groupby(["item_id", "date"])["qty"].sum()
    out = mv[(mv["date"] >= first) & (mv["qty"] < 0)].groupby(["item_id", "date"])["qty"].sum()
    h1 = [""] * 8; h2 = ["Category", "Brand", "Item", "Size / details", "Unit", "Price", "Current QTY", "Amount"]
    for d in days:
        lab = _dt.strptime(d, "%Y-%m-%d").strftime("%d %b %Y")
        h1 += [lab, "", "", ""]; h2 += ["Opening", "In", "Out", "Closing"]
    rows = [h1, h2]
    for _, it in items.iterrows():
        bal = float(before.get(it["id"], 0.0)); line = [it["category"], it["brand"], it["item"], it["spec"], it["unit"], it["price"], 0, 0]; cells = []
        for d in days:
            i_ = float(inn.get((it["id"], d), 0.0)); o_ = -float(out.get((it["id"], d), 0.0)); cl = bal + i_ - o_
            cells += [round(bal, 3), round(i_, 3), round(o_, 3), round(cl, 3)]; bal = cl
        line[6] = round(bal, 3); line[7] = round(bal * f(it["price"]) / (pack_of(it) or 1), 2)
        rows.append(line + cells)
    return "Register %s" % first[:7], rows

def dispatch_sheet(items_rows, moves_rows, upto=None):
    """Returns (tab_name, rows): every dispatched line of the month, one row each, oldest first, with a total per vehicle trip."""
    upto = upto or today(); month = upto[:7]
    items = items_df(items_rows, False).set_index("id")
    head = ["Date", "Slip no.", "Vehicle", "Customer / place", "Category", "Brand", "Item", "Size / details", "Qty", "Unit", "Entered by", "Note"]
    out = []
    for m in moves_rows:
        if m["type"] != "dispatch" or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good" or not str(m["date"]).startswith(month): continue
        it = items.loc[m["item_id"]] if m["item_id"] in items.index else None
        out.append((m["date"], m["ts"], trip_of(m["ref"]), m, it))
    out.sort(key=lambda x: (x[0], x[1], x[2]))
    rows = [["DISPATCH " + month, "Updated " + stamp()], head]
    for d, _, trip, m, it in out:
        q = abs(f(m["qty"]))
        rows.append([d, trip[:6].upper(), m["vehicle"], m["party"], it["category"] if it is not None else "", it["brand"] if it is not None else "",
                     it["item"] if it is not None else m["item_id"], it["spec"] if it is not None else "", q, it["unit"] if it is not None else "", m["user"], m["note"]])
    rows.append([]); rows.append(["Lines", len(out), "", "", "", "", "", "", "(quantities are not added up here because items use different units)"])
    return "Dispatch %s" % month, rows

def sync_register(store):
    tab, rows = register(store.rows("Items"), store.rows("Moves"))
    store.b.replace_tab(tab, rows)
    try:
        t2, r2 = dispatch_sheet(store.rows("Items"), store.rows("Moves"))
        store.b.replace_tab(t2, r2, header_rows=2)
        t3, r3 = vehicle_sheet(store.rows("Moves"))
        store.b.replace_tab(t3, r3, header_rows=2)
    except Exception as e:
        store.sync_error = "Dispatch / vehicle sheet: " + str(e)[:150]
    return tab


# ---------- daily backup, today's movement ----------
BACKUP_DAYS = 30
def backup_now(store, day):
    """A dated tab 'Backup YYYY-MM-DD' with Items, Moves, Orders, Freight, Fleet, Loads and Lists as they are now. One new tab a day; only the last BACKUP_DAYS days are kept."""
    rows = [["BACKUP", day, stamp()]]
    for t in ("Items", "Moves", "Orders", "Freight", "Fleet", "Loads", "Lists"):
        rows += [[], [t.upper()], SCHEMA[t]] + [[r.get(c, "") for c in SCHEMA[t]] for r in store.rows(t)]
    store.b.replace_tab("Backup " + day, rows, header_rows=1)
    store.b.prune_tabs("Backup", BACKUP_DAYS)

def day_book(store, d1, d2, kinds_names):
    """Everything that happened between two dates, like a day book: stock movements, orders taken, sprinkler loads. Oldest first. kinds_names maps a movement type to its label."""
    items = items_df(store.rows("Items"), False).set_index("id"); out = []
    def nm(iid):
        r = items.loc[iid] if iid in items.index else None
        return ((r["brand"] + " " + r["name"]).strip() if r is not None else str(iid)), (r["unit"] if r is not None else "")
    for m in store.rows("Moves"):
        if not (d1 <= str(m["date"]) <= d2): continue
        n, u = nm(m["item_id"]); q = f(m["qty"]); void = str(m["void"]) in ("1", "True", "true", "1.0")
        who = " · ".join(x for x in [" ".join(str(m["party"]).split()), m["vehicle"], ("Shift " + m["shift"]) if m["shift"] else "", m["machine"]] if x)
        if m["bucket"] != "good": who = (who + " " if who else "") + "[%s]" % m["bucket"]
        out.append(dict(date=str(m["date"]), time=str(m["ts"])[11:16], what=kinds_names.get(m["type"], m["type"]), item=n, unit=u, qin=q if q > 0 else 0.0, qout=-q if q < 0 else 0.0,
                        who=who, by=m["user"], note=str(m["note"]).split(" [")[0], void=void, kind="stock", sort=str(m["ts"])))
    for o in store.rows("Orders"):
        if not (d1 <= str(o["date"]) <= d2): continue
        n, u = nm(o["item_id"])
        out.append(dict(date=str(o["date"]), time=str(o["ts"])[11:16], what="Order taken", item=n, unit=u, qin=0.0, qout=0.0, who=" ".join(str(o["party"]).split()) + " · ordered %s %s, needed by %s" % (fmt(f(o["qty"])), u, str(o["due"])[5:]),
                        by=o["user"], note=str(o["note"]).split(" [")[0], void=str(o["status"]) == "cancelled", kind="order", sort=str(o["ts"])))
    for ld in store.rows("Loads"):
        if not (d1 <= str(ld["date"]) <= d2): continue
        out.append(dict(date=str(ld["date"]), time=str(ld["ts"])[11:16], what="Sprinkler load", item="", unit="", qin=0.0, qout=0.0,
                        who=" · ".join(x for x in [ld["vehicle"], "round %s" % ld["round"], ("%s sets" % fmt(ld["sets"])) if f(ld["sets"]) > 0 else "", place_text(ld["note"])] if x), by=ld["user"], note="", void=str(ld["void"]) in ("1", "True", "true"), kind="load", sort=str(ld["ts"])))
    return sorted(out, key=lambda x: (x["date"], x["sort"]))

def today_movement(items_rows, moves_rows, day=None):
    day = day or today(); items = items_df(items_rows, False).set_index("id"); mv = moves_df(moves_rows)
    mv = mv[(~mv["void"]) & (mv["bucket"] == "good") & (mv["date"] == day)]
    out = []
    for iid, g in mv.groupby("item_id"):
        if iid not in items.index: continue
        out.append(dict(Item=items.loc[iid, "brand"] + " | " + items.loc[iid, "name"], Unit=items.loc[iid, "unit"], In=g[g["qty"] > 0]["qty"].sum(), Out=-g[g["qty"] < 0]["qty"].sum()))
    return pd.DataFrame(out, columns=["Item", "Unit", "In", "Out"])


# ---------- unsaved work (so a half-entered dispatch survives a log-out or a reload) ----------
def draft_get(store, user, screen):
    r = next((x for x in store.rows("Drafts") if x["user"] == user and x["screen"] == screen), None)
    if not r or not r["data"]: return None
    try: return json.loads(r["data"])
    except Exception: return None

def draft_put(store, user, screen, data):
    """data=None clears it. One row per person per screen; written only when it changed."""
    payload = json.dumps(data, separators=(",", ":")) if data else ""
    r = next((x for x in store.rows("Drafts") if x["user"] == user and x["screen"] == screen), None)
    if r:
        if r["data"] == payload: return
        store.update("Drafts", r["_r"], dict(user=user, screen=screen, data=payload, ts=stamp()))
    elif payload:
        store.append("Drafts", [dict(user=user, screen=screen, data=payload, ts=stamp())])


# ---------- billed, waiting to load (bill made in office hours, truck loaded later) ----------
def bill_save(store, user, party, lines, note=""):
    """lines = [(item_id, qty_in_stock_units, name, unit, price_per_unit)]. Saved as one bill for one customer. No stock moves until it is dispatched."""
    if not (party or "").strip(): raise Problem("Choose the customer for this bill.")
    if not lines: raise Problem("Add at least one item.")
    bid = new_id()
    draft_put(store, "billed", bid, dict(id=bid, party=party.strip(), date=today(), by=user, note=note, lines=[list(x) for x in lines]))
    return bid

def bills_open(store):
    out = []
    for r in store.rows("Drafts"):
        if r["user"] == "billed" and r["data"]:
            try: d = json.loads(r["data"])
            except Exception: continue
            d["id"] = r["screen"]; out.append(d)
    return sorted(out, key=lambda d: (d.get("date", ""), d["id"]))

def bill_clear(store, bid): draft_put(store, "billed", bid, None)

def bill_check(bills, cart):
    """Safety check before a dispatch is saved: compare what the loaded bills say with what is on the vehicle.
    bills = the loaded bills; cart = [(item_id, qty, name, unit, party, price)]. Returns a list of plain sentences (empty = all agrees).
    Same item with another quantity, a billed line that is not loaded, and a loaded line that is not on the bill are all reported.
    A different item (for example another brand) with the same quantity is taken as a deliberate swap."""
    out = []
    for b in bills:
        p = b["party"]; cl = [c for c in cart if c[4] == p]; used = set(); left = []
        for l in b["lines"]:
            iid, q, nm = l[0], float(l[1]), l[2]
            m = [k for k, c in enumerate(cl) if k not in used and c[0] == iid]
            if m:
                used.add(m[0])
                if abs(cl[m[0]][1] - q) > 1e-9: out.append("%s: %s. Billed %s, loading %s." % (p, nm, fmt(q), fmt(cl[m[0]][1])))
            else: left.append((q, nm))
        for q, nm in left:
            m = [k for k, c in enumerate(cl) if k not in used and abs(c[1] - q) < 1e-9]
            if m: used.add(m[0])
            else: out.append("%s: %s. Billed %s, not loaded." % (p, nm, fmt(q)))
        for k, c in enumerate(cl):
            if k not in used: out.append("%s: %s. Loading %s, not on the bill." % (p, c[2], fmt(c[1])))
    return out


# ---------- transport: who carried what, where, and what it cost ----------
TRANSPORTERS = ["Jayanna", "Byre Gowda"]
PERSONAL = "Own vehicle (no cost)"      # your own car or a vehicle that carries no transport cost

def vkey(v): return "".join(str(v).upper().split())

def transporter_names(store):
    return sorted(set(TRANSPORTERS) | {PERSONAL} | {r["transporter"] for r in store.rows("Fleet") if r["transporter"]} | {r["transporter"] for r in store.rows("Freight") if r["transporter"]}, key=str.lower)

def transporter_of(store, vehicle):
    t = ""
    for r in store.rows("Fleet"):
        if vkey(r["vehicle"]) == vkey(vehicle): t = r["transporter"]
    return t

def set_transporter(store, vehicle, name):
    """Allot a vehicle number to a transporter (the latest allotment wins)."""
    v = " ".join(str(vehicle).upper().split()); name = " ".join(str(name).split())
    if not v or not name: return
    r = next((x for x in store.rows("Fleet") if vkey(x["vehicle"]) == vkey(v)), None)
    if r:
        if r["transporter"] != name: store.update("Fleet", r["_r"], dict(vehicle=v, transporter=name, ts=stamp()))
    else: store.append("Fleet", [dict(vehicle=v, transporter=name, ts=stamp())])

def set_freight(store, user, ref, day, vehicle, party, transporter, amount, note=""):
    """Cost of one drop (one customer on one trip). amount None/'' = not decided yet."""
    amt = "" if amount in (None, "") else round(f(amount), 2)
    if amt != "" and amt < 0: raise Problem("The cost cannot be negative.")
    row = dict(ref=ref, ts=stamp(), date=day, vehicle=vehicle, party=party, transporter=" ".join(str(transporter or "").split()), amount=amt, note=note, user=user, paid="", paid_on="")
    r = next((x for x in store.rows("Freight") if x["ref"] == ref), None)
    if r:   # more customers added to a trip that is already saved: keep what was there (cost, earlier customers, paid)
        row["paid"] = r.get("paid", ""); row["paid_on"] = r.get("paid_on", "")
        if amt == "" and r.get("amount") not in ("", None): row["amount"] = r["amount"]
        old = [p.strip() for p in str(r.get("party", "")).split(",") if p.strip()]; new = [p.strip() for p in str(party).split(",") if p.strip()]
        row["party"] = ", ".join(old + [p for p in new if p not in old])
        if not row["transporter"]: row["transporter"] = r.get("transporter", "")
        store.update("Freight", r["_r"], row)
    else: store.append("Freight", [row])

def set_paid(store, user, refs, day, paid=True):
    """Mark the cost of these vehicle trips as paid to the transporter (or back to unpaid)."""
    for ref in refs:
        r = next((x for x in store.rows("Freight") if x["ref"] == ref), None)
        if r and r["amount"] not in ("", None):
            row = dict(r); row["paid"] = "1" if paid else ""; row["paid_on"] = day if paid else ""; store.update("Freight", r["_r"], row)

def settled_upto(store, transporter):
    """The date up to which this transporter was last paid and settled. Trips on or before it are left out of every transport screen."""
    d = ""
    for r in store.rows("Lists"):
        if r["kind"] == "transport_settled" and "|" in str(r["name"]) and str(r["name"]).split("|", 1)[0] == transporter: d = str(r["name"]).split("|", 1)[1]
    return d

def set_settled(store, transporter, day):
    if transporter and day and settled_upto(store, transporter) != day: store.append("Lists", [dict(kind="transport_settled", name="%s|%s" % (transporter, day), active=1)])

def trip_key(day, vehicle, tno=""):
    return "T|%s|%s|%s" % (day, vkey(vehicle), str(tno).strip() or "1")

def freight_drops(store, d1, d2, with_own=False, with_settled=False):
    """One row per vehicle trip (same vehicle, same day, same trip number), however many customers it carried: where it went, transporter and the single cost."""
    fr = {r["ref"]: r for r in store.rows("Freight")}; g = {}
    for m in store.rows("Moves"):
        if m["type"] != "dispatch" or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good" or not (d1 <= m["date"] <= d2): continue
        k = trip_key(m["date"], m["vehicle"], m["shift"])
        e = g.setdefault(k, dict(ref=k, date=m["date"], vehicle=" ".join(str(m["vehicle"]).split()), trip=str(m["shift"]).strip() or "1", parties=[], qty=0.0))
        p = " ".join(str(m["party"]).split()) or "(no customer named)"
        if p.lower() not in [x.lower() for x in e["parties"]]: e["parties"].append(p)
        e["qty"] += abs(f(m["qty"]))
    for ld in store.rows("Loads"):
        if str(ld["void"]) in ("1", "True", "true", "1.0") or not (d1 <= ld["date"] <= d2): continue
        k = trip_key(ld["date"], ld["vehicle"], ld["round"])
        e = g.setdefault(k, dict(ref=k, date=ld["date"], vehicle=" ".join(str(ld["vehicle"]).split()), trip=str(ld["round"]).strip() or "1", parties=[], qty=0.0))
        _dest = place_text(ld.get("note"))
        e["parties"].append("Sprinkler load" + ((" to " + _dest) if _dest else "") + ((" (%s sets)" % fmt(ld["sets"])) if f(ld["sets"]) > 0 else ""))
    out = []
    for k, e in g.items():
        x = fr.get(k)
        tr = (x["transporter"] if x and x["transporter"] else "") or transporter_of(store, e["vehicle"])
        amt = None if (not x or x["amount"] in ("", None)) else f(x["amount"])
        out.append(dict(e, party=", ".join(e["parties"]), transporter=tr, amount=amt, note=x["note"] if x else "", paid=bool(x and str(x.get("paid", "")) in ("1", "True", "true")), paid_on=(x.get("paid_on", "") if x else "")))
    if not with_own: out = [x for x in out if x["transporter"] != PERSONAL]
    if not with_settled:
        sd = {t: settled_upto(store, t) for t in {x["transporter"] for x in out} if t}
        out = [x for x in out if not (x["transporter"] and sd.get(x["transporter"]) and x["date"] <= sd[x["transporter"]])]
    return sorted(out, key=lambda r: (r["date"], r["vehicle"], r["trip"]), reverse=True)


# ---------- sprinkler loads (no stock effect; they only feed the transport screens) ----------
def parse_place(note):  # returns (dist, taluk, rsk, other_parts)
    """A load note is 'Taluk: X, Dist: Y, RSK: Z | other parts | auto:key'. Older auto notes start with just the taluk. Returns (taluk, dist, rsk, other_parts)."""
    n = str(note or "").replace(" · ", " | "); parts = [p.strip() for p in n.split(" | ") if p.strip()]
    t = d = r = ""; rest = []
    for i, p in enumerate(parts):
        if re.match(r"(Taluk|Dist|RSK):", p):
            for seg in p.split(","):
                m = re.match(r"\s*(Taluk|Dist|RSK):\s*(.*)", seg)
                if m:
                    k, v = m.group(1), m.group(2).strip()
                    if k == "Taluk": t = v
                    elif k == "Dist": d = v
                    else: r = v
        elif i == 0 and any(x.startswith("auto:") for x in parts) and len(parts) > 1: t = p
        else: rest.append(p)
    return d, t, r, rest

def build_place_note(dist, taluk, rsk, rest):
    place = ", ".join(x for x in [("Dist: " + dist.strip()) if dist.strip() else "", ("Taluk: " + taluk.strip()) if taluk.strip() else "", ("RSK: " + rsk.strip()) if rsk.strip() else ""] if x)
    return " | ".join(x for x in [place] + list(rest) if x)

def set_load_place(store, load_id, dist, taluk, rsk):
    r = next((x for x in store.rows("Loads") if x["id"] == load_id), None)
    if not r: raise Problem("Load not found.")
    _, _, _, rest = parse_place(r["note"])
    row = dict(r); row["note"] = build_place_note(dist, taluk, rsk, rest); store.update("Loads", r["_r"], row)

def place_text(note):
    d, t, r, _ = parse_place(note)
    return ", ".join(x for x in [d, t, ("RSK " + r) if r else ""] if x)

def rsk_book(store):
    """What we learned from earlier loads: RSK (lower case) -> (district, taluk, RSK as written). The latest load wins."""
    book = {}
    for ld in sorted([x for x in store.rows("Loads") if str(x["void"]) not in ("1", "True", "true")], key=lambda x: (str(x["date"]), str(x["ts"]))):
        d, t, r, _ = parse_place(ld["note"])
        if r and (d or t): book[r.lower()] = (d, t, r)
    return book

def rsk_cost(store, transporter, rsk, skip_ref=""):
    """The cost of the latest earlier trip of this transporter to this RSK: (amount, date) or None."""
    if not rsk or not transporter: return None
    fr = {x["ref"]: x for x in store.rows("Freight")}; best = None
    for ld in sorted([x for x in store.rows("Loads") if str(x["void"]) not in ("1", "True", "true")], key=lambda x: (str(x["date"]), str(x["ts"]))):
        if parse_place(ld["note"])[2].lower() != rsk.lower(): continue
        ref = trip_key(ld["date"], ld["vehicle"], ld["round"]); x = fr.get(ref)
        if ref == skip_ref or not x or x["amount"] in ("", None): continue
        if (x["transporter"] or transporter_of(store, ld["vehicle"])) == transporter: best = (f(x["amount"]), ld["date"])
    return best

def add_load(store, user, day, vehicle, rnd, sets, note="", dist="", taluk="", rsk=""):
    v = " ".join(str(vehicle or "").upper().split())
    if not v: raise Problem("Enter the vehicle number.")
    note = build_place_note(" ".join(str(dist or "").split()), " ".join(str(taluk or "").split()), " ".join(str(rsk or "").split()), [note.strip()] if str(note or "").strip() else [])
    r = int(f(rnd, 1)) if f(rnd, 1) >= 1 else 1
    store.append("Loads", [dict(id=new_id(), ts=stamp(), date=day, vehicle=v, round=r, sets=round(max(f(sets), 0), 3) or "", note=note, user=user, void="")])

def void_load(store, load_id):
    r = next((x for x in store.rows("Loads") if x["id"] == load_id), None)
    if r: row = dict(r); row["void"] = "1"; store.update("Loads", r["_r"], row)

def vehicle_rounds_today(store, day, vehicle):
    """Rounds already recorded for this vehicle on this day (stock dispatches and sprinkler loads): {round: what}."""
    out = {}
    for m in store.rows("Moves"):
        if m["type"] == "dispatch" and m["date"] == day and vkey(m["vehicle"]) == vkey(vehicle) and str(m["void"]) not in ("1", "True", "true", "1.0"):
            out[str(m["shift"]).strip() or "1"] = "stock dispatch"
    for ld in store.rows("Loads"):
        if ld["date"] == day and vkey(ld["vehicle"]) == vkey(vehicle) and str(ld["void"]) not in ("1", "True", "true", "1.0"):
            out[str(ld["round"]).strip() or "1"] = "sprinkler load"
    return out

def vehicle_rounds(store, d1, d2):
    """Per vehicle: days it went, rounds, transporter and cost, for stock dispatches and sprinkler loads together."""
    g = {}
    for x in freight_drops(store, d1, d2, with_own=True, with_settled=False):
        e = g.setdefault(vkey(x["vehicle"]), dict(Vehicle=x["vehicle"], Transporter=x["transporter"], days=set(), Rounds=0, Cost=0.0, Undecided=0))
        e["days"].add(x["date"]); e["Rounds"] += 1
        if x["amount"] is None: e["Undecided"] += 1
        else: e["Cost"] += x["amount"]
    return [dict(Vehicle=e["Vehicle"], Transporter=e["Transporter"] or "(not allotted)", Days=len(e["days"]), Rounds=e["Rounds"], Cost=e["Cost"], Undecided=e["Undecided"]) for e in sorted(g.values(), key=lambda e: e["Vehicle"])]


# ---------- period summary and item movement ----------
def period_summary(store, d1, d2):
    """What was made, what was sent, who got most, transport cost and what is pending, between d1 and d2."""
    items = items_df(store.rows("Items"), False).set_index("id"); made = {}; sent = {}; cust = {}
    for m in store.rows("Moves"):
        if not (d1 <= m["date"] <= d2) or str(m["void"]) in ("1", "True", "true", "1.0") or m["bucket"] != "good": continue
        cat = items.loc[m["item_id"], "category"] if m["item_id"] in items.index else "Other"; q = abs(f(m["qty"]))
        if m["type"] == "production": made[cat] = made.get(cat, 0.0) + f(m["qty"])
        elif m["type"] == "dispatch":
            sent[cat] = sent.get(cat, 0.0) + q; p = " ".join(str(m["party"]).split()) or "(no customer)"; cust[p] = cust.get(p, 0.0) + q
    fr = freight_drops(store, d1, d2)
    by_tr = {}
    for x in fr:
        e = by_tr.setdefault(x["transporter"] or "(not allotted)", dict(trips=0, cost=0.0, undecided=0)); e["trips"] += 1
        if x["amount"] is None: e["undecided"] += 1
        else: e["cost"] += x["amount"]
    return dict(made=made, sent=sent, cust=dict(sorted(cust.items(), key=lambda kv: -kv[1])), transport=by_tr, pending=len(pending_orders(store)))

def item_movement(store, days=60):
    """Per item: stock now, made and sent in the last `days`, days since last sent, and a tag: Fast, Slow, Dead stock (stock but nothing sent for `days`)."""
    items = items_df(store.rows("Items")); mv = moves_df(store.rows("Moves")); tab = stock_table(items, mv).set_index("id")
    live = mv[(~mv["void"]) & (mv["bucket"] == "good")]; start = str(_date.fromisoformat(today()) - timedelta(days=days))
    out = []
    for iid, row in tab.iterrows():
        d = live[(live["item_id"] == iid) & (live["type"] == "dispatch")]; p = live[(live["item_id"] == iid) & (live["type"] == "production")]
        sent = -d[d["date"] >= start]["qty"].sum(); made = p[p["date"] >= start]["qty"].sum(); last = d["date"].max() if len(d) else ""
        stock = row["good"]
        if stock <= 0 and sent <= 0: continue
        perday = sent / days; cover = (stock / perday) if perday > 0 else None
        tag = "Dead stock" if (stock > 0 and sent <= 0) else ("Fast" if (cover is not None and cover < 14) else ("Slow" if (cover is not None and cover > 90) else "Normal"))
        out.append(dict(Item="%s %s" % (row["brand"], row["name"]), Category=row["category"], Unit=row["unit"], Stock=stock, Made=made, Sent=sent, Last_sent=last, Cover_days=cover, Tag=tag))
    return pd.DataFrame(out, columns=["Item", "Category", "Unit", "Stock", "Made", "Sent", "Last_sent", "Cover_days", "Tag"])
