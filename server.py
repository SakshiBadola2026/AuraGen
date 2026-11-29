import asyncio
import html
import json
import os
import re
import time
import uuid
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from google import genai
from google.genai import types

# --- 1. CONFIG & AUTO-DISCOVERED SCHEMA ---
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
load_dotenv(BASE_DIR / "env.env")

PRIMARY_MODEL = "gemini-3.5-flash-lite"
UI_CACHE, FIELD_GUIDE_CACHE = {}, {}
DATA_LOCK = asyncio.Lock()
key_index = 0


def load_form_schema(html_text=None):
    """Auto-read title, sections, and field labels from any HTML form (no fixed IDs)."""
    if html_text is None:
        p = BASE_DIR / "index.html"
        if not p.exists():
            return "Web Application", [], {}
        html_text = p.read_text(encoding="utf-8")

    t = (
        re.search(r'<h2[^>]*id="formTitle"[^>]*>(.*?)</h2>', html_text, re.DOTALL)
        or re.search(r"<h[12][^>]*>(.*?)</h[12]>", html_text, re.DOTALL)
        or re.search(r"<title[^>]*>(.*?)</title>", html_text, re.DOTALL)
    )
    title = " ".join(html.unescape(re.sub(r"<[^>]+>", "", t.group(1))).split()) if t else "Web Application"
    f = re.search(r'<form[^>]*id="proposalForm"[^>]*>(.*?)</form>', html_text, re.DOTALL) or re.search(r"<form\b[^>]*>(.*?)</form>", html_text, re.DOTALL)
    body = f.group(1) if f else html_text

    sections = list(dict.fromkeys(re.findall(r'data-section="([^"]+)"', body)))
    labels = {
        fid: " ".join(html.unescape(re.sub(r"<[^>]+>", "", lhtml)).replace("*", "").split())[:80]
        for fid, lhtml in re.findall(r'<label[^>]*for="([^"]+)"[^>]*>(.*?)</label>', body, re.DOTALL)
    }
    fields = {}
    for tag in re.findall(r"<(?:input|select|textarea)\b[^>]*>", body):
        nm = re.search(r'(?:name|data-field|id)="([^"]+)"', tag)
        im = re.search(r'id="([^"]+)"', tag)
        if nm:
            fields[nm.group(1)] = labels.get(im.group(1) if im else nm.group(1), nm.group(1))
    return title, sections, fields


FORM_TITLE, FORM_SECTIONS, FORM_FIELDS = load_form_schema()


# --- 2. GEMINI HELPER (KEY ROTATION + TIMEOUT) ---
def get_api_keys():
    keys = [k.strip() for k in os.getenv("GEMINI_API_KEYS", "").split(",") if k.strip()]
    if not keys and (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")):
        keys.append((os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")).strip())
    return keys


def parse_json(text):
    return json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip()))


async def ask_gemini(prompt, system=None, json_mode=False, timeout=5.0):
    global key_index
    keys = get_api_keys()
    if not keys:
        return None
    cfg = {"temperature": 0.15}
    if system:
        cfg["system_instruction"] = system
    if json_mode:
        cfg["response_mime_type"] = "application/json"

    for _ in range(min(len(keys), 3)):
        key = keys[key_index % len(keys)]
        key_index += 1
        try:
            client = genai.Client(api_key=key)
            res = await asyncio.wait_for(
                client.aio.models.generate_content(model=PRIMARY_MODEL, contents=prompt, config=types.GenerateContentConfig(**cfg)),
                timeout=timeout,
            )
            return res.text.strip()
        except Exception:
            continue
    return None


# --- 3. AI ELEMENT / FIELD GUIDANCE (ANY FRONTEND) ---
def safe_token(value, fallback="item"):
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(value or ""))[:40]
    return cleaned or fallback


async def warm_field_guides(custom_fields=None, app_title=FORM_TITLE, page_context=""):
    target_fields = custom_fields if custom_fields else FORM_FIELDS
    if (not custom_fields and FIELD_GUIDE_CACHE) or not get_api_keys() or not target_fields:
        return
    prompt = (
        f"Generate short helpful tooltips for '{app_title}'. "
        'Return JSON mapping each key to {"guide": "max 10 words", "example": "max 5 words"}: '
        + json.dumps(target_fields, ensure_ascii=False)
    )
    raw = await ask_gemini(prompt, json_mode=True, timeout=12.0)
    if not raw:
        return
    try:
        for k, v in parse_json(raw).items():
            if k in target_fields and isinstance(v, dict) and v.get("guide") and v.get("example"):
                cache_key = f"{page_context}:{k}" if page_context else k
                FIELD_GUIDE_CACHE[cache_key] = {"guide": str(v["guide"]).strip(), "example": str(v["example"]).strip()}
    except Exception:
        pass


