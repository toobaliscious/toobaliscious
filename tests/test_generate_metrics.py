"""Offline unit tests for zero-PAT GitHub Metrics SVG generator."""

from __future__ import annotations

from email.message import Message
import pathlib
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import xml.etree.ElementTree as ET

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
import generate_metrics as gm  # noqa: E402


class TestGenerateMetrics(unittest.TestCase):
    def test_rejects_non_github_api_urls(self) -> None:
        with self.assertRaises(ValueError):
            gm.github_get_json("https://evil.example.com/users/toobaliscious")

    def test_rate_limit_403_raises_clean_runtime_error(self) -> None:
        headers = Message()
        headers["X-RateLimit-Remaining"] = "0"
        headers["X-RateLimit-Reset"] = "1800000000"
        http_err = urllib.error.HTTPError(
            url="https://api.github.com/users/toobaliscious",
            code=403,
            msg="Forbidden",
            hdrs=headers,
            fp=None,
        )
        with mock.patch("urllib.request.urlopen", side_effect=http_err):
            with self.assertRaises(RuntimeError) as ctx:
                gm.github_get_json("https://api.github.com/users/toobaliscious")
        self.assertIn("rate limit", str(ctx.exception).lower())

    def test_render_svg_escapes_xml_and_handles_empty_languages(self) -> None:
        svg = gm.render_svg(
            {
                "username": "user<script>&test",
                "public_repos": 0,
                "stars": 0,
                "forks": 0,
                "member_since": "2024",
                "languages": [],
                "updated_utc": "2026-12-27 UTC",
            }
        )
        ET.fromstring(svg)
        self.assertNotIn("<script>", svg)
        self.assertIn("No public programming language data", svg)

    def test_collect_metrics_excludes_forks_private_and_html_css(self) -> None:
        fake_user = {"created_at": "2024-09-08T00:00:00Z", "public_repos": 3}
        fake_repos = [
            {
                "name": "orig1",
                "fork": False,
                "private": False,
                "stargazers_count": 2,
                "forks_count": 1,
                "languages_url": "https://api.github.com/repos/u/orig1/languages",
            },
            {
                "name": "forked",
                "fork": True,
                "private": False,
                "stargazers_count": 99,
                "forks_count": 50,
                "languages_url": "https://api.github.com/repos/u/forked/languages",
            },
        ]

        def fake_get(url: str):
            if url.endswith("/users/u"):
                return fake_user
            if "/repos?type=owner" in url:
                return fake_repos
            if url.endswith("/orig1/languages"):
                return {"Python": 600, "TypeScript": 400, "HTML": 5000, "CSS": 5000}
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(gm, "github_get_json", side_effect=fake_get):
            data = gm.collect_metrics("u")

        self.assertEqual(data["public_repos"], 1)
        self.assertEqual(data["stars"], 2)
        self.assertEqual(data["forks"], 1)
        self.assertEqual(data["languages"], [("Python", 60.0), ("TypeScript", 40.0)])

    def test_write_svg_atomic_writes_valid_file(self) -> None:
        svg = gm.render_svg(
            {
                "username": "toobaliscious",
                "public_repos": 5,
                "stars": 1,
                "forks": 0,
                "member_since": "2024",
                "languages": [("Python", 70.0), ("TypeScript", 30.0)],
                "updated_utc": "2026-12-27 UTC",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "dist" / "github-metrics.svg"
            gm.write_svg_atomic(svg, out)
            self.assertTrue(out.exists())
            self.assertFalse(out.with_suffix(".svg.tmp").exists())
            ET.fromstring(out.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
