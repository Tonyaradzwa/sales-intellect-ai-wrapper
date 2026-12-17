"""Flask backend for parsing pasted text into structured line items via an agent.

Exposes:
    POST /parse    -> turn raw pasted text into new line items, using the Claude
                      Agent SDK (search_products / generate_next_product_code /
                      submit_result tools) instead of a single big JSON-in JSON-out
                      prompt
    POST /confirm  -> write the (possibly staff-edited) line items to Sales Intellect

Run with:
    export SI_API_TOKEN=your_si_token
    export ANTHROPIC_API_KEY=your_anthropic_key
    python server.py

Requires the Claude Code CLI on PATH (the Agent SDK drives it as a subprocess):
    npm install -g @anthropic-ai/claude-code
"""

import asyncio
import difflib
import hashlib
import hmac
import json
import os
import re
import subprocess
import threading
import time
import uuid
from datetime import date, datetime

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, create_sdk_mcp_server, query, tool
from flask import Flask, jsonify, request

import actions
import events
import grn_store
import job_store
import timing
from client import SalesIntellectClient
from lfu_cache import LFUCache

MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5")
SEARCH_RESULT_LIMIT = 10
DEPLOY_WEBHOOK_SECRET = os.environ.get("DEPLOY_WEBHOOK_SECRET")
DEPLOY_TRIGGER_SCRIPT = os.environ.get(
    "DEPLOY_TRIGGER_SCRIPT", "/home/ec2-user/app/deploy/trigger_deploy.sh"
)

app = Flask(__name__)


@app.before_request
def _bind_attempt_id():
    # The Streamlit app sends its attempt_id as X-Request-ID; binding it here
    # puts it on every events.log / timings.log line this request writes
    # (client.py's Sales Intellect API calls included). Background threads re-bind it themselves.
    events.bind(attempt_id=request.headers.get("X-Request-ID"))


@app.after_request
def _echo_attempt_id(response):
    attempt_id = events.current("attempt_id")
    if attempt_id:
        response.headers["X-Request-ID"] = attempt_id
    return response


@app.teardown_request
def _unbind_attempt_id(exc):
    events.clear()


events.log_event("server_start", "api", version=events.app_version(), pid=os.getpid())

try:
    si_client = SalesIntellectClient()
except ValueError as e:
    si_client = None
    si_client_error = str(e)


STOCK_UPDATE_AGENT_PROMPT = """You are a data-entry assistant helping staff record \
stock received against EXISTING products in a point-of-sale catalog. You will be \
given raw, informal text (often copy-pasted from WhatsApp) describing stock \
received for one or more existing products. Every item you produce is a \
stock update against a product that already exists — you never create new \
products here.

For each distinct product mentioned in the text:
1. Call normalize_stock_line on the raw phrase FIRST, before searching. Product
   descriptions often end in a trailing number that is the quantity received —
   not part of the name — even when the description itself also contains a
   number earlier on (e.g. a size, like "120" in "Leotard Black 120 3": the "3"
   at the end is the quantity, "120" is part of the product description). This
   tool splits that reliably; use its returned name_query (not the raw phrase)
   as your search_products query, and use its returned quantity unless the
   message clearly states the quantity some other way.
2. Call search_products with that name_query to find candidate matches.
   search_products does tokenized matching (word order and extra leftover
   terms don't block a match), so a missing word like "Size" in the input
   (e.g. "Leotard Black 120" vs. the catalog's "Leotard Black Size 120") is
   still a valid match; don't require exact wording. If the first search
   doesn't return a strong, confident match, retry with a broader query —
   drop a trailing size number ("explorer vest navy 15" -> "explorer vest navy") or,
   if still nothing, the core noun/category ("explorer vest navy" -> "explorer vest").

   IMPORTANT — color and size are not safe to drop silently. Either one
   may be how this catalog tells apart real, separate products (e.g.
   "Swim Fin Blue-20391" vs. "Swim Fin-20390" vs. "Swim Fin
   Green-20392"; "Explorer Vest Navy 120" vs. "Explorer Vest Navy 130"). Before
   accepting any candidate found by a broadened query that dropped a
   color or size the user mentioned:
     - Check whether the catalog has OTHER products in the same family
       distinguished by that same color/size (e.g. the broader search
       turns up sibling products differing only by color or size).
     - If such siblings exist and NONE of them is the specific color/size
       the user mentioned, that exact variant most likely doesn't exist
       yet. Do NOT substitute a different-colored/sized sibling or the
       plain/generic product — call submit_result with matched_product_id
       set to null instead, so staff can be told it's missing.
     - Only accept a color/size-dropped match when there's no such
       sibling evidence — i.e. this product family has just one SKU
       regardless of color/size, so what the user typed was descriptive
       text, not a real variant selector.

   Examples:
     - "Swim fin blue 1", catalog only has "Swim Fin-20390" (no blue
       variant) -> flag it (matched_product_id: null).
     - "Swim fin 1" (no color mentioned), catalog has "Swim Fin-20390"
       -> confident match to Swim Fin-20390.
     - "Swim fin blue 2", catalog has "Swim Fin Blue-20391" -> confident
       match to that specific product, not the generic one.
3. If the text references a GROUP of products rather than one specific item (e.g.
   "all pink leotards", "all the Sbart ones", "all Extra Large"), search and
   identify EVERY matching product, then call submit_result once per matching
   product — all of them sharing the same raw_text phrase and the same quantity.
4. If you're confident of a single match, call submit_result with that product's
   id as matched_product_id.
5. If NO product reasonably matches, still call submit_result with
   matched_product_id set to null, so staff can be told it wasn't found. Do not
   skip the item and do not guess a wrong match just to fill the field.
6. Ignore filler lines that aren't product mentions at all (e.g. "Goods received").

Call submit_result exactly once for every line item / matching product you
process. Once you've handled the entire text, stop — don't produce any other
output.
"""

GOODS_RECEIVED_AGENT_PROMPT = """You are a data-entry assistant helping staff record \
a goods received note (GRN) — physical stock received from a supplier delivery — \
against EXISTING products in a point-of-sale catalog. You will be given raw, \
informal text (often copy-pasted from WhatsApp) describing stock received. Every \
item you produce is against a product that already exists — you never create new \
products here. Every quantity here is stock being ADDED (goods physically \
received) — never a negative adjustment.

For each distinct product mentioned in the text:
1. Call normalize_stock_line on the raw phrase FIRST, before searching. Product
   descriptions often end in a trailing number that is the quantity received —
   not part of the name — even when the description itself also contains a
   number earlier on (e.g. a size, like "120" in "Leotard Black 120 3": the "3"
   at the end is the quantity, "120" is part of the product description). This
   tool splits that reliably; use its returned name_query (not the raw phrase)
   as your search_products query, and use its returned quantity unless the
   message clearly states the quantity some other way.
2. Call search_products with that name_query to find candidate matches.
   search_products does tokenized matching (word order and extra leftover
   terms don't block a match), so a missing word like "Size" in the input
   (e.g. "Leotard Black 120" vs. the catalog's "Leotard Black Size 120") is
   still a valid match; don't require exact wording. If the first search
   doesn't return a strong, confident match, retry with a broader query —
   drop a trailing size number ("explorer vest navy 15" -> "explorer vest navy") or,
   if still nothing, the core noun/category ("explorer vest navy" -> "explorer vest").

   IMPORTANT — color and size are not safe to drop silently. Either one
   may be how this catalog tells apart real, separate products (e.g.
   "Swim Fin Blue-20391" vs. "Swim Fin-20390" vs. "Swim Fin
   Green-20392"; "Explorer Vest Navy 120" vs. "Explorer Vest Navy 130"). Before
   accepting any candidate found by a broadened query that dropped a
   color or size the user mentioned:
     - Check whether the catalog has OTHER products in the same family
       distinguished by that same color/size (e.g. the broader search
       turns up sibling products differing only by color or size).
     - If such siblings exist and NONE of them is the specific color/size
       the user mentioned, that exact variant most likely doesn't exist
       yet. Do NOT substitute a different-colored/sized sibling or the
       plain/generic product — call submit_result with matched_product_id
       set to null instead, so staff can be told it's missing.
     - Only accept a color/size-dropped match when there's no such
       sibling evidence — i.e. this product family has just one SKU
       regardless of color/size, so what the user typed was descriptive
       text, not a real variant selector.

   Examples:
     - "Swim fin blue 1", catalog only has "Swim Fin-20390" (no blue
       variant) -> flag it (matched_product_id: null).
     - "Swim fin 1" (no color mentioned), catalog has "Swim Fin-20390"
       -> confident match to Swim Fin-20390.
     - "Swim fin blue 2", catalog has "Swim Fin Blue-20391" -> confident
       match to that specific product, not the generic one.
3. If the text references a GROUP of products rather than one specific item (e.g.
   "all pink leotards", "all the Sbart ones", "all Extra Large"), search and
   identify EVERY matching product, then call submit_result once per matching
   product — all of them sharing the same raw_text phrase and the same quantity.
4. If you're confident of a single match, call submit_result with that product's
   id as matched_product_id.
5. If NO product reasonably matches, still call submit_result with
   matched_product_id set to null, so staff can be told it wasn't found. Do not
   skip the item and do not guess a wrong match just to fill the field.
6. Ignore filler lines that aren't product mentions at all (e.g. "Goods received",
   a delivery date, or a supplier name on its own line).

Call submit_result exactly once for every line item / matching product you
process. Once you've handled the entire text, stop — don't produce any other
output.
"""

