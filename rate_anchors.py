"""Rate anchors - real costs to OCC, by trade and scope item.

Built from vendor_bill_lines.csv (every vendor bill and card receipt line
harvested from QuickBooks) by build_rate_anchors.py into rate_anchors.csv.
This module is the shared half: the scope-item rules both sides use, and the
small runtime pieces the estimators load (Jason, Dec 15, 2026):

    load_anchors()             rate_anchors.csv as a tuple of dicts (cached)
    classify()                 trade + line text -> scope item and cost code
    detect_cost_codes()        report / scope text -> the cost codes it touches
    prompt_block()             anchors for a set of cost codes, as prompt text
    check_estimate()           flags AI lines whose cost falls outside the anchor range

Two kinds of anchor rows:
    unit_rate        a per-unit price (EA, SF, LF, HR...) from itemized lines
    job_comparable   a lump-sum line's whole price, or a whole sub invoice -
                     a comparable for the job, never a per-unit rate

All prices are OCC's cost before markup. Supplier receipts include sales tax.
The anchor is the MOST RECENT price; low/high/typical show the spread.

Light on memory (Render has 512 MB shared): the CSV is a few hundred rows,
read once, and nothing here imports anything heavy.
"""

import csv
import functools
import os
import re

_DIR = os.path.dirname(os.path.abspath(__file__))
ANCHORS_CSV = os.path.join(_DIR, "rate_anchors.csv")

UNIT_RATE = "unit_rate"
JOB_COMPARABLE = "job_comparable"
WHOLE_INVOICE = "Whole sub invoice (all lines)"

# Trades in vendor_bill_lines.csv -> (label, default 3-digit cost code name).
# Tile goes under Flooring (Jason's cost code rule). No trade maps to
# "Painting": paint is split into Interior / Exterior by scope item.
TRADES = {
    "electrical": ("Electrical", "Electrical"),
    "plumbing": ("Plumbing", "Plumbing"),
    "hvac": ("HVAC", "HVAC"),
    "painting": ("Painting", "Interior Paint"),
    "drywall": ("Drywall", "Drywall"),
    "flooring": ("Flooring", "Flooring"),
    "tile": ("Tile", "Flooring"),
    "finish_carpentry": ("Trim and Finish Carpentry", "Trim & Millwork"),
    "carpentry_framing": ("Framing and Carpentry", "Framing"),
    "lumber_building_materials": ("Lumber and Building Materials", "Framing"),
    "decking_railings": ("Decks and Railings", "Framing"),
    "glass_windows_doors": ("Windows, Doors and Glass", "Windows & Doors"),
    "hardware_fasteners": ("Hardware", "Hardware"),
    "cabinets": ("Cabinets", "Cabinetry"),
    "siding": ("Siding", "Siding & Trim"),
    "roofing": ("Roofing", "Roofing Materials"),
    "gutters": ("Gutters", "Gutters"),
    "masonry_concrete": ("Masonry and Concrete", "Masonry Materials"),
    "crawlspace": ("Crawlspace", "Crawlspace Work"),
    "insulation": ("Insulation", "Insulation Materials"),
    "demolition_hauling": ("Demolition and Hauling", "Demolition"),
    "general_labor": ("General Labor", "General Conditions"),
    "delivery": ("Trip and Delivery Charges", "General Conditions"),
    "excavation_sitework": ("Excavation and Sitework", "Concrete"),
    "other": ("Other", "Specialty Items"),
}
# Never anchors: permits notes and the like.
SKIP_TRADES = {"permits_fees"}

# ── Scope-item rules ─────────────────────────────────────────────────────────
# Per trade, in order: (scope item, regex, cost code override or None).
# The first rule whose regex matches the line text wins. Product lines from a
# supplier end in "(material)" so they never pool with a sub's installed price.
# Lines no rule catches land in "Other <trade>" (kept, but left out of prompts).