async def get_field_guidance(name, label, page_context=""):
    cache_key = f"{page_context}:{name}" if page_context else name
    if cache_key in FIELD_GUIDE_CACHE:
        return FIELD_GUIDE_CACHE[cache_key], "GEMINI_CACHE"
    ctx_note = f" on a '{page_context}' page" if page_context else ""
    raw = await ask_gemini(
        f'Return JSON {{"guide": "max 10 words tip", "example": "max 5 words"}} for UI element "{label}" ({name}){ctx_note}.',
        json_mode=True, timeout=4.5,
    )
    if raw:
        try:
            d = parse_json(raw)
            g, e = str(d.get("guide", "")).strip(), str(d.get("example", "")).strip()
            if g and e:
                FIELD_GUIDE_CACHE[cache_key] = {"guide": g, "example": e}
                return FIELD_GUIDE_CACHE[cache_key], "GEMINI_LIVE"
        except Exception:
            pass
    return {"guide": f"Helpful context for {label}.", "example": "Standard input"}, "OFFLINE_FALLBACK"


# --- 4. UNIVERSAL ADAPTIVE UI & SAFETY VALIDATOR (NO FIXED IDS) ---
def build_wizard_prompt(title=FORM_TITLE, sections=FORM_SECTIONS, form_tag_id="wizardForm", slots=None, actions=None):
    form_tag_id = safe_token(form_tag_id, "wizardForm")
    slots = [safe_token(s, "slot") for s in (slots or ["wizardFields", "wizardProgress", "wizardStatus"])]
    actions = [safe_token(a, "action") for a in (actions or ["previous", "next", "confirm", "restore"])]
    sec_rule = f"from: {', '.join(sections)}" if sections else "or omit data-start-section"
    slots_html = "".join(f'<div id="{s}"></div>' for s in slots)
    btn_classes = {"previous": "btn-ghost", "next": "btn-primary", "confirm": "btn-success", "restore": "btn-ghost"}
    btn_labels = {"previous": "Previous", "next": "Next section", "confirm": "Confirm &amp; Finish", "restore": "Back to Full Form"}
    btns_html = "".join(f'<button type="button" class="{btn_classes.get(a, "btn-ghost")}" data-action="{a}">{btn_labels.get(a, a.title())}</button>' for a in actions)
    return (
        f"You are AuraGen, an adaptive UI generator for '{html.escape(str(title))}'. Output compact raw HTML only (no markdown fences).\n"
        '- Root: <div class="wizard-box">...</div> with tailored <h2>, short <p>, and <div class="wizard-callout"><strong>...</strong><ul class="wizard-checklist"><li>...</li></ul></div> (2-3 items, no PII).\n'
        f'- One <form id="{form_tag_id}" data-start-section="SECTION"> ({sec_rule}) containing {slots_html}, and:\n'
        f'<div class="wizard-actions">{btns_html}</div>\n'
        "- Never use <input>, <select>, <textarea>, <style>, <script>, comments, or javascript:/data: URLs."
    )


UNIVERSAL_PROMPT = """You are AuraGen, a universal self-healing UI generator for any website or web app (e-commerce, SaaS, booking, dashboards, or forms).
Output compact raw HTML only (no markdown fences, no explanations).
- Root MUST be <div class="auragen-assist-panel">...</div>.
- Include a tailored <h2>, short reassuring <p>, a <div class="wizard-callout"><strong>...</strong><ul class="wizard-checklist"><li>...</li></ul></div> with 2-3 clear next steps, and optional <div class="wizard-actions"><button type="button" class="btn-primary" data-action="apply">...</button><button type="button" class="btn-ghost" data-action="dismiss">Dismiss</button></div>.
- Allowed tags ONLY: div, section, p, h2, h3, label, button, span, strong, ul, li.
- Allowed attrs ONLY: class, id, type, data-action, data-target. Never use <script>, <style>, <input>, onclick, comments, or javascript:/data: URLs."""


SYSTEM_PROMPT = build_wizard_prompt()


