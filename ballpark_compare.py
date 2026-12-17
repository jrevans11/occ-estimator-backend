"""Compare view for the Preliminary Ballpark Tool (Jason, Dec 17 2026).

When a job already has a budget, the tool runs as a preview and lays its
numbers next to that budget, phase by phase, with gaps flagged. Nothing is
written to the job.

The existing budget is grouped by its top-level cost group's number ("3100
Rough Structure" -> 3100), because the template's line cost codes are not
always right. A group with no number falls back to the line's cost code.
Anything that matches no phase lands in "Other".

Standard library only.
"""

import re

import ballpark_pricing as bp

PHASES = sorted(bp.PHASE_COST_CODES)          # "1000" ... "6200"
SMALL_LINE = 100                               # a line priced under this looks like a leftover template value
LOW, HIGH = 0.5, 1.5                           # budget / tool price outside this band is flagged
OTHER = "other"


def phase_for(number):
    """The tool phase a group or cost code number belongs to: the phase itself,
    or the nearest phase below it (4590 -> 4500, 5610 -> 5600)."""
    m = re.match(r"\s*(\d{3,4})", str(number or ""))
    if not m:
        return None
    n = int(m.group(1))
    if n < int(PHASES[0]):
        return None
    best = None
    for p in PHASES:
        if int(p) <= n:
            best = p
    return best


def _top_group(group):
    top = group or {}
    for _ in range(10):
        parent = top.get("parentCostGroup")
        if not parent:
            break
        top = parent
    return top


ITEM_NODES = {"id": {}, "name": {}, "cost": {}, "price": {}, "costCode": {"number": {}},
              "documentCostItems": {"$": {"size": 5}, "nodes": {"document": {"type": {}, "status": {},
                                                                              "fullName": {}}}},
              "timeEntries": {"count": {}}}


def _group_nodes(depth=4):
    group = {"id": {}, "name": {}}
    g = group
    for _ in range(depth):
        g["parentCostGroup"] = {"id": {}, "name": {}}
        g = g["parentCostGroup"]
    return group


def fetch_items(jobtread_query, job_id, extra_nodes=None, max_pages=40, page_size=50):
    """The job's budget lines (not estimate copies), with their group chain."""
    nodes = dict(ITEM_NODES, costGroup=_group_nodes(), **(extra_nodes or {}))
    items, page = [], None
    for _ in range(max_pages):
        args = {"size": page_size, "where": [["document", "id"], None]}
        if page:
            args["page"] = page
        resp = jobtread_query({"job": {"$": {"id": job_id}, "costItems": {"$": args, "nodes": nodes, "nextPage": {}}}})
        conn = ((resp or {}).get("job") or {}).get("costItems") or {}
        items.extend(conn.get("nodes") or [])
        page = conn.get("nextPage")
        if not page:
            break
    return items


def existing_budget(jobtread_query, job_id, max_pages=40):
    """The job's budget lines, totalled by phase."""
    return summarize(fetch_items(jobtread_query, job_id, max_pages=max_pages))


def phase_of(item):
    """The phase a budget line belongs to: its top group's number, else its
    cost code, else OTHER."""
    top = _top_group(item.get("costGroup"))
    return phase_for(top.get("name")) or phase_for((item.get("costCode") or {}).get("number")) or OTHER


def lock_reason(item):
    """Why a budget line must not be replaced: it's on an approved estimate,
    an invoice, a PO or bill, or has time logged against it. None if free."""
    for dci in ((item.get("documentCostItems") or {}).get("nodes") or []):
        doc = dci.get("document") or {}
        kind, status, name = doc.get("type") or "", doc.get("status") or "", doc.get("fullName") or "a document"
        if kind.startswith("vendor"):
            return f"on {name} (purchase order or bill)"
        if kind == "customerInvoice":
            return f"on invoice {name}"
        if kind == "customerOrder" and status == "approved":
            return f"on approved estimate {name}"
    if ((item.get("timeEntries") or {}).get("count") or 0) > 0:
        return "has time logged against it"
    return None


def summarize(items):
    phases = {}
    for it in items:
        top = _top_group(it.get("costGroup"))
        number = phase_of(it)
        ph = phases.setdefault(number, {"cost": 0.0, "price": 0.0, "lines": 0, "small_lines": 0, "groups": [],
                                        "locked": None})
        why = lock_reason(it)
        if why and not ph["locked"]:
            ph["locked"] = f"{it.get('name') or 'A line'} is {why}"
        cost, price = float(it.get("cost") or 0), float(it.get("price") or 0)
        ph["cost"] += cost
        ph["price"] += price
        ph["lines"] += 1
        if price < SMALL_LINE:
            ph["small_lines"] += 1
        name = top.get("name") or ""
        if name and name not in ph["groups"]:
            ph["groups"].append(name)
    for ph in phases.values():
        ph["cost"] = round(ph["cost"], 2)
        ph["price"] = round(ph["price"], 2)
    return {"phases": phases, "lines": len(items),
            "total_cost": round(sum(p["cost"] for p in phases.values()), 2),
            "total_price": round(sum(p["price"] for p in phases.values()), 2)}


def flag(tool_price, budget_price):
    if tool_price > 0 and budget_price <= 0:
        return "missing"
    if budget_price > 0 and tool_price <= 0:
        return "extra"
    if tool_price <= 0 and budget_price <= 0:
        return "none"
    ratio = budget_price / tool_price
    if ratio < LOW:
        return "low"
    if ratio > HIGH:
        return "high"
    return "close"


FLAG_TEXT = {
    "missing": "Not in the budget",
    "extra": "In the budget, not in the tool's",
    "low": "Budget is well under the tool",
    "high": "Budget is well over the tool",
    "close": "Close",
    "none": "",
}


def compare(result, existing):
    """Rows for every phase in either budget, in phase order, plus totals."""
    tool = {p["number"]: p for p in result.get("phases") or []}
    have = existing.get("phases") or {}
    numbers = sorted(set(tool) | (set(have) - {OTHER}), key=int)
    if OTHER in have:
        numbers.append(OTHER)
    rows = []
    for n in numbers:
        t, b = tool.get(n) or {}, have.get(n) or {}
        tool_price, budget_price = float(t.get("price") or 0), float(b.get("price") or 0)
        f = flag(tool_price, budget_price)
        name = t.get("name") or (b.get("groups") or [None])[0] or ("Other" if n == OTHER else n)
        rows.append({
            "number": n, "name": name,
            "tool_cost": round(float(t.get("cost") or 0), 2), "tool_price": round(tool_price, 2),
            "budget_cost": round(float(b.get("cost") or 0), 2), "budget_price": round(budget_price, 2),
            "difference": round(budget_price - tool_price, 2),
            "budget_lines": b.get("lines", 0), "small_lines": b.get("small_lines", 0),
            "flag": f, "flag_text": FLAG_TEXT[f],
            "locked": b.get("locked"),
            "replaceable": bool(t.get("lines")) and not b.get("locked") and n != OTHER,
        })
    gaps = [r for r in rows if r["flag"] in ("missing", "low")]
    return {
        "rows": rows,
        "tool_cost": round(float(result.get("total_cost") or 0), 2),
        "tool_price": round(float(result.get("total_price") or 0), 2),
        "budget_cost": existing.get("total_cost", 0), "budget_price": existing.get("total_price", 0),
        "budget_lines": existing.get("lines", 0),
        "small_lines": sum(r["small_lines"] for r in rows),
        "gap_price": round(sum(r["tool_price"] - r["budget_price"] for r in gaps), 2),
        "gaps": len(gaps),
    }