_R = [
    ("electrical", [
        ("Light fixture or bulb (material)", r"lighting|sconce|pendant|chandelier|fixture|bulb|\blamp\b|^(afx|savoy|crystorama|kuzco|capital|millennium|bellevue|satco|elegant|visual comfort|hinkley|kichler)", None),
        ("Trip / dispatch / service call minimum", r"dispatch|trip charge|service call|minimum charge|min(imum)? job", None),
        ("Panel, breaker or service work", r"\bpanel|breaker|service upgrade|\bmeter\b|sub-?panel|feeder|amp service|surge", None),
        ("Smoke / CO detector", r"smoke|carbon monoxide|\bco detector", None),
        ("Recessed / can light", r"recessed|can light|wafer|pot light|\bcans?\b", None),
        ("Ceiling fan", r"ceiling fan|fan install|install.*\bfan\b", None),
        ("Exhaust / bath fan", r"exhaust|bath fan|vent fan|ventilation fan", None),
        ("Under-cabinet / LED tape lighting", r"under ?-?cabinet|led strip|tape light|cabinet led|\bled\b.*cabinet|picture light|bookshel|art light", None),
        ("Doorbell / low voltage / data", r"doorbell|low voltage|\bdata\b|cat ?6|network|camera|\btv\b|speaker", None),
        ("Appliance circuit or hookup", r"dishwasher|disposal|\brange\b|dryer|washer|microwave|water heater|disconnect|oven|cooktop|hood|mini ?split|hvac|ev charger|mirror", None),
        ("Receptacle / switch / device", r"receptacle|outlet|switch|device|gfci|dimmer|\busb\b|cover plate|junction box", None),
        ("Light fixture install", r"fixture|pendant|chandelier|sconce|vanity light|lighting|lantern|flood ?light|landscape", None),
        ("Circuit / wiring run", r"circuit|nmb|romex|home run|wiring|rewire|\bwire\b|trench", None),
        ("Rough-in / trim-out package", r"rough|trim ?-?out|added scope|scope", None),
        ("Change order (electrical, mixed)", r"change order", None),
    ]),
    ("plumbing", [
        ("Shower valve rough-in (material)", r"^delta r1\d{4}|rough-?in valve|valve body|pressure balanc|thermostatic valve(?! trim)", None),
        ("Repair parts and small plumbing parts (material)", r"^delta rp|proflo|cartridge|escutcheon|drain kit|drain assembly|tub drain|stopper|p-?trap|supply line|angle stop|\bwaste\b", None),
        ("Shower / tub trim kit (material)", r"^(delta|brizo) t\d|trim kit|valve trim|diverter|tub spout|tub filler", None),
        ("Showerhead / hand shower / body spray (material)", r"showerhead|shower head|hand ?shower|body spray|shower arm|slide bar|rain", None),
        ("Kitchen faucet (material)", r"kitchen|pull ?-?down|pull ?-?out|bar faucet|pot filler|^delta 9\d{3}|^delta 19\d{2}", None),
        ("Bathroom faucet (material)", r"widespread|single hole|lav(atory)? faucet|bath(room)? faucet|^delta [23]\d{3}", None),
        ("Sink (material)", r"\bsink|basin|blanco|kraus|ruvati|shaws|elkay|farmhouse|lavatory", None),
        ("Tub (material)", r"\btub\b|soaking|duravit|alcove|free ?standing", None),
        ("Toilet (material)", r"toilet|^toto|\bseat\b|bidet|^american standard 3|\btank\b", None),
        ("Faucet / fixture trim, model only (material)", r"^(delta|moen|kohler|brizo|signature hardware|american standard|pfister|grohe|hansgrohe|rohl|newport brass|dxv|victoria|altair|california faucets|amerock|deltana)\b", None),
        ("Water heater replacement", r"water heater|tankless|navien|rheem|bradford", None),
        ("Sewer / water main line", r"sewer|main line|water main|water line|yard line|ejector|pump", None),
        ("Rough-in / trim-out or re-pipe package", r"rough[ -]?in|re-?pipe|repipe|trim out|trim-out", None),
        ("Toilet pull / reset / repair", r"toilet|wax ring|flange", None),
        ("Leak diagnosis / repair", r"leak|diagnos|dispatched|inspect", None),
        ("Appliance hookup (dishwasher, ice maker, washer)", r"dishwasher|disposal|ice maker|washer|barometric|refrigerator", None),
        ("Sink / faucet install", r"sink|faucet|lavatory|vanity", None),
        ("Shut-off / supply / valve repair", r"shut ?-?off|supply line|angle stop|pressure|valve|spigot|hose bib", None),
        ("Gas line (plumber)", r"\bgas\b", "Gas Line Work"),
        ("Change order (plumbing, mixed)", r"change order|install|repair", None),
    ]),
    ("hvac", [
        ("HVAC system install (heat pump, furnace, mini split)", r"air conditioner|furnace|heat pump|mini ?split|air handler|\bcoil\b|condenser|\bsystem\b", None),
        ("Gas line run", r"gas line|gas to|run gas|\bgas\b", "Gas Line Work"),
        ("Dryer vent", r"dryer vent", None),
        ("Refrigerant leak search / repair", r"refrigerant|leak", None),
        ("Flue / venting repair", r"\bflue\b", None),
        ("Dehumidifier ducting", r"dehumidifier", "Crawlspace Work"),
        ("Ductwork, supply or return", r"duct|supply|return|diffuser|register|grill|vent", None),
        ("HVAC service call / diagnostic", r"service|diagnos|tune|maintenance|repair|install", None),
    ]),
    ("painting", [
        ("Paint (material)", r"gallon|\bgal\b|quart|primer|sherwin|benjamin moore|behr|valspar|\bpaint\b", None),
        ("Cabinet painting / refinish", r"cabinet|hood|vanity|built-?in|bookcase|shelves", None),
        ("Deck / fence stain", r"\bdeck\b|fence|stain deck|stair treads", "Exterior Paint"),
        ("Exterior paint - siding, trim, elevations", r"siding|exterior|elevation|hardie|soffit|fascia|shutter|right side|left side|front elevation|\brear\b|porch|garage door|duration exterior", "Exterior Paint"),
        ("Drywall repair and paint", r"drywall repair|drywall patch|standard drywall|patches|hang and finish|framing|drywall around", "Drywall"),
        ("Interior repaint - bath, laundry, closet, small room", r"bath|powder|laundry|closet|water closet|mudroom|foyer|entry|pantry|nook|stair", None),
        ("Interior repaint - bedroom, living, kitchen, standard room", r"bedroom|living|kitchen|dining|\bden\b|family|office|gym|hall|room|bonus|loft|study", None),
        ("Door paint / stain", r"\bdoors?\b", None),
        ("Trim / baseboard paint or install", r"trim|baseboard|shoe molding|crown", None),
        ("Paint change order / touch-up / trip", r"change order|touch ?-?up|trip|min job|repaint|reprime", None),
        ("Interior repaint - bedroom, living, kitchen, standard room", r"ceiling|walls", None),
    ]),
    ("drywall", [
        ("Drywall patch / repair", r"repair|patch|float|crack", None),
        ("Hang and finish - room or area", r"hang|finish|turn-?key|install|sheetrock|drywall", None),
    ]),
    ("flooring", [
        ("Flooring minimum / trip / freight", r"minimum|trip charge|freight", None),
        ("Move appliances or furniture", r"\bmove\b", "General Conditions"),
        ("Floor demo / take-up and disposal", r"take up|demo|remove|disposal|tear", None),
        ("Flush floor vents", r"flush.*vent|\bvents?\b", None),
        ("Subfloor prep / leveling / plywood", r"subfloor|level|plywood|underlayment|moisture barrier|floor prep|ply install|cdx|grind", None),
        ("Hardwood sand and finish", r"\bsand(ing)?\b|refinish|screen|recoat|buff|finish", None),
        ("Hardwood lace-in / patch / repair", r"lace|patch|repair|replace", None),
        ("Hardwood install (nail-down or glue-down)", r"install.*(nail|glue|hardwood|solid)|hardwood install", None),
        ("Floating floor / LVP / laminate install", r"install.*(float|vinyl|lvp|evp|laminate|plank)|(vinyl|evp|lvp|laminate).*install|\bevt\b", None),
        ("Carpet install", r"carpet.*(install|step)|install.*carpet|stretch|retuck", None),
        ("Stair nosing / treads / stair work", r"stair|tread", None),
        ("Transitions and floor trim (material)", r"reducer|threshold|t[ -]?mold|quarter round|\bshoe\b|baby thresh|end cap|stair nose|nosing", None),
        ("Adhesive and sundries (material)", r"adhesive|glue|caulk|tape|grout|poly\b|moisture|sausage", None),
        ("Hardwood flooring (material)", r"oak|heart pine|hickory|maple|walnut|\bselect\b|#\d common|character|hardwood|pine", None),
        ("Carpet and pad (material)", r"carpet|\bpad\b|cushion|groundwork|smartcushion", None),
        ("LVP / vinyl / laminate flooring (material)", r"coretec|lvp|vinyl|laminate|harbor plank|resurge|avery grove|lunge plank|serenity|impressions|plank|florz|\blam\b", None),
        ("Misc flooring labor", r"labor|service|\bcut\b|toe kick", None),
    ]),
    ("tile", [
        ("Tile demo / removal", r"demo|removal|remove|tear", "Demolition"),
        ("Grout, thinset and setting products (material)", r"hydroment|sanded grout|unsanded|grout \d|\d+ ?lb|thinset|flexcolor|sealer|porous|ram board|cmt brd|cement board|screws|shower pan|membrane|kerdi", None),
        ("Tile (material)", r"\btile\b|stone|marble|porcelain|ceramic|mosaic", None),
        ("Shower floor tile (mosaic / small format)", r"shower floor|mosaic|penny|hex", None),
        ("Shower / tub wall tile", r"shower wall|tub wall|surround|shower\b", None),
        ("Backsplash tile", r"backsplash", None),
        ("Niche / shelf / bench", r"niche|shelf|bench|seat", None),
        ("Bullnose / edge trim", r"bullnose|pencil|schluter|\bedge|metal trim|\btrim\b", None),
        ("Linear drain", r"linear dr|drain", None),
        ("Waterproofing / pan / backer prep", r"waterproof|kerdi|membrane|\bpan\b|cement board|backer|leveling|level", None),
        ("Window / curb / threshold tile", r"window|curb|threshold|saddle", None),
        ("Grout / regrout / tile repair", r"grout|crack|repair|re-?set|loose|replace", None),
        ("Setting materials (sub-supplied)", r"setting material|thinset|mortar", None),
        ("Floor tile", r"\bfloor", None),
        ("Cover / protect floors", r"cover|protect", None),
    ]),
    ("finish_carpentry", [
        ("Miratec trim board (material)", r"miratec", None),
        ("PVC trim board (material)", r"\bpvc\b|azek|versatex|royal ?trim", None),
        ("Primed finger-joint board (material)", r"\d+x\d+x\d+.*(prmd|primed|\bfj\b)|(prmd|primed).*\bp?fj\b", None),
        ("Molding - base, shoe, casing, crown, stool (material)", r"\bwm\d|base shoe|\bbase\b|casing|crown|stool|brickmo|cove|quarter round|mould|molding|\bpfj\b|prmd|\b\d{3,4} pfj", None),
        ("Boards - pine, poplar, T&G (material)", r"t&g|v-?joint|poplar|pine|\bsyp\b|board|primed|\bfj\b|\d+x\d+x\d+", None),
        ("Shoe molding / baseboard install", r"shoe ?mold|shoemold|baseboard|\bbase\b", None),
        ("Casing / cased opening / jambs", r"casing|cased|archway|jamb", None),
        ("Built-ins / shelving / closet organizers / mantel", r"built ?-?in|shelv|closet|pantry|organizer|mantel|bookshel|cubb|bench|concealment", None),
        ("Crown molding", r"crown", None),
        ("Wainscot / paneling / shiplap", r"wainscot|panel|shiplap|board and batten|beadboard", None),
        ("Stair parts / railing", r"stair|tread|baluster|newel|handrail", None),
        ("Trim carpentry labor (whole job)", r"labor|trim|install|draw|description of work|box", None),
    ]),
    ("carpentry_framing", [
        ("Carpentry labor (hourly)", r"\bhours?\b|man hours", None),
        ("Subfloor / plywood replacement", r"subfloor|plywood|overlay|cdx|sheet ply", None),
        ("Fur out wall", r"fur(red)? ?-?out|furring", None),
        ("Pocket door install / framing", r"pocket door", None),
        ("Blocking", r"blocking", None),
        ("Fireplace reframe", r"fireplace|chimney", None),
        ("Attic access", r"attic", None),
        ("Framing labor (whole job or change order)", r"fram|ceiling|roof|wall|labor|change order|structural", None),
    ]),
    ("lumber_building_materials", [
        ("Sheet goods - OSB / plywood / lauan (material)", r"osb|plywood|lauan|sheath|cdx|\bply\b|extira", None),
        ("Treated lumber (material)", r"\btrt\b|treated|grd c[on]t|ground contact|^\d+x\d+x\d+(\s*ft\.?)?\s+pt\b", None),
        ("PVC / cedar boards (material)", r"\bpvc\b|cedar", None),
        ("Timbers / beams / LVL (material)", r"\b(4x1[02]|4x8|6x6|6x8)\b|beam|lvl|glulam|timber|4x12|\bfir\b", None),
        ("Studs / KD dimensional lumber (material)", r"\bkd\b|spf|syp|stud|#2|e&cb|dimensional lumber|prime lumber", None),
        ("Flush vents (material)", r"vent", "Flooring"),
        ("Material reimbursement / pickup (sub)", r"reimburse|material", None),
    ]),
    ("decking_railings", [
        ("Deck fasteners, clips and plugs (material)", r"clip|screw|fastener|epxy|epoxy|plug", "Hardware"),
        ("Composite deck boards (material)", r"trex|timbertech|azek|armadillo|composite|cinn cove|castle gate|\bsoe\b|\bgrv\b|evolution", None),
        ("Aluminum railing kit / stair rail (material)", r"rail kit|stair rail|\blevel\b|\bstair\b|post|c/g|lincoln|rail", None),
        ("Railing install (labor)", r"railing", None),
        ("Deck build / repair (labor)", r"deck|frame|footing|stair|louver|labor", None),
    ]),
    ("glass_windows_doors", [
        ("Shower glass door or panel", r"shower door|shower glass|frameless|glass panel|\bshower\b", "Shower Glass"),
        ("Door / window install (labor)", r"install|framing mod|labor", None),
        ("Window screens (material)", r"screen", None),
        ("Door lever / passage / entry hardware (material)", r"passage|privacy|lever|knob|handleset|deadbolt|schlage|kwikset|emtek|baldwin", "Hardware"),
        ("Patio / sliding door unit (material)", r"patio|slider|sliding|french", None),
        ("Exterior door unit (material)", r"exterior|entry|fiberglass|\bfg\b|\bfir\b|steel door|dyke|huttig|db flush", None),
        ("Interior door (material)", r"interior|bifold|\bhc\b|\bsc\b|6pn|logan|louver|slab|prehung|doors?;", None),
        ("Window unit (material)", r"window|casement|sgl-?hung|single hung|double hung|picture|transom|fixed|\bsdl\b|\bdbl\b|woodwind", None),
    ]),
    ("hardware_fasteners", [
        ("Gutter / downspout parts (material)", r"elbow|downspout|gutter", "Gutters"),
        ("Cabinet knob / pull (material)", r"cabinet|knob|\bpull\b|top knobs|amerock|franklin brass|bar pull|tk\d", None),
        ("Door lever / passage / entry hardware (material)", r"passage|privacy|lever|schlage|kwikset|emtek|baldwin|handleset|deadbolt|door stop|deltana|hinge|egress", None),
        ("Bath accessories - towel bar, ring, tissue holder (material)", r"^delta (7|4|1)\d{3}|^moen|towel|tissue|robe hook|toilet paper|bath acc", "Plumbing"),
        ("Joist hangers / connectors / structural hardware (material)", r"hgus|hhus|h2\.5|\blus\d|\bsu[rl]\d|\baba\d|\bssa\d|ssna|hanger|simpson|connector|brkt|bracket|post base|strap|\btie\b|foot block|t10300", None),
        ("Deck fasteners / screws / clips (material)", r"hidden fastener|plugs|screw|clip|joist tape|fascia scr|plug tool", None),
        ("Nails and fasteners (material)", r"nail|fastener|staple", None),
    ]),
    ("cabinets", [
        ("Vanity (material)", r"vanit(y|ies)|james martin|^signature hardware|ronbow|wyndham", None),
        ("Cabinet hardware (material)", r"^(top knobs|emtek|amerock|franklin brass)|\bknob\b|\bpull\b", "Hardware"),
        ("Cabinet hardware install", r"hardware|pulls?\b|knobs?\b|drilled", None),
        ("Cabinet refinish / paint", r"refinish|paint|coating|color match", "Interior Paint"),
        ("Custom build / modify cabinet", r"built|modify|rework|cut down|reworked|holes", None),
        ("Cabinet install labor", r"install|set\b|reinstall|cabinet|labor|vanit", None),
    ]),
    ("siding", [
        ("Housewrap / sheathing (material)", r"housewrap|\bwrap\b|sheath", None),
        ("Soffit (material)", r"soff|\bsof\b", None),
        ("J-channel / coil / siding accessories (material)", r"j ?chan|trim coil|coil|corner|starter|utility trim|elbow|oscp|awop|cw230|mvj|\bal[s]?\b", None),
        ("Vinyl siding (material)", r"\bd[45]\b|clapboard|\broy\b|\bct\b|mainstreet|vinyl|resident", None),
        ("Fiber cement trim board (material)", r"\bhld\b|trim", None),
        ("Fiber cement siding / panel (material)", r"\bjh\b|hardie|plank|allura|\blap\b|panel", None),
        ("Siding install (labor)", r"install|boxing|siding|service|labor", None),
    ]),
    ("roofing", [
        ("Roof replacement (shingle or metal)", r"roofing installed|roofing installation|metal roof(ing)? install|replace roof|re-?roof", None),
        ("Flashing / chimney / wall reflash", r"flash", None),
        ("Roof repair (small)", r"repair|vent|recover|satel|patch|leak", None),
    ]),
    ("gutters", [
        ("Gutter guards", r"guard", None),
        ("Gutter repair / clean / reattach", r"repair|patch|clean|attach|move downspout|reattach", None),
        ("Gutters and downspouts (install)", r"gutter|downspout|coil|elbow|mitre|end cap", None),
    ]),
    ("masonry_concrete", [
        ("Bagged concrete / mortar (material)", r"concrete mix|handicrete|mortar mix|\bbag\b|\d+#", "Concrete"),
        ("Pressure washing", r"pressure wash", None),
        ("Pavers", r"paver", None),
        ("Concrete driveway / pad / flatwork", r"driveway|concrete pad|\bslab|sidewalk|walkway|pour", "Concrete"),
        ("Masonry steps / stoop", r"\bsteps?\b|stoop|stair", None),
        ("Footings / foundation / block", r"footer|footing|foundation|\bblock", "Concrete"),
        ("Chimney / fireplace masonry", r"chimney|fireplace", None),
        ("Stone veneer / stone repair", r"\bstone", None),
        ("Brick veneer / brick infill or repair", r"brick|veneer", None),
        ("Retaining / garden / fence wall", r"retaining|\bwall", None),
        ("Grading / dirt / haul", r"grad|dirt|excavat|haul|gravel", "Concrete"),
    ]),
    ("crawlspace", [
        ("Crawlspace poly (material)", r"\bpoly\b|6 ?mil", None),
        ("Foundation vent sealing", r"seal.*vents?|foundation vents?|secure.*vents?|penetration", None),
        ("Dehumidifier ducting", r"duct", "HVAC"),
        ("Crawlspace dehumidifier", r"dehumidifier", None),
        ("Crawlspace vapor barrier / encapsulation", r"vapor barrier|encapsul|partition", None),
        ("Crawlspace clean-out / debris removal", r"clean ?-?out|debris", None),
        ("Crawlspace drain / sump", r"drain|sump", None),
        ("Fungal / mold treatment", r"fungal|mold|treatment", None),
        ("Crawlspace outlet for dehumidifier", r"outlet|electrical", None),
        ("Crawlspace insulation", r"insulation", None),
        ("Crawlspace structural - girder, piers, joists, sill", r"girder|pier|joist|sister|\bsill|structural|support|jack", None),
    ]),
    ("insulation", [
        ("Insulation removal", r"remove", None),
        ("Spray foam (open-cell)", r"spray|open-cell|easyseal|\bses\b|huntsman", None),
        ("Blown attic insulation", r"loosefill|blown|jetstream", None),
        ("Crawl / floor batts", r"crawl|floor|pin up", None),
        ("Wall / ceiling batts", r"batt|ecobatts|r-\d\d|ceiling|wall", None),
    ]),
    ("demolition_hauling", [
        ("Dumpster haul / swap (with tonnage)", r"dumpster|tonnage|swap", "Cleanup & Disposal"),
        ("Dump trailer site service", r"dump trailer|site service|smashing", "Cleanup & Disposal"),
        ("Crawlspace clean-out fee", r"clean ?-?out", "Crawlspace Work"),
        ("Floor demo / take-up", r"floor|carpet|hardwood|take up|\btile", None),
        ("Exterior demo - deck, wall, chimney, structure", r"deck|greenhouse|brick wall|chimney|exterior|porch", None),
        ("Interior demo - rooms, drywall, cabinets", r"demo|removed|remove|tear|wainscot", None),
    ]),
    ("general_labor", [
        ("Labor (hourly crew rate)", r"hour|\bhrs?\b", None),
        ("Move appliances or furniture", r"\bmove\b", None),
        ("Material handling fee", r"handling", None),
        ("Punch list / misc labor", r"labor|punch|misc|\bcut\b|repair|level", None),
    ]),
    ("delivery", [
        ("Trip / dispatch charge", r"dispatch|trip", None),
        ("Freight / delivery / material pickup", r"freight|deliver|pick ?up|fuel", None),
    ]),
    ("excavation_sitework", [
        ("Trenching / excavation", r"trench|excavat|cut ground|dig", None),
        ("Grading", r"grad", None),
        ("Tree removal", r"tree", None),
    ]),
    ("other", [
        ("Mirror (material)", r"mirror|uttermost", "Specialty Items"),
        ("Range hood (material)", r"range hood|hood insert|zline", "Appliance Selection"),
    ]),
]
SCOPE_RULES = {t: [(name, re.compile(rx, re.I), cc) for name, rx, cc in rules] for t, rules in _R}