class SafeHTMLCheck(HTMLParser):
    ALLOWED_TAGS = {"div", "section", "form", "p", "h2", "h3", "label", "button", "span", "strong", "ul", "li"}
    ALLOWED_ATTRS = {"class", "id", "type", "data-action", "data-start-section", "data-target"}

    def __init__(self, wizard_mode=True, valid_sections=None, form_tag_id="wizardForm", slots=None, actions=None):
        super().__init__(convert_charrefs=True)
        self.wizard_mode = wizard_mode
        self.secs = set(FORM_SECTIONS) if valid_sections is None else valid_sections
        self.form_tag_id = form_tag_id
        self.expected_slots = set(slots) if slots is not None else {"wizardFields", "wizardProgress", "wizardStatus"}
        self.expected_actions = set(actions) if actions is not None else {"previous", "next", "confirm", "restore"}
        self.ok, self.stack, self.root_seen, self.ids, self.slots, self.acts, self.forms = True, [], False, set(), set(), {}, 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag not in self.ALLOWED_TAGS or any(k not in self.ALLOWED_ATTRS for k in a) or (self.root_seen and not self.stack):
            self.ok = False
        if any("javascript:" in v.lower() or "data:" in v.lower() for v in a.values()):
            self.ok = False
        if not self.root_seen:
            self.root_seen = True
            if tag != "div" or a.get("class") not in {"wizard-box", "auragen-assist-panel"}:
                self.ok = False
            elif self.wizard_mode and a.get("class") != "wizard-box":
                self.ok = False
        if a.get("id"):
            if a["id"] in self.ids or (self.wizard_mode and a["id"] in self.expected_slots and "form" not in self.stack):
                self.ok = False
            self.ids.add(a["id"])
            if a["id"] in self.expected_slots:
                self.slots.add(a["id"])
        if self.wizard_mode:
            if tag == "form":
                self.forms += 1
                sec = a.get("data-start-section")
                if a.get("id") != self.form_tag_id or (sec and self.secs and sec not in self.secs):
                    self.ok = False
            if tag == "button":
                act = a.get("data-action")
                if "form" not in self.stack or a.get("type") != "button" or act not in self.expected_actions:
                    self.ok = False
                else:
                    self.acts[act] = self.acts.get(act, 0) + 1
        elif tag == "form":
            self.ok = False
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag.lower():
            self.ok = False
        else:
            self.stack.pop()

    def handle_comment(self, data): self.ok = False
    def handle_decl(self, decl): self.ok = False


def validate_html(markup, wizard_mode=True, valid_sections=None, form_tag_id="wizardForm", slots=None, actions=None):
    if not markup or len(markup) > 15000:
        return False
    p = SafeHTMLCheck(wizard_mode=wizard_mode, valid_sections=valid_sections, form_tag_id=form_tag_id, slots=slots, actions=actions)
    try:
        p.feed(markup)
        p.close()
    except Exception:
        return False
    if not (p.ok and p.root_seen and not p.stack):
        return False
    if wizard_mode:
        return p.forms == 1 and p.slots == p.expected_slots and p.acts == {a: 1 for a in p.expected_actions}
    return True


def fallback_html(wizard_mode=True, form_tag_id="wizardForm", slots=None, actions=None):
    if wizard_mode:
        form_tag_id = safe_token(form_tag_id, "wizardForm")
        slots = [safe_token(s, "slot") for s in (slots or ["wizardFields", "wizardProgress", "wizardStatus"])]
        actions = [safe_token(a, "action") for a in (actions or ["previous", "next", "confirm", "restore"])]
        btn_classes = {"previous": "btn-ghost", "next": "btn-primary", "confirm": "btn-success", "restore": "btn-ghost"}
        btn_labels = {"previous": "Previous", "next": "Next section", "confirm": "Confirm &amp; Finish", "restore": "Back to Full Form"}
        slots_html = "".join(f'<div id="{s}"></div>' for s in slots)
        btns_html = "".join(f'<button type="button" class="{btn_classes.get(a, "btn-ghost")}" data-action="{a}">{btn_labels.get(a, a.title())}</button>' for a in actions)
        return f'<div class="wizard-box"><form id="{form_tag_id}">{slots_html}<div class="wizard-actions">{btns_html}</div></form></div>'
    return '<div class="auragen-assist-panel"><h2>Need a hand?</h2><p>Here is a quick summary of what you can do next.</p><div class="wizard-callout"><strong>Quick Steps</strong><ul class="wizard-checklist"><li>Review the highlighted section</li><li>Use search or filters to jump directly</li></ul></div><div class="wizard-actions"><button type="button" class="btn-ghost" data-action="dismiss">Dismiss</button></div></div>'


