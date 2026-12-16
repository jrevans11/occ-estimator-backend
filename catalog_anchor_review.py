"""Match JobTread catalog items to rate anchors, for Jason's review.

Offline and read-only: it never calls JobTread. Input is a TSV of catalog
items (id, name, unit cost, unit, cost code, type M/S/O), output is a CSV
with the current cost next to the anchor's most recent cost. Nothing is
written to JobTread from here - changes go in only after Jason approves them.

    python3 catalog_anchor_review.py catalog.tsv review.csv [reno_ids.txt]
"""
import csv
import re
import sys

import rate_anchors as ra

FIELDS = ["in_reno_template", "confidence", "item_id", "item", "cost_type", "cost_code", "unit", "current_cost", "suggested_cost",
          "change_pct", "anchor_typical", "anchor_id", "anchor_scope_item", "anchor_basis", "anchor_range", "anchor_lines", "anchor_date",
          "anchor_vendor", "match_note"]

# Catalog cost codes that are not in the 3-digit set, mapped to the one the
# anchors use.
CODE_ALIASES = {"Rough Electrical": "Electrical", "Drywall Labor": "Drywall", "Tile": "Flooring",
                "Demolition- Rental": "Demolition", "Completion": "Specialty Items"}


def _money(v):
    return round(float(v), 2)


def match(item, rows):
    """(anchor row, suggested cost, note) or None. Materials match supplier
    and mixed unit rates of the same unit; boards sold by the piece match the
    per-LF anchor for their nominal size times their length. Sub items match
    a sub anchor (unit rate of the same unit, else a job comparable)."""
    name, unit, kind = item["name"], item["unit"], item["type"]
    code = CODE_ALIASES.get(item["cost_code"], item["cost_code"])
    trades = {r["trade"] for r in rows if r["cost_code"] == code}
    trades |= {r["trade"] for r in rows if r["cost_code"] in ra.detect_cost_codes(name)}
    source = "sub" if kind == "S" else "supplier"
    fam = ra._unit_family(unit) or ("EA" if not unit else None)
    if kind == "S":
        r = None
        if fam and fam != "EA":
            r = ra._best_anchor(rows, trades, name, ra.UNIT_RATE, unit=fam, source="sub")
        if r is None and fam == "EA":
            r = ra._best_anchor(rows, trades, name, ra.UNIT_RATE, unit="EA", source="sub")
        if r is None and fam in ("EA", None):   # an hourly or per-SF item is not a whole visit
            r = ra._best_anchor(rows, trades, name, ra.JOB_COMPARABLE, source="sub")
        if r is None or r["source"] == "supplier" or r["cost_code"] not in {code} | ra.detect_cost_codes(name):
            return None
        return r, r["recent"], ("Job comparable - one sub visit or lump line, check the scope matches"
                                if r["kind"] == ra.JOB_COMPARABLE else "")
    if fam is None or fam in ("BOX", "ROLL", "BAG"):   # pack sizes differ too much to compare
        return None
    allowed = {code} | ra.detect_cost_codes(name)
    nominal, length = ra.board_dims(name)
    if nominal and length:   # a board: only its own size's per-LF anchor will do
        if fam != "EA":
            return None
        r = ra._best_anchor(rows, trades, name, ra.UNIT_RATE, unit="LF", source=source)
        if r is not None and r["cost_code"] in allowed and r["scope_item"].endswith(f" - {nominal}"):
            return r, r["recent"] * length, f"Per-LF anchor x {length:g} ft"
        return None
    r = ra._best_anchor(rows, trades, name, ra.UNIT_RATE, unit=fam, source=source)
    if r is None or r["source"] == "sub" or r["cost_code"] not in allowed:
        return None
    if r["scope_item"].rsplit(" - ", 1)[-1][:1].isdigit():   # a board-size anchor, but no size here
        return None
    note = "Generic anchor - size, thickness or grade not matched" if r["scope_item"].startswith("Sheet goods") else ""
    return r, r["recent"], note


_STOP = {"material", "materials", "install", "installation", "repair", "labor", "other", "with", "from", "white",
         "black", "each", "unit", "room", "area", "kit", "cabinet", "stair", "pier"}


def _norm(w):
    w = w.rstrip("s")
    return {"moulding": "molding", "mould": "molding", "door": "door", "window": "window"}.get(w, w)


def _words(text):
    return {_norm(w) for w in re.findall(r"[a-z]{4,}", text.lower())} - _STOP