# Lines that are money movement, not work: never anchors.
SKIP_LINE_RE = re.compile(
    r"customer deposit|\bdeposit\b|received as payment|payment on account|bottom line|price adjustment|"
    r"\bcredit\b|refund|\bdraw\b|progress labor|^\s*warranty\s*$|^\*\*phase", re.I)


def trade_label(trade):
    return TRADES.get(trade, (trade.replace("_", " ").title(), None))[0]


def default_cost_code(trade):
    return TRADES.get(trade, (None, "Specialty Items"))[1]


def other_item(trade):
    return f"Other {trade_label(trade).lower()}"


MATERIAL_SUFFIX = "(material)"
_DATEISH_RE = re.compile(r"^[a-z]{3,9}\.? \d{1,2},? \d{4}$|^[\d/ -]+$|^install$|^repair$|^labor$|^change order$", re.I)


def _heads(text):
    """The line's heading first (before the first " | ", or its first 80
    characters), then the whole line. A long scope paragraph mentions many
    things; its heading says what the line is."""
    t = " ".join(str(text or "").split()).lower()
    parts = [p.strip() for p in t.split(" | ") if p.strip()]
    head = parts[0] if parts else t
    if len(parts) > 1 and (_DATEISH_RE.match(head) or len(head) < 4):
        head = parts[1]
    if len(parts) <= 1:
        head = t[:80]
    return [head, t] if head != t else [t]


