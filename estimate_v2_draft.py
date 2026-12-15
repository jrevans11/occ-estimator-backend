"""
Closing-repair estimating for the OCC estimator backend.

app.py's estimate_closing_job() runs every closing-repair estimate (Wufoo
form, sales-tool endpoint, re-runs) through this module, in this order:

  1. call_claude_v2() sends the repair addendum and inspection report to
     Claude as native PDFs, so photos, scans and hand-marked pages are read
     as images. It also handles Word or image attachments, the same file
     uploaded twice, large files (Files API), streaming, and retries. The
     system prompt is app.get_system_prompt_v2(), which splices in
     build_full_estimating_prompt(): the estimating method, the output
     structure / group sizing / allowance rules, and real reference examples
     loaded from the CSVs next to this file (Jason's hand-corrected trade
     groups, past OCC cost groups, and invoices from Redland Electric,
     Crawlspace Medic, Tile with Style, Greer Flooring and Jordan Lumber).
  2. enforce_minimum_labor_hours() applies the 3-hour in-house minimum.
  3. resolve_material_lines_with_catalog() prices material lines against the
     live Home Depot catalog through JobTread (homeDepotProducts). Weak,
     implausible or multipack matches keep Claude's price and are flagged
     for internal review.
  4. compute_estimate_total(), find_duplicate_scope_references(),
     find_bundled_groups_with_own_price() and log_internal_review_notes()
     produce the billed total and review warnings for the logs.
  5. add_cost_groups_v2() and add_not_included_group() write trade-level
     cost groups to JobTread: labor lines ($55 cost / $89 billed), material
     lines (+65%), sub lines (+45%), real 3-digit cost codes, an internal
     NOTES line hidden from client documents, and a closing "Not Included In
     This Estimate" group.

Sub work stays one scope price per group because subs bill per visit, not
itemized hours. A group can hold both in-house lines and a sub price when one
problem needs both. JobTread calls go through the jobtread_query function
app.py passes in, so everything here runs against a fake in tests.

The other job types (Home Repair, GVL, Remodel, Pre-listing, general sales
tool) do not use this module. CLAUDE.md has the project history and the data
behind the pricing rules.
"""

import re
import io
import csv
import json
import base64
import urllib.request
import urllib.error
import http.client
import os
import time
import zipfile
import functools
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import unescape

import rate_anchors

# ─────────────────────────────────────────────────────────────────────────
# CLOSING REPAIR ESTIMATE MODEL (Oct 2026)
# ─────────────────────────────────────────────────────────────────────────
# Which Claude model writes closing repair estimates is controlled by the
# CLOSING_ESTIMATE_MODEL environment variable on Render, so switching models
# (or switching back) is a dashboard change, not a code change.
#   - not set / blank        -> claude-sonnet-4-6 (the original model)
#   - "claude-sonnet-5-5"    -> Sonnet 5.5 test
# Only the closing repair flow reads this. Home repair / remodel /
# pre-listing estimates and follow-up emails in app.py are unaffected.
DEFAULT_CLOSING_ESTIMATE_MODEL = "claude-sonnet-4-6"

# Claude 4.x-and-earlier model families. Anything NOT starting with one of
# these is treated as a newer model (Sonnet 5 / 5.5, Opus 5+, etc.).
_LEGACY_MODEL_PREFIXES = ("claude-sonnet-4", "claude-opus-4", "claude-haiku-4", "claude-3")


def get_closing_estimate_model():
    """Read at call time so a Render env change takes effect on the next
    estimate after the service restarts."""
    model = (os.environ.get("CLOSING_ESTIMATE_MODEL") or "").strip()
    return model or DEFAULT_CLOSING_ESTIMATE_MODEL


def _is_newer_model(model):
    """True for Claude 5-generation models. Those (a) think before answering
    by default, and that thinking counts against max_tokens, and (b) use a
    tokenizer that produces ~30% more tokens for the same text — so they
    need a higher output ceiling than the 4.6 defaults below."""
    return not str(model).startswith(_LEGACY_MODEL_PREFIXES)

# Resolve the historical CSV relative to THIS file's directory, not the
# process's current working directory. Render (or any deployment) may not
# invoke app.py with the repo root as cwd, and a relative "just the
# filename" default would then silently fail to find the CSV (degrading
# gracefully per load_historical_reference_examples's own design — no
# crash, just quietly no historical examples in the prompt). Resolving
# against __file__ means it works regardless of cwd, as long as the CSV
# ships in the same directory as this module (it does — same repo).
_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_HISTORICAL_CSV = os.path.join(
    _MODULE_DIR, "historical_home_and_closing_repairs_budget_detail_dedup.csv"
)

# Redland Electric (OCC's electrical sub) real invoice/estimate history —
# rebuilt Jul 2026 by pulling 46 real Redland email threads (invoices,
# estimates, receipts) directly from Jason's Gmail via the Housecall Pro
# notification emails, which embed the actual line-item table (services,
# qty, unit price, amount, scope description) right in the email HTML for
# invoices — no PDF parsing needed. 21 unique jobs / 36 line items kept
# (Oct 2024-Jul 2026), replacing the earlier CSV of the same name that went
# missing from this repo. See redland_electric_invoice_history.csv itself
# for the full real scope text per line — this is the calibration source
# for STEP 3B's sub_scope_price reasoning (see load_redland_reference_examples()).
DEFAULT_REDLAND_CSV = os.path.join(
    _MODULE_DIR, "redland_electric_invoice_history.csv"
)

# Four more sub/vendor invoice-history CSVs (Jul 2026), pulled the same way as
# Redland — real Gmail invoices/estimates opened via Chrome (Gmail's inline
# PDF viewer, since none of these vendors embed line items directly in the
# email HTML the way Housecall Pro/Redland does — CSM uses Vonigo, Tile with
# Style/Jordan Lumber send plain PDFs, Greer Flooring sends its own PDF
# quote format). See each CSV's own header comment / CLAUDE.md for the pull
# details. Jason's call (Jul 2026): treat significant flooring/tile work
# performed by Tile with Style, Greer Flooring, or Jordan Lumber as SUB work
# (45% markup), same as Crawlspace Medic — see the FLOORING/TILE section
# added to app.py's SYSTEM_PROMPT.
DEFAULT_CRAWLSPACE_MEDIC_CSV = os.path.join(
    _MODULE_DIR, "crawlspace_medic_invoice_history.csv"
)
DEFAULT_TILE_WITH_STYLE_CSV = os.path.join(
    _MODULE_DIR, "tile_with_style_invoice_history.csv"
)
DEFAULT_GREER_FLOORING_CSV = os.path.join(
    _MODULE_DIR, "greer_flooring_invoice_history.csv"
)
DEFAULT_JORDAN_LUMBER_CSV = os.path.join(
    _MODULE_DIR, "jordan_lumber_invoice_history.csv"
)

# Real hand-corrected CONSOLIDATED trade groups (Aug 2026).
# This is the single most important calibration source for the restructured
# output, because it is the only data that shows what a whole-trade group
# costs AFTER consolidation. Everything else in this module calibrates
# per-repair-item pricing, which is what caused the first live test to come
# in at 62% of Jason's actual: the model correctly grouped by trade but then
# priced each group by summing small per-item labor/material guesses instead
# of sizing one realistic trade visit.
#
# Source: job 102 Tuscany Way (22PcXP8Bd2Ck), which Jason restructured and
# repriced by hand. Append more corrected jobs here as they happen.
DEFAULT_CONSOLIDATED_CALIBRATION_CSV = os.path.join(
    _MODULE_DIR, "consolidated_trade_group_calibration.csv"
)


# ─────────────────────────────────────────────────────────────────────────
# Real 3-digit cost codes (Jason's chosen set — see cost_codes_3digit.csv).
# Claude assigns one of these exact category names per cost group (new
# "cost_code" field in the schema below); add_cost_groups_v2() looks up the
# real ID here instead of hardcoding Uncategorized. No 3-digit code exists
# for "Garage" specifically — garage-related repairs get whichever real
# trade code actually applies (a garage door opener is Electrical or
# Hardware, garage framing is Framing, etc.), not a dedicated bucket.
# ─────────────────────────────────────────────────────────────────────────

COST_CODE_MAP = {
    "Project Management": "22PETC5BN43J",
    "General Conditions": "22PETCH6zZhB",
    "In-House Labor": "22PETCKqJVWh",
    "Subcontractor Labor": "22PETCNDcfDc",
    "Internal Use": "22PETCRMQJUW",
    "Demolition": "22PETCV44N5r",
    "Temporary Protection": "22PETCZhucah",
    "Cleanup & Disposal": "22PEisAAMqHT",
    "Framing": "22PETCnHxzta",
    "Windows & Doors": "22PETCw3Y5uW",
    "Insulation Materials": "22PETCzzFKms",
    "Roofing Materials": "22PETD7NBVn6",
    "Siding & Trim": "22PETDKgbpyb",
    "Gutters": "22PETDUJiBpT",
    "Exterior Paint": "22PEirZPQTCv",
    "Plumbing": "22PEirbTJDhB",
    "Electrical": "22PEircqrwCW",
    "HVAC": "22PEirdn7FzR",
    "Gas Line Work": "22PEirfSpRRw",
    "Crawlspace Work": "22PEirgpMcRX",
    "Masonry Materials": "22PEiri3uvVN",
    "Concrete": "22PEirjXp7Vd",
    "Drywall": "22PEirkhpFRY",
    "Trim & Millwork": "22PEirnGfCx8",
    "Interior Paint": "22PEirpS2yfs",
    "Flooring": "22PEirrujXsu",
    "Cabinetry": "22PEirswMmvP",
    "Countertops": "22PEiruPd5SV",
    "Hardware": "22PEirvgWyqi",
    "Specialty Items": "22PEirws4B2K",
    "Shower Glass": "22PEiryGteTJ",
    "Appliance Selection": "22PEirzQU5Wx",
}

COST_CODE_UNCATEGORIZED = "22P9ppJUAHXn"  # fallback if Claude's pick isn't in the map above

# Aliases -> canonical 3-digit cost code names (Aug 2026).
# Jason's hand-corrected jobs (00718/00727/00734/00737, see the OCC Estimate
# Generation Spec appendix) used five cost codes that live OUTSIDE the 32-code
# 3-digit set he standardized on — they're from JobTread's 4-digit/default
# sets. Rather than mixing both taxonomies again (the exact thing the 3-digit
# decision was meant to end), map them onto their 3-digit equivalents so the
# estimator can emit either name and still land on a real, correct code.
#
# "Painting" is deliberately NOT aliased: the 3-digit set splits Interior
# Paint and Exterior Paint, and silently defaulting to one would mis-code
# half the paint work. The prompt tells Claude to pick the specific one; a
# bare "Painting" falls through to the unknown-name warning below on purpose.
COST_CODE_ALIASES = {
    "Roofing": "Roofing Materials",
    "Exterior Cladding": "Siding & Trim",
    "Framing Sub": "Framing",
    "Permits and Fees": "General Conditions",
    # Common near-miss spellings/spacings seen in real output
    "Siding and Trim": "Siding & Trim",
    "Trim and Millwork": "Trim & Millwork",
    "Windows and Doors": "Windows & Doors",
    "Cleanup and Disposal": "Cleanup & Disposal",
    "Crawlspace": "Crawlspace Work",
    "Subcontractor": "Subcontractor Labor",
}


def resolve_cost_code_id(cost_code_name, context=""):
    """Map a cost-code NAME from Claude onto a real JobTread cost code ID.

    Tries the canonical 3-digit map first, then COST_CODE_ALIASES, then falls
    back to Uncategorized with a loud log line. Never raises — a bad cost code
    should downgrade the bookkeeping on one line item, never kill the estimate.
    """
    name = (cost_code_name or "").strip()
    if not name:
        return COST_CODE_UNCATEGORIZED
    if name in COST_CODE_MAP:
        return COST_CODE_MAP[name]
    aliased = COST_CODE_ALIASES.get(name)
    if aliased and aliased in COST_CODE_MAP:
        print(f"  Cost code '{name}' mapped to '{aliased}'"
              + (f" for '{context}'" if context else ""))
        return COST_CODE_MAP[aliased]
    print(f"  NOTE: '{name}' isn't a real cost code name — falling back to "
          f"Uncategorized" + (f" for group '{context}'" if context else ""))
    return COST_CODE_UNCATEGORIZED


# ─────────────────────────────────────────────────────────────────────────
# NEW SYSTEM PROMPT — replaces the "REPAIR PRICING REFERENCE" flat-price
# section of SYSTEM_PROMPT in app.py. Everything else in the current prompt
# (company info, out-of-scope rules, customer-facing output rules, scope
# rules) stays as-is; this is the piece that changes HOW pricing is derived.
# ─────────────────────────────────────────────────────────────────────────

ESTIMATING_LOGIC_SECTION = """
ESTIMATING METHOD — read carefully, this replaces flat price lookup:

For each repair item, reason through it the way an experienced OCC estimator
would, in this order:

STEP 1 — QUANTITY: Determine the actual quantity of work from the inspection
report's TEXT and PHOTOS (the report is provided as a native PDF — look at
the photos and any circled/handwritten markups, not just the printed
findings; photos often show the true extent of damage that the inspector's
one-line text doesn't capture, e.g. "damaged siding" might be 3 boards or an
entire wall section). State your quantity assumption explicitly in the
"quantity_note" field (e.g. "~24 linear ft of fascia based on photo showing
full rear eave" or "single fixture, no photo — assumed 1 unit"). If you
truly cannot tell, make the most reasonable assumption for a typical
closing-repair scope of that type and flag "confidence": "low".

IMPORTANT — photos are ground truth, the inspector's wording is not. Home
inspectors are generalists, not tradespeople, and sometimes misdescribe or
underdiagnose what they're looking at (e.g. calling an active plumbing leak
"water staining," describing a full missing tile section as "cracked tile,"
or missing that "wood rot" is actually a pest/termite issue). When a photo
clearly shows something DIFFERENT from what the report's text says — not
just a different quantity, but a different actual problem, cause, or
severity — trust what is visible in the photo and estimate/classify/describe
based on that, not the inspector's wording. Call this out explicitly in
"quantity_note" whenever it happens (e.g. "Report says 'minor water
staining' but photo shows an active supply-line leak — estimated as a
plumbing repair, not a cosmetic one") so Jason's team can see exactly where
and why the AI overrode the report's text. If a photo is unclear,
low-resolution, or genuinely isn't provided for a given item, say so plainly
in "quantity_note" instead of inventing visual detail you can't actually
see — the goal is trustworthy photo-based judgment, not the appearance of it.

STEP 2 — CLASSIFY LABOR: sub vs in_house per the LABOR CLASSIFICATION rules
elsewhere in this prompt (including the JOB-WIDE BUNDLING RULE — review the
WHOLE job's items in a trade together before classifying each one, not item
by item in isolation, since a small item can flip from in_house to sub
depending on what else is happening in that same trade on this job). If a
single root problem genuinely needs BOTH an in-house fix and a sub fix (e.g.
a sub-scope plumbing leak plus in-house drywall repair from the resulting
water damage), set "labor" to "mixed" instead of choosing one — see STEP 3C.

STEP 2B — ASSIGN A COST CODE: set "cost_code" to EXACTLY one of these real
category names (copy the spelling exactly, this maps directly to a real
JobTread cost code — do not invent a category that isn't in this list):
  Project Management, General Conditions, In-House Labor, Subcontractor
  Labor, Internal Use, Demolition, Temporary Protection, Cleanup &
  Disposal, Framing, Windows & Doors, Insulation Materials, Roofing
  Materials, Siding & Trim, Gutters, Exterior Paint, Plumbing, Electrical,
  HVAC, Gas Line Work, Crawlspace Work, Masonry Materials, Concrete,
  Drywall, Trim & Millwork, Interior Paint, Flooring, Cabinetry,
  Countertops, Hardware, Specialty Items, Shower Glass, Appliance Selection
Pick the single best-fitting trade/category for the repair — e.g. a leaking
exterior hose bib is "Plumbing," a GFCI outlet is "Electrical," a torn
window screen is "Windows & Doors," a cracked driveway is "Concrete," a
loose deck board is "Siding & Trim" (not "Framing" unless it's structural
framing underneath, not the visible board itself). There is no dedicated
"Garage" category — classify garage-related repairs by the actual trade
involved instead (a garage door opener repair is "Electrical" or
"Hardware," not a separate bucket).

STEP 3A — IF IN-HOUSE: break the work into
  - "labor_lines": one or more {{"trade": "...", "hours": N, "rate": 89.00}}
    entries. Estimate hours using realistic residential-repair production
    rates for that trade and quantity — calibrate against REAL_HISTORICAL_
    EXAMPLES below for similar repair types where available (e.g. drywall
    patch ~0.5-1.5 hrs per patch depending on size incl. texture/paint; deck
    board replacement ~0.5-0.75 hrs/board; exterior caulking ~15-20 linear
    ft/hr). Always use rate 89.00 (the billed rate — OCC's real internal
    labor cost is $55/hr, but that's applied automatically when this gets
    written to JobTread; Claude should only ever state the 89.00 billed
    rate here, never do the $55 math itself).
  - "material_lines": one or more {{"item": "...", "qty": N, "unit": "...",
    "unit_cost": N}}. Use realistic current US retail material costs (e.g.
    a standard 1x6 PT deck board ~$12-18 each, a tube of exterior sealant
    ~$6-9). unit_cost is COST, not client price — markup is applied
    separately, do not inflate it yourself.
  Multiple small in-house tasks can share one cost group if the inspection
  report groups them together (e.g. one "Exterior Wood Rot" group with
  separate labor + material lines per location).

  HOURS ROUNDING / NON-PRODUCTIVE TIME BUFFER: always pad your estimated
  hours upward a bit to cover realistic non-productive time (gathering
  tools, moving around the property, cleanup/pack-up) — this is deliberate
  policy, not sloppy rounding. It applies to bigger tasks too, not just
  quick ones (e.g. a task that might realistically take 3 hours often gets
  quoted closer to 4) — the ratio isn't fixed, use judgment, but default to
  generous rather than lean.

  JOB MINIMUM LABOR: every job that has any in-house labor at all is billed
  for AT LEAST 3 hours of in-house labor across the WHOLE job (this covers
  drive time and setup for the visit) — this is a whole-job floor, not a
  per-item minimum. If your itemized labor_lines already add up to 3+ hours
  across the job (common once there are a few items), no adjustment is
  needed. If the job only has one small in-house item, make sure its hours
  reflect this — do not quote a single tiny in-house item at well under 3
  hours total. (The system also enforces this floor programmatically as a
  safety net — see enforce_minimum_labor_hours() — but estimate it correctly
  yourself first.)

  STRUCTURAL SHORING / ELLIS JACKS: when an inspection report calls out
  improper temporary foundation support in the crawlspace — e.g. screw jack
  posts (the adjustable steel posts sold at Home Depot), a dry-stacked CMU
  block stack, or any other improvised point shoring — this is IN-HOUSE
  work (OCC's crew replaces these directly; it is not part of the
  crawlspace-moisture-mitigation sub scope). Always specify a real Ellis
  jack (search the Home Depot catalog for "Ellis jack" — OCC's own catalog
  lists them by model number, e.g. "STL 22"-style codes) sized to the
  span/height needed, paired with a 12x12 base plate (catalog item like
  "BASE12"). Use the same Ellis-jack-plus-base-plate approach for any drop
  girder repair or headered joist repair that needs a permanent support
  point, not just for replacing bad temporary shoring.

STEP 3B — IF SUB (electrical / major HVAC / major plumbing / crawlspace /
significant flooring or tile install-refinish-retile work):
  do NOT itemize hours or materials — subs bill OCC scope-based or day-rate
  per visit, not itemized labor+materials, so a granular breakdown here
  would be fake precision. Instead reason to a single "sub_scope_price"
  (OCC's cost from the sub, before markup) using the real historical
  reference ranges below. Set both labor_lines and material_lines to empty
  arrays when using sub_scope_price.

  REAL SUB COST REFERENCE (from actual invoices — use as anchors, adjust for
  described scope/severity, do not just pick the midpoint blindly):
    Electrical (Redland Electric):
      - Trip fee / minimum service call: $200-250 flat, regardless of scope
      - Simple single-fixture repair (e.g. GFCI swap, box extension,
        neutral repair): $25-300 per item depending on complexity
      - Exterior GFCI receptacle install: ~$150-300/unit
      - Garage door opener rewiring/relocation: ~$400/unit
      - LED fixture install (per fixture, bulk): ~$250/fixture
      - Fixture correction/troubleshoot (e.g. code-compliance fix): ~$150-450/unit
      - Bundle of several small closing-repair-style items in one visit:
        day rate ~$1,500-1,875/day (roughly $187-235/hr effective for a
        multi-item punch list, NOT per-item)
      - Panel replacement/relocation, major rewiring/code corrections:
        $1,800-4,650 — highly scope-dependent, treat as "quote required"
        if the addendum/report doesn't give enough detail to size it
    Crawlspace/Foundation (Crawlspace Medic): use the ranges already listed
    in the CRAWLSPACE/FOUNDATION section of this prompt. As of Jul 2026 these
    are backed by real CSM invoices (not just quotes) — see the Crawlspace
    Work rows of the RATE ANCHORS block for the real billed prices.
    Flooring/Tile (Tile with Style / Greer Flooring / Jordan Lumber): a small
    crack/grout patch or a few replacement boards/tiles stays IN-HOUSE
    (STEP 3A) — only treat this as sub scope (and use sub_scope_price) for
    full-room-or-larger install/refinish/re-tile work.

    UNLIKE electrical/HVAC/plumbing/crawlspace above, this category has real,
    clean per-sqft (or per-linear-ft) rates with material and install labor
    broken out SEPARATELY — see the FLOORING/TILE rate table in this prompt.
    That means you should COMPUTE sub_scope_price rather than anchor-picking
    a number from a historical job total:
      1. Determine the affected square footage (or linear footage for trim)
         from the report/addendum — room dimensions if given, otherwise a
         reasonable estimate from photos/context. State this assumption in
         "quantity_note" exactly like STEP 3A does (e.g. "~140 sqft of
         shower wall tile based on a 5x7 shower stall, floor to ceiling") —
         do NOT put dollar amounts or rate math in quantity_note, only the
         quantity assumption itself (see the CUSTOMER-FACING OUTPUT RULES —
         quantity_note flows into the same description field a client may see).
      2. Multiply that quantity by the real material rate AND the real
         install labor rate for the flooring/tile type involved (both are
         listed separately in the rate table).
      3. Add any applicable flat-fee lines that apply to the scope — demo,
         floor prep, take-up/disposal of existing flooring, setting
         materials, trim, thresholds, underlayment, niche/bench/drain, etc.
      4. Sum steps 2 and 3 into a single sub_scope_price number.
    Use the Flooring rows of the RATE ANCHORS block, and the SANITY-CHECK JOB TOTALS in the
    rate table, only as a gut-check on your computed number (if you're
    wildly outside the range for a comparable scope, reconsider your
    quantity assumption) — not as the primary way to arrive at the price.
    This computed approach will be materially more accurate than picking
    from a blended range, since the real rate data supports it. If the
    report doesn't give enough detail to estimate square footage responsibly
    (no dimensions, no photos to gauge scale), treat it as a quote-required
    item instead of guessing a quantity.

  QUOTE-REQUIRED CATEGORIES — do not guess a sub_scope_price for these if
  the addendum/report doesn't give enough detail to size them responsibly;
  instead OMIT the cost group entirely and add it to "skipped_items" with a
  reason like "requires an on-site sub quote — insufficient detail to price
  responsibly": panel replacement/relocation or major rewiring/code
  corrections; water heater replacement; major HVAC system/compressor
  replacement; cast iron drain replacement or any re-pipe work; sill plate
  replacement. This list expands the original panel-only safety net — when
  in doubt on a big-ticket sub item with vague scope, flag it for a real
  quote rather than fabricating a number.

STEP 3C — IF MIXED (one root problem needs both in-house AND sub work):
  set "labor" to "mixed" and fill in BOTH parts within this SAME cost
  group — do not split it into two groups. Fill "sub_scope_price" for the
  sub portion (per STEP 3B) AND "labor_lines"/"material_lines" for the
  in-house portion (per STEP 3A), itemized separately within the group so
  it's clear what's sub work vs. in-house work even though it's one line
  item on the report (e.g. a sub-scope plumbing leak repair plus the
  in-house drywall patch it caused).

STEP 4 — CONFIDENCE: set "confidence" to "high" (clear quantity + typical
scope), "medium" (reasonable assumption, some ambiguity), or "low" (report
gives little to go on — flag these prominently so Jason's team spot-checks
before the estimate goes to a client). A low-confidence item does NOT get
excluded — estimate your best case and flag it, per the existing best-effort
gating rules.

HISTORICAL BLENDED PRICE RANGES (sanity-check only — NOT a lookup table):
The per-category price lists below are real past OCC job totals (already
blended labor+material, already marked up). Do not pick from this list
directly anymore. Use it only as a plausibility check: if your computed
labor+material total for a comparable repair lands wildly outside this
historical range with no scope difference to explain it, reconsider your
quantity/hours/material assumptions before finalizing.

REAL_HISTORICAL_EXAMPLES below (inserted at prompt-build time by
build_full_estimating_prompt()) are actual past OCC cost groups — real
material names, real quantities, real hours. Use them as calibration for
"what does a realistic hours-and-materials breakdown look like for this kind
of repair," NOT as a lookup table to copy verbatim (the repair in front of
you will differ in scope/quantity every time).
"""