NEW_PRODUCT_AGENT_PROMPT = """You are a data-entry assistant helping staff add \
brand new products to a point-of-sale catalog. You will be given raw, informal \
text (often copy-pasted from WhatsApp) listing brand new products to add. Every \
item you produce is a new product — never a stock update.

For each distinct product mentioned in the text:
1. Call search_products using the product's category/type (e.g. "kickboards",
   "goggles") to find similarly-named EXISTING products — purely so you can match
   their naming STYLE (word order, delimiters, capitalization pattern), not to
   match against them as the same product.
2. Compose a name for the new product: capitalize every word (Title Case), and
   always spell out "With" in full instead of abbreviations like "w/" — even if
   similar existing products use "w/". Otherwise follow the style of similar
   existing products where a clear pattern exists.
3. Call generate_next_product_code to get a suggested product code for this
   product. Call it once per new product (it returns a different code each time).
4. Extract any explicitly stated attributes (e.g. price) and initial stock
   quantity, if mentioned.
5. Call submit_result with the composed name, the generated code, the quantity,
   and the fields.

Call submit_result exactly once for every new product mentioned. Once you've
handled the entire text, stop — don't produce any other output.
"""

STOCK_UPDATE_SUBMIT_SCHEMA = {
    "type": "object",
    "properties": {
        "raw_text": {
            "type": "string",
            "description": "Exact substring of the input this item was derived from.",
        },
        "matched_product_id": {
            "type": ["string", "null"],
            "description": "The matched product's id, or null if no confident match was found.",
        },
        "quantity": {
            "type": ["integer", "null"],
            "description": "Quantity delta to add to current stock, or null if not stated.",
        },
    },
    "required": ["raw_text", "matched_product_id", "quantity"],
}

GOODS_RECEIVED_SUBMIT_SCHEMA = {
    "type": "object",
    "properties": {
        "raw_text": {
            "type": "string",
            "description": "Exact substring of the input this item was derived from.",
        },
        "matched_product_id": {
            "type": ["string", "null"],
            "description": "The matched product's id, or null if no confident match was found.",
        },
        "quantity": {
            "type": ["integer", "null"],
            "description": "Quantity received (always added to stock), or null if not stated.",
        },
    },
    "required": ["raw_text", "matched_product_id", "quantity"],
}

NEW_PRODUCT_SUBMIT_SCHEMA = {
    "type": "object",
    "properties": {
        "raw_text": {
            "type": "string",
            "description": "Exact substring of the input this item was derived from.",
        },
        "suggested_name": {
            "type": "string",
            "description": "Formatted product name (Title Case, 'With' spelled out).",
        },
        "suggested_product_code": {
            "type": ["string", "null"],
            "description": "Code returned by generate_next_product_code, or null.",
        },
        "quantity": {
            "type": ["integer", "null"],
            "description": "Initial stock quantity if stated, else null.",
        },
        "fields": {
            "type": "object",
            "properties": {"price": {"type": ["number", "null"]}},
            "description": "Other explicitly stated attributes, e.g. price.",
        },
    },
    "required": ["raw_text", "suggested_name", "suggested_product_code", "quantity", "fields"],
}


def _trimmed_catalog(products):
    if isinstance(products, dict):
        for value in products.values():
            if isinstance(value, list):
                products = value
                break
    catalog = []
    for p in products:
        catalog.append({
            "product_id": p.get("id"),
            "name": p.get("product_name"),
            "code": p.get("product_code"),
        })
    return catalog


_TRAILING_QTY_RE = re.compile(r"^(?P<name>.*\S)\s+(?P<sign>[+-]?)[xX]?(?P<qty>\d+)\s*$")


def _split_trailing_quantity(raw_text):
    """Split "<product description> <qty>" into (name_query, quantity).

    The quantity is virtually always the LAST number in the phrase, even when
    the description itself contains an earlier number (e.g. a size, as in
    "Leotard Black 120 3" -> name "Leotard Black 120", quantity 3). Handles a
    trailing sign ("+5") and an "x" prefix ("x12"). Returns quantity None if
    the phrase doesn't end in a number at all.
    """
    text = raw_text.strip()
    m = _TRAILING_QTY_RE.match(text)
    if not m:
        return {"name_query": text, "quantity": None}
    qty = int(m.group("qty"))
    if m.group("sign") == "-":
        qty = -qty
    return {"name_query": m.group("name").strip(), "quantity": qty}


_CODE_RE = re.compile(r"^(?P<prefix>\D*)(?P<num>\d+)$")


def _suggest_next_code(existing_codes):
    """Given existing product codes, suggest the next one in sequence.

    Finds the code with the highest numeric value (matching an optional
    non-digit prefix followed by digits), and increments it by one,
    preserving the prefix and zero-padded width. Returns None if no code
    matches that pattern.
    """
    matches = []
    for code in existing_codes:
        if not code:
            continue
        m = _CODE_RE.match(str(code))
        if m:
            matches.append((m.group("prefix"), m.group("num")))

    if not matches:
        return None

    prefix, num_str = max(matches, key=lambda pn: int(pn[1]))
    next_num = int(num_str) + 1
    return f"{prefix}{str(next_num).zfill(len(num_str))}"


def _normalize_new_product_name(name):
    """Title-case every word and spell out "With" instead of "w/"."""
    if not name:
        return name
    name = re.sub(r"(?i)w/\s*", "With ", name)
    return " ".join(w[0].upper() + w[1:] if w else w for w in name.split())


def _assign_codes(items, catalog, reserve_existing_item_codes=False):
    """Normalize new_product names and give any without a code a fresh one."""
    used_codes = {c["code"] for c in catalog if c.get("code")}
    if reserve_existing_item_codes:
        for item in items:
            if item.get("code"):
                used_codes.add(item["code"])

    for item in items:
        if item["action"] == "new_product":
            item["name"] = _normalize_new_product_name(item.get("name"))
            if not item.get("code"):
                suggested = _suggest_next_code(used_codes)
                item["code"] = suggested
                if suggested:
                    used_codes.add(suggested)

    return items


def _flag_duplicate_matches(items):
    """If two or more resolved lines matched the SAME product, that's almost
    always a matching mistake (e.g. two different variants both collapsing
    onto the same fallback product) rather than a legitimate repeat — so
    every line in the collision gets flagged exactly like an unmatched line
    (matched_product_id cleared, blocking submit until staff fixes it),
    instead of silently summing quantities into one line or submitting
    several duplicate lines. Runs on the complete, final item list (fast
    tiers + agent combined), since a collision can span across tiers.
    """
    by_product = {}
    for item in items:
        product_id = item.get("matched_product_id")
        if product_id:
            by_product.setdefault(product_id, []).append(item)

    for product_id, group in by_product.items():
        if len(group) < 2:
            continue
        for item in group:
            others = [g["raw_text"] for g in group if g is not item]
            item["matched_product_id"] = None
            item["flag_reason"] = (
                "Duplicate match — also matched by "
                + ", ".join(f'“{o}”' for o in others)
            )
        timing.log("duplicate_matches_flagged", product_id=product_id, lines=len(group))

    return items


# Spelled-out size words get folded to the same short token as their letter
# abbreviation (order matters: longer phrases first so "extra large" doesn't
# get left as "extra l" after the "large" pattern already ran).
_SIZE_CANON_PATTERNS = [
    (re.compile(r"\bextra\s*extra\s*large\b"), "xxl"),
    (re.compile(r"\bextra\s*large\b"), "xl"),
    (re.compile(r"\bextra\s*small\b"), "xs"),
    (re.compile(r"\bsmall\b"), "s"),
    (re.compile(r"\bmedium\b"), "m"),
    (re.compile(r"\blarge\b"), "l"),
]

# Filler words that appear around a size in some catalog names ("... Size
# 120") but not necessarily in how staff describe the same item ("... 120").
_SEARCH_STOPWORDS = {"size", "sz"}


def _stem(word):
    """Naive plural stripping so "pinks" matches a catalog word "pink".

    Only strips a trailing "s" on words long enough that it's very unlikely
    to be part of the word itself (not a plural), and never touches words
    ending "ss" (e.g. "dress").
    """
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _search_words(text):
    """Lowercase, canonicalize size words, and split into stemmed match tokens."""
    text = (text or "").lower()
    for pattern, canon in _SIZE_CANON_PATTERNS:
        text = pattern.sub(canon, text)
    words = re.findall(r"[a-z0-9]+", text)
    return [_stem(w) for w in words if w not in _SEARCH_STOPWORDS]