def classify(trade, text, source=None):
    """(scope item, cost code) for one line.

    source: "sub" never lands in a "(material)" item; "supplier" only lands
    in one (a supplier sells products, not installs); "mixed" or None tries
    every rule in order. The heading is tried against every rule before the
    whole line is. No match -> "Other <trade>" ("... (material)" for a
    supplier line)."""
    rules = SCOPE_RULES.get(trade, [])
    if source == "sub":
        rules = [r for r in rules if not r[0].endswith(MATERIAL_SUFFIX)]
    elif source == "supplier":
        rules = [r for r in rules if r[0].endswith(MATERIAL_SUFFIX)]
    for t in _heads(text):
        for name, rx, cc in rules:
            if rx.search(t):
                return name, cc or default_cost_code(trade)
    other = other_item(trade) + (f" {MATERIAL_SUFFIX}" if source == "supplier" else "")
    return other, default_cost_code(trade)


# ── Boards: per-piece prices become per-LF ───────────────────────────────────
# "2X4X16", "5/4X6X16", "1X8X18'", "2X4X104-5/8" (a stud, length in inches),
# "1x10 in. x 8 ft" (how the estimators name a board).
_DIM = r"(\d+(?:-\d+/\d+|/\d+|\.\d+)?)"
_INCH = r"\s*(?:in\.?|\")?\s*"
_BOARD_RE = re.compile(r"(?<![\d/.-])" + _DIM + _INCH + r"[xX*]" + _INCH + _DIM + _INCH + r"[xX*]\s*" + _DIM
                       + r"\s*(ft\b|foot|feet|'|in\.?|\")?", re.I)