def _head(text):
    """The item's last real word ("Primed Pine Brick Molding" -> molding,
    "Window Inspection" -> inspection) - what the item actually is."""
    words = [_norm(w) for w in re.findall(r"[a-z]{4,}", re.sub(r"\(.*?\)", " ", text.lower()))]
    words = [w for w in words if w not in _STOP and w not in ("pfj", "white", "reveal", "chrome", "nickel")]
    return words[-1] if words else ""


def shares_a_word(item_name, scope_item):
    """The catalog item's head word has to be in the anchor's scope item, or
    the match was the scope rules reaching too far ("Window Inspection" is
    not a window, "Vanity hardware" is not a vanity)."""
    return _head(item_name) in _words(scope_item)


GENERIC = ("parts", "Other ", "Change order", "Whole sub invoice", "hardware (material)", "Transitions")


def confidence(r, suggested, cur, note):
    """Strong / Check / None (left out: probably a different product)."""
    if any(g.lower() in r["scope_item"].lower() for g in GENERIC):
        return None
    if cur > 0 and not (1 / 3 <= suggested / cur <= 3):
        return None
    if note.startswith("Per-LF"):
        return "Strong" if not cur or 0.5 <= suggested / cur <= 2 else "Check"
    tight = r["low"] and r["high"] and r["high"] / r["low"] <= 3
    if cur > 0 and r["kind"] == ra.UNIT_RATE and (r["lines"] or 0) >= 3 and tight and 0.5 <= suggested / cur <= 2:
        return "Strong"
    return "Check"


def review_rows(items, rows=None, skipped=None):
    rows = rows if rows is not None else ra.load_anchors()
    out = []
    for it in items:
        m = match(it, rows)
        if m is None:
            continue
        r, suggested, note = m
        cur = float(it["unit_cost"] or 0)
        conf = confidence(r, suggested, cur, note)
        if conf and not note.startswith("Per-LF") and not shares_a_word(it["name"], r["scope_item"]):
            conf = None
        if conf is None:
            if skipped is not None:
                skipped.append((it["name"], r["scope_item"]))
            continue
        lo, hi = r["low"], r["high"]
        if r["kind"] == ra.UNIT_RATE and note.startswith("Per-LF"):
            length = suggested / r["recent"]
            lo, hi = lo * length, hi * length
        typical = r["typical"] * (suggested / r["recent"]) if r["recent"] else r["typical"]
        out.append({
            "confidence": conf, "anchor_typical": _money(typical), "item_id": it["id"], "item": it["name"], "cost_type": {"M": "Materials", "S": "Subcontractor",
                                                                   "O": "Other"}.get(it["type"], it["type"]),
            "cost_code": it["cost_code"], "unit": it["unit"], "current_cost": _money(cur),
            "suggested_cost": _money(suggested),
            "change_pct": round((suggested - cur) / cur * 100) if cur else "",
            "anchor_id": r["anchor_id"], "anchor_scope_item": r["scope_item"],
            "anchor_basis": f"{r['kind'].replace('_', ' ')}, {r['source']}, per {r['unit']}",
            "anchor_range": f"{_money(lo)} - {_money(hi)}", "anchor_lines": int(r["lines"] or 0),
            "anchor_date": r["recent_date"], "anchor_vendor": r["recent_vendor"],
            "match_note": note or ("Current cost is $0" if not cur else ""),
        })
    return out


def read_items(path):
    with open(path, newline="", encoding="utf-8") as f:
        return [dict(zip(("id", "name", "unit_cost", "unit", "cost_code", "type"), line.rstrip("\n").split("\t")))
                for line in f if line.strip()]


def main(src, dest, reno_ids_path=None):
    """reno_ids_path: optional file of catalog item ids used in the
    renovation templates (whitespace separated) - those rows are marked so
    they can go on their own review tab."""
    reno = set()
    if reno_ids_path:
        with open(reno_ids_path, encoding="utf-8") as f:
            reno = set(f.read().split())
    items = read_items(src)
    seen, unique = set(), []
    for it in items:   # pages can overlap
        if it["id"] not in seen:
            seen.add(it["id"])
            unique.append(it)
    items, skipped = unique, []
    out = review_rows(items, skipped=skipped)
    for r in out:
        r["in_reno_template"] = "yes" if r["item_id"] in reno else ""
    out.sort(key=lambda r: (r["confidence"] != "Strong", r["cost_code"], r["item"]))
    with open(dest, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(out)
    print(f"{len(items)} catalog items -> {len(out)} matched to an anchor -> {dest} "
          f"({len(skipped)} left out as a different product or a generic bucket)")
    return out


if __name__ == "__main__":
    main(*sys.argv[1:4])
