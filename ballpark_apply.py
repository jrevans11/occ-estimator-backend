"""Replace phases of an existing budget with the ballpark tool's version
(Jason, Dec 17 2026).

After a compare preview (ballpark_compare.py), Tyler ticks the phases he
wants to swap for the tool's lines, or presses "Select gaps" for the phases
the budget is missing or well under. Two calls:

    POST /ballpark/apply {job, run_started_at, phases, confirm: false}
        -> the plan: per phase, the lines that would be removed and added,
           and a token for that exact plan. Nothing is written.
    POST /ballpark/apply {job, run_started_at, phases, confirm: true, token}
        -> 202; the swap runs in the background and its progress shows on
           /ballpark/status as run.apply.

The swap, in this order, so nothing is lost if it stops part way:
  1. back up every line it will remove: a CSV file on the job (fallback: a
     Daily Log with the same CSV). If neither can be saved, stop: nothing
     else happens.
  2. write the tool's lines for each chosen phase (one cost group per phase,
     the same way a fresh ballpark is written)
  3. delete the old lines, then any of their groups left empty
  4. Daily Log "[BALLPARK] Replaced phases ..." with what changed

Locks: a phase can't be replaced while any of its lines is on an approved
estimate, an invoice, a purchase order or bill, or has time logged.
The token covers the chosen phases and the ids of the lines to remove, so a
budget edited between the review and the confirm is refused.
"""

import csv
import hashlib
import io
import urllib.request
from datetime import datetime, timezone

import ballpark_compare as cmp

BACKUP_MARKER = "[BALLPARK-BACKUP]"
APPLIED_MARKER = "[BALLPARK] Replaced phases"
CSV_FIELDS = ["phase", "group", "name", "quantity", "unit_cost", "unit_price", "cost", "price",
              "cost_code", "cost_type", "description", "item_id"]
APPLY_NODES = {"quantity": {}, "unitCost": {}, "unitPrice": {}, "description": {},
               "costCode": {"id": {}, "number": {}, "name": {}}, "costType": {"id": {}, "name": {}}}


class ApplyError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ── The plan ────────────────────────────────────────────────────────────────

def _group_path(item):
    names, g = [], item.get("costGroup") or {}
    for _ in range(10):
        if not g:
            break
        names.append(g.get("name") or "")
        g = g.get("parentCostGroup")
    return " > ".join(reversed([n for n in names if n]))


def make_plan(run, items, phases):
    """What a swap of these phases would remove and add. Raises ApplyError
    for a phase the tool has no lines for or one that is locked."""
    tool = {p["number"]: p for p in ((run.get("result") or {}).get("budget") or {}).get("phases") or []}
    chosen = []
    for n in phases:
        n = str(n)
        if n not in chosen:
            chosen.append(n)
    if not chosen:
        raise ApplyError("Pick at least one phase to replace.")
    by_phase = {}
    for it in items:
        by_phase.setdefault(cmp.phase_of(it), []).append(it)
    out, problems = [], []
    for n in chosen:
        t = tool.get(n)
        if not t or not t.get("lines"):
            problems.append(f"{n}: the tool has no lines for this phase")
            continue
        old = by_phase.get(n) or []
        locked = next(((it, cmp.lock_reason(it)) for it in old if cmp.lock_reason(it)), None)
        if locked:
            problems.append(f"{t['name']}: {locked[0].get('name') or 'a line'} is {locked[1]}")
            continue
        out.append({
            "number": n, "name": t["name"],
            "remove": [{"id": it["id"], "name": it.get("name") or "", "group": _group_path(it),
                        "cost": round(float(it.get("cost") or 0), 2), "price": round(float(it.get("price") or 0), 2)}
                       for it in old],
            "add": [{"name": l["name"], "cost": l["cost"], "price": l["price"], "placeholder": bool(l.get("placeholder"))}
                    for l in t["lines"]],
            "remove_price": round(sum(float(it.get("price") or 0) for it in old), 2),
            "remove_cost": round(sum(float(it.get("cost") or 0) for it in old), 2),
            "add_price": round(float(t.get("price") or 0), 2),
            "add_cost": round(float(t.get("cost") or 0), 2),
        })
    if problems:
        raise ApplyError("These phases can't be replaced: " + "; ".join(problems), 409)
    before = round(sum(float(it.get("price") or 0) for it in items), 2)
    removed = sum(p["remove_price"] for p in out)
    added = sum(p["add_price"] for p in out)
    plan = {"phases": out, "budget_before": before, "budget_after": round(before - removed + added, 2),
            "remove_lines": sum(len(p["remove"]) for p in out), "add_lines": sum(len(p["add"]) for p in out)}
    plan["token"] = plan_token(run, plan)
    return plan


def plan_token(run, plan):
    ids = sorted(r["id"] for p in plan["phases"] for r in p["remove"])
    raw = "|".join([run.get("started_at") or "", ",".join(p["number"] for p in plan["phases"]), ",".join(ids)])
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


# ── The backup ──────────────────────────────────────────────────────────────

def backup_csv(items_by_id, plan):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
    w.writeheader()
    for p in plan["phases"]:
        for r in p["remove"]:
            it = items_by_id.get(r["id"]) or {}
            w.writerow({
                "phase": p["name"], "group": r["group"], "name": r["name"],
                "quantity": it.get("quantity"), "unit_cost": it.get("unitCost"), "unit_price": it.get("unitPrice"),
                "cost": r["cost"], "price": r["price"],
                "cost_code": " ".join(str(x) for x in ((it.get("costCode") or {}).get("number"),
                                                        (it.get("costCode") or {}).get("name")) if x),
                "cost_type": (it.get("costType") or {}).get("name") or "",
                "description": (it.get("description") or "").replace("\r", ""), "item_id": r["id"],
            })
    return buf.getvalue()