_NOMINAL_RE = re.compile(r"(?<![\d/.-])(\d+(?:/\d+)?)" + _INCH + r"[xX]" + _INCH + r"(\d+(?:/\d+)?)(?![\d/]|\s*(?:ft\b|'|-))", re.I)
_PLAIN_LEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:-?\s*ft\b|-?\s*foot|\s*feet|')", re.I)


def _frac(s):
    s = s.strip()
    if "-" in s:
        whole, part = s.split("-", 1)
        return float(whole) + _frac(part)
    if "/" in s:
        a, b = s.split("/", 1)
        return float(a) / float(b) if float(b) else 0.0
    return float(s)


def board_dims(text):
    """(nominal size like "2x4", length in feet or None) from a board's name;
    (None, None) when it names no thickness x width. A length outside 4-24 ft
    is treated as not a board length (None)."""
    t = str(text or "")
    m = _BOARD_RE.search(t)
    if m:
        try:
            third = _frac(m.group(3))
        except (ValueError, ZeroDivisionError):
            return None, None
        unit = (m.group(4) or "").lower()
        if unit.startswith(("in", '"')) or (not unit and ("-" in m.group(3) or third > 24)):
            third = third / 12.0
        nominal = f"{m.group(1)}x{m.group(2)}"
        return nominal, (third if 4 <= third <= 24 else None)
    m2 = _NOMINAL_RE.search(t)
    if not m2:
        return None, None
    m3 = _PLAIN_LEN_RE.search(t)
    length = float(m3.group(1)) if m3 else None
    return f"{m2.group(1)}x{m2.group(2)}", (length if length and 4 <= length <= 24 else None)