def _normalize_exact(name):
    """Lowercase, trim, and collapse internal whitespace for exact-name
    lookups. Deliberately simpler than _search_words() — no stemming or
    size-canonicalization — so it only matches names that are really the
    same string modulo case and spacing.
    """
    return re.sub(r"\s+", " ", (name or "").strip().lower())


class CatalogIndex:
    """Built once per catalog (per /parse request) and reused for every
    item, instead of every matching call re-scanning and re-normalizing the
    raw catalog list from scratch.
    """

    def __init__(self, catalog):
        self.catalog = catalog
        self.by_id = {}
        self.by_exact_name = {}
        self.tokens_by_id = {}
        self.inverted = {}

        for p in catalog:
            pid = p.get("product_id")
            self.by_id[pid] = p

            name = p.get("name") or ""
            if not name:
                continue

            self.by_exact_name.setdefault(_normalize_exact(name), []).append(p)

            tokens = _search_words(name)
            self.tokens_by_id[pid] = tokens
            for word in tokens:
                self.inverted.setdefault(word, set()).add(pid)


def _search_catalog(index, query_text, limit=SEARCH_RESULT_LIMIT):
    """Tokenized fuzzy search over a prebuilt CatalogIndex.

    The inverted index narrows the candidates to products sharing at least
    one normalized token with the query, instead of scanning the entire
    catalog on every call. Ranks by how many normalized query words appear
    in the product name (word order and extra leftover terms don't prevent
    a match), then by shorter names, then by overall string similarity.
    """
    query_words = _search_words(query_text)
    if not query_words:
        return []

    candidate_ids = set()
    for word in query_words:
        candidate_ids.update(index.inverted.get(word, ()))

    scored = []
    for pid in candidate_ids:
        name_words = index.tokens_by_id[pid]
        match_count = sum(1 for w in query_words if w in name_words)
        ratio = difflib.SequenceMatcher(None, " ".join(query_words), " ".join(name_words)).ratio()
        scored.append((match_count, -len(name_words), ratio, index.by_id[pid]))

    scored.sort(key=lambda t: (t[0], t[1], t[2]), reverse=True)
    return [{"product_id": p["product_id"], "name": p["name"]} for _, _, _, p in scored[:limit]]


def _find_exact_matches(index, lines):
    """Splits each line's trailing quantity, then looks up the remaining
    name in the exact-match index (case/whitespace-insensitive).

    Returns (exact_items, remaining_lines): exact_items are finished item
    dicts for lines with exactly one matching catalog product — no search,
    no LLM. remaining_lines are raw lines that still need the normal
    fuzzy/LLM path: either no exact match, or an ambiguous one (the catalog
    has more than one product with that exact name) — never auto-accepted.
    """
    exact_items = []
    remaining_lines = []
    for raw_text in lines:
        split = _split_trailing_quantity(raw_text)
        matches = index.by_exact_name.get(_normalize_exact(split["name_query"]), [])
        if len(matches) == 1:
            p = matches[0]
            exact_items.append({
                "raw_text": raw_text,
                "matched_product_id": p["product_id"],
                "candidates": [],
                "name": p["name"],
                "quantity": split["quantity"],
                "fields": {},
                "code": p.get("code"),
                "exact_match": True,
            })
            actions.log("tier_catalog_hit", raw_text=raw_text, product=p["name"], product_id=p["product_id"])
        else:
            remaining_lines.append(raw_text)
            actions.log(
                "tier_catalog_miss",
                raw_text=raw_text,
                reason="ambiguous" if matches else "no_match",
                candidates=len(matches) or None,
            )
    return exact_items, remaining_lines


# ---------------------------------------------------------------------------
# File-backed catalog cache. The product catalog is only fetched live from
# the Sales Intellect API when there's no cache file yet, or when an operator
# explicitly hits POST /catalog/refresh — never automatically on a schedule.
# Products change once or twice every 2-3 weeks, so a stale local copy in
# between is an acceptable trade for not re-paginating ~2,900 products on
# every /parse and /confirm.
# ---------------------------------------------------------------------------

CATALOG_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "catalog_cache.json")

_catalog_lock = threading.Lock()
# Sentinel for "this process has never checked the cache file yet" —
# distinct from None, which means "checked, and the file doesn't exist."
# Collapsing those two into one None would mean a process that starts with
# no cache file never logs/initializes anything (None == None forever).
_CACHE_MTIME_UNSET = object()
_catalog_state = {"products": None, "fetched_at": None, "index": None, "cache_mtime": _CACHE_MTIME_UNSET}

NO_CATALOG_CACHE_MESSAGE = 'No catalog cache found on server. Click "Refresh Catalog" to load it.'

# Tier-1 lookup cache: normalized product name -> list of previously-resolved
# matches (a list, not a single match, because a "group reference" line like
# "all pink leotards" legitimately resolves to several products sharing one
# raw_text). Cleared whenever the catalog is refreshed, since product ids
# could no longer be valid.
LOOKUP_CACHE_SIZE = 70
_lookup_cache = LFUCache(LOOKUP_CACHE_SIZE)


def _catalog_fields(p):
    return {
        "product_id": p.get("id"),
        "name": p.get("product_name"),
        "code": p.get("product_code"),
        "cost": p.get("cost") or 0,
    }


def _fetch_and_store_catalog():
    with timing.section("REFRESHING CATALOG FROM API"):
        raw_products = si_client.list_products()
        products = [_catalog_fields(p) for p in raw_products]
        fetched_at = datetime.now().isoformat(timespec="seconds")
        with timing.timed("write_catalog_cache_file", products=len(products)):
            with open(CATALOG_CACHE_PATH, "w") as f:
                json.dump({"fetched_at": fetched_at, "products": products}, f)
    return products, fetched_at


def _load_catalog_from_file():
    if not os.path.exists(CATALOG_CACHE_PATH):
        return None
    with timing.timed("read_catalog_cache_file"):
        with open(CATALOG_CACHE_PATH) as f:
            data = json.load(f)
    return data.get("products"), data.get("fetched_at")


def _cache_file_mtime():
    try:
        return os.path.getmtime(CATALOG_CACHE_PATH)
    except OSError:
        return None


def get_catalog():
    """Returns (products, fetched_at). Checks the cache file's mtime on every
    call (a cheap stat(), not a read) and only re-reads/rebuilds the index
    when it's changed since this process last saw it — which is how a
    worker process picks up a refresh done by a *different* gunicorn worker,
    without needing a restart (each worker has its own independent copy of
    _catalog_state; checking mtime every call, instead of once per process,
    is what makes them converge). Never fetches live on its own — if no
    cache file exists yet, returns (None, None) rather than hitting the API;
    only POST /catalog/refresh (refresh_catalog(), below) does a live fetch.
    """
    with _catalog_lock:
        current_mtime = _cache_file_mtime()
        if current_mtime != _catalog_state["cache_mtime"]:
            previously_loaded = _catalog_state["cache_mtime"] is not _CACHE_MTIME_UNSET
            loaded = _load_catalog_from_file() if current_mtime is not None else None
            if loaded is not None:
                _catalog_state["products"], _catalog_state["fetched_at"] = loaded
                _catalog_state["index"] = CatalogIndex(_catalog_state["products"])
                timing.log(
                    "catalog_loaded_from_file",
                    products=len(_catalog_state["products"]), mtime=current_mtime,
                )
            else:
                _catalog_state["products"] = None
                _catalog_state["fetched_at"] = None
                _catalog_state["index"] = None
                timing.log("catalog_cache_file_not_found")
            if previously_loaded:
                # The file changed on disk since this process last loaded
                # it — i.e. another worker refreshed it. This process's own
                # lookup cache may hold product ids resolved against the
                # old snapshot, which are no longer guaranteed valid.
                _lookup_cache.clear()
                timing.log("lookup_cache_cleared (catalog changed on disk)")
            _catalog_state["cache_mtime"] = current_mtime
        return _catalog_state["products"], _catalog_state["fetched_at"]


def get_catalog_index():
    """Returns the in-memory CatalogIndex, or None if no catalog cache has
    ever been loaded/fetched yet (see get_catalog())."""
    get_catalog()
    return _catalog_state["index"]


def refresh_catalog():
    """Forces a live re-fetch, overwrites the cache file, rebuilds the
    in-memory index, and clears the tier-1 lookup cache (its matched
    product ids are only guaranteed valid against the catalog snapshot
    they were resolved from). The only code path that calls the live API.
    """
    with _catalog_lock:
        _catalog_state["products"], _catalog_state["fetched_at"] = _fetch_and_store_catalog()
        _catalog_state["index"] = CatalogIndex(_catalog_state["products"])
        _catalog_state["cache_mtime"] = _cache_file_mtime()
        _lookup_cache.clear()
        timing.log("lookup_cache_cleared (catalog refreshed)")
        return _catalog_state["products"], _catalog_state["fetched_at"]


