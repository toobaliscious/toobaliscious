"""Unit tests for scripts/sync_project_updates.py (offline, deterministic)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_project_updates as spu  # noqa: E402


class TestSyncProjectUpdates(unittest.TestCase):
    def test_filters_trivial_and_bot_commits(self) -> None:
        self.assertTrue(spu.is_trivial_commit("Merge pull request #12 from user/branch", "toobaliscious"))
        self.assertTrue(spu.is_trivial_commit("fix typo in header", "toobaliscious"))
        self.assertTrue(spu.is_trivial_commit("bump vite from 6.0 to 6.1", "dependabot[bot]"))
        self.assertTrue(spu.is_trivial_commit("Update file", "github-actions[bot]"))
        self.assertFalse(spu.is_trivial_commit("feat: add multi-seed evaluation harness", "toobaliscious"))

    def test_private_repositories_are_never_exposed(self) -> None:
        with mock.patch.object(
            spu,
            "github_request_json",
            return_value={"name": "secret-repo", "private": True, "pushed_at": "2026-12-27T00:00:00Z"},
        ):
            self.assertIsNone(spu.fetch_repo_snapshot("toobaliscious", "secret-repo"))

    def test_detect_meaningful_changes_ignores_unchanged_state(self) -> None:
        base = {
            "Fieldleaf": {
                "name": "Fieldleaf",
                "html_url": "https://github.com/toobaliscious/Fieldleaf",
                "description": "Botanical CV study",
                "pushed_date": "2026-12-21",
                "latest_release_tag": "",
                "latest_release_date": "",
                "readme_sha": "abc123456789",
                "latest_commit_sha": "111222333444",
                "latest_commit_date": "2026-12-21",
                "latest_commit_subject": "docs: enhance README",
            }
        }
        # Identical snapshot -> no changes
        self.assertEqual(spu.detect_meaningful_changes(base, base), {})

        # New release + README update -> detected with exact reasons
        updated = json.loads(json.dumps(base))
        updated["Fieldleaf"]["latest_release_tag"] = "v1.0.0"
        updated["Fieldleaf"]["readme_sha"] = "def987654321"
        changes = spu.detect_meaningful_changes(base, updated)
        self.assertIn("Fieldleaf", changes)
        self.assertIn("New release `v1.0.0`", changes["Fieldleaf"])
        self.assertIn("README updated", changes["Fieldleaf"])

    def test_update_readme_preserves_surrounding_design_byte_for_byte(self) -> None:
        original = (
            "# Dreamy Pastel Hero\n\n"
            "<details><summary>Lizzy</summary></details>\n\n"
            "<!-- PORTFOLIO-UPDATES:START -->\nOLD CONTENT\n<!-- PORTFOLIO-UPDATES:END -->\n\n"
            "## Connect\n"
        )
        updated = spu.update_readme_section(original, "NEW TABLE CONTENT")
        self.assertIn("# Dreamy Pastel Hero\n\n<details><summary>Lizzy</summary></details>", updated)
        self.assertIn("NEW TABLE CONTENT", updated)
        self.assertNotIn("OLD CONTENT", updated)
        self.assertTrue(updated.endswith("## Connect\n"))

    def test_update_readme_raises_when_markers_missing(self) -> None:
        with self.assertRaises(ValueError):
            spu.update_readme_section("# No markers here", "content")

    def test_rate_limit_403_raises_clean_rate_limit_error(self) -> None:
        err = urllib.error.HTTPError(
            url="https://api.github.com/repos/toobaliscious/Fieldleaf",
            code=403,
            msg="Forbidden",
            hdrs={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000000"},
            fp=io.BytesIO(b"{}"),
        )
        with mock.patch("urllib.request.urlopen", side_effect=err):
            with self.assertRaises(spu.RateLimitError):
                spu.github_request_json("https://api.github.com/repos/toobaliscious/Fieldleaf")

    def test_rejects_non_github_api_urls(self) -> None:
        with self.assertRaises(ValueError):
            spu.github_request_json("https://example.com/evil")

    def test_upsert_pull_request_updates_existing_without_duplicating(self) -> None:
        calls = []

        def fake_req(url, method="GET", token=None, payload=None, allow_404=False):
            calls.append((method, url))
            if method == "GET":
                return [{"number": 7, "html_url": "https://github.com/toobaliscious/toobaliscious/pull/7"}]
            if method == "PATCH":
                return {"number": 7, "html_url": "https://github.com/toobaliscious/toobaliscious/pull/7"}
            raise AssertionError(f"Unexpected call: {method} {url}")

        with mock.patch.object(spu, "github_request_json", side_effect=fake_req):
            res = spu.upsert_pull_request(
                owner="toobaliscious",
                repo="toobaliscious",
                head_branch="automation/latest-project-updates",
                base_branch="main",
                title="chore(profile): sync latest featured project updates",
                body="Updated body",
                token="fake-token",
            )
        self.assertEqual(res["action"], "updated")
        self.assertEqual(res["number"], 7)
        self.assertEqual([c[0] for c in calls], ["GET", "PATCH"])

    def test_save_and_load_state_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "state.json"
            sample = {"Fieldleaf": {"name": "Fieldleaf", "pushed_date": "2026-12-21"}}
            spu.save_state(p, sample)
            self.assertEqual(spu.load_state(p), sample)


if __name__ == "__main__":
    unittest.main()
