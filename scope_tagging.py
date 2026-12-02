"""Scope Type / Scope Tags auto-tagging for new leads (Dec 2026).

Close-rate-by-scope project (Tyler's Nov 30 2026 sales-meeting ask). Every
JobTread job carries two custom fields:

- Scope Type (one pick, 20 options) - the main bucket for close-rate reports.
- Scope Tags (multi-select, 18 trade buckets) - every trade the job touches.

Closing / pre-listing repairs are their own Scope Type, with the trades as tags.

Who fills them in:
- Sales Lead Tool form: the person picks Scope Type. If they leave it blank,
  the tool posts to /auto-scope-tag and this module fills it in.
- Wufoo web forms: app.create_job() calls auto_tag_job() right after the job
  is created (Home Repair, GVL Today, Remodel, Pre-listing, Closing Repair).
- Closing-repair AI estimate: once the trade groups are written,
  tag_from_estimate() adds the trades it found to Scope Tags.

Rules that keep this safe:
- Never overwrites a value a person already set. Scope Type is only written
  when blank; tags are only ever ADDED to.
- Never raises. Every public function catches everything and logs, so a
  tagging problem can never lose a lead or break an estimate.
- One small Claude call per new lead (short text in, a few words out). If the
  call fails, a plain keyword match is used instead.
"""

import json
import re

SCOPE_TYPE_FIELD = "22Pj7bvPPp32"
SCOPE_TAGS_FIELD = "22Pj7bwAqrKk"

CLOSING_SCOPE = "Closing / Pre-listing Repairs"
MULTI_TRADE = "Multi-Trade Punch List"

# Must match the JobTread field options exactly (and lib/scope-types.ts in the
# Sales Lead Tool).
SCOPE_TAGS = [
    "Crawlspace & Moisture",
    "Floor Framing & Structural",
    "Water Damage / Leak Repair",
    "Exterior Wood Rot & Trim",
    "Siding",
    "Decks, Porches, Fences & Railings",
    "Windows & Doors",
    "Gutters & Drainage",
    "Painting & Staining",
    "Roofing",
    "Bathroom Remodel",
    "Kitchen Remodel",
    "Flooring",
    "Interior Carpentry & Finish",
    "Electrical / Plumbing / HVAC Service",
    "Concrete, Driveway & Masonry",
    "Sunroom, Addition & Porch Enclosure",
    "Whole-Home Renovation",
]
SCOPE_TYPES = SCOPE_TAGS + [MULTI_TRADE, CLOSING_SCOPE]

# Job types whose Scope Type is always the closing bucket.
CLOSING_JOB_TYPES = {"Closing Repair", "Pre-listing Repair", "PI Closing Repairs"}

MAX_TAGS = 4

# Keyword fallback (and the estimate-group matcher). Order matters only for
# ties. Patterns are matched case-insensitively against whole words.
KEYWORD_RULES = [
    ("Crawlspace & Moisture", r"crawl ?space|vapor barrier|dehumidifier|encapsulat|fungal|mold|moisture|sump"),
    ("Floor Framing & Structural", r"joist|girder|sister|shoring|structural|sag(ging)?|subfloor|framing|foundation|truss|load[- ]bearing|pier"),
    ("Water Damage / Leak Repair", r"leak(ing|s)?|water damage|flood(ed|ing)?|water stain"),
    ("Exterior Wood Rot & Trim", r"wood rot|rot(ted|ten|ting)?|fascia|soffit|exterior trim|eave|carpenter bee"),
    ("Siding", r"siding|hardie|vinyl siding|cladding"),
    ("Decks, Porches, Fences & Railings", r"deck|porch|fence|railing|handrail|stair rail|steps|stoop|pergola|lattice|ramp"),
    ("Windows & Doors", r"window|door|threshold|weatherstrip|glass|slider|shutter"),
    ("Gutters & Drainage", r"gutter|downspout|drainage|french drain|grading"),
    ("Painting & Staining", r"paint(ing)?|stain(ing)?|pressure wash|soft wash|power wash|seal(er|ant) the deck"),
    ("Roofing", r"roof|shingle|flashing|chimney cap|skylight|boot"),
    ("Bathroom Remodel", r"bath(room)? remodel|shower|tub|vanity|bathroom"),
    ("Kitchen Remodel", r"kitchen|cabinet|countertop|backsplash"),
    ("Flooring", r"floor(ing)?|lvp|hardwood|carpet|tile floor|laminate"),
    ("Interior Carpentry & Finish", r"drywall|sheetrock|trim|baseboard|crown|molding|closet|shelv|mantel|ceiling|interior door|attic (ladder|stair)"),
    ("Electrical / Plumbing / HVAC Service", r"electric(al)?|outlet|gfci|breaker|panel|wiring|plumb(ing|er)?|faucet|toilet|water heater|drain|pipe|hvac|duct|furnace|a/?c\b|condensate|smoke detector|gas line|spigot|hose bib"),
    ("Concrete, Driveway & Masonry", r"concrete|driveway|masonry|brick|mortar|stone|patio|walkway|retaining wall|slab|stucco"),
    ("Sunroom, Addition & Porch Enclosure", r"sunroom|addition|enclos(e|ure)|screen(ed)? porch|three[- ]season|bonus room|adu|garage conversion"),
    ("Whole-Home Renovation", r"whole[- ]home|whole house|full (gut|renovation|remodel)|gut (job|renovation)|entire house"),
]
_COMPILED = [(tag, re.compile(r"\b(?:%s)" % pat, re.IGNORECASE)) for tag, pat in KEYWORD_RULES]


