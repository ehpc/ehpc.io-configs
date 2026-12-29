"""Verify real Nix rendering preserves a recoverable YouTube session export."""
import base64
import http.cookiejar
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class YoutubeSessionTest(unittest.TestCase):
    def test_bootstrap_secret_preserves_netscape_cookie_bytes(self):
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=repr(newline)):
                original = newline.join([
                    "# Netscape HTTP Cookie File",
                    '#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t4102444800\tSID\t'
                    'quoted"value: # test',
                    "www.youtube.com\tFALSE\t/\tTRUE\t4102444800\tPREF\tf6=40000000",
                    "",
                ]).encode()
                encoded = base64.b64encode(original).decode()
                expression = f'''(import {ROOT / 'nixos/rke2.nix'} {{
                  config.sops.placeholder."audio-youtube-cookies-base64" =
                    {json.dumps(encoded)};
                  lib = {{}}; pkgs = {{}}; sops = {{}};
                }}).sops.templates."audio-youtube-session".content'''
                rendered = json.loads(subprocess.check_output([
                    "nix-instantiate", "--eval", "--strict", "--json",
                    "--expr", expression,
                ], text=True))
                manifest = yaml.safe_load(rendered)
                self.assertEqual(manifest["kind"], "Secret")
                self.assertEqual(manifest["metadata"], {
                    "name": "audio-youtube-session", "namespace": "default",
                })
                restored = base64.b64decode(
                    manifest["data"]["cookies.txt"], validate=True,
                )
                self.assertEqual(restored, original)
                self.assertEqual(
                    manifest["stringData"]["cookie-file"],
                    "/run/audio-youtube/cookies.txt",
                )
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "cookies.txt"
                    path.write_bytes(restored)
                    jar = http.cookiejar.MozillaCookieJar(str(path))
                    jar.load(ignore_discard=True, ignore_expires=False)
                    self.assertEqual({cookie.name: cookie.value for cookie in jar}, {
                        "SID": 'quoted"value: # test', "PREF": "f6=40000000",
                    })


if __name__ == "__main__":
    unittest.main()