async def generate_adaptive_ui(trigger, score, context):
    wizard_mode = context.get("mode") == "wizard" or bool(context.get("formId"))
    form_tag_id = safe_token(context.get("wizardFormId"), "wizardForm")
    slots = list(dict.fromkeys(safe_token(s, "slot") for s in context["slots"][:8])) if isinstance(context.get("slots"), list) and context["slots"] else None
    actions = list(dict.fromkeys(safe_token(a, "action") for a in context["actions"][:8])) if isinstance(context.get("actions"), list) and context["actions"] else None
    sections = context.get("sections") if isinstance(context.get("sections"), list) else FORM_SECTIONS

    key = f"{int(wizard_mode)}|{trigger}|{json.dumps(context, sort_keys=True)}"
    if key in UI_CACHE:
        return UI_CACHE[key], "CACHE_HIT"

    sys_prompt = build_wizard_prompt(context.get("title", FORM_TITLE), sections, form_tag_id, slots, actions) if wizard_mode else UNIVERSAL_PROMPT
    raw = await ask_gemini(f"Trigger: {trigger} (score {score}/100). Context: {json.dumps(context, ensure_ascii=False)}", system=sys_prompt, timeout=8.0)
    if raw:
        markup = re.sub(r"^```(?:html)?\s*|\s*```$", "", raw.strip())
        if validate_html(markup, wizard_mode=wizard_mode, valid_sections=set(sections), form_tag_id=form_tag_id, slots=slots, actions=actions):
            UI_CACHE[key] = markup
            return markup, "GEMINI_STREAM"
    return fallback_html(wizard_mode, form_tag_id, slots, actions), "SERVER_SAFE_FALLBACK"


generate_wizard_html = generate_adaptive_ui


# --- 5. AI UNDERWRITING & UNIVERSAL SUBMISSION REVIEW ---
PII_KEYS = {"name", "fullname", "email", "phone", "mobile", "address", "pan", "aadhaar", "ssn", "password", "idnumber", "nomineename", "token"}


async def assess_proposal_with_llm(data):
    """Evaluate insurance proposals OR any generic application payload without PII."""
    if "sumInsured" not in data and "policyType" not in data:
        safe_data = {k: v for k, v in data.items() if k.lower() not in PII_KEYS}
        raw = await ask_gemini(
            "Review this anonymized application/checkout submission. "
            'Return JSON {"status": "REVIEWED", "category": "2-4 word summary tier", "note": "1 concise professional sentence"}: '
            + json.dumps(safe_data, ensure_ascii=False),
            json_mode=True, timeout=8.0,
        )
        if raw:
            try:
                r = parse_json(raw)
                return "", {"status": str(r.get("status", "REVIEWED")), "riskTier": str(r.get("category", "Standard")), "underwritingNote": str(r.get("note", "Submission reviewed.")), "assessedBy": "GEMINI_LLM"}
            except Exception:
                pass
        return "", {"status": "REVIEWED", "riskTier": "Standard", "underwritingNote": "Submission verified locally.", "assessedBy": "OFFLINE_FALLBACK"}

    sum_str, freq = str(data.get("sumInsured", "₹10,00,000")), str(data.get("frequency", "Annual"))
    profile = {k: data.get(k, d) for k, d in (("policyType", "Health Insurance"), ("sumInsured", sum_str), ("tenure", "3 Years"), ("frequency", freq), ("dob", ""), ("tobacco", "No"), ("occupation", ""), ("income", ""), ("medical", "None"))}
    prompt = (
        "Calculate INR insurance quote from this anonymized profile (basePremium=0.0085*sumInsured; +20% tobacco if Occasional/Regular/Yes; +15% medical if not None; -8% if Annual; net=max(1800,...); gst18=0.18*net; totalPayable=net+gst18). "
        'Return JSON {"riskTier":"Standard Risk"|"Rated Risk","basePremium":num,"discount":num,"gst18":num,"totalPayable":num,"status":"APPROVED_PRELIMINARY","underwritingNote":"1 sentence"}: '
        + json.dumps(profile)
    )
    raw = await ask_gemini(prompt, json_mode=True, timeout=8.0)
    if raw:
        try:
            r = parse_json(raw)
            return sum_str, {
                "riskTier": str(r["riskTier"]), "basePremium": round(float(r["basePremium"]), 2),
                "discount": round(float(r["discount"]), 2), "gst18": round(float(r["gst18"]), 2),
                "totalPayable": round(float(r["totalPayable"]), 2), "status": str(r.get("status", "APPROVED_PRELIMINARY")),
                "underwritingNote": str(r.get("underwritingNote", "Preliminary underwriting completed.")), "assessedBy": "GEMINI_LLM",
            }
        except Exception:
            pass

    amt = 5_000_000 if ("50,00,000" in sum_str or "50L" in sum_str) else 2_500_000 if ("25,00,000" in sum_str or "25L" in sum_str) else 500_000 if ("5,00,000" in sum_str or "5L" in sum_str) else 1_000_000
    base = amt * 0.0085
    tob = base * 0.20 if any(w in str(data.get("tobacco", "")).lower() for w in ("regular", "occasional", "yes")) else 0.0
    med = base * 0.15 if (str(data.get("medical", "")).strip().lower() not in ("", "none")) else 0.0
    disc = base * 0.08 if "annual" in freq.lower() else 0.0
    net = max(1800, base + tob + med - disc)
    gst = round(net * 0.18, 2)
    return sum_str, {"riskTier": "Standard Risk" if tob == 0 and med == 0 else "Rated Risk", "basePremium": round(base, 2), "discount": round(disc, 2), "gst18": gst, "totalPayable": round(net + gst, 2), "status": "APPROVED_PRELIMINARY", "underwritingNote": "Preliminary quote calculated via local fallback rules.", "assessedBy": "OFFLINE_FALLBACK"}