# ── Detecting which cost codes a job touches ─────────────────────────────────
# Report / addendum words -> cost codes. Used to cut the anchor list down to
# the trades actually in the job. Deliberately generous: a stray extra trade
# costs a few lines of prompt, a missing one costs the anchor.
_DETECT = [
    ("Electrical", r"electric|outlet|receptacle|gfci|afci|breaker|\bpanel\b|wiring|\bwire|switch|light fixture|junction box|smoke detector|ceiling fan"),
    ("Plumbing", r"plumb|faucet|toilet|\bleak|drain|water heater|supply line|sewer|shut-?off|spigot|hose bib|\bsink|\btrap\b|water pressure|tpr"),
    ("HVAC", r"hvac|furnace|air handler|condens|\bduct|heat pump|refrigerant|air condition|\bfilter\b|thermostat|mini split|dryer vent"),
    ("Gas Line Work", r"\bgas\b|sediment trap|gas line"),
    ("Crawlspace Work", r"crawl|vapor barrier|dehumid|sump|\bpier|girder|moisture"),
    ("Roofing Materials", r"\broof|shingle|flashing|drip edge|boot|chimney cap"),
    ("Gutters", r"gutter|downspout"),
    ("Siding & Trim", r"siding|soffit|fascia|exterior trim|hardie|vinyl"),
    ("Exterior Paint", r"exterior paint|peeling|\bpaint|stain|caulk"),
    ("Interior Paint", r"interior paint|\bpaint|touch ?-?up|stain"),
    ("Windows & Doors", r"window|\bdoor|weather ?strip|screen|glass|sash|threshold"),
    ("Shower Glass", r"shower door|shower glass|shower enclosure"),
    ("Flooring", r"\bfloor|carpet|hardwood|vinyl|laminate|\btile|grout|lvp"),
    ("Drywall", r"drywall|sheetrock|ceiling stain|nail pop|\bcrack"),
    ("Trim & Millwork", r"\btrim\b|baseboard|casing|molding|moulding|shoe"),
    ("Framing", r"fram|joist|rafter|subfloor|\bstud|\brot\b|decay|\bdeck|handrail|\brail|stair|guard"),
    ("Masonry Materials", r"brick|mortar|masonry|\bstone|chimney|tuckpoint|repoint"),
    ("Concrete", r"concrete|\bslab|walkway|\bpatio|stoop|\bsteps?\b"),
    ("Insulation Materials", r"insulat|\battic"),
    ("Cabinetry", r"cabinet|vanity"),
    ("Hardware", r"hardware|\bknob|\block|deadbolt|latch|hinge|towel bar"),
    ("Demolition", r"debris|demo|remove|haul"),
    ("Cleanup & Disposal", r"debris|haul|disposal|dumpster"),
]
_DETECT_RE = [(cc, re.compile(rx, re.I)) for cc, rx in _DETECT]