def keyword_tags(text):
    """Tags whose keywords appear in text, most hits first (ties keep list order)."""
    if not text:
        return []
    hits = []
    for i, (tag, rx) in enumerate(_COMPILED):
        n = len(rx.findall(text))
        if n:
            hits.append((-n, i, tag))
    hits.sort()
    return [tag for _, _, tag in hits]


def _clean_tags(tags):
    out = []
    for t in tags or []:
        if t in SCOPE_TAGS and t not in out:
            out.append(t)
    return out


def build_prompt(job_type, text):
    return (
        "You classify home repair and remodeling leads for Owners Choice Construction.\n"
        f"Job type: {job_type or 'unknown'}\n"
        f"What the client asked for:\n{(text or '').strip()[:3000]}\n\n"
        "Pick ONE scope_type from this list (exact text):\n"
        + "\n".join(f"- {s}" for s in SCOPE_TYPES)
        + "\n\nRules: use \"" + CLOSING_SCOPE + "\" only for home-sale inspection repairs. "
        "Use \"" + MULTI_TRADE + "\" when it is a list of small repairs across 3 or more trades with no clear main one. "
        "If the request says too little to tell, use null.\n"
        "Then pick up to 4 tags (exact text, most important first) from the same list minus the last two, "
        "one for each trade the work clearly touches.\n"
        'Answer with JSON only: {"scope_type": "..." or null, "tags": ["..."]}'
    )


def parse_classification(raw):
    """(scope_type or None, tags) from Claude's reply; anything off-list is dropped."""
    if not raw:
        return None, []
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        return None, []
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None, []
    st = data.get("scope_type")
    st = st if st in SCOPE_TYPES else None
    return st, _clean_tags(data.get("tags"))[:MAX_TAGS]


def classify(job_type, text, ask_claude=None):
    """Return (scope_type or None, tags, source). ask_claude(prompt) -> str."""
    closing = job_type in CLOSING_JOB_TYPES
    scope_type, tags, source = None, [], "keywords"
    if ask_claude and (text or "").strip():
        try:
            scope_type, tags = parse_classification(ask_claude(build_prompt(job_type, text)))
            source = "claude"
        except Exception as e:
            print(f"  scope-tag: Claude call failed ({e}); using keywords")
            scope_type, tags, source = None, [], "keywords"
    if source == "keywords":
        tags = keyword_tags(text)[:MAX_TAGS]
        if not closing and tags:
            scope_type = tags[0]
    if closing:
        scope_type = CLOSING_SCOPE
    elif scope_type == CLOSING_SCOPE:
        # A Home Repair/Remodel lead isn't a closing repair even if it reads like one.
        scope_type = tags[0] if tags else None
    return scope_type, tags, source


def read_current(jobtread_query, job_id):
    """(scope_type or None, tags) currently on the job."""
    resp = jobtread_query({
        "job": {
            "$": {"id": job_id},
            "customFieldValues": {
                "$": {"where": [["customField", "id"], "in", [SCOPE_TYPE_FIELD, SCOPE_TAGS_FIELD]], "size": 25},
                "nodes": {"value": {}, "customField": {"id": {}}},
            },
        }
    })
    nodes = ((((resp or {}).get("job") or {}).get("customFieldValues") or {}).get("nodes")) or []
    scope_type, tags = None, []
    for n in nodes:
        fid = ((n.get("customField") or {}).get("id"))
        val = n.get("value")
        if not val:
            continue
        if fid == SCOPE_TYPE_FIELD:
            scope_type = val
        elif fid == SCOPE_TAGS_FIELD:
            # Multi-select comes back as one node per value; tolerate a list too.
            tags.extend(val if isinstance(val, list) else [val])
    return scope_type, tags