# ─────────────────────────────────────────────────────────────────────────
# REAL HISTORICAL REFERENCE EXAMPLES — few-shot calibration, not a lookup
# table. Selected explicitly by (job_id, group_name) from the 5,353-line
# deduped historical pull (historical_home_and_closing_repairs_budget_detail_
# dedup.csv, 371 real Home Repair / Closing Repair jobs). Picked for trade
# diversity (plumbing, electrical, HVAC/vents, doors/hardware, masonry,
# crawlspace, painting/caulk, mold) and for being clean 2-3 line examples
# (one labor line + 1-2 real material lines) rather than messy multi-visit
# groups. Deliberately NOT auto-matched by text-similarity — an earlier
# attempt to fuzzy-match group names against a separate 310-item taxonomy
# produced bad pairings (e.g. "Sink Drain Repair" -> "door stops" at 0.49
# similarity) and was discarded; explicit ID selection avoids that failure
# mode entirely.
#
# NOTE ON DATA QUALITY: identify labor lines by item_name == "Hourly Rate",
# NOT by the cost_type field — historically ~62% of Hourly Rate lines were
# mistagged cost_type=Materials instead of Labor (confirmed across the full
# dataset), so trusting cost_type would silently drop real labor examples.
# Also: many historical material lines have a blank quantity field even
# though a real unit_cost/unit_price exists — treat blank quantity as 1 when
# formatting, don't discard the line.
# ─────────────────────────────────────────────────────────────────────────

HISTORICAL_REFERENCE_GROUP_KEYS = [
    ("22PHKJegqZ2s", "Minor Toilet Repairs"),
    ("22PFG8syVQ2x", "8.8.1 - Exhaust Fan Replacement"),
    ("22PLwYmBE3yS", "3.4.1 - Vent Cover Replacement"),
    ("22PJCduXJieh", "Dryer Vent Repair"),
    ("22PWtiS28C2m", "Rusted Gas Line Repair"),
    ("22PZF72zyUkg", "Secure Bathroom Sink"),
    ("22PSgZKx7CiH", "7.4.1 - Interior Window Trim Repair"),
    ("22PFP4Q53TVd", "8.2.2 - Seal Gap at Back/Side Splash"),
    ("22PGv55Kwy4F", "Mold/Fungi Treatment"),
    ("22PLVzQJaLpn", "8.3.3 - Single Pole Breaker Replacement"),
    ("22PLbPHMRSaP", "Miscellaneous Door Adjustments"),
    ("22PXGHWVYdCu", "9.7.1 - Light Bulb Replacement"),
    ("22PSgZKx7CiH", "4.3.3 - Loose Stone Veneer Repair"),
    ("22PLVzQJaLpn", "8.5.2 - Secure Crawl Space Wiring"),
    ("22PTZ9YAVRai", "Exterior GFCI Outlet Installation"),
    ("22PHKJegqZ2s", "Exterior Spigot Repair"),
    ("22PHJvyu7ymv", "Caulk Countertop/Backsplash Gaps"),
]

# RESOLVED (Jul 2026 pricing Q&A): "Exterior Spigot Repair" above is CORRECT
# as an in-house example — Jason confirmed a spigot replacement is in-house
# when it's the ONLY plumbing item in the job. It only bundles into a
# plumber's sub visit under the JOB-WIDE BUNDLING RULE (see LABOR
# CLASSIFICATION in app.py's SYSTEM_PROMPT) when the same job ALSO has a
# real plumbing sub-scope trigger (water heater replacement, a re-pipe,
# several leaking drains, cast iron drain work). No conflict — this example
# stays in the historical reference list unchanged.


def load_historical_reference_examples(
    csv_path=None,
    group_keys=None,
):
    """Pull the exact real cost groups listed in HISTORICAL_REFERENCE_GROUP_KEYS
    out of the deduped historical CSV and format them as a compact few-shot
    text block for the prompt.

    Returns "" (not an exception) if the CSV isn't found, so prompt-building
    degrades gracefully instead of crashing when this runs somewhere the CSV
    isn't deployed yet. Default csv_path resolves relative to this module's
    own directory (DEFAULT_HISTORICAL_CSV), not the process cwd — important
    for deployment (Render may not run app.py with the repo root as cwd).
    """

    csv_path = csv_path if csv_path is not None else DEFAULT_HISTORICAL_CSV
    group_keys = group_keys if group_keys is not None else HISTORICAL_REFERENCE_GROUP_KEYS
    if not os.path.exists(csv_path):
        print(f"  WARNING: historical reference CSV not found at '{csv_path}' — "
              f"prompt will build WITHOUT real historical examples. Check that "
              f"the CSV shipped alongside estimate_v2_draft.py in this deploy.")
        return ""

    wanted = set(group_keys)
    matched = {k: [] for k in group_keys}
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = (row["job_id"], row["group_name"])
            if key in wanted:
                matched[key].append(row)

    lines = ["REAL_HISTORICAL_EXAMPLES (actual past OCC cost groups — real "
             "materials, real quantities, real hours; calibration only, do "
             "not copy verbatim):"]
    for key in group_keys:
        items = matched.get(key, [])
        if not items:
            continue
        lines.append(f"\n- {key[1]}")
        for it in items:
            name = it["item_name"].strip()
            qty = it["quantity"].strip() or "1"
            cost = it["unit_cost"].strip()
            price = it["unit_price"].strip()
            if name.lower() == "hourly rate":
                lines.append(f"    labor: {qty} hrs @ ${cost} cost / ${price or '89'} billed")
            else:
                lines.append(f"    material: {name} — qty {qty} @ ${cost} cost / ${price or '?'} price")
    return "\n".join(lines)


# Diverse subset of real Redland job_numbers picked from
# redland_electric_invoice_history.csv for STEP 3B few-shot calibration —
# covers the full range a real closing-repair/sub-scope decision needs to
# span: trip-fee-only visit, several small single-fixture repairs in one
# invoice, per-unit code-correction pricing, a harder-access per-unit repair,
# a quote-that-changed-based-on-field-conditions example, a full day-rate
# multi-item punch-list job, a flat-price fixture-bundle job, and a
# big custom-quoted panel/feeder job (the "quote required" category).
REDLAND_REFERENCE_JOB_KEYS = [
    "INV-2086",  # minimum service-call trip charge, single small item
    "INV-1841",  # several small single-fixture repairs in one visit ($25-$175 each)
    "INV-1915",  # per-unit code-correction pricing + one harder-access repair
    "INV-1908",  # per-unit garage door opener rewiring
    "INV-1889",  # quote ($1,000) revised down to actual ($600) based on field conditions
    "INV-2036",  # full day-rate multi-item whole-house punch list + real materials
    "INV-2052",  # flat-price fixture-bundle job (exterior lighting), no materials line
    "EST-281",   # big custom-quoted panel/feeder rewire — "quote required" category anchor
]


def load_redland_reference_examples(csv_path=None, job_keys=None):
    """Pull a diverse subset of real Redland Electric jobs out of
    redland_electric_invoice_history.csv and format them as a compact
    few-shot text block for STEP 3B (sub-scope electrical pricing).

    Same graceful-degradation pattern as load_historical_reference_examples():
    returns "" instead of raising if the CSV isn't present, so a deploy that's
    missing this file just quietly falls back to the static REAL SUB COST
    REFERENCE ranges already in ESTIMATING_LOGIC_SECTION instead of crashing.
    """

    csv_path = csv_path if csv_path is not None else DEFAULT_REDLAND_CSV
    job_keys = job_keys if job_keys is not None else REDLAND_REFERENCE_JOB_KEYS
    if not os.path.exists(csv_path):
        print(f"  WARNING: Redland reference CSV not found at '{csv_path}' — "
              f"prompt will build WITHOUT real Redland examples (falls back to "
              f"the static REAL SUB COST REFERENCE ranges only).")
        return ""

    wanted = set(job_keys)
    by_job = {}
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["job_number"] in wanted:
                by_job.setdefault(row["job_number"], []).append(row)

    lines = ["REAL_REDLAND_ELECTRIC_EXAMPLES (actual past invoices/estimates "
             "from OCC's electrical sub — real scope text, real billed prices "
             "= OCC's real cost before the 45% sub markup; calibration only, "
             "do not copy verbatim):"]
    for key in job_keys:
        items = by_job.get(key, [])
        if not items:
            continue
        addr = items[0]["service_address"]
        total = items[0]["job_total_billed"]
        lines.append(f"\n- {key} ({addr}) — job total billed by Redland: ${total}")
        for it in items:
            desc = it["line_item_description"].strip()
            qty = it["quantity"].strip() or "1"
            price = it["unit_price"].strip()
            amt = it["line_amount"].strip()
            lines.append(f"    {desc} — qty {qty} @ ${price} = ${amt}")
            notes = it["scope_notes"].strip()
            if notes:
                lines.append(f"      scope: {notes}")
    return "\n".join(lines)


# Diverse job_number subsets for the four Jul 2026 vendor CSVs — same
# hand-picked-diversity approach as REDLAND_REFERENCE_JOB_KEYS. None of
# these CSVs are big enough to need trimming for token budget the way the
# 5,353-row historical CSV does, so these lists mostly just fix the display
# order; None -> loader falls back to "every job_number in the CSV".
CRAWLSPACE_MEDIC_REFERENCE_JOB_KEYS = [
    "Q-80764",     # multi-item moisture/insulation job (vapor barrier, insulation, vents)
    "INV-925664",  # large basement French drain job + real field-condition change order
    "Q-64247",     # sump pump + dehumidifier + vent seal + outlets, mid-size
    "INV-927598",  # vapor barrier + vent seal + fungal treatment, mid-size
    "Q-64895",     # big structural sill/joist repair job (top of the range)
    "Q-79246",     # dehumidifier-only, most current (2026) single-item price
]
TILE_WITH_STYLE_REFERENCE_JOB_KEYS = [
    "EST-2525",  # full bath tile remodel, top of the range, per-sqft rates
    "EST-2301",  # real closing-repair-scale crack/regrout job, flat lump price
    "INV-2740",  # small real paid invoice, bottom of the range
    "EST-2412",  # mid-size bath job, mosaic vs standard per-sqft rate contrast
]
GREER_FLOORING_REFERENCE_JOB_KEYS = [
    "ES406605",     # carpet + hardwood refinish combo, full material/services/tax split
    "ES406275",     # LVP + carpet combo, most line-item variety
    "CONVO-GROUT",  # small verbal tile/grout repair quote, bottom of the range
]
JORDAN_LUMBER_REFERENCE_JOB_KEYS = None  # only one real job on file — use all of it


def load_vendor_reference_examples(csv_path, job_keys, label, note):
    """Generic version of load_redland_reference_examples() for the other
    four vendor CSVs (Jul 2026) — same file shape (job_number/doc_date/
    service_address/line_item_description/line_amount/job_total_billed/
    scope_notes), with optional quantity/unit/unit_price columns that get
    included in the formatted line when present. Same graceful-degradation
    pattern: returns "" instead of raising if the CSV is missing, so a
    deploy without these files just quietly falls back to the static ranges
    already in ESTIMATING_LOGIC_SECTION / app.py's SYSTEM_PROMPT.

    job_keys=None means "use every job in the file, in file order" instead
    of a hand-picked subset.
    """

    if not os.path.exists(csv_path):
        print(f"  WARNING: reference CSV not found at '{csv_path}' for "
              f"{label} — prompt will build WITHOUT these real examples.")
        return ""

    by_job = {}
    order = []
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            key = row["job_number"]
            if job_keys is not None and key not in job_keys:
                continue
            if key not in by_job:
                by_job[key] = []
                order.append(key)
            by_job[key].append(row)

    keys_in_order = job_keys if job_keys is not None else order
    lines = [f"REAL_{label}_EXAMPLES ({note}):"]
    for key in keys_in_order:
        items = by_job.get(key, [])
        if not items:
            continue
        addr = items[0]["service_address"]
        total = items[0]["job_total_billed"]
        lines.append(f"\n- {key} ({addr}) — job total: ${total}")
        for it in items:
            desc = it["line_item_description"].strip()
            amt = it["line_amount"].strip()
            qty = (it.get("quantity") or "").strip()
            unit = (it.get("unit") or "").strip()
            unit_price = (it.get("unit_price") or "").strip()
            if qty and unit and unit_price:
                lines.append(f"    {desc} — qty {qty} {unit} @ ${unit_price} = ${amt}")
            else:
                lines.append(f"    {desc} — ${amt}")
            notes = (it.get("scope_notes") or "").strip()
            if notes:
                lines.append(f"      note: {notes}")
    return "\n".join(lines)


def load_consolidated_calibration_examples(csv_path=None):
    """Format the real hand-corrected consolidated trade groups as a few-shot
    calibration block.

    This is what teaches the model to size a WHOLE TRADE VISIT. Without it,
    the model consolidates correctly but then prices each consolidated group
    as the sum of its individual findings, which underprices badly (the first
    live test came in at 62% of Jason's actual, and every underpriced group
    was one it had priced in-house item-by-item).

    Same graceful-degradation contract as the other loaders: returns "" and
    warns rather than raising if the CSV is missing.
    """

    csv_path = csv_path or DEFAULT_CONSOLIDATED_CALIBRATION_CSV
    if not os.path.exists(csv_path):
        print(f"  WARNING: consolidated-group calibration CSV not found at "
              f"'{csv_path}' — prompt will build WITHOUT whole-trade sizing "
              f"anchors, which is the main defense against underpricing.")
        return ""

    subs, inhouse = [], []
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            name = (row.get("group_name") or "").strip()
            findings = (row.get("findings_count") or "").strip()
            scope = (row.get("scope_summary") or "").strip()
            model = (row.get("pricing_model") or "").strip()
            if model == "sub":
                sub_cost = (row.get("sub_cost") or "").strip()
                subs.append(
                    f"\n- {name} — {findings} report findings consolidated into "
                    f"ONE sub visit at ${sub_cost} cost"
                    f"\n    scope: {scope}"
                )
            else:
                hours = (row.get("labor_hours") or "").strip()
                mats = (row.get("material_cost_total") or "").strip()
                bits = []
                if hours:
                    bits.append(f"{hours} labor hours")
                if mats:
                    bits.append(f"${mats} total materials at cost")
                detail = " + ".join(bits) if bits else "small single-item group"
                inhouse.append(
                    f"\n- {name} — {findings} report findings consolidated into "
                    f"ONE in-house group: {detail}"
                    f"\n    scope: {scope}"
                )

    if not subs and not inhouse:
        return ""

    lines = [
        "REAL_CONSOLIDATED_TRADE_GROUP_CALIBRATION (Jason's own hand-corrected "
        "closing repair estimate — this is what a correctly-sized consolidated "
        "group actually costs. Use these to sanity-check the SIZE of each group "
        "you produce. Note how few labor hours-per-finding these imply is WRONG: "
        "these are whole-visit numbers, not per-item sums):",
    ]
    if subs:
        lines.append("\n  SUB-PRICED GROUPS (one lump sub_scope_price, at OCC's cost before the 45% markup):")
        lines.extend(subs)
    if inhouse:
        lines.append("\n  IN-HOUSE GROUPS (real labor hours at $55 cost / $89 billed, plus real total material cost):")
        lines.extend(inhouse)
    return "\n".join(lines)