# --- 6. FASTAPI APP, CORS, ROUTES & WEBSOCKET ---
app = FastAPI(title="AuraGen — Universal Adaptive UI Engine")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(warm_field_guides())


@app.get("/")
async def serve_frontend():
    index_file = BASE_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {"status": "ok", "service": "AuraGen Universal Adaptive UI Engine", "ws": "/ws/telemetry", "adapt": "/api/adapt"}


@app.get("/health")
async def health():
    return {"status": "ok", "platform": "AuraGen Enterprise", "keys_loaded": len(get_api_keys()), "sections_discovered": FORM_SECTIONS, "fields_discovered": len(FORM_FIELDS), "guides_cached": len(FIELD_GUIDE_CACHE), "model": PRIMARY_MODEL}


@app.get("/api/field-guidance")
async def get_field_guidance_endpoint(name: str, label: str = "", page: str = ""):
    t0 = time.time()
    guide, source = await get_field_guidance(name, label or FORM_FIELDS.get(name, name), page_context=page)
    return {"status": "ok", "fieldName": name, "source": source, "latencyMs": round((time.time() - t0) * 1000, 2), **guide}


@app.post("/api/adapt")
async def adapt_ui_endpoint(request: Request):
    """REST endpoint for any website or framework (React, Vue, HTML, mobile) without WebSockets."""
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return JSONResponse({"status": "error", "message": "Payload must be a JSON object"}, status_code=400)
        score = max(0, min(100, int(payload.get("cognitiveScore") if payload.get("cognitiveScore") is not None else 70)))
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid JSON or cognitiveScore"}, status_code=400)
    trigger = str(payload.get("trigger", "hesitation"))[:40]
    ctx = payload.get("domContext") if isinstance(payload.get("domContext"), dict) else {}
    t0 = time.time()
    markup, source = await generate_adaptive_ui(trigger, score, ctx)
    return {"status": "ok", "html": markup, "reason": trigger, "latencyMs": round((time.time() - t0) * 1000, 2), "source": source}


