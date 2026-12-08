import asyncio
import html
import json
import os
import re
import sqlite3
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


async def ask_gemini_stream(prompt, system=None, timeout=1.8, on_chunk=None):
    """Stream tokens from Gemini with a strict latency budget for sub-2s redesigns."""
    global key_index
    keys = get_api_keys()
    if not keys:
        return None
    cfg = {"temperature": 0.15}
    if system:
        cfg["system_instruction"] = system

    for _ in range(min(len(keys), 3)):
        key = keys[key_index % len(keys)]
        key_index += 1
        chunks = []
        try:
            client = genai.Client(api_key=key)

            async def _consume():
                stream = await client.aio.models.generate_content_stream(
                    model=PRIMARY_MODEL,
                    contents=prompt,
                    config=types.GenerateContentConfig(**cfg),
                )
                async for part in stream:
                    text = getattr(part, "text", None)
                    if text:
                        chunks.append(text)
                        if on_chunk:
                            await on_chunk(text)

            await asyncio.wait_for(_consume(), timeout=timeout)
            full_text = "".join(chunks).strip()
            if full_text:
                return full_text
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


DEFAULT_FIELD_FALLBACKS = {
    "policyType": ("Choose the insurance category that matches your protection goal.", "Health Insurance"),
    "sumInsured": ("Select your maximum annual coverage amount.", "₹10,00,000"),
    "tenure": ("Pick how many years this coverage period stays active.", "3 Years"),
    "startDate": ("Choose the date your policy coverage should begin.", "YYYY-MM-DD (e.g. today)"),
    "frequency": ("Select your billing schedule; Annual saves 8% automatically.", "Annual (Saves 8%)"),
    "fullName": ("Enter your full legal name exactly as on PAN or Aadhaar.", "Asha Sharma"),
    "dob": ("Enter your date of birth for age and eligibility verification.", "1995-05-15"),
    "gender": ("Select the gender listed on your official government ID.", "Female"),
    "maritalStatus": ("Select your current marital status (optional for individual plans).", "Married"),
    "nationality": ("Enter your country of citizenship.", "Indian"),
    "tobacco": ("Declare any tobacco or alcohol consumption honestly.", "No"),
    "occupation": ("Select the category that best describes your primary work.", "Salaried Professional"),
    "income": ("Choose your gross annual income range before deductions.", "₹5L – ₹15L"),
    "employer": ("Enter your current employer or registered business name.", "Acme Solutions Pvt Ltd"),
    "medical": ("List any pre-existing conditions or surgeries, or type None.", "None"),
    "email": ("Enter a valid email address for policy updates and summary.", "asha.sharma@example.com"),
    "phone": ("Enter your 10-digit mobile number for application updates.", "+91 98765 43210"),
    "address": ("Provide your flat/house number, building, and street address.", "42 Rajpur Road, Civil Lines"),
    "cityState": ("Enter your current city and state of residence.", "Dehradun, Uttarakhand"),
    "pincode": ("Enter your 6-digit residential postal PIN code.", "248001"),
    "idType": ("Choose the government-issued KYC ID you will verify next.", "PAN Card"),
    "idNumber": ("Enter your KYC ID number (10-char PAN or 12-digit Aadhaar).", "ABCDE1234F"),
    "nomineeName": ("Name the beneficiary who should receive claim benefits.", "Rohan Sharma"),
    "nomineeRelation": ("Select how the nominee is related to you.", "Spouse"),
    "prevPolicy": ("Optional: enter a prior policy number to carry forward NCB.", "POL-98234-OLD"),
    "agree": ("Check to confirm all stated details are accurate.", "Checked"),
}


