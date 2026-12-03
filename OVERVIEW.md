# AuraGen Project Overview

**Live Demo:** https://auragen-ycuq.onrender.com/

AuraGen is a local and cloud-ready demo of an adaptive insurance proposal form. It starts as a 25-field form (plus consent declaration) and can switch to a guided five-step wizard when the demo detects interaction friction.

This is only a UI demonstration. It is not an insurance application and does not submit proposals to an insurer.

## Run the application

On Windows, double-click `run.bat`. On its first run, it creates a Python virtual environment and installs the required packages. Later runs start the app without reinstalling them.

When the server is running, open <http://127.0.0.1:8765/> in a browser. Keep the server window open while using the app.

## Gemini configuration

The app uses Gemini (`gemini-3.5-flash-lite`) to auto-generate field guidance from static HTML labels at startup and render the guided wizard shell layout. To enable Gemini locally, copy `env.example` to `env.env` and add your API key(s):

```text
GEMINI_API_KEYS=your_key_1,your_key_2
GOOGLE_API_KEY=your_primary_key
```

`GEMINI_API_KEY` is also accepted. Restart the app after changing the file. Without a key, the app still runs using its built-in fallback interface and rules. Never commit `env.env` to Git.

## What the demo does

- Auto-discovers all 26 form controls (25 proposal fields plus consent declaration) and labels directly from `index.html` at startup and pre-generates Gemini tips/examples.
- Shows live Gemini guidance for every input and dropdown in both the standard form and wizard (pinned in the **Field Assistance** sidebar as well as inline beneath active text inputs).
- Tracks form interaction and hesitation in the browser while respecting slow typers (idle timer resets on every `input`, `change`, `keydown`, and `focusin`).
- Switches to the wizard after a supported friction event, such as a 10-second idle pause after interaction (3 seconds in Demo mode), 4+ rapid clicks within 2.5 seconds, 4+ misclicks, erratic cursor movement, or rapid repeated submission.
- Copies edits between the full form and wizard locally in the browser.
- Runs deterministic local underwriting (`LOCAL_ENGINE`) on submission with zero user data sent to AI, saves records in SQLite (`data/auragen.db`, `applications` table), and shows a downloadable demo receipt (nothing is sent to an insurer).

The browser sends only sanitized structural friction metadata—never entered form values—over WebSockets. Gemini receives only static field labels and structural trigger metadata for tooltip/wizard generation, and receives zero submission or risk-profile data.

## Backend endpoints

- `GET /` serves the web application.
- `GET /health` reports server status, loaded keys, discovered fields, and cached Gemini guides.
- `GET /api/field-guidance` returns Gemini-generated guidance for a field name and label.
- `POST /api/proposals/submit` (and `/api/submit`) validates entries, runs local underwriting (`LOCAL_ENGINE`), persists to SQLite (`data/auragen.db`), and returns the preliminary quote receipt.
- `WS /ws/telemetry` receives friction events / field guidance requests and returns a generated or fallback response.

## Project files

- `index.html` — frontend, form, styling, Gemini Field Copilot, and browser-side behavior.
- `server.py` — FastAPI backend, HTML field auto-discovery, Gemini integration, AST HTML validator, and fallback responses.
- `requirements.txt` — Python package dependencies.
- `run.bat` — Windows launcher.
- `env.example` — template for local API key configuration.
- `env.env` — local API key settings (git-ignored; keep real keys private).

## Privacy and limitations

Do not enter real names, government ID numbers, health details, contact details, or financial information. The demo has no authentication or insurer integration. Do not use it to collect real insurance applications.