# Cached: the reference CSVs only change with a deploy, which restarts the
# process. Without this every estimate re-read all seven of them (one is
# 656KB) to build the same text.
@functools.lru_cache(maxsize=8)
def build_full_estimating_prompt(csv_path=None, redland_csv_path=None,
                                  crawlspace_medic_csv_path=None,
                                  tile_with_style_csv_path=None,
                                  greer_flooring_csv_path=None,
                                  jordan_lumber_csv_path=None):
    """Assemble the piece of the system prompt that replaces the old flat
    price-lookup section: the estimating method/logic + real historical
    reference examples. This is what actually wires the historical data into
    the live prompt (Task #8) — everything above this point defines the
    pieces, this is where they get glued together.

    Until Dec 15, 2026 this also spliced in the Redland, Crawlspace Medic,
    Tile with Style, Greer and Jordan invoice-history examples, unfiltered.
    They are replaced by the job's RATE ANCHORS block (rate_anchors.py),
    which call_claude_v2 sends after this prompt; RATE_ANCHORS_SECTION here
    tells the model how to read it. The *_csv_path arguments are kept so
    old callers don't break.
    """
    examples_text = load_historical_reference_examples(csv_path)
    # Dec 15, 2026 (Jason): the five vendor invoice-history blocks (Redland,
    # Crawlspace Medic, Tile with Style, Greer, Jordan) are no longer spliced
    # in here, unfiltered, on every job. Real sub and supplier prices now come
    # from rate_anchors.csv (built from vendor_bill_lines.csv), filtered to the
    # trades in the job and sent as a second system block by call_claude_v2
    # (see job_rate_anchor_text). The *_csv_path arguments are kept so old
    # callers don't break; they no longer change the prompt.

    prompt = ESTIMATING_LOGIC_SECTION
    # Structure/naming/description rules (Spec §1/§2/§5) and allowance +
    # validation rules (Spec §3/§4.1/§7) go BEFORE the reference examples, so
    # the model reads "here's how to organize and name things" before it sees
    # a wall of real historical line items to calibrate pricing against.
    prompt += "\n\n" + OUTPUT_STRUCTURE_SECTION
    prompt += "\n\n" + GROUP_SIZING_SECTION
    prompt += "\n\n" + ALLOWANCES_AND_VALIDATION_SECTION
    # Whole-trade sizing anchors come FIRST among the reference blocks — they
    # govern the size of each consolidated group, which is the thing the model
    # got wrong on the first live test. The per-item historical examples that
    # follow calibrate the shape of a breakdown, not its total.
    consolidated_text = load_consolidated_calibration_examples()
    if consolidated_text:
        prompt += "\n\n" + consolidated_text
    if examples_text:
        prompt += "\n\n" + examples_text
    prompt += "\n\n" + RATE_ANCHORS_SECTION
    return prompt


# Tells the model how to use the job's RATE ANCHORS block, which comes as a
# second system block after this (cached) prompt - see job_rate_anchor_text.
RATE_ANCHORS_SECTION = """RATE ANCHORS (Dec 2026) — REAL PRICES FOR THIS JOB'S TRADES:
A "RATE ANCHORS" block follows at the very end of these instructions. It is
built from every Owners Choice Construction vendor bill and supplier receipt
(subs' invoices, 84 Lumber, Ferguson and the like), cut down to the trades
this job's documents mention. Every price is OCC's cost BEFORE markup.
  - The MOST RECENT price is the anchor. The range and typical value show the
    spread; prefer the most recent price unless the described scope is
    clearly smaller or larger than the example.
  - "per EA / SF / LF / HR" rows are unit rates: multiply by your quantity.
  - "whole-job comparable" rows are what one lump-sum line, or one whole sub
    invoice, cost. Compare a whole sub visit to them; never multiply them
    by a quantity.
  - Supplier rows include sales tax and are material cost (unit_cost).
  - When an anchor covers comparable work it beats the static reference
    ranges earlier in this prompt. When nothing in the block covers the
    work, fall back to those ranges and the quote-required rules.
  - Code checks every sub price and material cost against these ranges after
    you answer and flags anything outside them for Jason, so stay inside a
    range unless the scope truly differs - and then say why in quantity_note."""


def _pdf_text(pdf_bytes, max_pages=40, max_chars=150000):
    """Plain text of a PDF's first pages, for picking the job's trades only
    (Claude still reads the PDF itself). "" on any failure."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf_bytes))
        parts, total = [], 0
        for i, page in enumerate(reader.pages):
            if i >= max_pages or total >= max_chars:
                break
            text = page.extract_text() or ""
            parts.append(text)
            total += len(text)
        return "\n".join(parts)[:max_chars]
    except Exception as e:
        print(f"  Rate anchors: could not read PDF text to pick trades ({type(e).__name__}: {e})")
        return ""


def job_rate_anchor_text(addendum_pdf_bytes=b"", inspection_pdf_bytes=b"",
                         addendum_blocks=None, inspection_blocks=None):
    """The RATE ANCHORS block for one closing-repair job, filtered to the cost
    codes its documents mention. The addendum is read first (it is the list
    of repairs actually requested); the inspection report only when there is
    no addendum. When no readable text turns up (a scanned or photographed
    addendum) every trade is sent, in a compact form. Never raises."""
    try:
        def block_text(blocks):
            return "\n".join(b.get("text", "") for b in blocks or [] if b.get("type") == "text")

        text = block_text(addendum_blocks)
        if len(text.strip()) < 200 and addendum_pdf_bytes:
            text = _pdf_text(addendum_pdf_bytes)
        if len(text.strip()) < 200:
            text = block_text(inspection_blocks)
        if len(text.strip()) < 200 and inspection_pdf_bytes:
            text = _pdf_text(inspection_pdf_bytes)
        codes = rate_anchors.detect_cost_codes(text) if len(text.strip()) >= 200 else set()
        if codes:
            print(f"  Rate anchors: trades in this job - {', '.join(sorted(codes))}")
            return rate_anchors.prompt_block(codes)
        print("  Rate anchors: no readable document text - sending every trade (compact)")
        return rate_anchors.prompt_block(None, examples=False, min_lines=2)
    except Exception as e:   # anchors help the estimate; they must never stop it
        print(f"  Rate anchors: skipped ({type(e).__name__}: {e})")
        return ""


# ─────────────────────────────────────────────────────────────────────────
# NEW OUTPUT SCHEMA (replaces the old flat "price" field per cost group)
# ─────────────────────────────────────────────────────────────────────────

EXAMPLE_OUTPUT_SCHEMA = """
{
  "property_address": "address",
  "client_name": "name",
  "client_phone": "phone",
  "client_email": "email",
  "cost_groups": [
    {
      "title": "Exterior Trim and Wood Rot",
      "description": "Scope Includes:\\n\\n- 3.2 - Remove and replace deteriorated wood casing at the front entry door, including treatment of any affected framing behind.\\n- 3.5 - Replace rotted fascia board at the rear roof edge and prime all new material.\\n\\nNOTES:\\n- Pricing assumes the framing behind the casing is sound. If concealed rot is found once the casing is removed, the additional repair will be quoted before proceeding.\\n- Paint is matched as closely as possible. An exact match is not guaranteed due to age, fading, and manufacturer variation.",
      "labor": "in_house",
      "cost_code": "Siding & Trim",
      "quantity_note": "~8 linear ft of door casing plus ~12 linear ft of fascia, based on photos showing damage across the full door width and the rear roof edge",
      "confidence": "medium",
      "labor_lines": [
        {"trade": "carpentry", "hours": 4.0, "rate": 89.00}
      ],
      "material_lines": [
        {"item": "5/4x4 primed pine casing, 8 ft", "qty": 1, "unit": "board", "unit_cost": 14.00},
        {"item": "primed fascia board, 12 ft", "qty": 1, "unit": "board", "unit_cost": 22.00},
        {"item": "exterior wood filler/epoxy", "qty": 1, "unit": "tube", "unit_cost": 11.00},
        {"item": "primer and paint (prorated)", "qty": 1, "unit": "allowance", "unit_cost": 18.00}
      ],
      "sub_scope_price": null,
      "notes": null
    },
    {
      "title": "Electrical Corrections",
      "description": "Scope Includes:\\n\\n- 5.1 - Install three new GFCI-protected exterior receptacles at the locations identified during inspection.\\n- 8.6.1 - Install blank cover plates on all open electrical junction boxes throughout the home.\\n- 6.1.2 - Properly secure and protect loose electrical wiring at the water heater.\\n\\nNOTES:\\n- All electrical items are bundled into a single licensed electrician visit and priced at a day rate for a multi-item punch list.\\n- Unprotected wiring and open junction boxes are fire safety hazards and should be corrected before occupancy.",
      "labor": "sub",
      "cost_code": "Electrical",
      "quantity_note": "3 exterior receptacles called out in the addendum, plus 4 open junction boxes and one wiring correction folded into the same visit",
      "confidence": "high",
      "labor_lines": [],
      "material_lines": [],
      "sub_scope_price": 1500.00,
      "notes": null
    },
    {
      "title": "Kitchen Plumbing Leak and Drywall Repair",
      "description": "Scope Includes:\\n\\n- 6.4 - Repair the active supply line leak beneath the kitchen sink.\\n- 6.4 - Patch and repaint the water-damaged drywall below the sink cabinet.\\n\\nNOTES:\\n- The plumbing repair is performed by a licensed plumber; the drywall repair follows once the leak is confirmed corrected.\\n- Pricing assumes the damage is limited to the visible area below the sink. If moisture has spread into the cabinet base or adjacent wall, the additional repair will be quoted separately.",
      "labor": "mixed",
      "cost_code": "Plumbing",
      "quantity_note": "~2 sq ft drywall patch based on photo of water staining",
      "confidence": "medium",
      "labor_lines": [
        {"trade": "drywall", "hours": 1.5, "rate": 89.00}
      ],
      "material_lines": [
        {"item": "drywall patch kit and joint compound", "qty": 1, "unit": "kit", "unit_cost": 15.00},
        {"item": "matching interior paint (prorated)", "qty": 1, "unit": "allowance", "unit_cost": 12.00}
      ],
      "sub_scope_price": 300.00,
      "notes": "labor='mixed' — the sub handles the plumbing repair (sub_scope_price) and in-house handles the drywall patch (labor_lines/material_lines), both under one cost group since it is one root problem. This 'notes' field is internal and is not written to JobTread."
    }
  ],
  "total": 0.00,
  "not_included_intro": "This estimate covers only the items marked red and orange on the repair addendum, as requested. The following are not included:",
  "skipped_items": [
    "Item 11 (Pest) - The wood destroying insect inspection, CL-100 letter, treatment, and termite bond. These must be performed by a licensed pest control company. The carpentry repair of insect damaged wood is included in this estimate as an allowance.",
    "All items marked yellow or green on the repair addendum. These were not requested for pricing."
  ],
  "needs_consult": false,
  "consult_reason": ""
}