@app.post("/api/submit")
@app.post("/api/proposals/submit")
async def submit_proposal(request: Request):
    try:
        data = await request.json()
        if not isinstance(data, dict):
            return JSONResponse({"status": "error", "message": "Payload must be a JSON object"}, status_code=400)
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid JSON"}, status_code=400)

    sum_str, underwriting = await assess_proposal_with_llm(data)
    if "sumInsured" in data or "policyType" in data:
        record = {
            "applicationId": f"AURA-{datetime.now().year}-{uuid.uuid4().hex[:6].upper()}",
            "submittedAt": datetime.now().isoformat(),
            "applicant": {k: data.get(k, "") for k in ("fullName", "email", "phone", "dob", "cityState", "idType", "idNumber", "nomineeName", "nomineeRelation")},
            "coverage": {"policyType": data.get("policyType", "Health Insurance"), "sumInsured": sum_str, "tenure": data.get("tenure", "3 Years"), "frequency": str(data.get("frequency", "Annual"))},
            "underwriting": underwriting,
        }
        record["applicant"]["fullName"] = record["applicant"]["fullName"] or "Applicant"
    else:
        record = {"applicationId": f"AURA-{datetime.now().year}-{uuid.uuid4().hex[:6].upper()}", "submittedAt": datetime.now().isoformat(), "data": data, "review": underwriting}

    async with DATA_LOCK:
        db_file = DATA_DIR / "applications.json"
        try:
            existing = json.loads(db_file.read_text(encoding="utf-8")) if db_file.exists() else []
            if not isinstance(existing, list):
                existing = []
        except Exception:
            existing = []
        existing.append(record)
        db_file.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")
    return JSONResponse({"status": "success", "record": record})


TRIGGERS = {"hesitation", "rage_click", "rapid_submit", "erratic_cursor"}


@app.websocket("/ws/telemetry")
async def telemetry_ws(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            try:
                payload = json.loads(await ws.receive_text())
                if not isinstance(payload, dict):
                    continue
                if payload.get("type") == "PING":
                    await ws.send_json({"type": "PONG"})
                    continue
                if payload.get("type") == "REGISTER_CONTEXT":
                    fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else {}
                    title = str(payload.get("title", "Web App"))[:60]
                    page_ctx = str(payload.get("page") or payload.get("title") or "")[:40]
                    asyncio.create_task(warm_field_guides(fields, title, page_context=page_ctx))
                    await ws.send_json({"type": "CONTEXT_REGISTERED", "count": len(fields)})
                    continue
                if payload.get("type") == "FIELD_GUIDANCE_REQUEST":
                    name = str(payload.get("fieldName", "")).strip()
                    label = str(payload.get("fieldLabel", FORM_FIELDS.get(name, name))).strip()
                    page = str(payload.get("page", "")).strip()
                    t0 = time.time()
                    guide, source = await get_field_guidance(name, label, page_context=page)
                    await ws.send_json({"type": "FIELD_GUIDANCE_RESPONSE", "fieldName": name, "latencyMs": round((time.time() - t0) * 1000, 2), "source": source, **guide})
                    continue

                events = payload.get("events") if isinstance(payload.get("events"), list) else []
                trigger = next((e.get("type") for e in events if isinstance(e, dict) and (e.get("type") in TRIGGERS or payload.get("universal"))), None)
                if not trigger:
                    continue
                raw_score = payload.get("cognitiveScore")
                score = max(0, min(100, int(raw_score if raw_score is not None else 0)))
                ctx = payload.get("domContext") if isinstance(payload.get("domContext"), dict) else {}
                safe_ctx = {
                    k: v for k, v in {
                        "formId": str(ctx.get("formId", ""))[:40] or None,
                        "wizardFormId": str(ctx.get("wizardFormId", ""))[:40] or None,
                        "mode": str(ctx.get("mode", ""))[:20] or None,
                        "pageType": str(ctx.get("pageType", ""))[:40] or None,
                        "title": str(ctx.get("title", ""))[:60] or None,
                        "activeSection": str(ctx.get("activeSection", ""))[:40] or None,
                        "activeField": str(ctx.get("activeField", ""))[:60] or None,
                        "sections": [str(s)[:30] for s in ctx["sections"][:8]] if isinstance(ctx.get("sections"), list) else None,
                        "slots": [str(s)[:30] for s in ctx["slots"][:8]] if isinstance(ctx.get("slots"), list) else None,
                        "actions": [str(s)[:20] for s in ctx["actions"][:8]] if isinstance(ctx.get("actions"), list) else None,
                        "incompleteSections": [str(s)[:30] for s in ctx["incompleteSections"][:8]] if isinstance(ctx.get("incompleteSections"), list) else None,
                    }.items() if v is not None
                }
                t0 = time.time()
                markup, source = await generate_adaptive_ui(trigger, score, safe_ctx)
                await ws.send_json({"type": "RENDER_UI", "html": markup, "reason": trigger, "latencyMs": round((time.time() - t0) * 1000, 2), "source": source})
            except (json.JSONDecodeError, ValueError, TypeError) as err:
                await ws.send_json({"type": "ERROR", "message": str(err)})
    except WebSocketDisconnect:
        pass