def backup_name(job, when=None):
    when = when or datetime.now(timezone.utc)
    return f"{job.get('number') or job.get('id')} - budget backup before ballpark replace {when:%Y-%m-%d %H%M}.csv"


def upload_job_file(jobtread_query, org_id, job_id, name, text, description=""):
    """Upload text as a file on the job: createUploadRequest, PUT to the signed
    URL with the headers JobTread returns, createFile. Returns the file id."""
    body = text.encode("utf-8")
    resp = jobtread_query({"createUploadRequest": {
        "$": {"organizationId": org_id, "type": "text/csv", "size": len(body)},
        "createdUploadRequest": {"id": {}, "url": {}, "method": {}, "headers": {}}}})
    up = ((resp or {}).get("createUploadRequest") or {}).get("createdUploadRequest") or {}
    if not up.get("id") or not up.get("url"):
        raise RuntimeError(f"createUploadRequest returned no upload URL: {resp}")
    headers = up.get("headers") or {}
    if isinstance(headers, list):
        headers = {h.get("name"): h.get("value") for h in headers if h.get("name")}
    req = urllib.request.Request(up["url"], data=body, method=up.get("method") or "PUT",
                                 headers={str(k): str(v) for k, v in headers.items()})
    with urllib.request.urlopen(req, timeout=60) as r:
        if r.status not in (200, 201, 204):
            raise RuntimeError(f"storage upload returned HTTP {r.status}")
    args = {"name": name, "targetType": "job", "targetId": job_id, "uploadRequestId": up["id"],
            "folder": "Budget backups"}
    if description:
        args["description"] = description
    resp = jobtread_query({"createFile": {"$": args, "createdFile": {"id": {}}}})
    return (((resp or {}).get("createFile") or {}).get("createdFile") or {}).get("id")


# ── The swap ────────────────────────────────────────────────────────────────

def empty_groups(items, removed_ids):
    """Group ids, deepest first, that hold only removed lines (counting the
    lines under their subgroups)."""
    keep, drop, depth = set(), set(), {}
    for it in items:
        chain, g = [], it.get("costGroup") or {}
        for _ in range(10):
            if not g or not g.get("id"):
                break
            chain.append(g["id"])
            g = g.get("parentCostGroup")
        for i, gid in enumerate(chain):
            depth[gid] = max(depth.get(gid, 0), len(chain) - i)
        (drop if it["id"] in removed_ids else keep).update(chain)
    return sorted(drop - keep, key=lambda gid: -depth.get(gid, 0))


def swap(jobtread_query, org_id, job, run, plan, items, write_budget, write_daily_log, step=print, log=print):
    """Back up, write the tool's phases, then delete the old lines. Returns a
    summary dict. Raises if the backup can't be saved (nothing changed then)."""
    by_id = {it["id"]: it for it in items}
    text = backup_csv(by_id, plan)
    name = backup_name(job)
    phases_text = ", ".join(p["name"] for p in plan["phases"])

    step("backing up the old lines")
    backup = None
    try:
        upload_job_file(jobtread_query, org_id, job["id"], name, text,
                        f"{BACKUP_MARKER} Lines removed when these phases were replaced with the ballpark "
                        f"tool's version: {phases_text}")
        backup = f"file '{name}'"
    except Exception as e:
        log(f"Ballpark apply: backup file failed ({e}); saving it as a Daily Log")
        try:
            write_daily_log(jobtread_query, job["id"], f"{BACKUP_MARKER} {name}\n"
                            f"Lines removed when these phases were replaced: {phases_text}\n\n{text}")
            backup = f"Daily Log '{BACKUP_MARKER} {name}'"
        except Exception as e2:
            raise ApplyError(f"Couldn't save a backup of the old lines, so nothing was changed ({e2}).", 502)

    step("writing the tool's lines")
    tool = {p["number"]: p for p in run["result"]["budget"]["phases"]}
    write_budget(jobtread_query, job["id"], {"phases": [tool[p["number"]] for p in plan["phases"]]},
                 {"confidence": run["result"].get("confidence")})

    step("removing the old lines")
    removed = {r["id"] for p in plan["phases"] for r in p["remove"]}
    for iid in removed:
        jobtread_query({"deleteCostItem": {"$": {"id": iid}}})
    groups = empty_groups(items, removed)
    for gid in groups:
        try:
            jobtread_query({"deleteCostGroup": {"$": {"id": gid}}})
        except Exception as e:      # a parent deleted with its child already, or a group JobTread keeps
            log(f"Ballpark apply: group {gid} not deleted ({e})")

    summary = {"phases": [p["name"] for p in plan["phases"]], "removed_lines": len(removed),
               "removed_price": round(sum(p["remove_price"] for p in plan["phases"]), 2),
               "added_lines": plan["add_lines"], "added_price": round(sum(p["add_price"] for p in plan["phases"]), 2),
               "budget_after": plan["budget_after"], "backup": backup}
    step("writing the summary")
    try:
        write_daily_log(jobtread_query, job["id"],
                        f"{APPLIED_MARKER} {phases_text} with the Preliminary Ballpark Tool's version. "
                        f"Removed {summary['removed_lines']} lines (${summary['removed_price']:,.2f} price), added "
                        f"{summary['added_lines']} lines (${summary['added_price']:,.2f} price). "
                        f"The old lines are in the backup {backup}.")
    except Exception as e:
        log(f"Ballpark apply: summary Daily Log failed ({e})")
    return summary