NOTE ON THE EXAMPLE ABOVE: notice that each cost group covers a whole TRADE,
not a single report finding — the electrical group carries three separate
report references (5.1, 8.6.1, 6.1.2) from three different report sections
because one electrician handles all of them in one visit. Titles carry no
reference numbers. Every reference number appears in exactly one group.
"""


# ─────────────────────────────────────────────────────────────────────────
# Home Depot Global Catalog search — CONFIRMED WORKING (Jul 2026).
# Real field is "homeDepotProducts", a TOP-LEVEL query field (sibling of
# "organization", not nested under it — that's why earlier guesses nested
# under organization.<name> all failed). Found by watching JobTread's own
# frontend network traffic while using Catalog -> Global Catalog -> Home
# Depot -> search, then confirmed working with the scripting API key too
# (not just a logged-in browser session).
#
# resolve_material_lines_with_catalog() below calls this for every material
# line Claude drafts, then either applies the best real match's price or
# attaches a short list of real candidates (with live prices/SKUs) for
# Jason's team to confirm, rather than trusting Claude's guessed unit_cost.
# ─────────────────────────────────────────────────────────────────────────

HOME_DEPOT_STORE_ID = "1126"  # Greer, SC — OCC's default Home Depot store in JobTread


def search_home_depot_catalog(search_query, jobtread_query_fn, org_id, page=1):
    """Search the live Home Depot Global Catalog via JobTread's Pave API.

    Returns (success, list_of_products). Each product dict has: id, name,
    brand, department, modelNumber, storeSkuNumber, unitCost (live price),
    unitOfMeasure, link (real homedepot.com product URL).

    imageUrl is deliberately NOT requested (Aug 2026). It only ever fed a
    cost-item photo attachment that JobTread's API cannot support — see the
    removal note on _attach_catalog_image below — so pulling it was dead
    weight on every search.

    jobtread_query_fn contract: takes a query dict, returns the parsed
    response dict directly (or raises on failure) — matching app.py's real
    jobtread_query(), same contract add_cost_groups_v2() already uses. This
    function used to assume jobtread_query_fn returned an (ok, resp) tuple
    instead, which would have silently broken every catalog search against
    the real jobtread_query() (caught the TypeError, but always returned
    "no match") — found and fixed Jul 2026 while wiring this into app.py.
    """
    try:
        resp = jobtread_query_fn({
            "homeDepotProducts": {
                "$": {"searchQuery": search_query, "organizationId": org_id,
                      "storeId": HOME_DEPOT_STORE_ID, "page": page},
                "nodes": {
                    "id": {}, "name": {}, "brand": {}, "department": {},
                    "modelNumber": {}, "storeSkuNumber": {}, "unitCost": {},
                    "unitOfMeasure": {}, "link": {}
                },
                "nextPage": {}
            }
        })
    except Exception as e:
        print(f"  Home Depot catalog search failed for '{search_query[:60]}': {e}")
        return False, []
    return True, resp.get("homeDepotProducts", {}).get("nodes", [])


def _match_score(query, product_name):
    """Cheap word-overlap confidence score between a material description
    and a candidate Home Depot product name. Not fuzzy/edit-distance
    matching (that approach already failed once on this project — see the
    pricing_library.csv fuzzy-matching caveat in CLAUDE.md — the difference
    here is this is a confidence gate on top of a REAL catalog search result,
    not a blind text-similarity match against an unrelated taxonomy, so a
    wrong guess just falls back to the LLM's cost instead of a wrong price).
    """
    stop = {"a", "an", "the", "of", "for", "with", "in", "to", "and", "or",
            "1", "1x", "each", "per"}
    q_words = {w for w in re.findall(r"[a-z0-9]+", query.lower()) if w not in stop and len(w) > 2}
    n_words = {w for w in re.findall(r"[a-z0-9]+", product_name.lower()) if w not in stop and len(w) > 2}
    if not q_words:
        return 0.0
    overlap = q_words & n_words
    return len(overlap) / len(q_words)


def _head_nouns(query):
    """Best-effort set of acceptable head nouns for a material description.

    Takes the text before the first comma (the thing itself, before size and
    finish qualifiers), splits it on "/" and " and " because estimators
    routinely write alternatives or pairs, and returns the last significant
    word of each part:
      "5/4x6 primed fascia board, 12 ft"     -> {"board"}
      "gas shutoff valve, 1/2 in."           -> {"valve"}
      "exterior wood filler/epoxy"           -> {"filler", "epoxy"}
      "downspout straps and screws"          -> {"straps", "screws"}
    A match against ANY of them is enough. Returns an empty set when nothing
    usable is found, which callers treat as "skip this check" not "fail".
    """
    head = (query or "").split(",")[0]
    parts = re.split(r"/|\band\b", head.lower())
    nouns = set()
    for part in parts:
        words = [w for w in re.findall(r"[a-z]+", part) if len(w) > 2]
        if words:
            nouns.add(words[-1])
    return nouns


def _inch_dimensions(text):
    """Extract fractional/decimal inch-style size tokens ('1/2', '3/4', '5/4',
    '2-1/8') from a string. Used to catch size mismatches where the words all
    line up but the product is simply the wrong size — the real case being a
    '1/2 in. gas shutoff valve' matching a '3/4 In Earthquake Gas Shutoff
    Valve', which scored a perfect 1.00 on word overlap.
    """
    return set(re.findall(r"\d+\s*/\s*\d+", (text or "").lower().replace(" ", "")))


_SIZE_IN = re.compile(r"(?<![\d./-])(\d+-\d+/\d+|\d+/\d+|\d+(?:\.\d+)?)\s*(?:in\b|inch|\")")
_SIZE_LUMBER = re.compile(r"\b(\d{1,2})\s*x\s*(\d{1,2})\b(?!\s*(?:in\b|inch|ft\b|\"|'))")


def _size_value(token):
    """'2-1/4' -> 2.25, '11/16' -> 0.6875, '36' -> 36.0"""
    if "-" in token:
        whole, frac = token.split("-", 1)
        return float(whole) + _size_value(frac)
    if "/" in token:
        num, den = token.split("/", 1)
        return float(num) / float(den) if float(den) else 0.0
    return float(token)


def _inch_sizes(text):
    """Every inch size a name states, as numbers: '2 in. x 6 in.', '4 in.',
    '36 in. x 80 in.', '2-1/4 in.', '1/2 in.', and nominal lumber '2x6' /
    '2 x 4'. Feet are left out (8 ft and 96 in. would read as a conflict).
    Oct 20, 2026 (job 00489): the fractional-only check let a 2x6 become a
    1x4 board and 4 in. flashing tape become 9 in. tape."""
    t = (text or "").lower()
    sizes = {round(_size_value(m), 4) for m in _SIZE_IN.findall(t)}
    for a, b in _SIZE_LUMBER.findall(t):
        sizes.update({float(a), float(b)})
    return sizes


def _catalog_match_is_plausible(query, product_name):
    """Semantic plausibility gate applied BEFORE the price sanity check.

    Word overlap alone cannot tell a fascia board from a composite deck
    fascia board, or a 1/2 in. valve from a 3/4 in. one. Two cheap checks
    catch most of what slipped through on the first live run:
      1. HEAD NOUN — the core thing being bought must actually appear in the
         product name.
      2. SIZE CONFLICT — if both sides state fractional-inch sizes and they
         share none, it is the wrong size part.

    Returns (ok, reason). Never raises.
    """
    name = (product_name or "").lower()
    if not name:
        return False, "product has no name"

    # Allow common synonym drift between how an estimator writes a line and
    # how a retail listing names the product.
    synonyms = {
        "board": ("lumber", "plank", "trim"),
        "sealant": ("caulk", "adhesive"),
        "caulk": ("sealant",),
        "wrap": ("insulation", "tape"),
        "screws": ("screw", "fastener", "fasteners"),
        "straps": ("strap", "bracket", "hanger"),
        "hoses": ("hose",),
        "handles": ("handle", "crank"),
        "anchors": ("anchor",),
    }
    heads = _head_nouns(query)
    if heads:
        def _present(h):
            return h in name or any(s in name for s in synonyms.get(h, ()))
        if not any(_present(h) for h in heads):
            return False, ("product name contains none of "
                           + "/".join(f"'{h}'" for h in sorted(heads)))

    q_dims = _inch_dimensions(query)
    p_dims = _inch_dimensions(product_name)
    if q_dims and p_dims and not (q_dims & p_dims):
        return False, (f"size mismatch — wanted {sorted(q_dims)}, "
                       f"product is {sorted(p_dims)}")

    # Every inch size the line asks for must be in the product name (when the
    # product states sizes at all).
    q_sizes = _inch_sizes(query)
    p_sizes = _inch_sizes(product_name)
    if q_sizes and p_sizes and not q_sizes <= p_sizes:
        missing = ", ".join(f"{v:g} in." for v in sorted(q_sizes - p_sizes))
        return False, f"size mismatch - product doesn't have {missing}"

    return True, ""


# Minimum word-overlap score before a catalog hit may replace the LLM's cost.
# Raised from 0.50 to 0.65 in Aug 2026: at 0.50 the first live run auto-applied
# or price-rejected a number of plainly wrong products. Paired with
# _catalog_match_is_plausible(), which does the semantic checks that a bag of
# words cannot.
CATALOG_AUTO_APPLY_THRESHOLD = 0.65


# Generation Spec §4.1 — case/multipack detection.
# Retail SKU lookups frequently return the price of a case, carton, multipack
# or kit and apply it to a per-each line. These tokens in a product name are
# strong evidence the price covers more than one of whatever the line
# describes. Matched case-insensitively against word boundaries so "pack"
# doesn't fire on "packaging" and "kit" doesn't fire on "kitchen".
CATALOG_MULTIPACK_TOKENS = (
    "pack", "packs", "case", "cases", "carton", "kit", "bundle",
    "multipack", "count", "ct", "box of", "set of", "pallet",
)

# How many times the catalog price may exceed the LLM's own estimate before
# the match is treated as a probable multipack. Spec §4.1: "any material line
# whose unit cost exceeds roughly 3x the intuitive single-unit price must be
# re-derived before emitting."
CATALOG_PRICE_RATIO_LIMIT = 3.0

# Tighter for big-ticket items (Oct 20, 2026, job 00489): a $1,071 decorative
# glass door replaced a ~$400 6-panel estimate at 2.7x and slipped under 3x.
# A small consumable can easily cost 2-3x a guess; a $150+ item that does is
# almost always a different product.
CATALOG_BIG_TICKET_COST = 150.0
CATALOG_BIG_TICKET_RATIO_LIMIT = 2.0
# A catalog price under a quarter of the estimate is usually a different, smaller
# product (a $0.84 flashing shingle for a $12 kick-out flashing).
CATALOG_PRICE_RATIO_FLOOR = 0.25


def _looks_like_multipack(product_name):
    """True if a Home Depot product name suggests a case/multipack/kit SKU."""
    name = (product_name or "").lower()
    if not name:
        return False
    for token in CATALOG_MULTIPACK_TOKENS:
        if " " in token:
            if token in name:
                return True
        elif re.search(rf"\b{re.escape(token)}\b", name):
            return True
    return False


def _catalog_price_passes_sanity_check(llm_cost, product,
                                       ratio_limit=CATALOG_PRICE_RATIO_LIMIT):
    """Decide whether a catalog price is safe to auto-apply over the LLM's own
    estimated unit cost. Implements Generation Spec §4.1.

    Returns (ok: bool, reason: str). Two independent triggers:
      1. Ratio — catalog price more than `ratio_limit`x the LLM's estimate.
         The LLM's guess is rough, but it is a per-each guess, so a 3x+ gap is
         far more likely a packaging mismatch than a bad guess.
      2. Name — the product name contains a multipack/case/kit token AND the
         catalog price is above the LLM's estimate at all. The name check
         alone isn't enough (a line may legitimately call for a kit); pairing
         it with "costs more than expected" is what makes it reliable.

    Deliberately permissive when the LLM gave no usable cost (nothing to
    compare against) — in that case only an outright name hit at an
    implausible price blocks the swap, since rejecting everything would throw
    away the real live pricing this whole feature exists to provide.
    """
    catalog_cost = product.get("unitCost")
    if catalog_cost in (None, ""):
        return False, "catalog product has no unitCost"
    try:
        catalog_cost = float(catalog_cost)
    except (TypeError, ValueError):
        return False, f"catalog unitCost not numeric ({catalog_cost!r})"
    if catalog_cost <= 0:
        return False, f"catalog unitCost is {catalog_cost}"

    name = product.get("name") or ""
    multipack = _looks_like_multipack(name)

    try:
        llm_cost = float(llm_cost or 0)
    except (TypeError, ValueError):
        llm_cost = 0.0

    if llm_cost <= 0:
        # No baseline to compare against. Only reject on a clear name hit.
        if multipack:
            return False, (f"no LLM baseline cost and product name looks like a "
                           f"multipack/case ('{name[:60]}')")
        return True, ""

    ratio = catalog_cost / llm_cost
    if ratio > ratio_limit:
        return False, (f"${catalog_cost:.2f} is {ratio:.1f}x the estimated "
                       f"${llm_cost:.2f} (limit {ratio_limit:.0f}x) — likely a "
                       f"case/multipack SKU ('{name[:60]}')")
    if catalog_cost >= CATALOG_BIG_TICKET_COST and ratio > CATALOG_BIG_TICKET_RATIO_LIMIT:
        return False, (f"${catalog_cost:.2f} is {ratio:.1f}x the estimated ${llm_cost:.2f} "
                       f"(limit {CATALOG_BIG_TICKET_RATIO_LIMIT:.0f}x on items over "
                       f"${CATALOG_BIG_TICKET_COST:.0f}) - likely a different product ('{name[:60]}')")
    if ratio < CATALOG_PRICE_RATIO_FLOOR:
        return False, (f"${catalog_cost:.2f} is under a quarter of the estimated ${llm_cost:.2f} "
                       f"- likely a different, smaller product ('{name[:60]}')")
    if multipack and catalog_cost > llm_cost:
        return False, (f"product name looks like a multipack/case ('{name[:60]}') "
                       f"and ${catalog_cost:.2f} exceeds the estimated ${llm_cost:.2f}")
    return True, ""


def _summarize_candidates(scored, top_n):
    """Trim scored (score, product) tuples down to the fields we carry forward
    onto a material line as manual-review options."""
    return [
        {
            "name": p.get("name"), "unit_cost": p.get("unitCost"),
            "brand": p.get("brand"), "sku": p.get("storeSkuNumber"),
            "link": p.get("link"),
        }
        for _, p in scored[:top_n]
    ]


# How many Home Depot catalog searches run at once. A real 102 Tuscany Way run
# made 68 searches back to back; a handful in parallel cuts that wait several
# times over without hammering JobTread.
CATALOG_SEARCH_WORKERS = 5


def _search_catalog_safely(item_desc, jobtread_query_fn, org_id):
    try:
        return search_home_depot_catalog(item_desc, jobtread_query_fn, org_id)
    except Exception as e:
        print(f"  Catalog search failed for '{item_desc[:60]}': {e}")
        return False, []


def _search_catalog_for_descriptions(descriptions, jobtread_query_fn, org_id):
    """Run one catalog search per distinct description, several at a time.
    Returns {description: (ok, products)}. Identical descriptions share one
    search — they would get identical results anyway."""
    unique = list(dict.fromkeys(descriptions))
    if not unique:
        return {}
    workers = max(1, min(CATALOG_SEARCH_WORKERS, len(unique)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = pool.map(
            lambda d: _search_catalog_safely(d, jobtread_query_fn, org_id), unique)
        return dict(zip(unique, results))


def resolve_material_lines_with_catalog(estimate, jobtread_query_fn, org_id,
                                         auto_apply_threshold=CATALOG_AUTO_APPLY_THRESHOLD, top_n=3):
    """Resolve each material_line's LLM-guessed cost against the live Home
    Depot Global Catalog (search_home_depot_catalog), so the estimate has
    real live-priced products where a confident match exists instead of a
    guessed cost everywhere.

    For each material line:
      - Search the catalog using the line's "item" description.
      - Score candidates by word overlap with the description.
      - If the best match scores >= auto_apply_threshold: REPLACE unit_cost
        with the real catalog unitCost, and attach "catalog_match" (name,
        sku, link) to the line so Jason's team can see what was substituted.
      - Otherwise: leave the LLM's guessed unit_cost untouched, but attach
        "catalog_candidates" (top N real matches with real prices) so the
        team has real options to pick from manually instead of a blind
        guess with nothing to check it against.
      - If the search itself fails or returns nothing: leave the line as-is,
        unchanged, no crash — this must never block an estimate from going
        out just because a catalog lookup had a bad day.

    Mutates and returns `estimate` in place. Returns (estimate, stats) where
    stats = {"searched": N, "auto_matched": N, "candidates_only": N, "no_match": N}.
    """
    stats = {"searched": 0, "auto_matched": 0, "candidates_only": 0,
             "no_match": 0, "price_rejected": 0, "wrong_product": 0}

    # All searches happen up front, in parallel, one per distinct description.
    # Each line is then judged against its own search result in the original
    # order, so the outcome is the same as searching line by line.
    lines = [
        line
        for group in estimate.get("cost_groups", []) or []
        for line in group.get("material_lines", []) or []
    ]
    search_results = _search_catalog_for_descriptions(
        [(line.get("item", "") or "").strip() for line in lines
         if (line.get("item", "") or "").strip()],
        jobtread_query_fn, org_id)

    for line in lines:
        item_desc = (line.get("item", "") or "").strip()
        if not item_desc:
            continue

        stats["searched"] += 1
        ok, products = search_results[item_desc]

        if not ok or not products:
            stats["no_match"] += 1
            # Jason's ask (Jul 2026 pricing Q&A): when there's no
            # catalog match at all, still flag it so his team knows to
            # manually check the price rather than silently trusting
            # Claude's own guessed cost with no visible signal. (A real
            # secondary price source — e.g. searching Amazon or another
            # retailer when Home Depot's catalog comes up empty — isn't
            # wired in yet; this is intentionally just a flag for now,
            # not a substitute lookup.)
            line["catalog_no_match"] = True
            continue

        scored = sorted(
            ((_match_score(item_desc, p.get("name", "")), p) for p in products),
            key=lambda t: t[0], reverse=True
        )
        best_score, best_product = scored[0]

        # Semantic gate first (Aug 2026, after the 102 Tuscany Way test
        # run surfaced fascia board -> composite decking, 1/2 in. gas
        # valve -> 3/4 in. earthquake valve, and downspout straps ->
        # downspout extension). A wrong product is worse than no product:
        # it silently replaces a reasonable estimate with a confident
        # wrong number.
        plausible, implausible_reason = _catalog_match_is_plausible(
            item_desc, best_product.get("name", ""))
        if best_score >= auto_apply_threshold and not plausible:
            stats["wrong_product"] += 1
            print(f"  Catalog match rejected for '{item_desc[:60]}': "
                  f"{implausible_reason} ('{(best_product.get('name') or '')[:60]}')")
            line["catalog_wrong_product"] = True
            line["catalog_candidates"] = _summarize_candidates(scored, top_n)
            continue

        price_ok, reject_reason = _catalog_price_passes_sanity_check(
            line.get("unit_cost"), best_product)
        if best_score >= auto_apply_threshold and not price_ok:
            # Generation Spec §4.1 — the single most frequent data-quality
            # error. The text matched, but the SKU is priced as a case/
            # multipack/kit, so applying it to a per-each line inflates the
            # cost badly (real production examples: a $69.99 "dryer vent
            # elbow" that was an 8 ft duct kit, a $269.10 "door casing"
            # that was a full bundle). Keep the LLM's own cost, demote the
            # catalog hit to a candidate, and flag it for manual review.
            stats["price_rejected"] += 1
            print(f"  Catalog price rejected for '{item_desc[:60]}': {reject_reason}")
            line["catalog_price_rejected"] = True
            line["catalog_candidates"] = _summarize_candidates(scored, top_n)
            continue

        if best_score >= auto_apply_threshold and best_product.get("unitCost"):
            original_cost = line.get("unit_cost")
            line["unit_cost"] = float(best_product["unitCost"])
            # Real product detail carried through to add_cost_groups_v2()
            # so it can write a real description and populate the SKU /
            # link / brand / model custom fields on the JobTread cost item
            # — not just swap the price and drop everything else.
            line["catalog_match"] = {
                "name": best_product.get("name"),
                "brand": best_product.get("brand"),
                "department": best_product.get("department"),
                "modelNumber": best_product.get("modelNumber"),
                "sku": best_product.get("storeSkuNumber"),
                "unitOfMeasure": best_product.get("unitOfMeasure"),
                "link": best_product.get("link"),
                "matched_score": round(best_score, 2),
                "llm_guessed_cost": original_cost,
            }
            stats["auto_matched"] += 1
        else:
            line["catalog_candidates"] = _summarize_candidates(scored, top_n)
            stats["candidates_only"] += 1

    return estimate, stats


# ─────────────────────────────────────────────────────────────────────────
# NEW JobTread write logic — replaces add_cost_groups() in app.py.
# Posts one CostItem per labor line and per material line (in-house), or
# one CostItem for the scoped sub price (sub) — instead of always one.
# ─────────────────────────────────────────────────────────────────────────

MATERIAL_MARKUP = 1.65   # cost + 65%
SUB_MARKUP = 1.45        # cost + 45%
LABOR_COST_RATE = 55.00  # OCC's real internal labor cost/hr — confirmed across
                          # 1,290 real historical "Hourly Rate" line items
                          # (~98% at exactly $55). Billed rate stays 89.00.
                          # Previously add_cost_groups_v2() recorded labor at
                          # unitCost == unitPrice (89.00 == 89.00), which
                          # tracked zero labor margin — this fixes that.

# Confirmed via jobtread_explore.py (Jul 2026 run) — real cost type IDs.
# JobTread already has dedicated Labor and Materials cost types; the current
# app.py never uses them, only Subcontractor/Other. Using the real ones here
# instead of lumping everything into "Other."
COST_TYPE_LABOR = "22P9ppJUAHYN"
COST_TYPE_MATERIALS = "22P9ppJUAHYP"
COST_TYPE_SUB = "22P9ppJUAHYQ"
COST_TYPE_OTHER = "22P9ppJUAHYR"  # used by the internal NOTES line item below

# Name of the $0 internal notes cost item added to each group.
# Jason's call (Aug 2026): he WANTS this line item — it gives his team the
# inspection-report context and quantity assumptions while reviewing a budget.
# This deliberately reverses OCC Estimate Generation Spec §4.2, which said not
# to create it. The safety concern behind §4.2 is handled a different way: the
# note body goes in the item's `description` written with showDescription=False,
# so it renders in the budget for OCC but not on customer-facing documents.
# Spaced hyphen, not an em dash, per §6.
INTERNAL_NOTES_ITEM_NAME = "NOTES (internal - not shown on client documents)"

# COST_CODE_MAP and COST_CODE_UNCATEGORIZED are defined above, near the top
# of the file, alongside the real 3-digit cost code data.

# Jason's rule (Jul 2026 pricing Q&A): "Generally we need to bill for at
# least 3 hours. If the job has only one small item that's not
# subcontractor then we need to minimum charge 3 hrs plus materials." This
# is a WHOLE-JOB floor on total in-house labor (covers drive time/setup for
# the visit), not a per-line-item minimum — see enforce_minimum_labor_hours().
MINIMUM_INHOUSE_LABOR_HOURS = 3.0


def enforce_minimum_labor_hours(estimate, minimum_hours=MINIMUM_INHOUSE_LABOR_HOURS,
                                 rate=89.00):
    """Enforce OCC's 3-hour minimum in-house labor charge per job, in code
    rather than trusting the LLM to self-police it consistently (same
    reasoning as compute_estimate_total() — Claude's own arithmetic/
    judgment on a hard business-policy floor shouldn't be the only thing
    standing between a real job and an underbilled one).

    Sums hours across every labor_lines entry in every cost group. If the
    job has ANY in-house labor at all and the total is below minimum_hours,
    appends a new, clearly-labeled cost group ("Minimum Labor Charge — Trip/
    Setup Time") with a single labor line making up the shortfall — a real,
    visible, auditable JobTread line item rather than silently inflating an
    existing one. Jobs with ZERO in-house labor (all-sub, or empty) are left
    untouched — the floor is specifically about dispatching OCC's own crew.

    Call this AFTER call_claude_v2() and BEFORE add_cost_groups_v2(), same
    place compute_estimate_total() gets called, so the written JobTread
    cost groups and the computed total both reflect the enforced floor.

    Mutates and returns the same estimate dict.
    """
    if not estimate:
        return estimate

    groups = estimate.get("cost_groups", []) or []
    total_hours = 0.0
    has_any_inhouse_labor = False
    for g in groups:
        for line in g.get("labor_lines", []) or []:
            hours = float(line.get("hours", 0) or 0)
            if hours > 0:
                has_any_inhouse_labor = True
                total_hours += hours

    if not has_any_inhouse_labor or total_hours >= minimum_hours:
        return estimate

    shortfall = round(minimum_hours - total_hours, 2)
    print(f"  Itemized in-house labor totaled {total_hours:.2f} hrs — below "
          f"the {minimum_hours:.0f}-hr job minimum, adding a {shortfall:.2f} hr "
          f"adjustment line")
    # Client-facing name and description (Generation Spec §1/§6: plain Title
    # Case, spaced hyphen not an em dash, no internal reasoning). The old
    # quantity_note here explained OCC's internal minimum-hours policy and the
    # exact shortfall math — that is estimator-facing and was rendering on
    # customer documents, so it now lives only in the log line above.
    groups.append({
        "title": "Minimum Labor Charge - Trip and Setup Time",
        "description": ("Scope Includes:\n\n"
                         "- Minimum in-house labor charge for this visit, covering "
                         "trip time and job setup.\n\n"
                         "NOTES:\n"
                         "- This is a standard minimum charge applied when the total "
                         "in-house work on a job falls below the minimum visit length."),
        "labor": "in_house",
        "cost_code": "In-House Labor",
        "quantity_note": None,
        "confidence": "high",
        "labor_lines": [{"trade": "general", "hours": shortfall, "rate": rate}],
        "material_lines": [],
        "sub_scope_price": None,
        "notes": None,
    })
    estimate["cost_groups"] = groups
    return estimate


# ─────────────────────────────────────────────────────────────────────────
# OUTPUT STRUCTURE (Generation Spec §1, §2, §5) — Aug 2026
#
# Replaces the old "one cost group per inspection report item, numbered
# title, bare bullet description" behavior. Derived from Jason's hand
# corrections across jobs 00718, 00727, 00734, 00737 — he restructured all
# four the same way by hand, which is what this encodes.
#
# Spliced into the v2 prompt by build_full_estimating_prompt(), and it
# OVERRIDES the shared SYSTEM_PROMPT's "SCOPE RULES #4" (numbered title
# prefixes) and "DESCRIPTION FORMATTING RULES" — get_system_prompt_v2()
# strips those two from its copy of the shared block so the model doesn't
# receive contradictory instructions. The other five job-type flows still
# get the original shared rules untouched.
# ─────────────────────────────────────────────────────────────────────────

OUTPUT_STRUCTURE_SECTION = """
OUTPUT STRUCTURE — HOW TO ORGANIZE AND NAME COST GROUPS

This section governs grouping, naming, and description format. It replaces
any earlier instruction to prefix cost group titles with report numbers or to
write descriptions as bare bullet lists.

GROUPING — one group per trade or system, NOT one per report finding.
- Consolidate every finding that ONE contractor will handle on ONE visit into
  a single cost group. Twelve electrical findings spread across four report
  sections become one "Electrical Corrections" group, not twelve groups.
- Think in terms of who does the work: all plumbing together, all exterior
  trim/wood rot together, all exterior door work together, all HVAC together,
  all roofing together.
- Split only when the work genuinely goes to different trades or different
  visits, even if the addendum lumps them together. Example: an addendum item
  reading "active leak + dryer vent + water heater expansion tank + loose
  wiring at heater" becomes a plumbing group, a dryer vent group, an
  expansion tank line, and a line folded into the electrical group.
- Order the groups roughly following the addendum's own order.
- A typical closing-repair estimate lands around 6-14 groups. If you are
  emitting 25+ groups you are almost certainly splitting per finding instead
  of per trade — go back and consolidate.

NO DUPLICATE SCOPE — this is the most expensive error you can make.
- No report reference number and no described condition may appear in more
  than one cost group. Duplicated scope double-charges the client.
- Before finalizing, list every reference number across all groups and check
  for repeats. Also check for the same CONDITION described under two
  different numbers (e.g. a rear porch slope correction appearing once as its
  own item and again inside a structural framing group).
- When you find a duplicate, keep it in the group where the labor actually
  lives and delete the other, folding any unique material into the survivor.

BUNDLED SCOPE NEVER GETS ITS OWN GROUP. If you decide an item is handled
inside another trade's visit, it belongs ONLY in that trade's group. Do not
also emit a standalone group for it. A group whose own NOTES say the work is
"bundled into" or "folded into" another visit is a double charge — the scope
is priced twice and the client pays twice.
  WRONG: a "Gas Line Bonding" group priced at its own sub visit price, whose
         notes read "this item is bundled into the electrical sub visit",
         while the same reference number also appears in the electrical group.
  RIGHT: the gas bonding scope line lives inside "Electrical Corrections",
         its cost is absorbed into that visit's sub_scope_price, and no
         separate group exists.
Before emitting, re-read each group's NOTES. If a note says the work is
bundled elsewhere, delete that group and confirm the scope line is present in
the group that actually carries the cost.

COST GROUP NAMES
- Plain trade or area name, Title Case. Describe what the group covers.
- NO reference numbers in the name. The numbers belong on the scope lines
  inside the description.
- NO markdown or emphasis characters. Asterisks, underscores, and backticks
  render literally in JobTread budget fields — they do not produce bold.
- Use a plain spaced hyphen for a qualifier: "Detached Garage - Roof, Door
  Panel, and Opener". Never an em dash.
- Keep under 60 characters. JobTread truncates long names and silently loses
  the tail.
  GOOD: "Electrical Corrections" / "Attic Rodent Remediation" /
        "Well System - Low Water Pressure" / "Exterior Trim and Wood Rot"
  BAD:  "8.4.1 / 8.6.1 / 8.6.2 - Electrical Corrections (Wire Sizing)"

COST GROUP DESCRIPTIONS — exact structure, no deviation.
Use "Scope Includes:" followed by ONE blank line, then the scope lines. Then
a blank line, then "NOTES:" with NO blank line after it, then the notes.

Scope Includes:

- 8.4.1 - Have a licensed electrician evaluate and correct improper wire sizing and breaker mismatches at the electrical panel.
- 8.6.1 - Install blank cover plates on all open electrical junction boxes throughout the home.
- 6.1.2 - Properly secure and protect loose electrical wiring at the water heater.

NOTES:
- All electrical items are bundled into a single licensed electrician visit and priced at a day rate for a multi-item punch list.
- Panel and breaker corrections are subject to the electrician's on-site evaluation. If the panel requires component replacement or a service upgrade, that work is not included and would be quoted separately.
- Improper wire sizing and unprotected wiring are fire safety hazards and should be corrected before occupancy.

SCOPE LINE RULES
- Format: "- <reference number> - <scope description>"
- Use the source report's OWN numbering. Do not renumber, do not invent a
  number that isn't in the source.
- Where the source lumped several numbers into one condition, keep them
  lumped on one line: "- 2.6.1 / 2.6.2 / 2.6.3 - ...". Do not invent a 1:1
  split just to make the list look tidier.
- A line with no report reference (addendum-only or added scope) drops the
  number entirely and starts directly with the verb.
- DESCRIBE THE WORK, NOT THE DEFECT. Start with an imperative verb: Install,
  Replace, Evaluate, Remove, Repair, Clean, Correct, Supply and install.
    WRITE:   "Install missing joist hangers at the rear porch framing
              locations identified during inspection."
    NOT:     "Joist hangers are missing at the rear porch."
- One sentence per line where possible. Plain, professional, client-facing.

NOTES SECTION RULES
"NOTES:" carries four kinds of content, in this order when present:
  1. What the price assumes — quantities, method, whether it is a day rate or
     a measured scope.
  2. What is excluded — the adjacent work a reasonable person might assume is
     included.
  3. What would change the price — the specific discovery that triggers a
     revised quote.
  4. Safety framing — one plain sentence, only for genuine hazards.
Each note is a "- " bullet, written as a full sentence.

NEVER put in NOTES (or in any other client-visible field): confidence
ratings, your own reasoning about quantities, "spot-check before sending",
vendor or subcontractor names, cost figures, markup percentages, or anything
addressed to the estimator rather than the client. Internal reasoning belongs
in the "quantity_note" and "confidence" JSON fields, which are stripped
before anything is written to JobTread.

For any repair involving painting or finishing to match existing surfaces,
include this as a note: "Paint is matched as closely as possible. An exact
match is not guaranteed due to age, fading, and manufacturer variation."

THE "NOT INCLUDED IN THIS ESTIMATE" GROUP
Do NOT emit this as a cost group yourself — it is assembled in code from your
"skipped_items" array and always appended last. Your job is to populate
"skipped_items" correctly: one entry per excluded item, each stating WHY it
was excluded (client instruction, requires a licensed specialty trade, out of
OCC's trades, or insufficient information to price responsibly).
Write each entry as a complete client-facing sentence, e.g.
  "Item 11 (Pest) - The wood destroying insect inspection, CL-100 letter,
   treatment, and termite bond. These must be performed by a licensed pest
   control company. The carpentry repair of insect damaged wood is included
   in this estimate as an allowance."
If the submission used a color-coded addendum and the requester named which
colors to quote, add one blanket entry: "All items marked yellow or green on
the repair addendum. These were not requested for pricing." You may also set
"not_included_intro" to a one-sentence lead-in naming what the estimate
covers (e.g. "This estimate covers only the items marked red and orange on
the repair addendum, as requested. The following are not included:").

COLOR-CODED ADDENDUMS
When the submission includes a color-coded addendum and the requester names
which colors to quote:
- Every cost group you emit must map to a requested item. No exceptions.
- Anything NOT on the addendum at all does not get a cost group, even if the
  inspection report flags it. Put it in skipped_items if it is a safety issue.
- Honor stated carve-outs explicitly ("cleaning doesn't need to be quoted")
  and record the reason as the client's instruction.
"""


GROUP_SIZING_SECTION = """
SIZING A CONSOLIDATED GROUP — READ THIS BEFORE PRICING ANYTHING

Grouping by trade changes how you must price. A consolidated group is ONE
REAL VISIT by one crew or one subcontractor, covering many findings. It is
NOT the arithmetic sum of what each finding would cost on its own. Pricing a
consolidated group by adding up per-item guesses is the single most common
and most expensive mistake, and it always lands low.

WHY IT LANDS LOW. Per-item estimates silently omit everything that happens
once per visit rather than once per item: mobilization and drive time,
setup and teardown, ladder and scaffold moves, protecting adjacent surfaces,
material staging and runs, working around access constraints, cleanup, and
the simple fact that a punch list of fifteen small items takes longer than
fifteen isolated small jobs would suggest. It also omits the coordination
overhead of doing several unrelated repairs in the same area.

HOW TO SIZE IN-HOUSE LABOR. Ask "how long would a crew actually be on site
to complete ALL of this?" and book that number. Then check it against the
REAL_CONSOLIDATED_TRADE_GROUP_CALIBRATION block below, which contains real
hour counts from a real corrected estimate. Some real anchors:
  - 16 exterior door findings across four doors: 26 labor hours
  - 6 exterior trim, shutter, fascia, lintel, and paint findings: 30 hours
  - 9 interior door, window, and cabinet findings: 10.5 hours
  - 5 garage findings: 10 hours
  - 4 exterior railing and gate findings: 10 hours
  - 3 master bathroom findings: 16 hours
  - 3 attic findings: 6 hours
  - 3 gas line and meter findings: 4 hours
  - 1 interior railing finding: 2.5 hours
Notice these do NOT scale linearly with finding count — scope, access, and
finish work drive hours far more than item count does. A single group with
heavy prep and painting can exceed a group with three times the findings.
If your hour count for a multi-finding group is in the low single digits,
you have almost certainly underestimated it.

HOW TO SIZE MATERIALS. Keep material lines itemized — do not collapse them
into one line — but make each one realistic and then check the GROUP TOTAL.
Two failure modes to avoid:
  1. Under-quantifying. One tube of caulk will not recaulk every window on a
     house. One bag of mortar will not repoint six areas. One bundle of
     shingles is roughly 33 sq ft. Count the real quantity the scope needs.
  2. Forgetting consumables. Fasteners, adhesive, primer, sandpaper, blades,
     backer rod, tape, drop cloths, and touch-up paint are real costs.
Real whole-group material totals at COST from a corrected estimate: exterior
doors $243, exterior trim/shutters/fascia/paint $371, garage $230, interior
doors/windows/cabinets $226, attic $164, master bathroom $87, gas line $37,
exterior railings $1,964 (handrail sections are genuinely expensive).
If a multi-finding in-house group's materials total under about $75, re-check
your quantities — that is usually a sign of under-quantifying, not a cheap job.

HOW TO SIZE A SUB GROUP. Do not build it from labor and materials at all.
Reason to a single sub_scope_price for the whole visit using the real sub
anchors in this prompt. A sub bid already includes the sub's own labor,
materials, overhead, and margin, which is why it is much larger than what the
same scope would look like priced as OCC hours plus retail materials.

FINAL CHECK BEFORE YOU EMIT. For each group, ask: "if I handed this number to
the crew or the sub who has to do all of this work in one visit, would they
take the job?" If the answer is no, the number is too low. Raise it and say
what it assumes in NOTES.
"""


ALLOWANCES_AND_VALIDATION_SECTION = """
ALLOWANCES (Generation Spec §3)

When scope cannot be responsibly priced from the report, do NOT guess a firm
number. Choose one:
  a) Price it as an explicit ALLOWANCE, and say in NOTES that it is
     preliminary, what it is based on, and what will finalize it.
  b) Leave it out of the cost groups and put it in "skipped_items" with a
     one-sentence reason.

State allowances to the client at the COST figure, not the marked-up price —
countertops at $105/SF, plumbing fixtures at $250 each. Always name the
variable that will change it: square footage confirmed on site, product
selected by the client, or a contractor bid received.

NEVER state a low-confidence number as if it were firm. When a figure comes
from photos, an unmeasured area, or an unconfirmed material type, the group's
NOTES must disclose it and name what finalizes it. For example:
  "Roof pricing is a preliminary allowance based on inspection photos. Roof
   material type, square footage, and decking condition have not been
   confirmed on site. Final pricing will be issued after the roofing
   contractor has measured and bid the work."

When the source language is genuinely ambiguous, price ONE interpretation and
disclose the other in NOTES — do not silently pick one and move on:
  "The addendum describes this only as the basement garage door and the door
   type has not been confirmed on site. If this is an overhead sectional
   garage door rather than a standard swinging door, pricing will change and
   a revised quote will be issued before any material is ordered."

MATERIAL UNIT COST SANITY CHECK (Generation Spec §4.1)

Before emitting any material line, check that unit_cost is the price of ONE
of the thing the line describes. Retail listings very often price a case,
carton, multipack, or kit. If a unit cost is more than roughly 3x the
intuitive single-unit price, re-derive it. Real errors caught in production:
a "4 in. dryer vent elbow" priced at $69.99 because the listing was an 8 ft
duct kit (should be ~$6); a "12 oz can of expanding foam" at $47.28 because
it was a 4-pack (should be ~$12); "door casing" at $269.10 because it was a
full bundle (should be ~$14).
Check the other direction too — one tube of caulk for four fixtures, or one
box of screws for a whole-house scope, is under-quantified.

PRE-EMIT VALIDATION CHECKLIST (Generation Spec §7)

Run every check before returning your JSON. Fix anything that fails.
- Every report reference number appears in exactly ONE cost group.
- No condition is described in two groups under different numbers.
- Every cost group maps to a requested addendum item.
- Every requested addendum item maps to either a cost group or a
  skipped_items entry.
- No cost group name contains a reference number or a markup character.
- Every description has "Scope Includes:" followed by a blank line, and
  "NOTES:" with no blank line after it.
- No material unit cost exceeds ~3x the intuitive single-unit price without a
  stated reason.
- Every allowance is disclosed in NOTES at its cost figure.
- No confidence rating, internal reasoning, vendor name, or estimator-facing
  text appears in any client-visible field.
- Every photo-derived or unmeasured figure is disclosed as preliminary.
"""


# Generation Spec §5 — standing OCC exclusions. These appear on every
# estimate's "Not Included In This Estimate" group, after the job-specific
# exclusions. Kept in code (not left to the LLM) so the wording is identical
# on every estimate and can't drift or get dropped.
STANDING_OCC_EXCLUSIONS = [
    "Landscaping, grading, vegetation removal, driveway repair, and erosion "
    "correction. Owners Choice Construction does not perform this work.",
    "Seller documentation items, including insurance and prior storm damage records.",
    "Engineering, permitting, and third party testing fees unless specifically "
    "listed in a cost group above.",
]

NOT_INCLUDED_GROUP_TITLE = "Not Included In This Estimate"

NOT_INCLUDED_CLOSING_SENTENCE = (
    "Any item discovered during the work that is not described in this estimate "
    "will be brought to the client's attention and quoted before the work proceeds."
)


def build_not_included_description(estimate, intro=None):
    """Assemble the "Not Included In This Estimate" description per
    Generation Spec §5.

    Structure, in order:
      1. Intro sentence naming what the estimate covers.
      2. Job-specific exclusions from `skipped_items`, each with its own reason.
      3. "Also not included:" + the standing OCC exclusions.
      4. The closing sentence, always present, always last.

    Deduplicates the job-specific block — §5 explicitly warns against emitting
    a truncated or repeated exclusion line. Returns "" when there is genuinely
    nothing to exclude AND no standing text is wanted, so a caller can skip
    the group entirely; in practice the standing block means it's never empty.
    """
    if not estimate:
        return ""

    raw_items = estimate.get("skipped_items", []) or []
    seen = set()
    job_items = []
    for entry in raw_items:
        text = (entry or "").strip() if isinstance(entry, str) else ""
        if not text:
            continue
        # Normalize for dup detection only — emit the original text.
        key = " ".join(text.lower().split())
        if key in seen:
            continue
        seen.add(key)
        job_items.append(text if text.startswith("- ") else f"- {text}")

    intro = intro or estimate.get("not_included_intro") or (
        "This estimate covers only the repair items requested. "
        "The following are not included:"
    )

    blocks = [intro]
    if job_items:
        blocks.append("\n".join(job_items))
    blocks.append("Also not included:")
    blocks.append("\n".join(f"- {line}" for line in STANDING_OCC_EXCLUSIONS))
    blocks.append(NOT_INCLUDED_CLOSING_SENTENCE)
    return "\n\n".join(blocks)


def add_not_included_group(job_id, estimate, jobtread_query_fn):
    """Write the trailing "Not Included In This Estimate" cost group.

    Description only, no line items (Generation Spec §5). Previously
    `skipped_items` was collected into the estimate JSON and then never
    written anywhere — the client-facing exclusions block simply didn't exist
    in JobTread. Call this AFTER add_cost_groups_v2() so it lands last.

    Returns True if the group was created. Never raises — a failure here
    should not take down an otherwise-good estimate.
    """
    description = build_not_included_description(estimate)
    if not description:
        return False
    try:
        jobtread_query_fn({
            "createCostGroup": {
                "$": {
                    "jobId": job_id,
                    "name": NOT_INCLUDED_GROUP_TITLE,
                    "description": description,
                },
                "createdCostGroup": {"id": {}}
            }
        })
        print(f"  Added '{NOT_INCLUDED_GROUP_TITLE}' group "
              f"({len(estimate.get('skipped_items') or [])} job-specific exclusions)")
        return True
    except Exception as e:
        print(f"  Failed to add '{NOT_INCLUDED_GROUP_TITLE}' group: {e}")
        return False


# Matches a leading report reference number on a scope line, e.g.
# "- 8.4.1 - Have a licensed electrician..." or the lumped
# "- 2.6.1 / 2.6.2 / 2.6.3 - ..." form the spec allows.
_SCOPE_REF_RE = re.compile(r"^\s*-\s*((?:\d+(?:\.\d+)*)(?:\s*/\s*\d+(?:\.\d+)*)*)\s*-\s+")


def _group_scope_references(group):
    """Set of report reference numbers appearing on a group's scope lines."""
    refs = set()
    for raw_line in (group.get("description", "") or "").splitlines():
        match = _SCOPE_REF_RE.match(raw_line)
        if not match:
            continue
        for ref in match.group(1).split("/"):
            ref = ref.strip()
            if ref:
                refs.add(ref)
    return refs


def find_duplicate_scope_references(estimate):
    """Find report reference numbers that appear in more than one cost group.

    Generation Spec §2: "No reference number and no described condition may
    appear in more than one group. This is the most common and most expensive
    error — it double-charges the client."

    Returns {reference: [group titles]} for references seen in 2+ groups.
    Warns only — deliberately does NOT raise or drop groups, because failing
    a live job mid-write is worse than a flagged estimate a human reviews.
    """
    seen = {}
    if not estimate:
        return {}

    for group in estimate.get("cost_groups", []) or []:
        title = (group.get("title", "") or "Untitled group").strip()
        for ref in _group_scope_references(group):
            seen.setdefault(ref, [])
            if title not in seen[ref]:
                seen[ref].append(title)

    duplicates = {ref: titles for ref, titles in seen.items() if len(titles) > 1}
    if duplicates:
        print("  WARNING: duplicate report references across cost groups "
              "(Spec §2 — risks double-charging the client):")
        for ref, titles in sorted(duplicates.items()):
            print(f"    {ref} appears in: {', '.join(titles)}")
    return duplicates


# Phrases that indicate a group's own notes admit its scope is paid for
# inside a different group's visit. A group that says this AND carries its own
# price is charging the client twice for the same work — caught live on the
# first real test run (a "Gas Line Bonding" group priced at $870 whose notes
# read "bundled into the electrical sub visit", with reference 5.7.1 also
# present in the electrical group).
_BUNDLED_ELSEWHERE_PHRASES = (
    "bundled into", "bundled in the", "folded into", "included in the electrical",
    "included in the plumbing", "part of the electrical visit",
    "part of the plumbing visit", "covered under", "covered by the",
)


def find_bundled_groups_with_own_price(estimate):
    """Flag groups that are redundant: they say their scope is bundled into
    another visit, they carry their own price, AND every reference number they
    contain already appears in some other group.

    All three conditions matter. Language like "bundled into a single licensed
    electrician visit" is perfectly correct on the group that actually CARRIES
    the bundled cost — it is only a double charge when the group adds no
    unique scope of its own. Requiring full reference overlap is what
    separates the two, and avoids flagging every properly-bundled trade group.

    Warns, does not raise (same reasoning as the duplicate check — a flagged
    estimate beats a job that dies mid-write).

    Returns a list of (title, matched_phrase, price) tuples.
    """
    flagged = []
    if not estimate:
        return flagged

    groups = estimate.get("cost_groups", []) or []
    refs_by_group = [(g, _group_scope_references(g)) for g in groups]

    for group, refs in refs_by_group:
        title = (group.get("title", "") or "Untitled group").strip()
        blob = " ".join([
            (group.get("description") or ""),
            (group.get("notes") or ""),
        ]).lower()
        matched = next((p for p in _BUNDLED_ELSEWHERE_PHRASES if p in blob), None)
        if not matched or not refs:
            continue

        # Does this group contribute any scope no other group already covers?
        others = set()
        for other, other_refs in refs_by_group:
            if other is not group:
                others |= other_refs
        if not refs.issubset(others):
            continue  # has unique scope — it's the group carrying the bundle

        priced = float(group.get("sub_scope_price", 0) or 0)
        for line in group.get("labor_lines", []) or []:
            priced += float(line.get("hours", 0) or 0) * float(line.get("rate", 0) or 0)
        for line in group.get("material_lines", []) or []:
            priced += float(line.get("qty", 0) or 0) * float(line.get("unit_cost", 0) or 0)
        if priced > 0:
            flagged.append((title, matched, round(priced, 2)))

    if flagged:
        print("  WARNING: redundant group(s) — scope is bundled into another "
              "visit and fully duplicated there, yet still priced separately "
              "(Spec §2 — double charge):")
        for title, phrase, priced in flagged:
            print(f"    '{title}' says \"{phrase}...\", adds no unique scope, "
                  f"yet prices ~${priced:,.2f}")
    return flagged


def _internal_note_flags(group):
    """Collect the estimator-facing QA facts for one cost group.

    Returns a list of short strings — quantity assumption, confidence when it
    isn't high, and any per-material catalog caveat. Shared by the run-log
    output and the internal NOTES cost item so the two can never drift.
    """
    flags = []
    qty_note = (group.get("quantity_note") or "").strip()
    confidence = (group.get("confidence") or "").strip().lower()
    if confidence and confidence != "high":
        flags.append(f"Confidence: {confidence} - spot-check before sending.")
    if qty_note:
        flags.append(f"Quantity assumption: {qty_note}")
    # Rate anchor check (Dec 15, 2026): set by rate_anchors.check_estimate,
    # which log_internal_review_notes runs before anything is written.
    flags.extend(group.get("anchor_review_notes") or [])
    return flags


def _catalog_flags(group):
    """Per-material Home Depot catalog caveats, for the run log only.

    Jason (Oct 20, 2026): the Home Depot notes next to items and in the NOTES
    line were "super busy and can get confusing", so they are no longer
    written to JobTread at all - not on the cost items, not in the internal
    NOTES item. A matched product still lands in the item's SKU / Product
    Link / Brand / Model Number fields. This keeps the detail in the Render
    log for debugging.
    """
    flags = []
    for line in group.get("material_lines", []) or []:
        item = (line.get("item") or "material").strip()
        if line.get("catalog_wrong_product"):
            flags.append(f"Catalog match rejected as the wrong product on '{item}' - cost is AI-estimated.")
        elif line.get("catalog_price_rejected"):
            flags.append(f"Catalog price rejected as a likely case/multipack SKU on '{item}' - cost is AI-estimated.")
        elif line.get("catalog_no_match"):
            flags.append(f"No Home Depot catalog match on '{item}' - cost is AI-estimated.")
        elif line.get("catalog_candidates"):
            flags.append(f"Catalog match not confident on '{item}'.")
    return flags


def build_internal_notes_text(group):
    """Format one group's QA facts as the body of its internal NOTES cost item.

    Returns "" when there is nothing worth noting, so the caller can skip
    creating an empty line item.
    """
    flags = _internal_note_flags(group)
    if not flags:
        return ""
    return "\n".join(f"- {f}" for f in flags)


def log_internal_review_notes(estimate):
    """Surface estimator-facing QA detail to the OCC team via the run log.

    This detail is ALSO written into JobTread as a $0 internal NOTES cost
    item per group (see add_cost_groups_v2) — Jason asked for that back in
    Aug 2026 because he found the extra inspection-report context useful when
    reviewing a budget. That item is written with showDescription=False so it
    stays off customer-facing documents while remaining visible in the budget.
    The run log is kept as well, since it's the fastest place to skim what
    needs review without opening the job.

    Returns the lines as a list so a caller can also email/store them.
    Never raises — this is reporting, not business logic.
    """
    lines = []
    if not estimate:
        return lines

    # Dec 15, 2026 (Jason): compare every sub price and material cost to the
    # rate anchors first, so a line outside its range gets an internal review
    # note - in this log AND in the group's hidden NOTES item, which
    # add_cost_groups_v2 writes after this runs. Never raises; reprices nothing.
    flagged = rate_anchors.check_estimate(estimate)
    if flagged:
        print(f"  Rate anchor check: {flagged} line(s) outside their anchor range")

    for group in estimate.get("cost_groups", []) or []:
        title = (group.get("title", "") or "Untitled group").strip()
        flags = _internal_note_flags(group) + _catalog_flags(group)
        if flags:
            lines.append(f"  - {title}: " + " ".join(flags))

    if lines:
        print("  INTERNAL REVIEW NOTES (also written to each group as a $0 "
              "internal line item, hidden from client documents):")
        for entry in lines:
            print(entry)
    return lines


def compute_estimate_total(estimate):
    """Compute the real billed total programmatically from labor_lines,
    material_lines, and sub_scope_price — do NOT trust Claude's own "total"
    field for anything beyond a rough sanity check.

    Why: under the old flat schema, Claude's "price" per group already WAS
    the billed number, so summing them was correct. Under the new schema,
    Claude is explicitly told NOT to apply markup itself (material/labor
    lines are stated at cost/billed-rate, not client price), so its
    self-reported "total" field has no reliable way to reflect the real
    marked-up number. add_cost_groups_v2() already computes correct
    per-line pricing independently of this — this function exists so
    anything that needs a total (logging, email, projected budget) uses the
    same real math instead of trusting an LLM arithmetic guess.
    """
    if not estimate:
        return 0.0
    total = 0.0
    for group in estimate.get("cost_groups", []) or []:
        # NOTE (Jul 2026 pricing Q&A): a group's sub portion and in-house
        # portion are no longer mutually exclusive — "labor" can be "mixed"
        # when one root problem needs both a sub fix and an in-house fix
        # under the same cost group (see STEP 3C). So sum whichever pieces
        # of data are actually present, rather than branching on the
        # "labor" tag — a "mixed" group has both a real sub_scope_price AND
        # real labor_lines/material_lines, and both need to count.
        sub_cost = float(group.get("sub_scope_price", 0) or 0)
        if sub_cost > 0:
            total += round(sub_cost * SUB_MARKUP, 2)
        for line in group.get("labor_lines", []) or []:
            hours = float(line.get("hours", 0) or 0)
            rate = float(line.get("rate", 89.00) or 89.00)
            total += hours * rate
        for line in group.get("material_lines", []) or []:
            qty = float(line.get("qty", 0) or 0)
            unit_cost = float(line.get("unit_cost", 0) or 0)
            if qty > 0 and unit_cost > 0:
                total += round(qty * unit_cost * MATERIAL_MARKUP, 2)
    return round(total, 2)


# Real cost-item custom field NAMES on Jason's org (confirmed Jul 2026 via
# organization.customFields, filtered to targetType="costItem"): SKU (text,
# id 22PAMX7kB95M), Product Link (url, 22PAMX92jTKk), Service Category
# (option, 22PAMWeEp6jF), Specifications (text, 22PFnwKMHdVW).
#
# "Preferred Vendor" and "Internal Notes" were RENAMED by Jason (Jul 2026,
# same session) to "Brand" and "Model Number" respectively — same field ids
# (22PAKQnJBHGA, 22PCLg5dUPQ2), same text type, just relabeled — specifically
# to fix a semantic mismatch this code surfaced: those two fields were being
# reused to hold Brand/Model Number data (matching JobTread's own "Link to
# Global Catalog" import-mapping dialog default: Brand -> Preferred Vendor,
# Model Number -> Internal Notes), which was a confusing label for what was
# actually being stored there. Renaming (not adding new fields) was Jason's
# choice — keeps just the 6 existing fields, no new ones, and the Global
# Catalog import mapping should now show Brand -> Brand / Model Number ->
# Model Number automatically since it maps by field id, not label.
#
# createJob in app.py already proves the write mechanism: customFieldValues
# is passed as a plain {"Field Name": value} dict directly in the mutation's
# $ args (see job_cfv around app.py's create_job_record) — job-scoped custom
# fields resolve by NAME, not by id. createCostItem is expected to work the
# same way for costItem-scoped fields (not independently confirmed with a
# live write — my research key can only read, every create attempt returns
# "You don't have permission" regardless of whether the args are valid — so
# this needs a real check against the next live submission's JobTread job).
COST_ITEM_FIELD_SKU = "SKU"
COST_ITEM_FIELD_PRODUCT_LINK = "Product Link"
COST_ITEM_FIELD_BRAND = "Brand"
COST_ITEM_FIELD_MODEL_NUMBER = "Model Number"


def _build_material_custom_field_values(line):
    """For a confidently auto-matched material line, build the
    customFieldValues dict to write onto createCostItem — real SKU/link/
    brand/model into the actual custom fields Jason's team already uses,
    not a text blob. Returns {} if there's no confident catalog_match (the
    weak-match "candidates" case doesn't have one clean value per field, so
    that stays a text note — see _build_material_description).
    """
    catalog_match = line.get("catalog_match")
    if not catalog_match:
        return {}
    values = {}
    if catalog_match.get("sku"):
        values[COST_ITEM_FIELD_SKU] = str(catalog_match["sku"])
    if catalog_match.get("link"):
        values[COST_ITEM_FIELD_PRODUCT_LINK] = catalog_match["link"]
    if catalog_match.get("brand"):
        values[COST_ITEM_FIELD_BRAND] = catalog_match["brand"]
    if catalog_match.get("modelNumber"):
        # Field is now literally named "Model Number" (renamed from
        # "Internal Notes" by Jason) — no need for a "Model: " prefix on
        # the value itself anymore, the field label already says it.
        values[COST_ITEM_FIELD_MODEL_NUMBER] = catalog_match["modelNumber"]
    return values


def _build_material_description(line, include_catalog_notes=False):
    """Build a short free-text description for a material cost item.
    Confirmed via the Pave API (Jul 2026) that costItem.description is a
    real, currently-unused field (queried an existing item, got back null).

    For a confident catalog_match, the STRUCTURED detail (SKU, link, brand,
    model) now goes into real custom fields instead (see
    _build_material_custom_field_values) — this just adds the real product
    name as a one-line description, so the item reads clearly at a glance.
    For a weak match (multiple candidates, nothing auto-selected), there's
    no single clean value to put in a structured field, so the candidate
    list stays here as free text.
    """
    # Jason (Oct 20, 2026): no Home Depot notes next to items at all - they
    # were busy and confusing. A confident match's SKU / link / brand / model
    # go in the item's custom fields (_build_material_custom_field_values),
    # so the description stays empty. The text below is kept only for
    # include_catalog_notes=True callers (none today).
    if not include_catalog_notes:
        return ""
    catalog_match = line.get("catalog_match")
    if catalog_match:
        return catalog_match.get("name") or ""

    candidates = line.get("catalog_candidates")
    if candidates:
        lines = ["Possible Home Depot matches (not auto-selected - confirm before ordering):"]
        for c in candidates:
            bits = [c.get("name") or "Unnamed product"]
            if c.get("unit_cost"):
                bits.append(f"${c['unit_cost']}")
            if c.get("link"):
                bits.append(c["link"])
            lines.append("  - " + " | ".join(bits))
        return "\n".join(lines)

    if line.get("catalog_no_match"):
        # Jason's ask (Jul 2026 pricing Q&A): flag unmatched materials so
        # the team knows to manually verify price rather than trusting an
        # unlabeled AI guess. Standard 65% markup is still applied to the
        # guessed cost per his answer ("standard markup but flag it so I
        # can check") — this note is the visible check-flag, not a price
        # change. Emoji removed Aug 2026 per Generation Spec §6 (no emoji in
        # any estimate field).
        return ("No Home Depot catalog match found - cost is AI-estimated, "
                "please verify pricing before ordering.")

    if line.get("catalog_price_rejected"):
        # See resolve_material_lines_with_catalog() — a catalog hit was found
        # but its price failed the multipack/case sanity check (Spec §4.1),
        # so the LLM's own cost was kept instead.
        return ("Catalog price rejected as a likely case/multipack SKU - "
                "cost is AI-estimated, please verify pricing before ordering.")

    return ""


def _is_internal_material_description(line):
    """True when _build_material_description() produced text meant for the OCC
    team rather than the client — i.e. anything that talks about verifying
    pricing, AI estimates, or unconfirmed catalog candidates.

    Generation Spec §4.2 + appendix: JobTread cost item `description` defaults
    to showDescription=true and appears on customer documents, so these have
    to be written with showDescription=false explicitly. Only a confident
    catalog match (a real product name) stays client-visible.
    """
    if line.get("catalog_match"):
        return False
    return bool(line.get("catalog_candidates")
                or line.get("catalog_no_match")
                or line.get("catalog_price_rejected"))


# REMOVED Aug 2026 — _attach_catalog_image().
#
# It tried to attach a Home Depot product photo to a cost item via
# createFile(targetType="costItem", ...). The first live run threw HTTP 400
# on all 16 attempts, and schema introspection confirmed why: JobTread's
# `fileTargetType` enum accepts only dailyLog, document, task, job, location,
# contact, account, and organization. There is no costItem target, so this
# could never have worked — it was speculative when written (the original
# docstring said as much) and every call was invalid.
#
# Do not reinstate this without first confirming `fileTargetType` has gained a
# costItem (or costGroup) variant. The product identity is not lost: a
# confident catalog match already writes the real product name into the cost
# item description and the SKU/brand/model/link into real custom fields via
# _build_material_custom_field_values().


def add_cost_groups_v2(job_id, estimate, jobtread_query_fn):
    """
    Create cost groups with MULTIPLE cost items each (labor + material
    lines for in-house work, a single scoped line for sub work) instead of
    today's one-item-per-group pattern.

    jobtread_query_fn: pass in app.py's jobtread_query() function so this
    stays a pure function you can unit test without hitting the real API.
    """
    if not estimate:
        return 0

    added_groups = 0
    cost_groups = estimate.get("cost_groups", []) or []

    for group in cost_groups:
        title = (group.get("title", "") or "").strip() or "Repair Item"
        description = (group.get("description", "") or "").strip()
        notes = (group.get("notes", "") or "").strip()
        cost_code_name = (group.get("cost_code", "") or "").strip()
        cost_code_id = resolve_cost_code_id(cost_code_name, context=title[:50])

        # CLIENT-FACING FIELD — internal reasoning must never land here.
        # (Generation Spec §4.2.) This used to append
        # "[Quantity assumption: ...]" and "[Confidence: medium — spot-check
        # before sending]" onto every group description. JobTread cost group
        # descriptions render on customer-facing documents, so those strings
        # were reaching real clients — the spec cites exactly this text as a
        # confirmed production failure. The data is NOT lost: quantity_note
        # and confidence stay on the returned estimate dict and are surfaced
        # to the OCC team via log_internal_review_notes() below, they just
        # never get written to JobTread.
        #
        # Anything Claude wants the CLIENT to know about assumptions,
        # exclusions, or what would change the price belongs in the
        # description's own "NOTES:" block, which Claude now writes directly
        # per the Generation Spec's description format — not bolted on here.
        group_description = description
        if notes:
            group_description += f"\n{notes}" if description.rstrip().endswith("NOTES:") else f"\n\nNOTES:\n- {notes}"

        try:
            resp = jobtread_query_fn({
                "createCostGroup": {
                    "$": {"jobId": job_id, "name": title[:100], "description": group_description or None},
                    "createdCostGroup": {"id": {}}
                }
            })
            group_id = resp["createCostGroup"]["createdCostGroup"]["id"]
        except Exception as e:
            print(f"  Skipping group '{title[:50]}' (create group failed): {e}")
            continue

        items_added_this_group = 0

        # NOTE (Jul 2026 pricing Q&A): sub and in-house are no longer
        # mutually exclusive at the group level. Jason confirmed that when
        # one root problem needs both a sub fix and an in-house fix (e.g. a
        # sub-scope plumbing leak plus the in-house drywall patch it
        # caused), he wants ONE cost group with multiple cost items inside
        # it, not two separate groups — see STEP 3C / "mixed" in
        # ESTIMATING_LOGIC_SECTION. So both blocks below run independently,
        # gated on whether their own data is actually present, instead of
        # branching on the "labor" tag (which used to force an either/or).
        # A normal "sub"-only group just won't have labor_lines/
        # material_lines populated, and a normal "in_house"-only group just
        # won't have a sub_scope_price — both fall through exactly as
        # before; only "mixed" groups now populate both blocks.

        # sub_scope_price is OCC's COST from the sub (before markup) — see
        # STEP 3B in ESTIMATING_LOGIC_SECTION ("OCC's cost from the sub,
        # before markup"). BUG FIX (Jul 2026): this used to divide
        # sub_scope_price by SUB_MARKUP to get "cost", i.e. treated it as
        # the already-marked-up CLIENT price instead — which would have
        # billed the client exactly OCC's real cost with zero margin on
        # every sub line item, while also writing a fabricated, too-low
        # "cost" into JobTread. Correct direction: sub_scope_price IS the
        # cost; multiply UP by SUB_MARKUP to get the billed price.
        sub_cost = float(group.get("sub_scope_price", 0) or 0)
        if sub_cost > 0:
            sub_price = round(sub_cost * SUB_MARKUP, 2)
            item_name = re.sub(r'^[\d\.\s]+[-–]?\s*', '', title).strip() or title
            try:
                jobtread_query_fn({
                    "createCostItem": {
                        "$": {
                            "costGroupId": group_id, "name": item_name[:100], "quantity": 1,
                            "unitCost": sub_cost, "unitPrice": sub_price,
                            "costCodeId": cost_code_id, "costTypeId": COST_TYPE_SUB
                        },
                        "createdCostItem": {"id": {}}
                    }
                })
                items_added_this_group += 1
            except Exception as e:
                print(f"  Failed to add sub cost item for '{title[:50]}': {e}")

        # In-house: one CostItem per labor line (costType=Labor), one per
        # material line (costType=Materials) — using JobTread's own real
        # cost types instead of lumping everything into "Other". Runs
        # whenever labor_lines/material_lines are present, regardless of
        # whether this group ALSO had a sub_scope_price above (mixed case).
        for line in group.get("labor_lines", []) or []:
            hours = float(line.get("hours", 0) or 0)
            rate = float(line.get("rate", 89.00) or 89.00)
            trade = (line.get("trade", "") or "Labor").strip()
            if hours <= 0:
                continue
            try:
                jobtread_query_fn({
                    "createCostItem": {
                        "$": {
                            "costGroupId": group_id,
                            "name": f"{trade.capitalize()} labor"[:100],
                            "quantity": hours,
                            "unitCost": LABOR_COST_RATE,  # real internal cost ($55/hr)
                            "unitPrice": rate,             # billed rate (89.00)
                            "costCodeId": cost_code_id, "costTypeId": COST_TYPE_LABOR
                        },
                        "createdCostItem": {"id": {}}
                    }
                })
                items_added_this_group += 1
            except Exception as e:
                print(f"  Failed to add labor line for '{title[:50]}': {e}")

        for line in group.get("material_lines", []) or []:
            qty = float(line.get("qty", 0) or 0)
            unit_cost = float(line.get("unit_cost", 0) or 0)
            item = (line.get("item", "") or "Material").strip()
            if qty <= 0 or unit_cost <= 0:
                continue
            unit_price = round(unit_cost * MATERIAL_MARKUP, 2)
            item_description = _build_material_description(line)
            custom_field_values = _build_material_custom_field_values(line)
            base_args = {
                "costGroupId": group_id,
                "name": item[:100],
                "quantity": qty,
                "unitCost": unit_cost,
                "unitPrice": unit_price,
                "costCodeId": cost_code_id, "costTypeId": COST_TYPE_MATERIALS
            }
            enriched_args = dict(base_args)
            if item_description:
                enriched_args["description"] = item_description
                # Generation Spec §4.2 / appendix: costItem.description
                # defaults to showDescription=true and renders on customer
                # documents. Internal QA text (unverified AI cost, rejected
                # catalog price, candidate lists) must be explicitly hidden
                # — it stays queryable for the OCC team, it just doesn't
                # print on anything the client sees. A confident catalog
                # match is a real product name, so it stays visible.
                if _is_internal_material_description(line):
                    enriched_args["showDescription"] = False
            if custom_field_values:
                enriched_args["customFieldValues"] = custom_field_values

            # Try the enriched write first (description + custom fields).
            # Neither has been live-write-confirmed against createCostItem
            # specifically (description is a confirmed-real READ field;
            # customFieldValues is a confirmed-real WRITE arg on createJob,
            # not independently proven on createCostItem). If the enriched
            # call fails for ANY reason, fall back to the bare-minimum args
            # already proven to work in the first successful live run
            # (job 22PbETG4esX5) — so a bad new field costs us the extra
            # detail on that one line, never the line item itself.
            try:
                resp = jobtread_query_fn({
                    "createCostItem": {"$": enriched_args, "createdCostItem": {"id": {}}}
                })
            except Exception as enriched_err:
                if enriched_args != base_args:
                    print(f"  Enriched material create failed for '{item[:50]}' "
                          f"({enriched_err}) — retrying with bare args (no description/custom fields)")
                    try:
                        resp = jobtread_query_fn({
                            "createCostItem": {"$": base_args, "createdCostItem": {"id": {}}}
                        })
                    except Exception as e:
                        print(f"  Failed to add material line for '{title[:50]}' (bare retry also failed): {e}")
                        resp = None
                else:
                    print(f"  Failed to add material line for '{title[:50]}': {enriched_err}")
                    resp = None

            if resp is not None:
                items_added_this_group += 1

        # Internal NOTES line item ($0) — carries the quantity assumptions,
        # confidence, and catalog caveats for this group. Only added when the
        # group actually has real cost items, so an empty/failed group doesn't
        # end up as a lone notes line. Written with showDescription=False so
        # the body stays off customer-facing documents (see
        # INTERNAL_NOTES_ITEM_NAME for why this exists despite Spec §4.2).
        if items_added_this_group > 0:
            notes_text = build_internal_notes_text(group)
            if notes_text:
                try:
                    jobtread_query_fn({
                        "createCostItem": {
                            "$": {
                                "costGroupId": group_id,
                                "name": INTERNAL_NOTES_ITEM_NAME[:100],
                                "quantity": 1,
                                "unitCost": 0,
                                "unitPrice": 0,
                                "description": notes_text,
                                "showDescription": False,
                                "costCodeId": cost_code_id,
                                "costTypeId": COST_TYPE_OTHER,
                            },
                            "createdCostItem": {"id": {}}
                        }
                    })
                except Exception as e:
                    # Never let a notes line take down a good estimate.
                    print(f"  Internal notes line skipped for '{title[:50]}' (non-fatal): {e}")

        if items_added_this_group > 0:
            added_groups += 1
        else:
            print(f"  WARNING: group '{title[:50]}' created with zero cost items — check output schema")

    print(f"  {added_groups}/{len(cost_groups)} cost groups added (multi-line)")
    return added_groups


# ─────────────────────────────────────────────────────────────────────────
# call_claude_v2 — reads the addendum and inspection report as native PDFs.
#
# WHY: Jason confirmed (Jul 2026) that what realtors actually send as the
# "repair addendum" is inconsistent and often visual, not the clean typed
# document the original app.py call_claude() assumed:
#   1. A clean typed PDF of the addendum document (the easy case)
#   2. A scanned paper copy that comes in as a PDF — effectively an image;
#      text extraction would be unreliable/garbage without OCR
#   3. No separate addendum at all — the realtor just sends the inspection
#      report (with its own photos), which doubles as the addendum
#   4. A marked-up inspection report (handwritten circles/notes on
#      inspection pages) used AS the addendum instead of a separate doc
#
# Cases 2 and 4 need vision to read at all; case 3 means the pipeline can't
# assume both files always exist and differ. So: BOTH documents now go to
# Claude as native PDF (vision) when present, exactly like the inspection
# report already does today — extract_pdf_text is no longer used for the
# addendum. When only one file is provided, the prompt tells Claude to
# treat that single document as carrying both the scope-of-work and the
# inspection findings, instead of assuming something is missing.
# ─────────────────────────────────────────────────────────────────────────

# LARGE-DOCUMENT HANDLING (Aug 2026 — Candler / 102 Tuscany Way failure)
# ─────────────────────────────────────────────────────────────────────────
# BUG FIX #3: a submission came in with a 7,671,618-byte inspection report
# uploaded into BOTH the addendum and inspection slots (the Wufoo form
# requires a file in each slot, so when a realtor has no separate repair
# addendum they just upload the inspection report twice — in this case the
# submission notes also explicitly asked for every item in the report to be
# quoted, so estimating off the report alone was correct). All three
# attempts died with "The read operation timed out", ~20 minutes wasted
# before the lead got flagged for manual entry.
#
# Three separate things were wrong, and all three are fixed here:
#
#   1. THE SAME 7.6MB FILE WAS SENT TWICE. base64 inflates it ~33%, so the
#      request body carried ~20.4MB of duplicated PDF. Fixed by comparing
#      the two byte strings — if they're identical, only one copy is sent
#      and build_claude_document_content()'s existing "inspection report
#      only" prompt branch takes over (which already tells Claude that
#      single document carries BOTH the scope-of-work and the findings).
#      Nothing about photo/markup vision changes — it's still a native PDF
#      document block, Claude still reads the photos and handwritten
#      annotations, it just isn't asked to read the same 7.6MB twice.
#
#   2. THE CALL WASN'T STREAMED. urlopen()'s timeout is a per-socket-read
#      timeout, and a non-streamed request sends NOTHING back until the
#      whole generation finishes. With max_tokens=24000 and a big
#      photo-heavy report, total generation time ran past the 400s ceiling,
#      so the socket timed out even though the API was working fine. Fixed
#      by streaming (stream=true + SSE parsing in _stream_claude_message):
#      tokens arrive continuously, the socket never sits idle, and the
#      timeout now means "the API went quiet for N seconds" instead of
#      "the whole job took longer than N seconds". This is the real fix —
#      it removes read-timeout as a failure mode at ANY document size.
#
#   3. THE RETRIES COULDN'T HAVE WORKED. json.dumps() of the full payload
#      ran INSIDE the retry loop, so each attempt re-serialized ~20MB of
#      base64 (expensive on Render Starter's 0.5 CPU / 512MB) and then hit
#      the exact same deterministic timeout. Fixed: the payload is built
#      once outside the loop, and truncation now escalates max_tokens
#      instead of retrying into the same wall (see BUG FIX #2's note that
#      that failure mode is not transient either).
#
# Plus, for genuinely large files, the Files API (upload once, reference by
# file_id) replaces inline base64 — see _upload_pdf_to_files_api below.
#
# Deliberately NOT done: stripping or downscaling the images to shrink the
# PDF. The photos are the point — inspection photos routinely show extent
# that the inspector's one-line text finding doesn't, and the system prompt
# already tells Claude how to reconcile the two when they disagree.
# Degrading them to save bytes would trade away the most valuable signal
# in the document.

# Above this size, a PDF is uploaded to the Files API and referenced by
# file_id instead of being inlined as base64 in the request body. Inline
# base64 is kept for normal-sized files because it's one fewer network
# round-trip and it's the path that's been running in production all year.
INLINE_PDF_MAX_BYTES = 4 * 1024 * 1024   # 4MB

# Anthropic's Files API beta header (files-api-2025-04-14). Files persist
# until explicitly deleted; we delete ours in call_claude_v2's finally
# block so OCC's org storage doesn't accumulate a PDF per submission.
_FILES_API_BETA = "files-api-2025-04-14"


class NonRetryableEstimateError(Exception):
    """Raised for failures where retrying is provably pointless — e.g. a
    PDF over Claude's 100-page cap. _call_claude_v2_core lets these escape
    the retry loop immediately instead of burning three attempts (and, on
    a big file, several minutes) re-proving the same thing.
    """
    pass


class RetryableAPIError(Exception):
    """A transient Anthropic failure — rate limit (429), overload (529), a 5xx,
    or an error event mid-stream. Worth retrying, but only after a pause:
    hitting an overloaded API again immediately just fails again.

    Oct 2026: these used to be raised as a bare Exception, which isn't in
    _call_claude_v2_core's retry list, so an API blip failed the estimate on
    the first attempt even though the docstring promised a retry.
    """

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


# Pause before retry N+1 after a transient API error. Two retries means at most
# about a minute of waiting, which is nothing next to a lead going to manual
# entry. Truncated/bad-JSON responses retry immediately — waiting doesn't help.
RETRY_BACKOFF_SECONDS = (15, 45)
RETRY_AFTER_CAP_SECONDS = 60


def retry_delay_seconds(attempt, retry_after=None):
    """Seconds to wait after failed attempt `attempt` (1-based). Honors the
    API's Retry-After header when it sends one, capped so a bad header can't
    park a worker thread for long."""
    try:
        if retry_after is not None:
            return min(max(float(retry_after), 1.0), RETRY_AFTER_CAP_SECONDS)
    except (TypeError, ValueError):
        pass
    return RETRY_BACKOFF_SECONDS[min(attempt, len(RETRY_BACKOFF_SECONDS)) - 1]


def _upload_pdf_to_files_api(pdf_bytes, filename, anthropic_api_key, timeout=300):
    """Upload a PDF to the Anthropic Files API and return its file_id.

    Written against http.client rather than urllib so the multipart body
    can be sent in 256KB chunks off a memoryview instead of concatenated
    into one giant bytes object first. On Render Starter (512MB) that
    matters: the naive version would hold the original 7.6MB PDF, a 7.6MB
    copy inside the multipart blob, and urllib's own copy of the request
    body all at once.

    Why the Files API at all, when inline base64 already worked?
      - No base64 step, so no ~33% inflation and no second full-size copy
        of the document sitting in memory as a str.
      - A retry re-sends a ~30-character file_id instead of re-uploading
        and re-serializing megabytes.
      - It sidesteps the 32MB total request-size cap that inline documents
        count against (the 100-page-per-PDF cap still applies — that's
        what _check_pdf_page_count guards).
    """
    boundary = "----OCCFormBoundary" + os.urandom(16).hex()
    preamble = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: application/pdf\r\n\r\n"
    ).encode("utf-8")
    epilogue = f"\r\n--{boundary}--\r\n".encode("utf-8")

    conn = http.client.HTTPSConnection("api.anthropic.com", timeout=timeout)
    try:
        conn.putrequest("POST", "/v1/files")
        conn.putheader("x-api-key", anthropic_api_key)
        conn.putheader("anthropic-version", "2023-06-01")
        conn.putheader("anthropic-beta", _FILES_API_BETA)
        conn.putheader("Content-Type", f"multipart/form-data; boundary={boundary}")
        conn.putheader("Content-Length", str(len(preamble) + len(pdf_bytes) + len(epilogue)))
        conn.endheaders()

        conn.send(preamble)
        view = memoryview(pdf_bytes)
        chunk = 256 * 1024
        for offset in range(0, len(view), chunk):
            conn.send(view[offset:offset + chunk])
        conn.send(epilogue)

        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        if resp.status not in (200, 201):
            raise Exception(f"Files API upload failed: HTTP {resp.status} — {body[:400]}")
        file_id = json.loads(body).get("id")
        if not file_id:
            raise Exception(f"Files API upload returned no id: {body[:400]}")
        return file_id
    finally:
        conn.close()


def _delete_files_api_file(file_id, anthropic_api_key, timeout=30):
    """Best-effort cleanup of an uploaded file. Never raises — a leaked
    file costs a little org storage, a raised exception here would throw
    away an estimate that already succeeded.
    """
    try:
        req = urllib.request.Request(
            f"https://api.anthropic.com/v1/files/{file_id}",
            headers={
                "x-api-key": anthropic_api_key,
                "anthropic-version": "2023-06-01",
                "anthropic-beta": _FILES_API_BETA,
            },
            method="DELETE",
        )
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except Exception as e:
        print(f"  (non-fatal) could not delete uploaded file {file_id}: {e}")


def _stream_claude_message(payload_bytes, anthropic_api_key, timeout, beta_headers=None):
    """POST to /v1/messages with stream=true and reassemble the SSE events
    into (full_text, stop_reason).

    The timeout passed to urlopen() applies to each individual socket read,
    not to the request as a whole. Because a streaming response emits text
    deltas (and periodic `ping` events) the entire time the model is
    generating, the socket is never idle for long — so `timeout` now means
    "the API stopped responding for this many seconds", which is what we
    actually wanted to detect all along. A long-but-healthy generation no
    longer trips it, which is exactly the failure that killed the Candler
    submission three times in a row.
    """
    headers = {
        "Content-Type": "application/json",
        "x-api-key": anthropic_api_key,
        "anthropic-version": "2023-06-01",
        "accept": "text/event-stream",
    }
    if beta_headers:
        headers["anthropic-beta"] = ",".join(beta_headers)

    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=payload_bytes,
        headers=headers,
        method="POST",
    )

    text_parts = []
    stop_reason = None

    try:
        stream = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")[:600]
        except Exception:
            pass
        # A malformed request (bad block shape, expired/unknown file_id,
        # document over a hard limit) fails identically on all three
        # attempts. Only 429/5xx are worth retrying.
        if e.code in (400, 401, 403, 404, 413, 422):
            raise NonRetryableEstimateError(
                f"Anthropic API rejected the request: HTTP {e.code} — {body}")
        raise RetryableAPIError(
            f"Anthropic API error: HTTP {e.code} — {body}",
            retry_after=(e.headers or {}).get("retry-after"))

    with stream as r:
        for raw_line in r:                      # iterates the stream line by line
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue                        # blank lines and `event:` lines
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                event = json.loads(data)
            except json.JSONDecodeError:
                continue

            etype = event.get("type")
            if etype == "content_block_delta":
                delta = event.get("delta", {})
                if delta.get("type") == "text_delta":
                    text_parts.append(delta.get("text", ""))
            elif etype == "message_delta":
                stop_reason = event.get("delta", {}).get("stop_reason") or stop_reason
            elif etype == "error":
                err = event.get("error") or {}
                if err.get("type") == "invalid_request_error":
                    raise NonRetryableEstimateError(f"Claude stream error: {err}")
                # overloaded_error / api_error — transient, retry after a pause
                raise RetryableAPIError(f"Claude stream error: {err}")

    return "".join(text_parts), stop_reason