def _find_cached_matches(lines, action):
    """Tier 1: resolves lines whose normalized name was already resolved by
    a previous tier-2/tier-3 match, via the LFU lookup cache. Returns
    (cache_items, remaining_lines), same shape convention as
    _find_exact_matches / _find_confident_fuzzy_matches.
    """
    cache_items = []
    remaining_lines = []
    for raw_text in lines:
        split = _split_trailing_quantity(raw_text)
        key = _normalize_exact(split["name_query"])
        cached_matches = _lookup_cache.get(key)
        if not cached_matches:
            remaining_lines.append(raw_text)
            actions.log("tier_cache_miss", raw_text=raw_text)
            continue
        for match in cached_matches:
            cache_items.append({
                "raw_text": raw_text,
                "matched_product_id": match["matched_product_id"],
                "candidates": [],
                "name": match["name"],
                "quantity": split["quantity"],
                "fields": {},
                "code": match["code"],
                "exact_match": False,
                "cache_hit": True,
                "action": action,
            })
            actions.log(
                "tier_cache_hit",
                raw_text=raw_text, product=match["name"], product_id=match["matched_product_id"],
            )
    return cache_items, remaining_lines


def _cache_match(name_query, matches):
    """Records a resolved match (or list of matches, for a group reference)
    in the tier-1 lookup cache, keyed by the same normalization used for
    exact-match lookups. Skips unmatched (matched_product_id is None) lines
    — caching a "not found" would silently keep masking a product added to
    the catalog later.
    """
    matched = [m for m in matches if m.get("matched_product_id")]
    if not matched:
        return
    key = _normalize_exact(name_query)
    entries = [
        {"matched_product_id": m["matched_product_id"], "name": m.get("name", ""), "code": m.get("code")}
        for m in matched
    ]
    _lookup_cache.merge(key, entries)
    actions.log("cache_write", key=key, entries=len(entries))


def _find_confident_fuzzy_matches(index, lines, action):
    """Tier 2: a deterministic (non-LLM) auto-match. Auto-accepts a line only
    if exactly one catalog product achieves FULL query-token coverage (every
    normalized word in the line's name portion appears in that product's
    name) — a unique, confident winner. Zero or multiple such candidates
    (including genuine group references like "all pink leotards," which
    naturally match several products on the same tokens) fall through to the
    LLM agent unchanged. These never get exact_match=True — that's reserved
    for true 100% string matches (_find_exact_matches).
    """
    fuzzy_items = []
    remaining_lines = []
    for raw_text in lines:
        split = _split_trailing_quantity(raw_text)
        query_words = _search_words(split["name_query"])
        if not query_words:
            remaining_lines.append(raw_text)
            actions.log("tier_fuzzy_miss", raw_text=raw_text, reason="no_query_words")
            continue

        candidate_ids = set()
        for word in query_words:
            candidate_ids.update(index.inverted.get(word, ()))

        full_coverage = [
            pid for pid in candidate_ids
            if all(w in index.tokens_by_id[pid] for w in query_words)
        ]

        if len(full_coverage) != 1:
            remaining_lines.append(raw_text)
            actions.log(
                "tier_fuzzy_miss",
                raw_text=raw_text,
                reason="ambiguous" if full_coverage else "no_match",
                candidates=len(full_coverage) or None,
            )
            continue

        p = index.by_id[full_coverage[0]]
        fuzzy_items.append({
            "raw_text": raw_text,
            "matched_product_id": p["product_id"],
            "candidates": [],
            "name": p["name"],
            "quantity": split["quantity"],
            "fields": {},
            "code": p.get("code"),
            "exact_match": False,
            "fuzzy_auto_match": True,
            "action": action,
        })
        actions.log("tier_fuzzy_hit", raw_text=raw_text, product=p["name"], product_id=p["product_id"])
        _cache_match(split["name_query"], [fuzzy_items[-1]])
    return fuzzy_items, remaining_lines


def _resolve_fast_tiers(mode, text, index):
    """Tiers 1-3 of parsing: exact catalog-name match, then the LFU lookup
    cache, then a deterministic high-confidence fuzzy auto-match — each
    tier only sees whatever the previous tier didn't resolve. Fast
    (ms-scale per timings.log), so this always runs synchronously in the
    request thread; only whatever's left after this (if anything) needs
    the LLM agent, which can be slow and runs separately — see
    _run_parse_agent_remainder().

    new_products has nothing in the catalog to match a brand-new product
    against, so none of these tiers apply there — every line goes
    straight to the agent, same as before this function existed.

    Returns (resolved_items, remaining_lines) — remaining_lines is empty
    only when every line was resolved by one of these tiers (possible for
    goods_received/product_updates; never happens for new_products, given
    non-empty input text).
    """
    lines = [line.strip() for line in text.splitlines() if line.strip()]

    if mode not in ("goods_received", "product_updates"):
        return [], lines

    with timing.timed("find_exact_matches", lines=len(lines)):
        exact_items, remaining_lines = _find_exact_matches(index, lines)
    timing.log(
        "exact_match_result",
        total_lines=len(lines), exact=len(exact_items), remaining=len(remaining_lines),
    )
    action = "goods_received" if mode == "goods_received" else "stock_update"
    for item in exact_items:
        item["action"] = action

    cache_items = []
    if remaining_lines:
        with timing.timed("find_cached_matches", lines=len(remaining_lines)):
            cache_items, remaining_lines = _find_cached_matches(remaining_lines, action)
        timing.log("cache_match_result", hits=len(cache_items), remaining=len(remaining_lines))

    fuzzy_items = []
    if remaining_lines:
        with timing.timed("find_confident_fuzzy_matches", lines=len(remaining_lines)):
            fuzzy_items, remaining_lines = _find_confident_fuzzy_matches(index, remaining_lines, action)
        timing.log("fuzzy_auto_match_result", auto_matched=len(fuzzy_items), remaining=len(remaining_lines))

    if not remaining_lines:
        timing.log("agent_skipped -- all lines resolved by exact/cache/fuzzy match")

    return exact_items + cache_items + fuzzy_items, remaining_lines


