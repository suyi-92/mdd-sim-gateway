"""An in-SA VoLTE re-REGISTER rejected with 500/503/504 must fall back once to initial REGISTER.

Mavenir IMS P-CSCFs (Telefónica DE 262-03, Telefónica UK 234-10) reject protected in-SA
re-registrations with 503 Service Unavailable and a multi-minute Retry-After, whereas a
fresh initial registration over the unprotected port negotiates new SAs and completes with
200 OK in ~3 seconds. The patch falls back once (1 s) when VOLTE_STATE_REREGISTER gets
500/503/504 while leaving initial registration backoff, 4xx rejections and shutdown untouched.
"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATCHER = ROOT / "engine" / "patches" / "asterisk" / "volte_reregister_5xx_fallback.py"

HANDLER = (
    "static int handle_registration_response(void *data)\n"
    "{\n"
    "\tstruct registration_response *response = data;\n"
    "\tpjsip_regc_info info;\n"
    "\tchar server_uri[PJSIP_MAX_URL_SIZE];\n"
    "\tchar client_uri[PJSIP_MAX_URL_SIZE];\n"
    "\tuint8_t auts[14];\n"
    "\n"
    "volte_failed:\n"
    "\n"
    "\tif (!PJSIP_IS_STATUS_IN_CLASS(response->code, 200)) {\n"
    "\t\tif (response->client_state->volte) {\n"
    "\t\t\tvolte_set_state(response->client_state, VOLTE_STATE_UNREGISTERED);\n"
    "\t\t\tvolte_set_transport_state(response->client_state, PJ_FALSE);\n"
    "\t\t}\n"
    "\t}\n"
    "\tif (PJSIP_IS_STATUS_IN_CLASS(response->code, 200)) {\n"
    "\t\treturn 0;\n"
    "\t} else if (response->client_state->destroy) {\n"
    "\t\t/* We need to deal with the pending destruction instead. */\n"
    "\t} else if (response->retry_after) {\n"
    "\t\tschedule_retry(response, response->retry_after, server_uri, client_uri);\n"
    "\t}\n"
    "\treturn 0;\n"
    "}\n"
)


class VolteReregister5xxFallbackPatchTests(unittest.TestCase):
    def _apply(self, source):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / "res" / "res_pjsip_outbound_registration.c"
            target.parent.mkdir(parents=True)
            target.write_text(source)
            first = subprocess.run([sys.executable, str(PATCHER)],
                                   env={**os.environ, "AST_SRC": temp},
                                   capture_output=True, text=True)
            patched = target.read_text()
            second = subprocess.run([sys.executable, str(PATCHER)],
                                    env={**os.environ, "AST_SRC": temp},
                                    capture_output=True, text=True)
            return first, patched, target.read_text(), second

    def test_in_sa_reregister_5xx_triggers_one_shot_initial_registration_fallback(self):
        first, patched, twice, second = self._apply(HANDLER)

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("int volte_reregister_5xx_fallback = 0;", patched)
        # Only VOLTE_STATE_REREGISTER is eligible, and volte_state is reset immediately after
        # recording the flag so a subsequent 503 on VOLTE_STATE_REGISTER obeys Retry-After.
        flag_set = patched.index("response->client_state->volte_state == VOLTE_STATE_REREGISTER")
        state_reset = patched.index("volte_set_state(response->client_state, VOLTE_STATE_UNREGISTERED);")
        self.assertLess(flag_set, state_reset)
        self.assertIn("response->code == 500 || response->code == 503 || response->code == 504",
                      patched)
        # Shutdown destruction must take precedence over rescheduling, and fallback must run
        # before the Retry-After branch.
        destroy_at = patched.index("} else if (response->client_state->destroy) {")
        fallback_at = patched.index("} else if (volte_reregister_5xx_fallback) {")
        retry_after_at = patched.index("} else if (response->retry_after) {")
        self.assertLess(destroy_at, fallback_at)
        self.assertLess(fallback_at, retry_after_at)
        self.assertIn("schedule_registration(response->client_state, 1);", patched)
        # Idempotent on re-run.
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(twice, patched)

    def test_missing_anchor_fails_the_build_loudly(self):
        first, _patched, _twice, _second = self._apply(
            "static int handle_registration_response(void *data)\n{\n\treturn 0;\n}\n")

        self.assertEqual(first.returncode, 1)
        self.assertIn("not found", first.stderr)

    def test_duplicated_anchor_fails_the_build(self):
        first, _patched, _twice, _second = self._apply(HANDLER + HANDLER)

        self.assertEqual(first.returncode, 1)
        self.assertIn("not unique", first.stderr)


if __name__ == "__main__":
    unittest.main()