def detect_cost_codes(text):
    """The cost codes whose words show up in the text (a repair addendum, a
    site visit's scope items). Empty text -> empty set."""
    t = str(text or "")
    return {cc for cc, rx in _DETECT_RE if rx.search(t)}


# ── Loading ──────────────────────────────────────────────────────────────────

def _num(v):
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


@functools.lru_cache(maxsize=4)
def load_anchors(path=ANCHORS_CSV):
    """Every rate_anchors.csv row as a dict, numbers as floats. A missing or
    broken file gives () and a log line - never fatal."""
    try:
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
    except OSError:
        print(f"Rate anchors: {path} not found - estimating without rate anchors")
        return ()
    out = []
    for r in rows:
        for k in ("lines", "jobs", "low", "high", "typical", "recent"):
            r[k] = _num(r.get(k))
        if r.get("anchor_id") and r.get("recent"):
            out.append(r)
    return tuple(out)


def anchors_for(cost_codes=None, path=ANCHORS_CSV, include_other=False):
    """Anchors whose cost code is in cost_codes (None = all of them)."""
    rows = load_anchors(path)
    if cost_codes is not None:
        rows = [r for r in rows if r["cost_code"] in cost_codes]
    if not include_other:
        rows = [r for r in rows if not r["scope_item"].startswith("Other ")]
    return list(rows)


# ── Prompt text ──────────────────────────────────────────────────────────────

def _money(v):
    if v is None:
        return "?"
    return f"${v:,.2f}" if v < 100 else f"${v:,.0f}"


def anchor_line(r, examples=True):
    """One anchor as one line of prompt text."""
    if r["kind"] == UNIT_RATE:
        what = f"per {r['unit']}"
    else:
        what = "job comparable"
    rng = (f"range {_money(r['low'])}-{_money(r['high'])}, typical {_money(r['typical'])}"
           if r["lines"] and r["lines"] > 1 else "1 line")
    n = f", {int(r['lines'])} lines" if r["lines"] and r["lines"] > 1 else ""
    return (f"{r['anchor_id']} | {r['cost_code']} | {r['scope_item']} | {what} | "
            f"most recent {_money(r['recent'])} ({r['recent_date']}, {r['recent_vendor']}) | {rng}{n} | {r['source']}"
            + (f" | e.g. {r['example']}" if examples and r.get("example") else ""))


def prompt_block(cost_codes=None, path=ANCHORS_CSV, title="RATE ANCHORS", examples=True, min_lines=1):
    """The anchors for these cost codes as one block of prompt text, grouped by
    cost code. "" when there are none. examples=False with min_lines=2 is the
    compact form, for when every trade has to go."""
    rows = [r for r in anchors_for(cost_codes, path) if (r["lines"] or 0) >= min_lines]
    if not rows:
        return ""
    rows.sort(key=lambda r: (r["cost_code"], r["kind"] != UNIT_RATE, -(r["lines"] or 0), r["scope_item"]))
    scope = ("for this job's trades: " + ", ".join(sorted(cost_codes))) if cost_codes is not None else "all trades"
    head = (f"===== {title} ({scope}) =====\n"
            "Real costs to Owners Choice Construction from its own vendor bills and receipts, BEFORE OCC's markup "
            "(subs x 1.45, materials x 1.65 are applied by code). Use the MOST RECENT price as the anchor; the range "
            "shows the spread. \"per EA/SF/LF/HR\" rows are unit rates. A \"job comparable\" is what one lump-sum "
            "line or one whole sub invoice cost - compare a whole sub visit to it, never multiply it by a quantity. "
            "Source: sub = a subcontractor's price; supplier = a store receipt, sales tax included (material cost); "
            "mixed = a supply-and-install vendor.")
    return head + "\n" + "\n".join(anchor_line(r, examples) for r in rows)


# ── The range check ──────────────────────────────────────────────────────────
# Run after Claude's draft and the Home Depot catalog step, before writing.
# Code, not AI: each flagged line gets an internal review note (never
# client-facing) on its group. Nothing is repriced.

_LEN_FT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:ft\b|foot|feet|')", re.I)