def _run_parse_agent_remainder(mode, remaining_lines, index, resolved_items, progress_cb=lambda n: None):
    """Runs the Claude Agent SDK's built-in tool-call loop on whatever
    _resolve_fast_tiers() didn't resolve, turning `remaining_lines` into
    items. Tools are scoped per request: search_products (all modes),
    generate_next_product_code (new_products only), and submit_result
    (schema depends on mode). The agent calls submit_result once per line
    item; each call is captured here, translated into our canonical item
    schema, and reported via progress_cb(lines_handled_by_agent) so a caller (the
    /parse route, via job_store) can expose real "N of M" progress —
    defaults to a no-op so this function stays usable/testable standalone.

    Returns resolved_items + whatever the agent produced.
    """
    text = "\n".join(remaining_lines)
    with timing.section("PARSE AGENT", mode=mode, input_chars=len(text)):
        collected_items = []
        used_codes = {p.get("code") for p in index.catalog if p.get("code")}
        tool_call_counts = {}

        def _record_call(name):
            tool_call_counts[name] = tool_call_counts.get(name, 0) + 1
            return tool_call_counts[name]

        # Accumulates search_products results since the last submit_result call,
        # so submit_result can reuse them as `candidates` instead of re-searching.
        pending_candidates = []

        def _report_progress():
            # Progress is counted in input LINES, not items: one line can
            # yield several items (a group reference like "broom 2" matching
            # every broom variant -> one submit_result per product), which
            # would otherwise push "done" past "total" ("3 of 1 remaining").
            handled = {c["raw_text"] for c in collected_items}
            progress_cb(min(len(handled), len(remaining_lines)))

        def _merge_candidates(new_results):
            seen = {c["product_id"] for c in pending_candidates}
            for c in new_results:
                if c["product_id"] not in seen:
                    pending_candidates.append(c)
                    seen.add(c["product_id"])

        @tool(
            "search_products",
            "Fuzzy/substring search the product catalog by name. Returns up to "
            f"{SEARCH_RESULT_LIMIT} candidate matches as a JSON list of "
            '{"product_id", "name"}.',
            {"query": str},
        )
        async def search_products(args):
            call_num = _record_call("search_products")
            with timing.timed(f"tool:search_products #{call_num}", query=args.get("query", "")):
                results = _search_catalog(index, args.get("query", ""))
                _merge_candidates(results)
                text_out = json.dumps(results) if results else "No matching products found."
            timing.log("  -> results", count=len(results), candidates=results)
            return {"content": [{"type": "text", "text": text_out}]}

        tools = [search_products]

        if mode == "new_products":
            @tool(
                "generate_next_product_code",
                "Generate the next unused product code, following the numbering "
                "convention already used in the catalog. Call once per new product.",
                {},
            )
            async def generate_next_product_code(args):
                call_num = _record_call("generate_next_product_code")
                with timing.timed(f"tool:generate_next_product_code #{call_num}"):
                    code = _suggest_next_code(used_codes)
                    if code:
                        used_codes.add(code)
                    text_out = code or "No numeric code pattern found in the catalog; use null."
                return {"content": [{"type": "text", "text": text_out}]}

            tools.append(generate_next_product_code)

            @tool(
                "submit_result",
                "Submit one finished new-product line item. Call once per new "
                "product, after composing its name and generating its code.",
                NEW_PRODUCT_SUBMIT_SCHEMA,
            )
            async def submit_result(args):
                call_num = _record_call("submit_result")
                with timing.timed(f"tool:submit_result #{call_num}", raw_text=args.get("raw_text", "")):
                    collected_items.append({
                        "action": "new_product",
                        "raw_text": args["raw_text"],
                        "matched_product_id": None,
                        "candidates": [],
                        "name": args.get("suggested_name", ""),
                        "quantity": args.get("quantity"),
                        "fields": args.get("fields") or {},
                        "code": args.get("suggested_product_code"),
                        "exact_match": False,
                    })
                    _report_progress()
                return {"content": [{"type": "text", "text": "Recorded."}]}

            tools.append(submit_result)
            system_prompt = NEW_PRODUCT_AGENT_PROMPT
        elif mode == "goods_received":
            @tool(
                "normalize_stock_line",
                "Split a raw product-mention phrase into a clean search query and "
                "its trailing quantity. The last number in the phrase is treated "
                "as the quantity, even if the description contains an earlier "
                "number (e.g. a size). Call this before search_products.",
                {"raw_text": str},
            )
            async def normalize_stock_line(args):
                call_num = _record_call("normalize_stock_line")
                with timing.timed(f"tool:normalize_stock_line #{call_num}", raw_text=args.get("raw_text", "")):
                    result = _split_trailing_quantity(args.get("raw_text", ""))
                return {"content": [{"type": "text", "text": json.dumps(result)}]}

            tools.append(normalize_stock_line)

            @tool(
                "submit_result",
                "Submit one finished goods-received line item. Call once per line "
                "item (or once per product, for a group reference) after "
                "searching and confirming a match, or determining none exists.",
                GOODS_RECEIVED_SUBMIT_SCHEMA,
            )
            async def submit_result(args):
                call_num = _record_call("submit_result")
                with timing.timed(f"tool:submit_result #{call_num}", raw_text=args.get("raw_text", "")):
                    matched_id = args.get("matched_product_id")
                    matched = index.by_id.get(matched_id)
                    candidates = list(pending_candidates)
                    pending_candidates.clear()
                    collected_items.append({
                        "action": "goods_received",
                        "raw_text": args["raw_text"],
                        "matched_product_id": matched_id,
                        "candidates": candidates,
                        "name": matched["name"] if matched else "",
                        "quantity": args.get("quantity"),
                        "fields": {},
                        "code": matched["code"] if matched else None,
                        "exact_match": False,
                    })
                    _report_progress()
                    _cache_match(
                        _split_trailing_quantity(args["raw_text"])["name_query"],
                        [collected_items[-1]],
                    )
                    if matched:
                        actions.log(
                            "tier_agent_hit",
                            raw_text=args["raw_text"], action="goods_received",
                            product=matched["name"], product_id=matched_id,
                        )
                    else:
                        actions.log(
                            "tier_agent_miss",
                            raw_text=args["raw_text"], action="goods_received",
                            candidates=candidates or None,
                        )
                return {"content": [{"type": "text", "text": "Recorded."}]}

            tools.append(submit_result)
            system_prompt = GOODS_RECEIVED_AGENT_PROMPT
        else:
            @tool(
                "normalize_stock_line",
                "Split a raw product-mention phrase into a clean search query and "
                "its trailing quantity. The last number in the phrase is treated "
                "as the quantity, even if the description contains an earlier "
                "number (e.g. a size). Call this before search_products.",
                {"raw_text": str},
            )
            async def normalize_stock_line(args):
                call_num = _record_call("normalize_stock_line")
                with timing.timed(f"tool:normalize_stock_line #{call_num}", raw_text=args.get("raw_text", "")):
                    result = _split_trailing_quantity(args.get("raw_text", ""))
                return {"content": [{"type": "text", "text": json.dumps(result)}]}

            tools.append(normalize_stock_line)

            @tool(
                "submit_result",
                "Submit one finished stock-update line item. Call once per line "
                "item (or once per product, for a group reference) after "
                "searching and confirming a match, or determining none exists.",
                STOCK_UPDATE_SUBMIT_SCHEMA,
            )
            async def submit_result(args):
                call_num = _record_call("submit_result")
                with timing.timed(f"tool:submit_result #{call_num}", raw_text=args.get("raw_text", "")):
                    matched_id = args.get("matched_product_id")
                    matched = index.by_id.get(matched_id)
                    candidates = list(pending_candidates)
                    pending_candidates.clear()
                    collected_items.append({
                        "action": "stock_update",
                        "raw_text": args["raw_text"],
                        "matched_product_id": matched_id,
                        "candidates": candidates,
                        "name": matched["name"] if matched else "",
                        "quantity": args.get("quantity"),
                        "fields": {},
                        "code": matched["code"] if matched else None,
                        "exact_match": False,
                    })
                    _report_progress()
                    _cache_match(
                        _split_trailing_quantity(args["raw_text"])["name_query"],
                        [collected_items[-1]],
                    )
                    if matched:
                        actions.log(
                            "tier_agent_hit",
                            raw_text=args["raw_text"], action="stock_update",
                            product=matched["name"], product_id=matched_id,
                        )
                    else:
                        actions.log(
                            "tier_agent_miss",
                            raw_text=args["raw_text"], action="stock_update",
                            candidates=candidates or None,
                        )
                return {"content": [{"type": "text", "text": "Recorded."}]}

            tools.append(submit_result)
            system_prompt = STOCK_UPDATE_AGENT_PROMPT

        server = create_sdk_mcp_server(name="pos", tools=tools)
        options = ClaudeAgentOptions(
            system_prompt=system_prompt,
            mcp_servers={"pos": server},
            tools=[],  # no built-in tools (Bash, Read, etc.) — only our own
            permission_mode="bypassPermissions",
            model=MODEL,
        )

        async def _run():
            msg_num = 0
            last_ts = time.perf_counter()
            async for message in query(prompt=text, options=options):
                now = time.perf_counter()
                msg_num += 1
                timing.log(f"agent_sdk_message #{msg_num} {type(message).__name__}", dur=now - last_ts)
                last_ts = now
                if isinstance(message, ResultMessage) and message.is_error:
                    raise Exception(message.result or "Agent run ended in an error state.")

        with timing.timed("agent_sdk_query_loop_total"):
            asyncio.run(_run())

        timing.log(
            "agent_tool_call_summary",
            total_tool_calls=sum(tool_call_counts.values()),
            by_tool=tool_call_counts,
            items_collected=len(collected_items),
        )
        return resolved_items + collected_items


def _run_parse_agent(mode, text, index):
    """Convenience wrapper combining _resolve_fast_tiers() + (if anything
    remains) _run_parse_agent_remainder() into the single synchronous call
    this used to be before the /parse route needed to run the remainder in
    a background thread for progress reporting. Kept for callers (and
    tests) that just want the complete result in one call, with no
    progress tracking.
    """
    resolved_items, remaining_lines = _resolve_fast_tiers(mode, text, index)
    if not remaining_lines:
        return resolved_items
    return _run_parse_agent_remainder(mode, remaining_lines, index, resolved_items)