def write(jobtread_query, job_id, scope_type=None, tags=None):
    """Write Scope Type and/or the FULL Scope Tags list (pass existing + new)."""
    cfv = {}
    if scope_type:
        cfv[SCOPE_TYPE_FIELD] = scope_type
    if tags:
        cfv[SCOPE_TAGS_FIELD] = list(tags)
    if not cfv:
        return False
    try:
        jobtread_query({"updateJob": {"$": {"id": job_id, "customFieldValues": cfv}}})
        return True
    except Exception as e:
        if scope_type and tags:
            # Don't lose the Scope Type over a tag-format problem.
            print(f"  scope-tag: write with tags failed ({e}); retrying Scope Type alone")
            jobtread_query({"updateJob": {"$": {"id": job_id, "customFieldValues": {SCOPE_TYPE_FIELD: scope_type}}}})
            return True
        raise


def auto_tag_job(jobtread_query, job_id, job_type, text, ask_claude=None, source=""):
    """Fill in a new lead's Scope Type (if blank) and add Scope Tags. Never raises."""
    label = f" ({source})" if source else ""
    try:
        cur_type, cur_tags = read_current(jobtread_query, job_id)
        scope_type, tags, how = classify(job_type, text, ask_claude)
        new_type = scope_type if (scope_type and not cur_type) else None
        merged = list(cur_tags)
        for t in tags:
            if t not in merged:
                merged.append(t)
        new_tags = merged if merged != list(cur_tags) else None
        if not new_type and not new_tags:
            print(f"  scope-tag{label}: job {job_id} - nothing to add (current: {cur_type or '-'}; {how} found {scope_type or '-'})")
            return {"scope_type": cur_type, "tags": cur_tags, "written": False}
        write(jobtread_query, job_id, new_type, new_tags)
        print(f"  scope-tag{label}: job {job_id} -> {new_type or cur_type or '-'} | tags {merged} [{how}]")
        return {"scope_type": new_type or cur_type, "tags": merged, "written": True}
    except Exception as e:
        print(f"  scope-tag{label}: job {job_id} failed - {e}")
        return {"error": str(e)}


def estimate_group_tags(estimate):
    """Trade tags from a closing-repair estimate's cost groups (title + cost code;
    a group whose title says nothing falls back to its description)."""
    counts = {}
    order = []
    for g in (estimate or {}).get("cost_groups", []) or []:
        title = f"{g.get('title') or ''} {g.get('cost_code') or ''}"
        found = keyword_tags(title) or keyword_tags(g.get("description") or "")[:2]
        for t in found[:2]:
            if t in ("Bathroom Remodel", "Kitchen Remodel", "Whole-Home Renovation",
                     "Sunroom, Addition & Porch Enclosure"):
                continue  # small closing-repair items, not remodels
            if t not in counts:
                order.append(t)
            counts[t] = counts.get(t, 0) + 1
    first_seen = {t: i for i, t in enumerate(order)}
    return sorted(order, key=lambda t: (-counts[t], first_seen[t]))[:MAX_TAGS]


def tag_from_estimate(jobtread_query, job_id, estimate):
    """After a closing-repair AI estimate: Scope Type = closing bucket if blank,
    and add the estimate's trades to Scope Tags. Never raises."""
    try:
        tags = estimate_group_tags(estimate)
        cur_type, cur_tags = read_current(jobtread_query, job_id)
        merged = list(cur_tags) + [t for t in tags if t not in cur_tags]
        new_type = None if cur_type else CLOSING_SCOPE
        new_tags = merged if merged != list(cur_tags) else None
        if new_type or new_tags:
            write(jobtread_query, job_id, new_type, new_tags)
        print(f"  scope-tag (estimate): job {job_id} -> {new_type or cur_type} | tags {merged}")
    except Exception as e:
        print(f"  scope-tag (estimate): job {job_id} failed - {e}")


def handle_auto_scope_tag(body, jobtread_query, ask_claude=None):
    """POST /auto-scope-tag {"job_id", "job_type", "text"} from the Sales Lead
    Tool when the person left Scope Type blank. Runs in the request's
    background thread."""
    try:
        data = json.loads(body) if body else {}
    except Exception:
        data = {}
    job_id = (data.get("job_id") or "").strip()
    if not job_id:
        print("  /auto-scope-tag: no job_id - nothing to do")
        return
    auto_tag_job(jobtread_query, job_id, data.get("job_type") or "", data.get("text") or "",
                 ask_claude=ask_claude, source="sales tool")