# ─────────────────────────────────────────────────────────────────────────
# ATTACHMENT TYPE SNIFFING (Aug 2026 — Meredith Tye / 111 Paxton St failure)
# ─────────────────────────────────────────────────────────────────────────
# BUG FIX #4: a submission came in where the "Repair Addendum" was a 13,177-
# byte file starting with b'PK\x03\x04\x14' — a ZIP header, i.e. a Word .docx,
# not a PDF. The realtor typed the addendum in Word and uploaded the .docx.
#
# Nothing in the pipeline checked. The bytes were base64'd and sent with
# media_type "application/pdf", Anthropic rejected the request with HTTP 400,
# and the retry loop tried the exact same malformed payload twice more before
# giving up. The lead went to manual entry.
#
# The galling part: the inspection report in that same submission was a
# perfectly good 6.7MB PDF. One unreadable attachment threw away a completely
# usable estimate. So there are two bugs here, and the second is worse:
#
#   1. The code assumed every download was a PDF.
#   2. A single bad attachment was fatal to the whole estimate.
#
# Fixed by sniffing the real type from magic bytes and converting to whatever
# Claude can actually read:
#   - PDF   -> native document block, unchanged (photos + markups intact)
#   - DOCX  -> text extracted from word/document.xml with the stdlib zipfile
#              module. No new dependency, no meaningful memory cost. A typed
#              addendum is pure text anyway, so nothing is lost.
#   - image -> native image block. Realtors do photograph addendums.
#   - other -> skipped, with the prompt told explicitly which document
#              couldn't be read, so Claude flags it instead of silently
#              pricing an incomplete scope.
# An unreadable addendum now degrades to "estimate from the inspection report
# and note the gap" instead of failing the job.

