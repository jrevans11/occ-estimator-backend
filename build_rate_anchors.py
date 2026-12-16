"""Build rate_anchors.csv from vendor_bill_lines.csv.

Run it by hand whenever vendor_bill_lines.csv is re-harvested:

    python3 build_rate_anchors.py

It reads every vendor bill / receipt line and writes one row per trade +
scope item (+ unit) with the line count, low, high, typical (median) and the
MOST RECENT price, which is the anchor. Jason's rules (Dec 15, 2026):

  - Supplier receipts (84 Lumber, Ferguson, Lansing, GBS, Floor & Decor)
    include their sales tax, spread over the lines by the receipt's own tax
    rate. Jordan Lumber and Greer Flooring tax only their materials, so their
    tax goes on the material lines only.
  - Negative and zero prices are dropped, and so are outliers (far outside
    the rest of their group).
  - The harvest's "itemized" flag doesn't match the qty / unit / unit_price
    columns, so it is ignored: a line is a per-unit rate only when it really
    has a quantity and a unit price in a real unit. Everything else is a
    lump sum, and lump sums become whole-job comparables, not unit rates.
  - Progress-billed lines only count when the full price is recoverable
    ("Item Total" in the notes, or a fractional quantity times the full
    unit price). A deposit, draw or payment line never counts.
  - Each sub invoice also gives one "Whole sub invoice" comparable per trade
    (its lines added up), to compare a bundled sub visit against.

Nothing here runs on Render; the estimators only read rate_anchors.csv.
"""

import csv
import os
import re
import statistics
import sys
from collections import Counter, defaultdict

import rate_anchors as ra

_DIR = os.path.dirname(os.path.abspath(__file__))
SOURCE_CSV = os.path.join(_DIR, "vendor_bill_lines.csv")
OUT_CSV = os.path.join(_DIR, "rate_anchors.csv")

SUPPLIERS = {"84 Lumber", "Ferguson", "Lansing BP", "GBS", "Floor & Decor"}
MIXED = {"Jordan Wholesale Lumber", "Greer Flooring Center Inc"}   # supply and install, tax on materials
DEFAULT_TAX = 0.06            # SC state rate, when a receipt's own rate isn't believable
TAX_PLAUSIBLE = (0.03, 0.09)
BOARD_TRADES = {"finish_carpentry", "lumber_building_materials", "decking_railings", "siding", "carpentry_framing"}
UNIT_MAP = {"EA": "EA", "PC": "EA", "OTHER": "EA", "TRIP": "EA", "SF": "SF", "LF": "LF", "HR": "HR",
            "SHEET": "SHEET", "ROLL": "ROLL", "BOX": "BOX", "GAL": "GAL", "BAG": "BAG", "DAY": "DAY"}
OUTPUT_FIELDS = ["anchor_id", "trade", "trade_label", "scope_item", "cost_code", "kind", "source", "unit",
                 "lines", "jobs", "low", "high", "typical", "recent", "recent_date", "recent_vendor",
                 "vendors", "outliers_dropped", "example"]

MIN_PRICE = 0.05
_PACKS_RE = re.compile(r"\bpacks?\b", re.I)
_ITEM_TOTAL_RE = re.compile(r"Item Total\s*\$?\s*([\d,]+(?:\.\d+)?)", re.I)
_ADDRESS_RE = re.compile(
    r"\b\d{2,6}\s+(?:[A-Z][A-Za-z.]*\s+){1,3}(?:Ave|Avenue|Dr|Drive|Rd|Road|St|Street|Ln|Lane|Way|Cir|Circle|"
    r"Ct|Court|Blvd|Ter|Terrace|Trl|Trail|Pl|Place|Pkwy|Hwy)\b\.?(?:,?\s*[A-Z][a-z]+)?(?:,?\s*SC)?(?:\s*\d{5})?")


def num(v):
    try:
        s = str(v).replace(",", "").replace("$", "").strip()
        return float(s) if s else None
    except ValueError:
        return None


def scrub(text, n=90):
    """A short, address-free example description."""
    t = " ".join(str(text or "").split())
    t = _ADDRESS_RE.sub("[address]", t)
    t = t.replace("|", "/")
    return t if len(t) <= n else t[:n - 3].rstrip() + "..."


def is_material(scope_item):
    return scope_item.endswith("(material)")


def doc_key(r):
    return (r["vendor"], r["qbo_txn_id"], r["doc_number"], r["source_type"])