async def get_field_guidance(name, label, page_context="", error_reason=""):
    safe_err = re.sub(r"[^A-Za-z0-9 _.:/-]", "", str(error_reason or "")).strip()[:64]
    cache_key = f"{page_context}:{name}:{safe_err}" if (page_context or safe_err) else name
    if cache_key in FIELD_GUIDE_CACHE:
        return FIELD_GUIDE_CACHE[cache_key], "GEMINI_CACHE"
    ctx_note = f" on a '{page_context}' page" if page_context else ""
    err_note = f" (current validation issue: '{safe_err}')" if safe_err else ""
    raw = await ask_gemini(
        f'Return JSON {{"guide": "max 10 words tip", "example": "max 5 words"}} for UI element "{label}" ({name}){ctx_note}{err_note}.',
        json_mode=True, timeout=6.0,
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
    fb_guide, fb_ex = DEFAULT_FIELD_FALLBACKS.get(name, (f"Complete the {label} field accurately.", "Verified entry"))
    if safe_err:
        fb_guide = f"{fb_guide} ({safe_err})"[:110]
    return {"guide": fb_guide, "example": fb_ex}, "OFFLINE_FALLBACK"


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
        f"You are AuraGen, an adaptive conversational UI generator for '{html.escape(str(title))}'. Output compact raw HTML only (no markdown fences).\n"
        "- Use AuraGen's design system classes: wizard-box, wizard-callout, wizard-checklist, wizard-actions, btn-primary, btn-ghost, btn-success.\n"
        "- Analyze frictionFieldLabel, activeField, activeFieldError, missingFieldDetails, incompleteSections, and telemetry (clickErrorRate, cursorVelocity, idleSeconds) to pinpoint the exact cause of confusion while never expecting personal user input values.\n"
        "- Root: <div class=\"wizard-box\">...</div> with a warm conversational <h2>, a reassuring short <p> specifically addressing the user's friction point, and <div class=\"wizard-callout\"><strong>...</strong><ul class=\"wizard-checklist\"><li>...</li></ul></div> (2-3 actionable tips targeting the bottleneck control/section, zero PII).\n"
        f'- One <form id="{form_tag_id}" data-start-section="SECTION"> ({sec_rule}; prefer activeSection or frictionSection if provided) containing {slots_html}, and:\n'
        f'<div class="wizard-actions">{btns_html}</div>\n'
        "- Allowed tags ONLY: div, section, form, p, h2, h3, label, button, span, strong, ul, li.\n"
        "- Never use <input>, <select>, <textarea>, <style>, <script>, comments, inline event handlers, or javascript:/data:/vbscript: URLs."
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
        if any(bad in v.lower() for v in a.values() for bad in ("javascript:", "data:", "vbscript:")):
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


async def generate_adaptive_ui(trigger, score, context, on_chunk=None):
    wizard_mode = context.get("mode") == "wizard" or bool(context.get("formId"))
    form_tag_id = safe_token(context.get("wizardFormId"), "wizardForm")
    slots = list(dict.fromkeys(safe_token(s, "slot") for s in context["slots"][:8])) if isinstance(context.get("slots"), list) and context["slots"] else None
    actions = list(dict.fromkeys(safe_token(a, "action") for a in context["actions"][:8])) if isinstance(context.get("actions"), list) and context["actions"] else None
    sections = context.get("sections") if isinstance(context.get("sections"), list) else FORM_SECTIONS

    # Cache by structural layout context (ignore volatile numeric counters so repeat triggers hit cache in <5ms)
    cache_ctx = {k: v for k, v in context.items() if k != "telemetry"}
    key = f"{int(wizard_mode)}|{trigger}|{json.dumps(cache_ctx, sort_keys=True)}"
    if key in UI_CACHE:
        return UI_CACHE[key], "CACHE_HIT"

    sys_prompt = build_wizard_prompt(context.get("title", FORM_TITLE), sections, form_tag_id, slots, actions) if wizard_mode else UNIVERSAL_PROMPT
    user_prompt = f"Trigger: {trigger} (Cognitive Load Score {score}/100). Non-PII DOM Context: {json.dumps(context, ensure_ascii=False)}"
    if on_chunk:
        raw = await ask_gemini_stream(user_prompt, system=sys_prompt, timeout=1.8, on_chunk=on_chunk)
    else:
        raw = await ask_gemini(user_prompt, system=sys_prompt, timeout=5.0)
    if raw:
        markup = re.sub(r"^```(?:html)?\s*|\s*```$", "", raw.strip())
        if validate_html(markup, wizard_mode=wizard_mode, valid_sections=set(sections), form_tag_id=form_tag_id, slots=slots, actions=actions):
            UI_CACHE[key] = markup
            return markup, "GEMINI_STREAM"
    return fallback_html(wizard_mode, form_tag_id, slots, actions), "SERVER_SAFE_FALLBACK"


async def warm_ui_cache():
    """Pre-warm adaptive wizard shells for primary friction triggers so redesigns resolve under 2 seconds."""
    if not get_api_keys() or not FORM_SECTIONS:
        return
    default_ctx = {
        "formId": "insurance-proposal-v1",
        "activeSection": FORM_SECTIONS[0],
        "activeField": "",
        "incompleteSections": FORM_SECTIONS,
    }
    for trig, score in (("hesitation", 72), ("rage_click", 85), ("erratic_cursor", 80)):
        try:
            await generate_adaptive_ui(trig, score, default_ctx)
        except Exception:
            pass


generate_wizard_html = generate_adaptive_ui


# --- 5. LOCAL UNDERWRITING & SQLITE STORAGE (ZERO USER DATA SENT TO AI) ---
def init_db():
    """Ensure the SQLite database and applications table exist."""
    db_path = DATA_DIR / "auragen.db"
    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS applications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    application_id VARCHAR(64) NOT NULL,
                    user_id INTEGER,
                    submitted_at DATETIME NOT NULL,
                    applicant_name VARCHAR(160) NOT NULL,
                    applicant_email VARCHAR(255) NOT NULL,
                    policy_type VARCHAR(100) NOT NULL,
                    sum_insured VARCHAR(60) NOT NULL,
                    risk_tier VARCHAR(80) NOT NULL,
                    total_payable FLOAT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
    finally:
        conn.close()


def save_application_to_db(record):
    """Save a submitted application record into the SQLite database."""
    init_db()
    db_path = DATA_DIR / "auragen.db"
    applicant = record.get("applicant", {})
    coverage = record.get("coverage", {})
    uw = record.get("underwriting") or record.get("review") or {}

    conn = sqlite3.connect(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO applications (
                    application_id, user_id, submitted_at, applicant_name,
                    applicant_email, policy_type, sum_insured, risk_tier,
                    total_payable, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.get("applicationId", ""),
                    None,
                    record.get("submittedAt", ""),
                    str(applicant.get("fullName") or record.get("data", {}).get("fullName") or "Applicant")[:160],
                    str(applicant.get("email") or record.get("data", {}).get("email") or "")[:255],
                    str(coverage.get("policyType") or record.get("data", {}).get("policyType") or "General")[:100],
                    str(coverage.get("sumInsured") or "")[:60],
                    str(uw.get("riskTier") or "Standard")[:80],
                    float(uw.get("totalPayable", 0.0)),
                    json.dumps(record, ensure_ascii=False),
                ),
            )
    finally:
        conn.close()


def compute_telemetry_score(telemetry):
    """Compute a bounded Cognitive Load Score (0-100) from velocity, hesitation, and click-error rate."""
    if not isinstance(telemetry, dict):
        return 0
    vel = max(0, int(telemetry.get("cursorVelocity") or 0))
    idle = max(0, int(telemetry.get("idleSeconds") or 0))
    inter = max(0, int(telemetry.get("interactions") or 0))
    errs = max(0, int(telemetry.get("clickErrors") or 0))
    total_clicks = max(0, int(telemetry.get("totalClicks") or 0))
    switches = max(0, int(telemetry.get("fieldSwitches") or 0))
    bursts = max(0, int(telemetry.get("erraticBursts") or 0))
    if "clickErrorRate" in telemetry and telemetry["clickErrorRate"] is not None:
        try:
            err_rate = min(1.0, max(0.0, float(telemetry["clickErrorRate"])))
        except (ValueError, TypeError):
            err_rate = min(1.0, errs / max(1, total_clicks)) if (total_clicks or errs) else 0.0
    else:
        err_rate = min(1.0, errs / max(1, total_clicks)) if (total_clicks or errs) else 0.0
    vel_factor = 22 if vel > 1400 else min(18, vel // 110)
    idle_factor = min(30, (idle - 4) * 5) if idle >= 5 else 0
    raw = (
        min(24, inter * 3)
        + (errs * 12)
        + round(err_rate * 28)
        + min(18, switches * 3)
        + (bursts * 12)
        + idle_factor
        + vel_factor
    )
    return max(0, min(100, int(raw)))


def sanitize_dom_context(ctx):
    """Keep only structural UI metadata and non-PII completion/telemetry counts (zero user-entered values)."""
    if not isinstance(ctx, dict):
        return {}
    telemetry = ctx.get("telemetry")
    safe_telemetry = None
    if isinstance(telemetry, dict):
        safe_telemetry = {}
        for k in ("cursorVelocity", "idleSeconds", "interactions", "clickErrors", "totalClicks", "fieldSwitches", "erraticBursts"):
            if k in telemetry:
                try:
                    safe_telemetry[k] = max(0, int(telemetry[k]))
                except (ValueError, TypeError):
                    pass
        if "clickErrorRate" in telemetry:
            try:
                safe_telemetry["clickErrorRate"] = round(min(1.0, max(0.0, float(telemetry["clickErrorRate"]))), 3)
            except (ValueError, TypeError):
                pass
        elif "clickErrors" in safe_telemetry or "totalClicks" in safe_telemetry:
            errs = safe_telemetry.get("clickErrors", 0)
            clicks = safe_telemetry.get("totalClicks", 0)
            safe_telemetry["clickErrorRate"] = round(min(1.0, errs / max(1, clicks)) if (clicks or errs) else 0.0, 3)

    clean_details = None
    if isinstance(ctx.get("missingFieldDetails"), list):
        clean_details = [
            re.sub(r"[\r\n<>]+", " ", str(s)).strip()[:90]
            for s in ctx["missingFieldDetails"][:8]
            if str(s).strip()
        ] or None

    return {
        k: v for k, v in {
            "formId": str(ctx.get("formId", ""))[:40] or None,
            "wizardFormId": str(ctx.get("wizardFormId", ""))[:40] or None,
            "mode": str(ctx.get("mode", ""))[:20] or None,
            "pageType": str(ctx.get("pageType", ""))[:40] or None,
            "title": str(ctx.get("title", ""))[:60] or None,
            "activeSection": str(ctx.get("activeSection", ""))[:40] or None,
            "activeField": str(ctx.get("activeField", ""))[:60] or None,
            "activeFieldLabel": str(ctx.get("activeFieldLabel", ""))[:80] or None,
            "activeFieldError": re.sub(r"[\r\n<>]+", " ", str(ctx.get("activeFieldError", ""))).strip()[:80] or None,
            "frictionField": str(ctx.get("frictionField", ""))[:60] or None,
            "frictionFieldLabel": str(ctx.get("frictionFieldLabel", ""))[:80] or None,
            "completedFieldCount": int(ctx["completedFieldCount"]) if isinstance(ctx.get("completedFieldCount"), int) else None,
            "totalFieldCount": int(ctx["totalFieldCount"]) if isinstance(ctx.get("totalFieldCount"), int) else None,
            "missingFields": [str(s)[:40] for s in ctx["missingFields"][:10]] if isinstance(ctx.get("missingFields"), list) else None,
            "missingFieldDetails": clean_details,
            "sections": [str(s)[:30] for s in ctx["sections"][:8]] if isinstance(ctx.get("sections"), list) else None,
            "slots": [str(s)[:30] for s in ctx["slots"][:8]] if isinstance(ctx.get("slots"), list) else None,
            "actions": [str(s)[:20] for s in ctx["actions"][:8]] if isinstance(ctx.get("actions"), list) else None,
            "incompleteSections": [str(s)[:30] for s in ctx["incompleteSections"][:8]] if isinstance(ctx.get("incompleteSections"), list) else None,
            "telemetry": safe_telemetry or None,
        }.items() if v is not None
    }


def calculate_local_quote(data, sum_str, freq):
    """Deterministically calculate INR quote amounts and default risk tier."""
    s_up = sum_str.upper()
    amt = (
        5_000_000 if ("50,00,000" in s_up or "50L" in s_up)
        else 2_500_000 if ("25,00,000" in s_up or "25L" in s_up)
        else 500_000 if ("5,00,000" in s_up or "5L" in s_up)
        else 1_000_000
    )
    base = amt * 0.0085
    tob = base * 0.20 if any(w in str(data.get("tobacco", "")).lower() for w in ("regular", "occasional", "yes")) else 0.0
    med_val = str(data.get("medical", "")).strip().lower()
    med = base * 0.15 if med_val not in ("", "none", "no", "n/a", "nil") else 0.0
    disc = base * 0.08 if "annual" in freq.lower() else 0.0
    net = max(1800.0, base + tob + med - disc)
    gst = round(net * 0.18, 2)
    return {
        "riskTier": "Standard Risk" if tob == 0 and med == 0 else "Rated Risk",
        "basePremium": round(base, 2),
        "discount": round(disc, 2),
        "gst18": gst,
        "totalPayable": round(net + gst, 2),
    }


async def assess_proposal_with_llm(data):
    """Evaluate proposals 100% locally so zero user data is ever sent to AI."""
    if "sumInsured" not in data and "policyType" not in data:
        return "", {
            "status": "REVIEWED",
            "riskTier": "Standard",
            "underwritingNote": "Submission verified locally with zero data sent to AI.",
            "assessedBy": "LOCAL_ENGINE",
        }

    sum_str = str(data.get("sumInsured") or "₹10,00,000")
    freq = str(data.get("frequency") or "Annual")
    quote = calculate_local_quote(data, sum_str, freq)
    note = (
        "Standard risk terms applied locally with zero data sent to AI."
        if quote["riskTier"] == "Standard Risk"
        else "Rated risk loading applied locally based on declared lifestyle or medical history; zero data sent to AI."
    )
    return sum_str, {
        **quote,
        "status": "APPROVED_PRELIMINARY",
        "underwritingNote": note,
        "assessedBy": "LOCAL_ENGINE",
    }


# --- 6. FASTAPI APP, CORS, ROUTES & WEBSOCKET ---
app = FastAPI(title="AuraGen — Universal Adaptive UI Engine")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=False, allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
async def startup_event():
    init_db()
    asyncio.create_task(warm_field_guides())
    asyncio.create_task(warm_ui_cache())


@app.get("/")
async def serve_frontend():
    index_file = BASE_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {"status": "ok", "service": "AuraGen Universal Adaptive UI Engine", "ws": "/ws/telemetry", "adapt": "/api/adapt"}


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "platform": "AuraGen Enterprise",
        "keys_loaded": len(get_api_keys()),
        "sections_discovered": FORM_SECTIONS,
        "fields_discovered": len(FORM_FIELDS),
        "guides_cached": len(FIELD_GUIDE_CACHE),
        "ui_cached": len(UI_CACHE),
        "model": PRIMARY_MODEL,
    }


@app.get("/api/field-guidance")
async def get_field_guidance_endpoint(name: str, label: str = "", page: str = "", error: str = ""):
    t0 = time.time()
    guide, source = await get_field_guidance(name, label or FORM_FIELDS.get(name, name), page_context=page, error_reason=error)
    return {"status": "ok", "fieldName": name, "source": source, "latencyMs": round((time.time() - t0) * 1000, 2), **guide}


@app.post("/api/adapt")
async def adapt_ui_endpoint(request: Request):
    """REST endpoint for any website or framework (React, Vue, HTML, mobile) without WebSockets."""
    try:
        payload = await request.json()
        if not isinstance(payload, dict):
            return JSONResponse({"status": "error", "message": "Payload must be a JSON object"}, status_code=400)
        ctx = sanitize_dom_context(payload.get("domContext"))
        raw_score = payload.get("cognitiveScore")
        if raw_score is not None:
            score = max(0, min(100, int(raw_score)))
        elif ctx.get("telemetry"):
            score = compute_telemetry_score(ctx["telemetry"])
        else:
            score = 70
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid JSON or cognitiveScore"}, status_code=400)
    trigger = str(payload.get("trigger", "hesitation"))[:40]
    t0 = time.time()
    markup, source = await generate_adaptive_ui(trigger, score, ctx)
    return {
        "status": "ok",
        "html": markup,
        "reason": trigger,
        "cognitiveScore": score,
        "latencyMs": round((time.time() - t0) * 1000, 2),
        "source": source,
        "astVerified": source != "SERVER_SAFE_FALLBACK",
    }


@app.post("/api/submit")
@app.post("/api/proposals/submit")
async def submit_proposal(request: Request):
    try:
        data = await request.json()
        if not isinstance(data, dict):
            return JSONResponse({"status": "error", "message": "Payload must be a JSON object"}, status_code=400)
        if not data:
            return JSONResponse({"status": "error", "message": "Submission payload cannot be empty"}, status_code=400)
    except Exception:
        return JSONResponse({"status": "error", "message": "Invalid JSON"}, status_code=400)

    is_insurance = "sumInsured" in data or "policyType" in data
    if is_insurance:
        if "agree" in data and not data.get("agree"):
            return JSONResponse({"status": "error", "message": "Declaration consent is required."}, status_code=400)
        if "agree" in data and not str(data.get("fullName", "")).strip():
            return JSONResponse({"status": "error", "message": "Full Legal Name is required."}, status_code=400)
        email = str(data.get("email", "")).strip()
        if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            return JSONResponse({"status": "error", "message": "Please enter a valid email address."}, status_code=400)
        pincode = str(data.get("pincode", "")).strip()
        if pincode and not re.match(r"^[0-9]{6}$", pincode):
            return JSONResponse({"status": "error", "message": "Postal PIN Code must be 6 digits."}, status_code=400)

    sum_str, underwriting = await assess_proposal_with_llm(data)
    if is_insurance:
        applicant_keys = (
            "fullName", "email", "phone", "dob", "gender", "maritalStatus", "nationality",
            "tobacco", "occupation", "income", "employer", "medical", "address",
            "cityState", "pincode", "idType", "idNumber", "nomineeName", "nomineeRelation",
            "prevPolicy", "agree",
        )
        record = {
            "applicationId": f"AURA-{datetime.now().year}-{uuid.uuid4().hex[:6].upper()}",
            "submittedAt": datetime.now().isoformat(),
            "applicant": {k: data.get(k, "") for k in applicant_keys},
            "coverage": {
                "policyType": data.get("policyType") or "Health Insurance",
                "sumInsured": sum_str,
                "tenure": data.get("tenure") or "3 Years",
                "startDate": data.get("startDate", ""),
                "frequency": str(data.get("frequency") or "Annual"),
            },
            "underwriting": underwriting,
        }
        record["applicant"]["fullName"] = str(record["applicant"]["fullName"]).strip() or "Applicant"
    else:
        record = {"applicationId": f"AURA-{datetime.now().year}-{uuid.uuid4().hex[:6].upper()}", "submittedAt": datetime.now().isoformat(), "data": data, "review": underwriting}

    async with DATA_LOCK:
        save_application_to_db(record)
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
                    err_reason = str(payload.get("errorReason", "")).strip()
                    t0 = time.time()
                    guide, source = await get_field_guidance(name, label, page_context=page, error_reason=err_reason)
                    await ws.send_json({"type": "FIELD_GUIDANCE_RESPONSE", "fieldName": name, "errorReason": err_reason, "latencyMs": round((time.time() - t0) * 1000, 2), "source": source, **guide})
                    continue

                events = payload.get("events") if isinstance(payload.get("events"), list) else []
                trigger = next((e.get("type") for e in events if isinstance(e, dict) and (e.get("type") in TRIGGERS or payload.get("universal"))), None)
                if not trigger:
                    continue
                safe_ctx = sanitize_dom_context(payload.get("domContext"))
                raw_score = payload.get("cognitiveScore")
                score = (
                    max(0, min(100, int(raw_score)))
                    if raw_score is not None
                    else compute_telemetry_score(safe_ctx.get("telemetry", {}))
                )
                t0 = time.time()
                chunk_seq = 0

                async def _stream_chunk(chunk_text):
                    nonlocal chunk_seq
                    chunk_seq += 1
                    await ws.send_json({
                        "type": "RENDER_UI_CHUNK",
                        "chunk": chunk_text[:240],
                        "seq": chunk_seq,
                        "elapsedMs": round((time.time() - t0) * 1000, 1),
                        "reason": trigger,
                    })

                markup, source = await generate_adaptive_ui(trigger, score, safe_ctx, on_chunk=_stream_chunk)
                await ws.send_json({
                    "type": "RENDER_UI",
                    "html": markup,
                    "reason": trigger,
                    "cognitiveScore": score,
                    "latencyMs": round((time.time() - t0) * 1000, 2),
                    "source": source,
                    "astVerified": source != "SERVER_SAFE_FALLBACK",
                })
            except (json.JSONDecodeError, ValueError, TypeError) as err:
                await ws.send_json({"type": "ERROR", "message": str(err)})
    except WebSocketDisconnect:
        pass