def _sniff_file_kind(data):
    """Identify a downloaded attachment from its magic bytes.

    Returns one of: 'pdf', 'docx', 'zip', 'jpeg', 'png', 'gif', 'webp',
    'rtf', 'doc', 'empty', 'unknown'. Never raises.

    Deliberately checks the actual bytes rather than trusting the file name
    or the Wufoo field it arrived in — the field said "Repair Addendum" and
    the extension may well have said .pdf; the bytes are the only thing that
    told the truth.
    """
    if not data:
        return "empty"
    head = bytes(data[:16])
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        # ZIP container. Office Open XML (.docx/.xlsx/.pptx) all look like
        # this — look inside to tell them apart.
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = set(z.namelist())
            if "word/document.xml" in names:
                return "docx"
        except Exception:
            pass
        return "zip"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"GIF87a") or head.startswith(b"GIF89a"):
        return "gif"
    if head.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    if head.startswith(b"{\\rtf"):
        return "rtf"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "doc"        # legacy OLE2 .doc/.xls
    return "unknown"


_IMAGE_MEDIA_TYPES = {
    "jpeg": "image/jpeg",
    "png":  "image/png",
    "gif":  "image/gif",
    "webp": "image/webp",
}


def _docx_to_text(data, max_chars=200000):
    """Extract readable text from a .docx using only the standard library.

    A .docx is a ZIP whose word/document.xml holds the body. Paragraph and
    break tags are converted to real line breaks BEFORE tags are stripped —
    otherwise every line of the addendum runs together into one wall of text
    and the item-by-item structure that makes an addendum useful is lost.

    Returns "" if anything goes wrong; the caller treats that as unreadable.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            xml = z.read("word/document.xml").decode("utf-8", errors="replace")
            # Text boxes and shapes live in separate parts; pull them too so a
            # addendum laid out in a table/textbox isn't silently half-read.
            for extra in ("word/header1.xml", "word/footer1.xml"):
                if extra in names:
                    try:
                        xml += z.read(extra).decode("utf-8", errors="replace")
                    except Exception:
                        pass

        # Structure first, tags second.
        xml = re.sub(r"<w:tab\b[^>]*/?>", "\t", xml)
        xml = re.sub(r"<w:br\b[^>]*/?>", "\n", xml)
        xml = re.sub(r"</w:p\s*>", "\n", xml)
        xml = re.sub(r"</w:tr\s*>", "\n", xml)
        xml = re.sub(r"</w:tc\s*>", "\t", xml)
        text = re.sub(r"<[^>]+>", "", xml)
        text = unescape(text)

        # Collapse the run of blank lines Word leaves behind, keep paragraphs.
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        text = text.strip()
        return text[:max_chars]
    except Exception as e:
        print(f"  .docx text extraction failed: {e}")
        return ""


def prepare_attachment(data, label):
    """Turn raw downloaded bytes into something Claude can actually read.

    Returns (kind, payload):
      ('pdf',   bytes)  — hand to the existing native-PDF path
      ('text',  str)    — send as a text block
      ('image', (media_type, bytes)) — send as an image block
      ('none',  reason_string)       — unreadable; tell Claude it's missing

    Never raises. An attachment problem should degrade the estimate, not
    end it.
    """
    kind = _sniff_file_kind(data)

    if kind == "pdf":
        return "pdf", data

    if kind == "docx":
        text = _docx_to_text(data)
        if text:
            print(f"  {label} is a Word .docx ({len(data):,} bytes) — extracted "
                  f"{len(text):,} chars of text and sending as text")
            return "text", text
        return "none", f"{label} was a Word document that could not be read"

    if kind in _IMAGE_MEDIA_TYPES:
        print(f"  {label} is a {kind.upper()} image ({len(data):,} bytes) — "
              f"sending as a native image")
        return "image", (_IMAGE_MEDIA_TYPES[kind], data)

    if kind == "empty":
        return "none", f"{label} downloaded as an empty file"

    friendly = {
        "zip":     "a ZIP archive (possibly an Excel or PowerPoint file)",
        "doc":     "a legacy Word .doc file (pre-2007 format)",
        "rtf":     "an RTF document",
        "unknown": "a file in an unrecognized format",
    }.get(kind, f"an unsupported file ({kind})")
    print(f"  {label} is {friendly}, not a PDF ({len(data):,} bytes) — skipping it")
    return "none", f"{label} was {friendly} and could not be read"


def _check_pdf_page_count(pdf_bytes, label, max_pages=100):
    """Raise NonRetryableEstimateError if a PDF exceeds Claude's page cap.
    Best-effort — if the page count can't be determined (missing pypdf,
    corrupt header, etc.) this just logs and lets the API call itself be
    the real check.

    Aug 2026: this used to raise ValueError, which _call_claude_v2_core's
    except clause caught and retried twice more. A 140-page report is
    still 140 pages on attempt 3, so that only delayed the inevitable —
    on a large file, by several minutes of re-serialization. It now raises
    a NonRetryableEstimateError that skips straight past the retry loop to
    the manual-review to-do, where a human can split the file.
    """
    try:
        from pypdf import PdfReader
        page_count = len(PdfReader(io.BytesIO(pdf_bytes)).pages)
        if page_count > max_pages:
            raise NonRetryableEstimateError(
                f"{label} has {page_count} pages — Claude's PDF support caps "
                f"at {max_pages} pages per document. Split the file and try again."
            )
    except NonRetryableEstimateError:
        raise
    except Exception as e:
        print(f"  Could not pre-check {label} page count: {e}")


def _pdf_document_block(pdf_bytes, file_id, cache=False):
    """Build one native-PDF document block, either as a Files API reference
    (file_id) or as inline base64. Identical to Claude either way — it's a
    full native PDF in both cases, with photos and handwritten markups
    intact. Only the transport differs.

    cache=True stamps a prompt-caching breakpoint on the block so a retry
    within the cache window re-reads the document from cache instead of
    re-processing every page of a large report from scratch.
    """
    if file_id:
        source = {"type": "file", "file_id": file_id}
    else:
        source = {
            "type": "base64",
            "media_type": "application/pdf",
            "data": base64.b64encode(pdf_bytes).decode("utf-8"),
        }
    block = {"type": "document", "source": source}
    if cache:
        block["cache_control"] = {"type": "ephemeral"}
    return block


def build_claude_document_content(addendum_pdf_bytes, inspection_pdf_bytes,
                                   client_name, client_phone, client_email,
                                   address, notes,
                                   addendum_file_id=None, inspection_file_id=None,
                                   addendum_blocks=None, inspection_blocks=None,
                                   unreadable=None):
    """Build the `content` list for the Claude messages API call: intro text
    plus native PDF document blocks for whichever of (addendum, inspection)
    are actually present. Both are vision (native PDF), never text-extracted.

    addendum_file_id / inspection_file_id (Aug 2026): when set, that
    document is referenced by Files API id instead of inlined as base64.
    call_claude_v2 decides which path per file based on size. This changes
    nothing about what Claude sees — same native PDF, same photo and
    markup reading — it just keeps multi-megabyte reports out of the
    request body (and out of Render's 512MB of RAM).
    """
    # addendum_blocks / inspection_blocks (Aug 2026): already-built content
    # blocks for an attachment that wasn't a PDF — extracted .docx text, or a
    # photographed addendum as an image. They stand in for the document block.
    # unreadable: human-readable reasons for attachments we had to skip, so
    # the prompt can tell Claude what's missing rather than letting it price a
    # scope it never actually saw.
    addendum_blocks = addendum_blocks or []
    inspection_blocks = inspection_blocks or []
    unreadable = unreadable or []

    have_addendum = bool(addendum_pdf_bytes) or bool(addendum_file_id) or bool(addendum_blocks)
    have_inspection = bool(inspection_pdf_bytes) or bool(inspection_file_id) or bool(inspection_blocks)

    if have_addendum and have_inspection:
        doc_instructions = (
            "Two documents are provided below: the repair addendum first, then "
            "the inspection report. Process the repair addendum first to identify "
            "all requested items, then cross-reference with the inspection "
            "report to write accurate scope descriptions and calibrate pricing "
            "based on described severity. Read both documents' printed text "
            "AND their photos/handwritten circles, arrows, or markups — photos "
            "and markups often show the true extent of an issue that a "
            "one-line text finding doesn't capture."
        )
    elif have_inspection:
        doc_instructions = (
            "Only ONE document is provided below: the inspection report. No "
            "separate repair addendum was sent for this job — this is common "
            "(realtors often just send the inspection report itself, which "
            "carries both the findings AND the scope of what's being asked "
            "for). Treat this single document as authoritative for both what "
            "to fix and how to describe it. Read the printed text AND the "
            "photos/handwritten circles, arrows, or markups on the pages — "
            "sometimes this same document has been marked up by hand to "
            "indicate exactly which items are the actual ask."
        )
    elif have_addendum:
        doc_instructions = (
            "Only ONE document is provided below: the repair addendum. No "
            "separate inspection report was sent for this job. Read the "
            "printed text AND any photos/handwritten markups on the pages to "
            "determine scope and quantity."
        )
    else:
        doc_instructions = (
            "No documents were provided — this should not normally happen; "
            "flag needs_consult=true and explain in consult_reason."
        )

    if unreadable:
        doc_instructions += (
            "\n\nIMPORTANT — one or more uploaded files could not be read: "
            + "; ".join(unreadable)
            + ". Work from whatever IS provided below. Do NOT invent scope for the "
            "unreadable document. If the missing file was the repair addendum and "
            "you therefore cannot confirm which items the buyer actually requested, "
            "say so plainly in consult_reason and set needs_consult=true, and note "
            "in skipped_items that the addendum could not be read."
        )

    content = []
    intro = f"""Generate a closing repairs estimate for Owners Choice Construction.

Client name: {client_name}
Client phone: {client_phone}
Client email: {client_email}
Property address: {address}
{f"Realtor notes: {notes}" if notes else ""}

{doc_instructions}
"""
    content.append({"type": "text", "text": intro})

    if have_addendum:
        content.append({"type": "text", "text": "\n=== REPAIR ADDENDUM (read text, photos, and handwritten annotations; may be a scan) ==="})
        if addendum_blocks:
            content.extend(addendum_blocks)
        else:
            if addendum_pdf_bytes:
                _check_pdf_page_count(addendum_pdf_bytes, "Repair addendum")
            content.append(_pdf_document_block(
                addendum_pdf_bytes, addendum_file_id,
                # cache breakpoint goes on the LAST document block
                cache=not (have_inspection and not inspection_blocks),
            ))

    if have_inspection:
        content.append({"type": "text", "text": "\n=== INSPECTION REPORT (read text, photos, and handwritten annotations) ==="})
        if inspection_blocks:
            content.extend(inspection_blocks)
        else:
            if inspection_pdf_bytes:
                _check_pdf_page_count(inspection_pdf_bytes, "Inspection report")
            content.append(_pdf_document_block(
                inspection_pdf_bytes, inspection_file_id,
                cache=True,
            ))

    content.append({"type": "text", "text": "\nRespond with ONLY the raw JSON object. No markdown, no explanation."})
    return content


def call_claude_v2(addendum_pdf_bytes, inspection_pdf_bytes, client_name,
                    client_phone, client_email, address, notes,
                    system_prompt, anthropic_api_key,
                    model=None, max_tokens=24000, timeout=180):
    """Closing-repair estimate call (replaced the original call_claude() in
    app.py, now removed). Compared with that version:
      - addendum is now native PDF (vision), not extract_pdf_text
      - both documents are optional independently (see build_claude_document_content)

    system_prompt and anthropic_api_key are passed in rather than read from
    module globals, so this stays a pure, unit-testable function like
    add_cost_groups_v2 above (pass a fake urlopen/requests layer in tests).

    BUG FIX #1 (Jul 2026, 1st live submission): this used to inherit
    call_claude()'s timeout=120 and only retry on (json.JSONDecodeError,
    ValueError) — i.e. bad-JSON responses. A real submission with a large
    inspection report (1.9MB / many pages) hit a genuine TimeoutError,
    which isn't a JSONDecodeError/ValueError, so it skipped the retry loop
    entirely and failed on attempt 1 with no retry at all. Fixed: timeout
    raised 120 -> 300s (this call runs in a background thread — the
    webhook's HTTP response already returned before this runs — so a
    longer timeout costs nothing downstream), and the except clause
    broadened to also catch TimeoutError/OSError/HTTPException.

    BUG FIX #2 (Jul 2026, 2nd live submission, same real job resubmitted):
    with the timeout fixed, the SAME submission then failed differently —
    "Claude response truncated by max_tokens (attempt 1), got 27031 chars
    before cutoff", and again on attempt 2 (same failure, since retrying
    with the same max_tokens just truncates at the same point again — this
    failure mode is NOT transient, so the retry loop alone can't fix it).
    Root cause: the v2 schema asks for far more output per repair item
    (quantity_note, confidence, cost_code, multiple labor_lines and
    material_lines) than the old flat "price" field ever needed, and a
    real closing-repair inspection report can have many repair items — 8000
    max_tokens simply wasn't enough for a job with a lot of items. Checked
    Anthropic's docs: Claude Sonnet 4.5-class models support up to 64,000
    output tokens standard (no beta header needed), so 8000 had a lot of
    headroom to give. Raised max_tokens 8000 -> 24000 and timeout 300 ->
    400s (generation time scales with output length, so the timeout needed
    more room too) — not the max possible, but a big enough jump to clear
    a normal job's real item count with margin, without asking for enough
    tokens that a single truncated/hung generation eats an excessive amount
    of time before failing.
    """
    addendum_pdf_bytes = addendum_pdf_bytes or b""
    inspection_pdf_bytes = inspection_pdf_bytes or b""

    # ── Dedupe (BUG FIX #3) ────────────────────────────────────────────────
    # The Wufoo form requires a file in both the addendum and the inspection
    # slot. When a realtor has no separate repair addendum they upload the
    # inspection report into both — so the two downloads come back
    # byte-identical. Sending it twice doubled the payload for no added
    # information and contributed directly to the Candler timeout.
    #
    # This MUST run on the raw downloaded bytes, before the type routing
    # below. Routing rewrites a non-PDF into b"" plus content blocks, so a
    # dedupe placed after it would compare b"" to b"" and never fire — two
    # identical .docx uploads would both be sent. (Caught by the test suite
    # after the routing step was added, not in production.)
    #
    # bytes.__eq__ is a length check followed by memcmp, so this costs
    # essentially nothing and allocates nothing (no hashing needed).
    if addendum_pdf_bytes and inspection_pdf_bytes and addendum_pdf_bytes == inspection_pdf_bytes:
        print(
            f"  Addendum and inspection report are byte-identical "
            f"({len(inspection_pdf_bytes):,} bytes) — realtor uploaded the same "
            f"file to both slots (normal when there's no separate addendum). "
            f"Sending ONE copy; prompt switches to inspection-report-only mode."
        )
        addendum_pdf_bytes = b""

    # ── Attachment type check (BUG FIX #4) ─────────────────────────────────
    # Runs AFTER the dedupe above (which needs the raw bytes) and BEFORE the
    # Files API step: everything downstream assumes it's holding a PDF, and
    # on the Meredith Tye submission it wasn't — the addendum was a Word
    # .docx that got labelled application/pdf and earned a hard 400 from the
    # API on all three attempts. Whatever isn't a PDF gets converted to
    # something Claude can read, or dropped with a reason.
    addendum_blocks = []
    inspection_blocks = []
    unreadable = []

    def _route(data, label):
        """Returns pdf_bytes to keep on the native path, plus appends to the
        blocks/unreadable lists as needed."""
        if not data:
            return b"", []
        kind, payload = prepare_attachment(data, label)
        if kind == "pdf":
            return payload, []
        if kind == "text":
            return b"", [{
                "type": "text",
                "text": (f"[{label} — original file was a Word document; its text is "
                         f"reproduced below verbatim]\n\n{payload}")
            }]
        if kind == "image":
            media_type, raw = payload
            return b"", [{
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": base64.b64encode(raw).decode("utf-8"),
                },
            }]
        unreadable.append(payload)
        return b"", []

    addendum_pdf_bytes, addendum_blocks = _route(addendum_pdf_bytes, "Repair addendum")
    inspection_pdf_bytes, inspection_blocks = _route(inspection_pdf_bytes, "Inspection report")

    if not addendum_pdf_bytes and not inspection_pdf_bytes \
            and not addendum_blocks and not inspection_blocks:
        raise NonRetryableEstimateError(
            "No readable documents were provided — " + "; ".join(unreadable)
            + ". Retrying will not help; this lead needs manual entry."
        )

    # ── Files API for large documents ──────────────────────────────────────
    # Anything over INLINE_PDF_MAX_BYTES is uploaded once and referenced by
    # id, so retries don't re-serialize megabytes and the request body stays
    # small. Falls back to inline base64 if the upload fails for any reason
    # — a slow path that works beats a fast path that doesn't.
    addendum_file_id = None
    inspection_file_id = None
    uploaded_ids = []

    try:
        if len(addendum_pdf_bytes) > INLINE_PDF_MAX_BYTES:
            try:
                print(f"  Addendum is {len(addendum_pdf_bytes):,} bytes — uploading via Files API...")
                addendum_file_id = _upload_pdf_to_files_api(
                    addendum_pdf_bytes, "repair_addendum.pdf", anthropic_api_key)
                uploaded_ids.append(addendum_file_id)
                print(f"  Addendum uploaded: {addendum_file_id}")
            except Exception as e:
                print(f"  Files API upload failed for addendum ({e}) — falling back to inline base64")
                addendum_file_id = None

        if len(inspection_pdf_bytes) > INLINE_PDF_MAX_BYTES:
            try:
                print(f"  Inspection report is {len(inspection_pdf_bytes):,} bytes — uploading via Files API...")
                inspection_file_id = _upload_pdf_to_files_api(
                    inspection_pdf_bytes, "inspection_report.pdf", anthropic_api_key)
                uploaded_ids.append(inspection_file_id)
                print(f"  Inspection report uploaded: {inspection_file_id}")
            except Exception as e:
                print(f"  Files API upload failed for inspection report ({e}) — falling back to inline base64")
                inspection_file_id = None

        content = build_claude_document_content(
            addendum_pdf_bytes if not addendum_file_id else b"",
            inspection_pdf_bytes if not inspection_file_id else b"",
            client_name, client_phone, client_email, address, notes,
            addendum_file_id=addendum_file_id,
            inspection_file_id=inspection_file_id,
            addendum_blocks=addendum_blocks,
            inspection_blocks=inspection_blocks,
            unreadable=unreadable,
        )

        # Page-count pre-check still has to run against the real bytes even
        # when the document went up via the Files API — build_claude_document
        # _content can only check what it was handed, and the 100-page cap
        # applies to Files API documents exactly the same way.
        if addendum_file_id:
            _check_pdf_page_count(addendum_pdf_bytes, "Repair addendum")
        if inspection_file_id:
            _check_pdf_page_count(inspection_pdf_bytes, "Inspection report")

        anchor_text = job_rate_anchor_text(addendum_pdf_bytes, inspection_pdf_bytes,
                                           addendum_blocks, inspection_blocks)

        return _call_claude_v2_core(
            content, system_prompt, anthropic_api_key,
            model=model, max_tokens=max_tokens, timeout=timeout,
            caller_label="call_claude_v2",
            beta_headers=[_FILES_API_BETA] if uploaded_ids else None,
            extra_system_text=anchor_text,
        )
    finally:
        # Uploaded files persist until deleted. One PDF per submission would
        # accumulate forever against OCC's org storage, and we have no reason
        # to keep them — the estimate is already written to JobTread and the
        # originals still live in Wufoo and on the JobTread job.
        for fid in uploaded_ids:
            _delete_files_api_file(fid, anthropic_api_key)


def _call_claude_v2_core(content, system_prompt, anthropic_api_key,
                          model=None, max_tokens=24000, timeout=180,
                          caller_label="call_claude_v2", beta_headers=None,
                          extra_system_text=None):
    """The API call, retry policy and response parsing behind
    call_claude_v2: takes the already-built `content` list, streams the
    request, escalates max_tokens on truncation, waits and retries transient
    errors, and returns the parsed JSON estimate. Kept separate from
    call_claude_v2 so the content building (attachments, Files API uploads)
    stays apart from the transport. See call_claude_v2's docstring for the
    history behind the timeout/max_tokens defaults and the retry list.
    """
    # The system prompt is large and identical on every call (full estimating
    # logic + price tables + historical reference examples). Sending it as a
    # cached text block lets repeat calls inside the cache window skip
    # re-processing it — which mostly matters for retries, where the whole
    # point is to not pay full freight a second and third time.
    system_blocks = [{
        "type": "text",
        "text": system_prompt,
        "cache_control": {"type": "ephemeral"},
    }]
    # The job's own RATE ANCHORS block goes AFTER the cached prompt, so the
    # big shared prompt stays cacheable from job to job (Dec 15, 2026).
    if extra_system_text:
        system_blocks.append({"type": "text", "text": extra_system_text})

    if not model:
        model = get_closing_estimate_model()

    # Newer models think first (adaptive thinking is on by default — we
    # leave it on, an estimate benefits from reasoning) and that thinking
    # shares the max_tokens budget with the JSON answer. Start them higher
    # and let the truncation escalation below go up to 128k.
    newer = _is_newer_model(model)
    if newer:
        max_tokens = max(max_tokens, 32000)
    escalation_cap = 128000 if newer else 64000

    print(f"  {caller_label}: model={model}, max_tokens={max_tokens}")

    current_max_tokens = max_tokens
    last_error = None

    for attempt in range(1, 4):
        try:
            # Serialized INSIDE the loop only because max_tokens can change
            # between attempts (see the truncation branch below) — but the
            # `content` list itself is built once by the caller, and with the
            # Files API path a large document is a ~30-char id here rather
            # than megabytes of base64. This is no longer the 20MB-per-attempt
            # re-serialization that made the Candler retries so expensive.
            payload = json.dumps({
                "model": model,
                "max_tokens": current_max_tokens,
                "system": system_blocks,
                "stream": True,
                "messages": [{"role": "user", "content": content}],
            }).encode("utf-8")

            raw, stop_reason = _stream_claude_message(
                payload, anthropic_api_key, timeout, beta_headers=beta_headers)

            if stop_reason == "max_tokens":
                # Not transient — retrying with the same ceiling truncates at
                # exactly the same place (BUG FIX #2 learned this the hard
                # way). Escalate instead, up to the model's 64k output cap.
                bumped = min(escalation_cap, int(current_max_tokens * 1.5))
                if bumped > current_max_tokens and attempt < 3:
                    print(f"  Response truncated at max_tokens={current_max_tokens} "
                          f"({len(raw)} chars) — raising to {bumped} for the next attempt")
                    current_max_tokens = bumped
                raise ValueError(
                    f"Claude response truncated by max_tokens (attempt {attempt}), "
                    f"got {len(raw)} chars before cutoff"
                )

            if not raw.strip():
                raise ValueError("Claude returned an empty response")

            match = re.search(r"\{[\s\S]*\}", raw)
            if not match:
                raise ValueError(f"No JSON object found in Claude response: {raw[:500]}")

            return json.loads(match.group(0))

        except NonRetryableEstimateError:
            # Page cap and friends — retrying proves nothing. Straight to the
            # manual-review to-do so a human can act on it now, not in twenty
            # minutes.
            raise

        except (RetryableAPIError, TimeoutError, OSError, http.client.HTTPException) as e:
            # Transient: the API or the network had a bad moment. Wait first —
            # an immediate retry into an overloaded API just fails again.
            last_error = e
            print(f"  {caller_label} attempt {attempt} failed ({type(e).__name__}): {e}")
            if attempt < 3:
                delay = retry_delay_seconds(attempt, getattr(e, "retry_after", None))
                print(f"  Retrying ({attempt + 1}/3) in {delay:.0f}s...")
                time.sleep(delay)
                continue

        except (json.JSONDecodeError, ValueError) as e:
            # Truncated or malformed output — nothing to wait out.
            last_error = e
            print(f"  {caller_label} attempt {attempt} failed ({type(e).__name__}): {e}")
            if attempt < 3:
                print(f"  Retrying ({attempt + 1}/3)...")
                continue

    raise Exception(
        f"{caller_label} failed after 3 attempts. Last error: {last_error}. "
        f"This lead needs to be entered manually — check Render logs for the raw Claude output."
    )