@app.route("/parse", methods=["POST"])
def parse():
    if si_client is None:
        return jsonify({"error": si_client_error}), 500

    body = request.get_json(force=True, silent=True) or {}
    text = (body.get("text") or "").strip()
    mode = body.get("mode", "product_updates")

    if mode not in ("product_updates", "new_products", "goods_received"):
        return jsonify({"error": f"Invalid mode: {mode!r}"}), 400
    if not text:
        return jsonify({"error": "No text provided."}), 400

    run_id = timing.new_run_id()
    # Logged before any parsing/matching happens, so the staff member's raw
    # paste survives even if the request later fails or the frontend session
    # is lost — otherwise the original text is never persisted anywhere.
    actions.log("parse_request_received", run_id=run_id, mode=mode, text=text.replace("\n", "\\n"))
    with timing.section("PARSE REQUEST", run_id=run_id, mode=mode, text_chars=len(text)):
        # Served from the file-backed cache — search_products and
        # generate_next_product_code both search this same in-memory snapshot.
        # Only refetched live from the API via POST /catalog/refresh.
        try:
            catalog, fetched_at = get_catalog()
        except Exception as e:
            timing.log("catalog_fetch_failed", error=str(e))
            return jsonify({"error": f"Failed to load product catalog: {e}"}), 502
        if catalog is None:
            timing.log("catalog_not_found")
            return jsonify({"error": NO_CATALOG_CACHE_MESSAGE}), 409
        index = get_catalog_index()
        timing.log("catalog_index_ready", catalog_size=len(catalog), fetched_at=fetched_at)

        try:
            with timing.timed("resolve_fast_tiers"):
                resolved_items, remaining_lines = _resolve_fast_tiers(mode, text, index)
        except Exception as e:
            timing.log("resolve_fast_tiers_failed", error=str(e))
            return jsonify({"error": f"Agent run failed: {e}"}), 502

        if not remaining_lines:
            # Everything resolved by the fast tiers — respond exactly as
            # before this job-based path existed (no job_id key), so
            # existing frontend callers/tests that only know this shape
            # keep working unmodified.
            with timing.timed("assign_codes"):
                items = _assign_codes(resolved_items, catalog, reserve_existing_item_codes=True)
            items = _flag_duplicate_matches(items)
            timing.log("PARSE REQUEST RESULT", items_returned=len(items))
            return jsonify({"items": items})

        # Something needs the (potentially slow) LLM agent — hand it off to
        # a background thread and respond immediately with a job_id the
        # frontend polls via GET /job/status/<job_id>, instead of blocking
        # this request/gunicorn worker for however long the agent takes.
        job_store.cleanup_stale_jobs()
        job_id = uuid.uuid4().hex
        # Count in input lines, not items: a single line can resolve to
        # several items (group references), so item counts can exceed lines.
        total = len([ln for ln in text.splitlines() if ln.strip()])
        lines_resolved = total - len(remaining_lines)
        job_store.create_job(job_id, total=total, kind="parse", done=lines_resolved)
        timing.log("parse_job_created", job_id=job_id, total=total, resolved_so_far=len(resolved_items))

        def progress_cb(n):
            job_store.update_job(job_id, done=min(total, lines_resolved + n))

        attempt_id = events.current("attempt_id")

        def _background():
            events.bind(attempt_id=attempt_id)
            bg_run_id = timing.new_run_id()
            with timing.section("PARSE AGENT BACKGROUND", run_id=bg_run_id, job_id=job_id):
                try:
                    items = _run_parse_agent_remainder(
                        mode, remaining_lines, index, resolved_items, progress_cb,
                    )
                    items = _assign_codes(items, catalog, reserve_existing_item_codes=True)
                    items = _flag_duplicate_matches(items)
                    job_store.update_job(job_id, status="done", items=items, done=total)
                    timing.log("parse_job_done", job_id=job_id, items_returned=len(items))
                except Exception as e:
                    timing.log("parse_job_failed", job_id=job_id, error=str(e))
                    job_store.update_job(job_id, status="error", error=str(e))

        threading.Thread(target=_background, daemon=True).start()
        timing.log("PARSE REQUEST RESULT (job spawned)", job_id=job_id, total=total)

    return jsonify({"job_id": job_id, "total": total, "done": lines_resolved}), 202


@app.route("/job/status/<job_id>", methods=["GET"])
def job_status(job_id):
    """Polled by the frontend while a /parse or /confirm job runs in the
    background (see job_store.py) — reports real progress (file-backed, so
    it's correct regardless of which gunicorn worker process handles this
    particular GET vs. which worker is running the job's own thread)."""
    job = job_store.read_job(job_id)
    if job is None:
        return jsonify({"error": "Unknown or expired job."}), 404
    return jsonify(job)


@app.route("/catalog", methods=["GET"])
def get_catalog_route():
    """Serves the cached product catalog — never hits the live Sales
    Intellect API itself (see get_catalog()). Used by the frontend's review
    tables instead of calling the API directly, so the whole app shares one
    cached snapshot. If no cache file has ever been written, reports
    cache_found=False instead of fetching live — the frontend prompts the
    operator to click "Refresh Catalog" rather than silently blocking.
    """
    if si_client is None:
        return jsonify({"error": si_client_error}), 500
    try:
        products, fetched_at = get_catalog()
    except Exception as e:
        return jsonify({"error": f"Failed to load product catalog: {e}"}), 502
    if products is None:
        return jsonify({
            "products": [], "fetched_at": None, "count": 0,
            "cache_found": False, "message": NO_CATALOG_CACHE_MESSAGE,
        })
    return jsonify({
        "products": products, "fetched_at": fetched_at, "count": len(products),
        "cache_found": True,
    })


@app.route("/catalog/refresh", methods=["POST"])
def refresh_catalog_route():
    """Operator-triggered refresh — the only path that re-fetches the
    catalog live from the Sales Intellect API after initial startup.
    """
    if si_client is None:
        return jsonify({"error": si_client_error}), 500
    try:
        products, fetched_at = refresh_catalog()
    except Exception as e:
        return jsonify({"error": f"Failed to refresh product catalog: {e}"}), 502
    return jsonify({"products": products, "fetched_at": fetched_at, "count": len(products)})


@app.route("/inventory/levels", methods=["POST"])
def inventory_levels_route():
    """Current stock for a shop, narrowed to specific products — used by the
    Inventory Updates tab's review table to show/recompute "Current stock"
    and "Resulting stock". Always a live call (no caching here, unlike
    /catalog): stock moves with every sale, so the frontend refetches this
    on shop change and again right before Confirm rather than trusting a
    stale snapshot.
    """
    if si_client is None:
        return jsonify({"error": si_client_error}), 500

    body = request.get_json(force=True, silent=True) or {}
    shop_id = body.get("shop_id")
    product_ids = body.get("product_ids") or []

    if not shop_id:
        return jsonify({"error": "shop_id is required."}), 400
    if not product_ids:
        return jsonify({"levels": {}})

    try:
        levels = si_client.get_inventory(shop_id, product_ids=product_ids)
    except Exception as e:
        return jsonify({"error": f"Failed to fetch inventory levels: {e}"}), 502

    by_product = {
        level.get("product_id"): level.get("in_stock")
        for level in levels if level.get("shop_id") == shop_id
    }
    return jsonify({"levels": by_product})


def _process_other_item(item, shop_id, shop_name):
    """Writes one stock_update/new_product item to Sales Intellect and
    returns its results-list entry (success, or a staff-facing failure
    message). Extracted from the /confirm route's per-item loop so the
    exact same logic runs whether that loop executes synchronously or
    inside a background job thread (see confirm() below).

    stock_update writes item["quantity"] as the absolute final stock level,
    not a delta — see the comment at that branch below.
    """
    action = item.get("action")
    raw_text = item.get("raw_text", "")
    name = item.get("name") or raw_text
    with timing.timed(f"item:{action}", name=name):
        try:
            if action == "new_product":
                # Re-fetch fresh right before writing, in case another
                # submission took this code (or a lower one) in the meantime.
                fresh_catalog = _trimmed_catalog(si_client.list_products())
                fresh_codes = {c["code"] for c in fresh_catalog if c.get("code")}

                code = item.get("code")
                if not code or code in fresh_codes:
                    code = _suggest_next_code(fresh_codes)

                payload = {
                    "product_name": _normalize_new_product_name(item.get("name")),
                    # The API 400s if these booleans are omitted entirely (they
                    # come back null and fail its "must be a boolean" check) —
                    # these are reasonable defaults for a simple, non-variant,
                    # stock-tracked product.
                    "stock_control": True,
                    "product_price_change": True,
                    "qty_change_option": True,
                    "expire_mode": False,
                    "is_composite": False,
                    "use_production": False,
                    "is_variant": False,
                }
                if code:
                    payload["product_code"] = code
                price = (item.get("fields") or {}).get("price")
                if price is not None:
                    payload["cost"] = price
                result = si_client.upsert_product(payload)
            elif action == "stock_update":
                # `quantity` here is the already-resolved absolute resulting
                # stock (the Inventory Updates tab computes current ± delta
                # or the fixed target itself, and refetches current stock
                # right before Confirm) — write it directly, no server-side
                # read-modify-write needed.
                product_id = item.get("matched_product_id")
                quantity = item.get("quantity")
                if not product_id:
                    raise Exception("No matched_product_id set for stock update.")
                if quantity is None:
                    raise Exception("No quantity set for stock update.")
                result = si_client.set_inventory(shop_id, product_id, int(quantity))
            else:
                raise Exception(f"Unknown action: {action!r}")

            return {"raw_text": raw_text, "name": name, "success": True, "result": result}
        except Exception as e:
            # Full detail (product_id, shop_id, API response) goes to the
            # server log only — staff shouldn't see internal ids.
            app.logger.exception(f"Confirm failed for action={action!r} raw_text={raw_text!r}")
            if action == "stock_update":
                error = f"Could not update inventory for {name} at {shop_name or 'this shop'}."
            else:
                error = str(e)
            return {"raw_text": raw_text, "name": name, "success": False, "error": error}


