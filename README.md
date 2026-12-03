# AuraGen — Insurance Proposal UI Demo

**Live Demo:** https://auragen-ycuq.onrender.com/

AuraGen is a privacy-first adaptive UI demo for a 25-field insurance proposal (plus consent declaration, 26 total controls).
Its vanilla HTML/CSS/JavaScript frontend observes interaction friction and turns the form into a guided five-section wizard. FastAPI serves the page, auto-discovers form fields from `index.html`, generates Gemini (`gemini-3.5-flash-lite`) field guidance and wizard shells over WebSockets, and runs deterministic local underwriting on demo submission.

## Privacy and demo limitations

- **Do not enter real PAN, Aadhaar, health, financial, or contact details.**
  This is a UI demo, not an insurer or an application processing system.
- **Zero user data sent to Gemini:** The WebSocket sends only sanitized structural context (`sanitize_dom_context`: friction trigger, cognitive-load score, active section/field names, and static form metadata). Gemini receives only auto-discovered static field labels and trigger metadata for tooltip/wizard generation—never user-entered form values or submission payloads.
  - The wizard displays a provenance badge: live/cached Gemini output is labeled `Gemini Guided Shell`; fallback output says `Offline Safe Shell`.
- Submitting the form validates required fields, calculates the quote locally (`LOCAL_ENGINE` in Python), and saves a demo record in a local SQLite database (`data/auragen.db`, `applications` table) alongside a downloadable summary receipt. Nothing is transmitted or submitted to an insurer.
- Before collecting real data, add an authorized backend, authentication, consent and retention policies, encryption, audit controls, and the insurer's approved submission integration.

## Run locally (Windows PowerShell)

For the quickest launch, double-click `run.bat`. It creates `.venv` if needed, installs the requirements, and starts the app at `http://127.0.0.1:8765/`.

Alternatively, from the project directory in PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
$secureKey = Read-Host "Google GenAI API key" -AsSecureString
$env:GOOGLE_API_KEY = [System.Net.NetworkCredential]::new("", $secureKey).Password
uvicorn server:app --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765/`. Port 8765 is used because port 8000 was already occupied in the development workspace. Copy `env.example` to `env.env` to enable Gemini locally; without a key, the server uses its built-in fallback wizard and rules. Do not commit `env.env` or put real keys in source files.

## Deploy to a Python ASGI host (Render)

Use the host's native Python runtime (Python 3.12 or newer):

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `uvicorn server:app --host 0.0.0.0 --port $PORT`
- Set `GEMINI_API_KEYS` (or `GOOGLE_API_KEY`) in the host's secret/environment-variable settings.
- Enable WebSocket proxying and HTTPS. The browser automatically switches to `wss:` on HTTPS deployments.
- Configure the platform health check to `GET /health`.

## Test the app

1. **Dropdown & field guidance:** Click, tab to, or change any field or dropdown (e.g., **Insurance Type**) to view live Gemini AI guidance in the **Field Assistance** panel and inline card.
2. **Extended pause hesitation:** Interact with any field and pause idle for 10 seconds (or use Demo Simulation for a 3-second pause).
3. **Rapid click / misclick friction:** Rapidly click a control 4+ times within 2.5 seconds (or misclick outside controls 4+ times).
4. **Rapid submit:** Click **Submit** three times within two seconds.
5. **Edit and restore:** Trigger the guided steps, edit fields across the five sections, then choose **Back to Full Form**. Edits are copied back in the browser.
6. **Confirm & Local Underwriting:** Complete required fields and consent, then choose **Confirm & Finish** (in guided steps) or **Submit** (in the full form).
7. **Offline fallback:** Stop the server and trigger friction. The browser renders the guided flow without a WebSocket.
8. **Reset:** Reload or return to the full form to clear metrics.
9. **Health check:** Run `Invoke-RestMethod http://127.0.0.1:8765/health`.
10. **Universal API:** Other web apps (React, Vue, e-commerce, SaaS) can call `POST /api/adapt`, `POST /api/submit`, or `WS /ws/telemetry` with custom IDs and page context.
