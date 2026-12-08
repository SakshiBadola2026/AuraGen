"""Mid-Project & Final Review Verification Suite for AuraGen (Project 1 Spec).

Verifies:
1. Generation Audit: design-system compliance and strict HTML AST security validation.
2. Telemetry Check: Cognitive Load Score stays low during calm input and spikes on simulated confusion
   (high pointer velocity, hesitation pauses, and elevated click-error rate).
3. Latency & Streaming: WebSocket RENDER_UI_CHUNK streaming, sub-2s cache/fallback redesigns,
   contextual zero-PII DOM preservation, and graceful degradation on malformed/unsafe LLM outputs.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import server


DESIGN_SYSTEM_VALID_WIZARD = (
    '<div class="wizard-box">'
    '<h2>Let us finish your KYC section</h2>'
    '<p>Your document ID entry raised a format validation alert; complete one step at a time.</p>'
    '<div class="wizard-callout"><strong>Document ID Quick Tips</strong>'
    '<ul class="wizard-checklist"><li>Use 10-character uppercase PAN format</li>'
    '<li>All previously entered fields stay preserved</li></ul></div>'
    '<form id="wizardForm" data-start-section="kyc">'
    '<div id="wizardFields"></div><div id="wizardProgress"></div><div id="wizardStatus"></div>'
    '<div class="wizard-actions">'
    '<button type="button" class="btn-ghost" data-action="previous">Previous</button>'
    '<button type="button" class="btn-primary" data-action="next">Next section</button>'
    '<button type="button" class="btn-success" data-action="confirm">Confirm &amp; Finish</button>'
    '<button type="button" class="btn-ghost" data-action="restore">Back to Full Form</button>'
    '</div></form></div>'
)


class GenerationAuditAndSecurityTests(unittest.TestCase):
    def setUp(self):
        server.UI_CACHE.clear()
        server.FIELD_GUIDE_CACHE.clear()

    def test_valid_design_system_wizard_passes_ast_validator(self):
        self.assertTrue(server.validate_html(DESIGN_SYSTEM_VALID_WIZARD, wizard_mode=True))
        for cls_name in ("wizard-box", "wizard-callout", "wizard-checklist", "wizard-actions", "btn-primary", "btn-ghost", "btn-success"):
            self.assertIn(cls_name, DESIGN_SYSTEM_VALID_WIZARD)

    def test_ast_gate_blocks_xss_scripts_events_and_unsafe_urls(self):
        malicious_samples = [
            '<div class="wizard-box"><script>alert(1)</script><form id="wizardForm"></form></div>',
            '<div class="wizard-box" onclick="alert(1)"><form id="wizardForm"><div id="wizardFields"></div><div id="wizardProgress"></div><div id="wizardStatus"></div></form></div>',
            '<div class="wizard-box"><a data-target="javascript:alert(1)"></a></div>',
            '<div class="wizard-box"><input type="text" name="secret"/></div>',
            '<!-- comment --><div class="wizard-box"><form id="wizardForm"></form></div>',
            DESIGN_SYSTEM_VALID_WIZARD + (" " * 16000),
        ]
        for bad in malicious_samples:
            self.assertFalse(server.validate_html(bad, wizard_mode=True))

    def test_fallback_degrades_gracefully_when_llm_outputs_broken_or_unsafe_markup(self):
        client = TestClient(server.app)
        with patch.object(server, "ask_gemini", AsyncMock(return_value="<script>evil()</script>")), patch.object(
            server, "get_api_keys", return_value=["dummy-key"]
        ):
            res = client.post(
                "/api/adapt",
                json={
                    "trigger": "rage_click",
                    "domContext": {
                        "formId": "insurance-proposal-v1",
                        "activeSection": "kyc",
                        "frictionField": "idNumber",
                        "frictionFieldLabel": "Document ID Number",
                        "activeFieldError": "Pattern or length mismatch",
                        "telemetry": {"cursorVelocity": 1800, "idleSeconds": 9, "clickErrors": 3, "totalClicks": 6, "clickErrorRate": 0.5},
                    },
                },
            )
        self.assertEqual(res.status_code, 200)
        body = res.json()
        self.assertEqual(body["source"], "SERVER_SAFE_FALLBACK")
        self.assertFalse(body["astVerified"])
        self.assertTrue(server.validate_html(body["html"], wizard_mode=True))


class TelemetryAndContextualPipelineTests(unittest.TestCase):
    def setUp(self):
        server.UI_CACHE.clear()

    def test_cognitive_load_spikes_on_simulated_confusion_vs_calm_entry(self):
        calm_score = server.compute_telemetry_score(
            {"cursorVelocity": 180, "idleSeconds": 1, "interactions": 2, "clickErrors": 0, "totalClicks": 6, "clickErrorRate": 0.0, "fieldSwitches": 1}
        )
        confused_score = server.compute_telemetry_score(
            {"cursorVelocity": 2150, "idleSeconds": 10, "interactions": 6, "clickErrors": 3, "totalClicks": 6, "clickErrorRate": 0.5, "fieldSwitches": 5, "erraticBursts": 3}
        )
        self.assertLess(calm_score, 25)
        self.assertGreaterEqual(confused_score, 80)

    def test_sanitize_dom_context_preserves_friction_telemetry_and_strips_pii(self):
        ctx = server.sanitize_dom_context(
            {
                "formId": "insurance-proposal-v1",
                "activeSection": "contact",
                "activeField": "pincode",
                "frictionField": "pincode",
                "frictionFieldLabel": "Postal PIN Code",
                "activeFieldError": "Pattern or length mismatch",
                "missingFieldDetails": ["Postal PIN Code: Pattern or length mismatch"],
                "fullName": "Sensitive Name Must Drop",
                "email": "private@example.com",
                "telemetry": {"cursorVelocity": 1650, "idleSeconds": 8, "interactions": 5, "clickErrors": 2, "totalClicks": 5},
            }
        )
        self.assertNotIn("fullName", ctx)
        self.assertNotIn("email", ctx)
        self.assertEqual(ctx["frictionField"], "pincode")
        self.assertEqual(ctx["activeFieldError"], "Pattern or length mismatch")
        self.assertEqual(ctx["telemetry"]["clickErrorRate"], 0.4)

    def test_websocket_streams_tokens_and_caches_under_2_seconds(self):
        async def fake_stream(prompt, system=None, timeout=1.8, on_chunk=None):
            if on_chunk:
                await on_chunk('<div class="wizard-box"><h2>Step Help</h2>')
                await on_chunk("<p>Focus one section at a time.</p>")
            return DESIGN_SYSTEM_VALID_WIZARD

        client = TestClient(server.app)
        with patch.object(server, "ask_gemini_stream", side_effect=fake_stream):
            with client.websocket_connect("/ws/telemetry") as ws:
                ws.send_json({"type": "PING"})
                self.assertEqual(ws.receive_json(), {"type": "PONG"})

                t0 = time.perf_counter()
                ws.send_json(
                    {
                        "events": [{"type": "rage_click"}],
                        "domContext": {
                            "formId": "insurance-proposal-v1",
                            "activeSection": "kyc",
                            "frictionField": "idNumber",
                            "frictionFieldLabel": "Document ID Number",
                            "activeFieldError": "Pattern or length mismatch",
                            "telemetry": {"cursorVelocity": 1900, "idleSeconds": 9, "clickErrors": 3, "totalClicks": 6, "clickErrorRate": 0.5},
                        },
                    }
                )
                frames = []
                while True:
                    msg = ws.receive_json()
                    frames.append(msg)
                    if msg["type"] == "RENDER_UI":
                        break
                stream_elapsed_ms = (time.perf_counter() - t0) * 1000.0

                chunks = [f for f in frames if f["type"] == "RENDER_UI_CHUNK"]
                final_msg = frames[-1]
                self.assertGreaterEqual(len(chunks), 2)
                self.assertEqual(final_msg["source"], "GEMINI_STREAM")
                self.assertTrue(final_msg["astVerified"])
                self.assertGreaterEqual(final_msg["cognitiveScore"], 60)
                self.assertLess(stream_elapsed_ms, 2000.0)

                # Repeat call hits UI_CACHE sub-second
                t1 = time.perf_counter()
                ws.send_json(
                    {
                        "events": [{"type": "rage_click"}],
                        "domContext": {
                            "formId": "insurance-proposal-v1",
                            "activeSection": "kyc",
                            "frictionField": "idNumber",
                            "frictionFieldLabel": "Document ID Number",
                            "activeFieldError": "Pattern or length mismatch",
                        },
                    }
                )
                cached_msg = ws.receive_json()
                self.assertEqual(cached_msg["type"], "RENDER_UI")
                self.assertEqual(cached_msg["source"], "CACHE_HIT")
                self.assertLess((time.perf_counter() - t1) * 1000.0, 2000.0)


class FrontendSpecContractTests(unittest.TestCase):
    def test_all_discovered_form_fields_have_helpful_fallback_guidance(self):
        self.assertGreaterEqual(len(server.FORM_FIELDS), 26)
        for field_name in server.FORM_FIELDS:
            self.assertIn(field_name, server.DEFAULT_FIELD_FALLBACKS)
            guide, example = server.DEFAULT_FIELD_FALLBACKS[field_name]
            self.assertNotIn("Standard input", example)
            self.assertTrue(len(guide) > 10 and len(example) > 1)

    def test_frontend_implements_click_error_rate_streaming_morph_and_domparser(self):
        html_text = (Path(__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
        for token in (
            "getClickErrorRate",
            "mErrorRate",
            "frictionFieldLabel",
            "activeFieldError",
            "RENDER_UI_CHUNK",
            "streamStatusBar",
            "new DOMParser().parseFromString",
            "syncWizardToForm",
            "friction-focus",
            "Download Summary (PDF)",
            "buildReceiptPdfBlob",
            "Session Activity",
            'id="sessionActivityWrap" hidden',
            'id="logBox"',
            "#0f172a",
            "eval-log-wrap",
        ):
            self.assertIn(token, html_text)
        # Ensure unnecessary UI clutter & non-Project-1 extras remain absent
        for extra in ("/api/model-info", "cognitive.py", "auragen-ui", "Download Summary (JSON)"):
            self.assertNotIn(extra, html_text)


def run_cli_audit() -> int:
    loader = unittest.TestLoader()
    suite = unittest.TestSuite(
        [
            loader.loadTestsFromTestCase(GenerationAuditAndSecurityTests),
            loader.loadTestsFromTestCase(TelemetryAndContextualPipelineTests),
            loader.loadTestsFromTestCase(FrontendSpecContractTests),
        ]
    )
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(run_cli_audit())
