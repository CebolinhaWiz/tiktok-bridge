"""Trava os patches locais do TikSocket pinado."""

import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class TestTikSocketPatch(unittest.TestCase):
    def test_dockerfile_aplica_patches_no_commit_pinado(self):
        dockerfile = _read("tiksocket", "Dockerfile")
        self.assertIn("2d5425c1dee543fe805fbc5488579fec5c3421c6", dockerfile)
        self.assertIn("git apply /tmp/tiksocket-patches/verify-page-guard.patch", dockerfile)
        self.assertIn("git apply /tmp/tiksocket-patches/submit-code-live-dialog.patch", dockerfile)

    def test_patch_protege_prompt(self):
        patch = _read("tiksocket", "patches", "verify-page-guard.patch")
        for marker in ("_page_alive", "verify screenshot unavailable",
                       "qr login watch retry", "account.sock.login is None"):
            self.assertIn(marker, patch)

    def test_submit_code_nao_reabre_login_e_valida_campo(self):
        patch = _read("tiksocket", "patches", "submit-code-live-dialog.patch")
        for marker in ("verification code field not found",
                       "verification code was not entered",
                       "verification submit button not found",
                       "verify code submitted"):
            self.assertIn(marker, patch)
        # submit/press/tap/drag voltam a exigir a pagina viva do dialogo
        self.assertEqual(patch.count("page = self._alive()"), 4)


if __name__ == "__main__":
    unittest.main()