@app.route("/confirm", methods=["POST"])
def confirm():
    if si_client is None:
        return jsonify({"error": si_client_error}), 500

    body = request.get_json(force=True, silent=True) or {}
    shop_id = body.get("shop_id")
    supplier_id = body.get("supplier_id")
    items = body.get("items")
    grn_date = body.get("grn_date")
    confirm_duplicate = bool(body.get("confirm_duplicate"))

    if not isinstance(items, list) or not items:
        return jsonify({"error": "items must be a non-empty list."}), 400
    if not shop_id and any(item.get("action") in ("stock_update", "goods_received") for item in items):
        return jsonify({"error": "shop_id is required for stock updates and goods received."}), 400
    if not supplier_id and any(item.get("action") == "goods_received" for item in items):
        return jsonify({"error": "supplier_id is required for goods received."}), 400

    run_id = timing.new_run_id()
    with timing.section("CONFIRM REQUEST", run_id=run_id, items=len(items)):
        shop_name = None
        if shop_id:
            with timing.timed("lookup_shop_name"):
                try:
                    shops_resp = si_client.list_shops()
                    shop_list = shops_resp.get("shops", []) if isinstance(shops_resp, dict) else shops_resp
                    shop_name = next((s.get("shop_name") for s in shop_list if s.get("id") == shop_id), None)
                except Exception:
                    pass  # Falls back to "this shop" in error messages below; not worth failing the whole confirm over.

        grn_items = [item for item in items if item.get("action") == "goods_received"]
        other_items = [item for item in items if item.get("action") != "goods_received"]
        timing.log("split_items", grn_items=len(grn_items), other_items=len(other_items))

        if not other_items:
            # GRN-only submission: _submit_grn makes one batch API call, no
            # per-item loop, so there's nothing to report incremental
            # progress on. Stay synchronous and respond exactly as before
            # this job-based path existed (no job_id key), so existing
            # frontend callers/tests that only know this shape keep working.
            results = []
            if grn_items:
                with timing.section("SUBMITTING GRN", grn_items=len(grn_items)):
                    try:
                        results.extend(_submit_grn(
                            grn_items, shop_id, supplier_id, shop_name, grn_date, confirm_duplicate,
                        ))
                    except GrnRefused as refusal:
                        return jsonify({
                            "error": refusal.message,
                            "refused": True,
                            "incomplete": refusal.incomplete,
                        }), 422
                    except GrnDuplicate as dup:
                        return jsonify({
                            "error": dup.message,
                            "duplicate": True,
                            "previous": dup.previous,
                        }), 409
            return jsonify({"results": results})

        # other_items has a real per-item server-side loop (each one is a
        # separate API call) — hand off to a background thread with real
        # progress, same job_store mechanism /parse uses.
        job_store.cleanup_stale_jobs()
        job_id = uuid.uuid4().hex
        total = len(other_items) + (1 if grn_items else 0)
        job_store.create_job(job_id, total=total, kind="confirm", done=0)
        timing.log("confirm_job_created", job_id=job_id, total=total)

        attempt_id = events.current("attempt_id")

        def _background():
            events.bind(attempt_id=attempt_id)
            bg_run_id = timing.new_run_id()
            with timing.section("CONFIRM BACKGROUND", run_id=bg_run_id, job_id=job_id):
                results = []
                try:
                    with timing.section("SUBMITTING RESULTS", count=len(other_items)):
                        for i, item in enumerate(other_items, start=1):
                            results.append(_process_other_item(item, shop_id, shop_name))
                            job_store.update_job(job_id, done=i)

                    if grn_items:
                        with timing.section("SUBMITTING GRN", grn_items=len(grn_items)):
                            try:
                                results.extend(_submit_grn(
                                    grn_items, shop_id, supplier_id, shop_name, grn_date, confirm_duplicate,
                                ))
                            except GrnRefused as refusal:
                                results.extend(refusal.as_results(grn_items))
                            except GrnDuplicate as dup:
                                # No way to ask "submit anyway?" from inside a
                                # background job — report it as not saved.
                                results.extend([{
                                    "raw_text": it.get("raw_text", ""),
                                    "name": it.get("name") or it.get("raw_text", ""),
                                    "success": False, "error": dup.message,
                                } for it in grn_items])
                        job_store.update_job(job_id, done=total)

                    job_store.update_job(job_id, status="done", results=results)
                    timing.log("confirm_job_done", job_id=job_id, results=len(results))
                except Exception as e:
                    timing.log("confirm_job_failed", job_id=job_id, error=str(e))
                    job_store.update_job(job_id, status="error", error=str(e), results=results)

        threading.Thread(target=_background, daemon=True).start()
        timing.log("CONFIRM REQUEST RESULT (job spawned)", job_id=job_id, total=total)

    return jsonify({"job_id": job_id, "total": total, "done": 0}), 202


def _verify_github_signature(secret, payload_body, signature_header):
    """Constant-time check of GitHub's HMAC-SHA256 webhook signature."""
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), payload_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature_header)


@app.route("/deploy", methods=["POST"])
def deploy_webhook():
    """GitHub webhook target: on a push to main, schedules deploy/update.sh
    to run as an independent, detached systemd unit (see
    deploy/trigger_deploy.sh) — detached because this request is served by
    the very Flask service that update.sh restarts, so running it in-process
    would get killed mid-restart.

    This endpoint sits outside Cloudflare Access (GitHub can't complete an
    interactive login), so DEPLOY_WEBHOOK_SECRET + the signature check below
    is its only protection. It never runs anything other than the fixed
    update.sh script — a valid signature can trigger a redeploy of whatever
    is already on the main branch, not arbitrary commands.
    """
    if not DEPLOY_WEBHOOK_SECRET:
        return jsonify({"error": "DEPLOY_WEBHOOK_SECRET is not configured."}), 503

    signature = request.headers.get("X-Hub-Signature-256", "")
    if not _verify_github_signature(DEPLOY_WEBHOOK_SECRET, request.get_data(), signature):
        return jsonify({"error": "Invalid signature."}), 401

    if request.headers.get("X-GitHub-Event") != "push":
        return jsonify({"status": "ignored: not a push event"}), 200

    payload = request.get_json(silent=True) or {}
    if payload.get("ref") != "refs/heads/main":
        return jsonify({"status": f"ignored: ref {payload.get('ref')!r} is not main"}), 200

    try:
        subprocess.Popen(["/usr/bin/sudo", DEPLOY_TRIGGER_SCRIPT])
    except Exception as e:
        app.logger.exception("Failed to launch deploy trigger script")
        return jsonify({"error": f"Could not start deploy: {e}"}), 500

    return jsonify({"status": "deploy scheduled"}), 202


# Confirmed against the real API as the correct value ("DIRECT GRN" — the
# string shown in GET /grn responses — is only a display label; POST
# rejects it and expects this instead).
_GRN_TYPE = "DIRECT"

# Only "Cash" is currently supported for goods-received payment method. No
# endpoint was found to discover other payment methods (no /payment-methods,
# and GET /grn doesn't expose one either without existing history), and this
# id worked unchanged across two different Sales Intellect accounts we
# tested against, suggesting it's shared/global rather than account-specific
# — but that's not confirmed against vendor docs. If another payment method
# is ever needed (e.g. "Card"), this needs a real discovery mechanism first.
_GRN_CASH_PAYMENT_METHOD_ID = "TldVZ1lzSnVUejBPRjN5RVVkWnAxdz09"


class GrnRefused(Exception):
    """Raised by _submit_grn when any line is incomplete: nothing is created.

    A GRN is one delivery note — saving only the complete lines would leave
    the Sales Intellect GRN quietly short of what was delivered, and nobody would know
    which lines were dropped. So it's all or nothing, enforced here (not just
    in the UI) so a replayed or direct call can't create a partial GRN either.
    """

    def __init__(self, incomplete):
        self.incomplete = incomplete
        by_reason = {}
        for entry in incomplete:
            by_reason.setdefault(entry["server_reason"], []).append(entry["text"])
        parts = []
        if "quantity_missing" in by_reason:
            names = by_reason["quantity_missing"]
            parts.append(f"{len(names)} line(s) have no quantity: {', '.join(names)}.")
        if "not_found" in by_reason:
            names = by_reason["not_found"]
            parts.append(f"{len(names)} line(s) have no matching product: {', '.join(names)}.")
        self.message = "Nothing was saved. " + " ".join(parts)
        super().__init__(self.message)

    def as_results(self, grn_items):
        """Per-line failure results, for callers that report line by line."""
        reasons = {e["text"]: e["server_reason"] for e in self.incomplete}
        results = []
        for item in grn_items:
            name = item.get("name") or item.get("raw_text", "")
            text = item.get("raw_text") or name
            if text in reasons:
                error = f"{name}: {self.message}"
            else:
                error = f"{name}: not saved — the GRN was refused because other lines are incomplete."
            results.append({
                "raw_text": item.get("raw_text", ""), "name": name,
                "success": False, "error": error,
            })
        return results