def tax_rates(rows):
    """{doc key: (rate for supplier lines, rate for mixed-vendor material lines)}."""
    by_doc = defaultdict(list)
    for r in rows:
        by_doc[doc_key(r)].append(r)
    out = {}
    for k, lines in by_doc.items():
        vendor = k[0]
        tax = num(lines[0]["doc_tax"]) or 0
        if tax <= 0 or (vendor not in SUPPLIERS and vendor not in MIXED):
            out[k] = 0.0
            continue
        if vendor in SUPPLIERS:
            base = num(lines[0]["doc_subtotal"]) or sum(num(x["amount"]) or 0 for x in lines)
        else:
            base = sum(num(x["amount"]) or 0 for x in lines
                       if is_material(ra.classify(x["trade"], x["description"], "mixed")[0]))
        rate = tax / base if base and base > 0 else 0
        out[k] = rate if TAX_PLAUSIBLE[0] <= rate <= TAX_PLAUSIBLE[1] else DEFAULT_TAX
    return out


def full_value(r):
    """(kind, unit, value per unit or whole lump, qty used) for one line, or
    None when the line can't be an anchor. Ignores the "itemized" flag."""
    flags = set(r["flags"].split(";"))
    qty, up, amt = num(r["qty"]), num(r["unit_price"]), num(r["amount"])
    ut = (r["unit_type"] or "").upper()

    if "progress_bill" in flags:
        m = _ITEM_TOTAL_RE.search(r["notes"] or "")
        if m:
            return ra.JOB_COMPARABLE, "LS", num(m.group(1)), 1
        if up and qty and 0 < qty < 1:
            return ra.JOB_COMPARABLE, "LS", up, 1
        return None
    if ut == "PCT" and up:
        return ra.JOB_COMPARABLE, "LS", up, 1
    if up and qty and 0 < qty < 1 and ut in ("LS", "NONE", "EA"):
        return ra.JOB_COMPARABLE, "LS", up, 1          # fraction billed of a full-priced item
    if ut in UNIT_MAP:
        if up is None and qty and amt:
            up = amt / qty
        if up is not None and (qty or r["vendor"] in SUPPLIERS or ut in ("SF", "LF", "HR")):
            return ra.UNIT_RATE, UNIT_MAP[ut], up, qty or 1
        if up is None and amt and r["vendor"] in SUPPLIERS and ut in ("EA", "PC"):
            return ra.UNIT_RATE, "EA", amt, 1          # receipt printed the line total only, qty 1
    if ut == "LS" and up and qty and qty > 1:
        return ra.UNIT_RATE, "EA", up, qty             # e.g. two dispatch charges on one line
    value = amt if amt is not None else (up * (qty or 1) if up else None)
    return ra.JOB_COMPARABLE, "LS", value, 1


def harvest(rows):
    """Every usable line as a dict ready to group, plus counters for the log."""
    taxes = tax_rates(rows)
    out, skipped = [], Counter()
    for r in rows:
        trade = r["trade"]
        flags = set(r["flags"].split(";"))
        desc = r["description"] or ""
        if trade in ra.SKIP_TRADES:
            skipped["trade not anchored"] += 1
            continue
        if "note_line" in flags or ra.SKIP_LINE_RE.search(desc):
            skipped["note / deposit / payment line"] += 1
            continue
        vendor = r["vendor"]
        source = "supplier" if vendor in SUPPLIERS else ("mixed" if vendor in MIXED else "sub")
        item, cost_code = ra.classify(trade, desc, source)
        if trade == "other" and item.startswith("Other "):
            skipped["unclassified 'other' line"] += 1
            continue
        fv = full_value(r)
        if fv is None:
            skipped["progress bill, full price unknown"] += 1
            continue
        kind, unit, value, qty = fv
        if value is None or value <= 0:
            skipped["zero or negative price"] += 1
            continue
        if value < MIN_PRICE:
            skipped["price under 5 cents (misread)"] += 1
            continue
        material = is_material(item)
        if kind == ra.UNIT_RATE and material and unit == "EA" and _PACKS_RE.search(desc):
            unit = "SF"                                 # flooring sold in packs, priced per SF
        if kind == ra.UNIT_RATE and unit == "LF" and vendor == "Ferguson":
            skipped["Ferguson 'LF' is a lead-free model suffix, not a unit"] += 1
            continue
        if kind == ra.UNIT_RATE and unit == "EA" and item.startswith("Molding") and value < 3:
            unit = "LF"                                 # molding priced per foot, harvested as EA
        rate = taxes.get(doc_key(r), 0.0)
        if vendor in SUPPLIERS or (vendor in MIXED and material):
            value *= 1 + rate
        if kind == ra.UNIT_RATE and trade in BOARD_TRADES and material and unit == "EA":
            nominal, length = ra.board_dims(desc)
            if nominal and length:
                unit, value, item = "LF", value / length, f"{item} - {nominal}"
        out.append({"trade": trade, "scope_item": item, "cost_code": cost_code, "kind": kind, "unit": unit,
                    "value": value, "date": r["doc_date"], "vendor": vendor, "doc": doc_key(r),
                    "source": source, "desc": desc, "breakdown": "breakdown_line" in flags,
                    "line_total": value * (qty or 1) if kind == ra.UNIT_RATE else value})
    return out, skipped