def _unit_family(unit_text):
    u = str(unit_text or "").strip().lower()
    if re.search(r"sq\.? ?ft|\bsf\b|square f", u):
        return "SF"
    if re.search(r"lin(ear)?\.? ?f|\blf\b", u):
        return "LF"
    if re.search(r"\bhrs?\b|hour", u):
        return "HR"
    if re.search(r"sheet", u):
        return "SHEET"
    if re.search(r"\bgal", u):
        return "GAL"
    if re.search(r"\bbag", u):
        return "BAG"
    if re.search(r"\bbox", u):
        return "BOX"
    if re.search(r"\broll", u):
        return "ROLL"
    if re.search(r"\bea\b|each|piece|\bpc|unit|board|kit|fixture|set|door|window|^$", u):
        return "EA"
    return None


def _range_for(r):
    """(low, high, how) to test against. Fewer than 3 lines is too thin for a
    real range, so it widens by 25% around what there is."""
    lo, hi = r["low"] or r["recent"], r["high"] or r["recent"]
    if (r["lines"] or 0) >= 3:
        return lo, hi, f"{int(r['lines'])} lines, {_money(lo)}-{_money(hi)}"
    return lo * 0.75, hi * 1.25, f"only {int(r['lines'] or 1)} line(s) at {_money(lo)}-{_money(hi)}, +/-25%"


def _trades_for_cost_code(cost_code, rows):
    return {r["trade"] for r in rows if r["cost_code"] == cost_code}


def _best_anchor(rows, trades, text, kind, unit=None, cost_code=None, source=None):
    """The anchor row for this text: classify it under each trade the cost
    code covers and take the first scope item that has an anchor of this kind.
    Per-LF board anchors carry the nominal size ("... - 2x4"), tried first."""
    nominal, _ = board_dims(text)
    for trade in sorted(trades):
        item, _ = classify(trade, text, source)
        if item.startswith("Other "):
            continue
        names = ([f"{item} - {nominal}"] if nominal and unit == "LF" else []) + [item]
        for name in names:
            for r in rows:
                if r["trade"] == trade and r["scope_item"] == name and r["kind"] == kind \
                        and (unit is None or r["unit"] == unit) and (cost_code is None or r["cost_code"] == cost_code):
                    return r
    return None


def _scope_line_count(description):
    return sum(1 for ln in str(description or "").splitlines() if ln.strip().startswith("-"))


def _cost_note(what, cost, r, lo, hi, how):
    side = "below" if cost < lo else "above"
    return (f"Rate anchor check: {what} at {_money(cost)} cost is {side} the anchor range for "
            f"'{r['scope_item']}' ({r['anchor_id']}: most recent {_money(r['recent'])} on {r['recent_date']} "
            f"from {r['recent_vendor']}; {how}). Check before sending.")


def check_group(group, rows):
    """Review notes for one v2 cost group (estimate_v2_draft schema). Returns a
    list of strings; [] when everything is inside its range or has no anchor."""
    notes = []
    cc = str(group.get("cost_code") or "").strip()
    trades = _trades_for_cost_code(cc, rows)
    if not trades:
        return notes
    title = str(group.get("title") or "")
    desc = str(group.get("description") or "")

    sub = _num(group.get("sub_scope_price")) or 0
    if sub > 0:
        r = None
        if _scope_line_count(desc) <= 1:   # one scope item: compare to that item's lump lines
            r = _best_anchor(rows, trades, f"{title} | {desc}", JOB_COMPARABLE, cost_code=cc, source="sub")
        if r is None:                       # a bundled visit: compare to whole sub invoices
            cands = [x for x in rows if x["trade"] in trades and x["scope_item"] == WHOLE_INVOICE]
            r = max(cands, key=lambda x: x["lines"] or 0) if cands else None
        if r is not None:
            lo, hi, how = _range_for(r)
            if not lo <= sub <= hi:
                notes.append(_cost_note("Sub price", sub, r, lo, hi, how))

    for line in group.get("material_lines") or []:
        item = str(line.get("item") or "")
        cost = _num(line.get("unit_cost")) or 0
        if cost <= 0 or "allowance" in item.lower() or line.get("allowance") is True:
            continue
        fam = _unit_family(line.get("unit"))
        r = _best_anchor(rows, trades, item, UNIT_RATE, unit=fam, source="supplier") if fam else None
        if r is None and fam == "EA":   # sold by the piece, anchored per LF: needs the length
            length = board_dims(f"{item} {line.get('unit') or ''}")[1]
            if not length:
                m = _LEN_FT_RE.search(f"{item} {line.get('unit') or ''}")
                length = float(m.group(1)) if m and 4 <= float(m.group(1)) <= 24 else None
            per_lf = _best_anchor(rows, trades, item, UNIT_RATE, unit="LF", source="supplier") if length else None
            if per_lf is not None:
                r, cost, item = per_lf, cost / length, f"{item} (per LF)"
        if r is None:
            continue
        lo, hi, how = _range_for(r)
        if not lo <= cost <= hi:
            notes.append(_cost_note(f"Material '{item}'", cost, r, lo, hi, how))
    return notes


def check_estimate(estimate, path=ANCHORS_CSV):
    """Run the range check over a v2 estimate. Sets group["anchor_review_notes"]
    on every group (so a re-run replaces, never stacks) and returns the count
    of notes. Never raises - a bad anchor file must not stop an estimate."""
    try:
        rows = load_anchors(path)
        total = 0
        for group in (estimate or {}).get("cost_groups", []) or []:
            notes = check_group(group, rows) if rows else []
            group["anchor_review_notes"] = notes
            total += len(notes)
        return total
    except Exception as e:   # reporting only
        print(f"Rate anchors: range check skipped ({type(e).__name__}: {e})")
        return 0
