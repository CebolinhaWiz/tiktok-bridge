"""Trava o patch local do TikSocket pinado.

O TikSocket nao vive neste repo: a imagem clona o commit pinado e
aplica tiksocket/patches/verify-page-guard.patch. Se alguem trocar o
commit ou remover o patch sem revisar, a verificacao por codigo volta
a explodir com page None/fechada (500) e a morrer no meio.
"""

import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class TestTikSocketPatch(unittest.TestCase):
    def test_dockerfile_aplica_patch_no_commit_pinado(self):
        dockerfile = _read("tiksocket", "Dockerfile")
        self.assertIn("2d5425c1dee543fe805fbc5488579fec5c3421c6",
                      dockerfile)
        self.assertIn("git apply /tmp/tiksocket-patches/"
                      "verify-page-guard.patch", dockerfile)

    def test_patch_protege_prompt_e_reabre_pagina(self):
        patch = _read("tiksocket", "patches", "verify-page-guard.patch")
        for marker in (
            "_ensure_page",
            "_page_alive",
            "verify screenshot unavailable",
            "qr login watch retry",
            'raise NotConnected("login page closed; request a new QR")',
            "account.sock.login is None",
        ):
            self.assertIn(marker, patch)


if __name__ == "__main__":
    unittest.main()