def whole_invoices(lines):
    """One comparable per sub invoice per trade: its usable lines added up.
    Breakdown lines are left out of the sum (they're inside another line)."""
    by = defaultdict(list)
    for x in lines:
        if x["source"] != "supplier" and not x["breakdown"]:
            by[(x["doc"], x["trade"])].append(x)
    out = []
    for (doc, trade), xs in by.items():
        if len(xs) < 2:
            continue      # a one-line invoice is already a lump comparable
        total = sum(x["line_total"] for x in xs)
        first = xs[0]
        out.append({"trade": trade, "scope_item": ra.WHOLE_INVOICE, "cost_code": ra.default_cost_code(trade),
                    "kind": ra.JOB_COMPARABLE, "unit": "LS", "value": total, "date": first["date"],
                    "vendor": first["vendor"], "doc": doc, "source": first["source"],
                    "desc": f"{len(xs)} lines: " + "; ".join(scrub(x['desc'], 30) for x in xs[:3]),
                    "breakdown": False, "line_total": total})
    return out


def _quartiles(vals):
    s = sorted(vals)
    q = statistics.quantiles(s, n=4, method="inclusive")
    return q[0], q[2]


def drop_outliers(group):
    """Tukey fences on the log of the price, and only when the line is also
    more than 2.5x off the median - small tight groups keep real variety."""
    if len(group) < 4:
        return group, 0
    import math
    logs = [math.log(x["value"]) for x in group]
    q1, q3 = _quartiles(logs)
    iqr = q3 - q1
    lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    med = statistics.median(x["value"] for x in group)
    keep = [x for x, lg in zip(group, logs)
            if not ((lg < lo and x["value"] < med / 2.5) or (lg > hi and x["value"] > med * 2.5))]
    return keep, len(group) - len(keep)


def summarize(lines):
    groups = defaultdict(list)
    for x in lines:
        groups[(x["trade"], x["scope_item"], x["kind"], x["unit"])].append(x)
    out = []
    for (trade, item, kind, unit), group in groups.items():
        group, dropped = drop_outliers(group)
        vals = [x["value"] for x in group]
        latest = max(x["date"] for x in group)
        recent_lines = [x for x in group if x["date"] == latest]
        last = recent_lines[-1]
        sources = {x["source"] for x in group}
        out.append({
            "trade": trade, "trade_label": ra.trade_label(trade), "scope_item": item,
            "cost_code": Counter(x["cost_code"] for x in group).most_common(1)[0][0],
            "kind": kind, "source": sources.pop() if len(sources) == 1 else "mixed", "unit": unit,
            "lines": len(group), "jobs": len({x["doc"] for x in group}),
            "low": round(min(vals), 2), "high": round(max(vals), 2),
            "typical": round(statistics.median(vals), 2),
            "recent": round(statistics.median(x["value"] for x in recent_lines), 2),
            "recent_date": latest, "recent_vendor": last["vendor"],
            "vendors": "; ".join(v for v, _ in Counter(x["vendor"] for x in group).most_common(3)),
            "outliers_dropped": dropped, "example": scrub(last["desc"]),
        })
    out.sort(key=lambda r: (r["cost_code"], r["trade"], r["scope_item"].startswith("Other "), r["scope_item"],
                            r["kind"], r["unit"]))
    for i, r in enumerate(out, 1):
        r["anchor_id"] = f"R{i:03d}"
    return out


def main(src=SOURCE_CSV, dest=OUT_CSV):
    with open(src, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    lines, skipped = harvest(rows)
    lines += whole_invoices(lines)
    anchors = summarize(lines)
    with open(dest, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OUTPUT_FIELDS)
        w.writeheader()
        w.writerows(anchors)
    print(f"{len(rows)} source lines -> {len(lines)} usable values -> {len(anchors)} anchors in {dest}")
    for why, n in skipped.most_common():
        print(f"  skipped {n}: {why}")
    other = sum(r["lines"] for r in anchors if r["scope_item"].startswith("Other "))
    print(f"  lines in 'Other <trade>' (no scope rule matched): {other}")
    print(f"  outliers dropped: {sum(r['outliers_dropped'] for r in anchors)}")
    return anchors


if __name__ == "__main__":
    main(*sys.argv[1:3])