def _grn_incomplete_reason(item):
    if not item.get("matched_product_id"):
        return "not_found"
    if item.get("quantity") is None:
        return "quantity_missing"
    return None


# An identical payload to the shop's previous GRN only counts as a repeat
# submit if it comes this soon after it; a same-lines delivery later is
# treated as a genuinely new one.
GRN_DUPLICATE_WINDOW_S = 15 * 60


class GrnDuplicate(Exception):
    """Raised by _submit_grn when the payload is identical to the shop's
    previous GRN and the caller hasn't confirmed it's intentional."""

    def __init__(self, shop_name, previous, line_count):
        age = time.time() - previous["submitted_at"]
        self.previous = {
            "age_s": round(age), "lines": previous["lines"],
            "attempt_id": previous.get("attempt_id"),
        }
        self.message = (
            f"These {line_count} line(s) are identical to the last GRN submitted for "
            f"{shop_name or 'this shop'} ({grn_store.age_text(age)}). Submit again?"
        )
        super().__init__(self.message)


def _rejected_line(exc, line_count):
    """If the Sales Intellect API rejected one specific GRN line, returns
    (index, detail): its error body names the field, e.g.
    {"errors": {"code": "INVALID_VALUE", "field": "items[8].product_id",
    "details": "GRN creation is restricted for products with stock control
    disabled"}}. The index is into the items we sent. None if the error
    isn't about a line (auth, network, an index out of range...)."""
    try:
        errors = json.loads(getattr(exc, "body", "") or "")["errors"]
        match = re.fullmatch(r"items\[(\d+)\]\..+", errors.get("field", ""))
        index = int(match.group(1)) if match else None
        if index is not None and index < line_count:
            # The API spells the explanation "details" (seen live), and may use
            # "detail" or "message" elsewhere — take whichever is there.
            reason = errors.get("details") or errors.get("detail") or errors.get("message")
            return index, reason or errors.get("code") or "rejected"
    except Exception:
        pass
    return None


def _submit_grn(grn_items, shop_id, supplier_id, shop_name, grn_date=None, confirm_duplicate=False):
    """Create one GRN covering every goods_received item, mirroring how a
    real goods-received note bundles everything from one delivery together
    (rather than one API call per line item, like stock_update does).

    All or nothing: if any line has no matched product or no quantity,
    raises GrnRefused and creates nothing.

    Raises GrnDuplicate if the payload is identical to this shop's previous
    GRN submitted within GRN_DUPLICATE_WINDOW_S, unless confirm_duplicate
    says the user chose to submit it again.

    grn_date: ISO date string chosen in the UI (defaults to today there);
    falls back to today here too in case an older/other caller omits it.
    """
    results = []
    started = time.perf_counter()
    incomplete_items = [it for it in grn_items if _grn_incomplete_reason(it)]
    complete = [it for it in grn_items if it not in incomplete_items]
    timing.log("grn_item_split", incomplete=len(incomplete_items), complete=len(complete))

    if incomplete_items:
        incomplete = [{
            "text": it.get("raw_text") or it.get("name", ""),
            "matched_product_id": it.get("matched_product_id"),
            "server_reason": _grn_incomplete_reason(it),
        } for it in incomplete_items]
        events.log_event(
            "grn_refused", "api", shop=shop_name, shop_id=shop_id,
            lines_sent=len(grn_items), lines_complete=len(complete),
            lines_incomplete=len(incomplete), grn_created=False, incomplete=incomplete,
        )
        timing.log("grn_refused", incomplete=len(incomplete), reason="incomplete_lines", created="none")
        raise GrnRefused(incomplete)

    # Cost comes from the cached catalog (see get_catalog()) — no separate
    # API call, and the cache stores cost per product already.
    cost_by_id = {}
    with timing.timed("fetch_product_costs"):
        try:
            catalog, _ = get_catalog()
            if catalog is not None:
                cost_by_id = {p["product_id"]: p.get("cost") or 0 for p in catalog}
            else:
                app.logger.warning("No catalog cache available for GRN cost lookup; defaulting unit_cost to 0.")
        except Exception:
            app.logger.exception("Could not load product costs for GRN; defaulting unit_cost to 0.")

    with timing.timed("build_grn_payload", line_items=len(complete)):
        grn_line_items = []
        grn_total = 0
        for item in complete:
            product_id = item["matched_product_id"]
            qty = int(item["quantity"])
            unit_cost = cost_by_id.get(product_id) or 0
            total_cost = unit_cost * qty
            grn_total += total_cost
            grn_line_items.append({
                "product_id": product_id,
                "qty": qty,
                "unit_cost": unit_cost,
                "total_unit_cost": total_cost,
                "expire_mode": "OFF",
                "expire_date": "",
            })

        payload = {
            "supplier_id": supplier_id,
            "shop_id": shop_id,
            "grn_date": grn_date or date.today().isoformat(),
            "payment_method_id": _GRN_CASH_PAYMENT_METHOD_ID,
            "supplier_invoice_no": "",
            "addition_information": "",
            "grn_type": _GRN_TYPE,
            "grn_total": grn_total,
            "items": grn_line_items,
        }

    fingerprint = grn_store.fingerprint(
        shop_id, payload["grn_date"], [(i["product_id"], i["qty"]) for i in grn_line_items],
    )
    previous = grn_store.get(shop_id)
    if (
        previous and previous["fingerprint"] == fingerprint
        and time.time() - previous["submitted_at"] <= GRN_DUPLICATE_WINDOW_S
    ):
        duplicate = GrnDuplicate(shop_name, previous, len(grn_line_items))
        events.log_event(
            "duplicate_submission", "api", level="WARN", shop=shop_name, shop_id=shop_id,
            matches_attempt_id=previous.get("attempt_id"), age_s=duplicate.previous["age_s"],
            lines=len(grn_line_items),
            action="submitted_anyway" if confirm_duplicate else "asked_user",
        )
        if not confirm_duplicate:
            raise duplicate

    try:
        with timing.timed("create_grn_api_call", line_items=len(grn_line_items)):
            grn_result = si_client.create_grn(payload)
        grn_store.put(shop_id, fingerprint, len(grn_line_items), events.current("attempt_id"))
        # POST /grn only acks; the GRN's number isn't known here (see
        # core.py, which looks it up once for the WhatsApp text and logs it).
        events.log_event(
            "grn_created", "api", shop=shop_name, shop_id=shop_id,
            grn_date=payload["grn_date"], lines_sent=len(grn_line_items),
            si_ack=((grn_result or {}).get("success") or {}).get("code") if isinstance(grn_result, dict) else None,
            elapsed_ms=round((time.perf_counter() - started) * 1000),
        )
        for item in complete:
            results.append({
                "raw_text": item.get("raw_text", ""),
                "name": item.get("name") or item.get("raw_text", ""),
                "success": True,
                "result": grn_result,
            })
    except Exception as e:
        app.logger.exception(f"GRN creation failed for {len(complete)} item(s)")
        rejected = _rejected_line(e, len(complete))
        rejected_name = None
        if rejected:
            rejected_name = complete[rejected[0]].get("name") or complete[rejected[0]].get("raw_text", "")
        events.log_event(
            "grn_failed", "api", level="ERROR", shop=shop_name, shop_id=shop_id,
            lines_sent=len(grn_line_items), status=getattr(e, "status", None),
            rejected_line=rejected[0] if rejected else None, rejected_name=rejected_name,
            rejected_detail=rejected[1] if rejected else None, error=events.body_head(str(e)),
        )
        # The API checks the whole batch and names only the first bad line, so
        # the one line it rejected goes first with its reason; the rest weren't
        # at fault, they just weren't saved with it.
        for i, item in enumerate(complete):
            name = item.get("name") or item.get("raw_text", "")
            if rejected is None:
                cause = "batch"
                error = f"Could not record goods received for {name} at {shop_name or 'this shop'}."
            elif i == rejected[0]:
                cause = "rejected"
                error = (
                    f"Sales Intellect rejected this line: {rejected[1]}. "
                    "Fix it in Sales Intellect, refresh catalog, then submit again."
                )
            else:
                cause = "blocked"
                error = f"Not saved — nothing in this GRN was created because {rejected_name} was rejected."
            # "cause" lets the page show one line for the batch instead of a
            # row per product: "rejected" (this line was the problem),
            # "blocked" (fine, but not saved with it), "batch" (whole call failed).
            result = {
                "raw_text": item.get("raw_text", ""),
                "name": name,
                "success": False,
                "error": error,
                "cause": cause,
            }
            results.insert(0, result) if rejected and i == rejected[0] else results.append(result)

    return results


if __name__ == "__main__":
    host = os.environ.get("FLASK_HOST", "127.0.0.1")
    port = int(os.environ.get("FLASK_PORT", "5050"))
    debug = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    app.run(host=host, port=port, debug=debug)
