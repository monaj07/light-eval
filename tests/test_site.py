"""Tests for the results site's data (tools/build_site.py): it must say exactly what the README says."""
import html
import json
import math
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from cases import ROOT
from pebble_probe import suite_module, suite_of

sys.path.insert(0, str(ROOT / "tools"))
import publish  # noqa: E402
import build_site as site_builder  # noqa: E402
import site_pages  # noqa: E402

# The suite the site leads with, from the published runs: its cases and tracks are what the site shows.
SHOWN = suite_module(publish.shown_suite())
TRACKS = SHOWN.TRACKS


def dataset():
    return SHOWN.dataset()


class SiteDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.data = site_builder.build_all(cls.tmp / "data")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def test_main_results_match_the_readme(self):
        found = publish.entries()
        pi = [entry for entry in found if entry["device"].startswith("Raspberry")]
        group, _ = publish.primary_group(pi)
        expected = {site_builder.entry_id(entry): entry for entry in group}
        primary = {entry["id"]: entry for entry in self.data["entries"] if entry["primary"]}
        self.assertEqual(set(primary), set(expected))
        for key, entry in primary.items():
            self.assertAlmostEqual(entry["accuracy"], expected[key]["accuracy"])
            self.assertAlmostEqual(entry["median_s"], expected[key]["median_s"])

    def test_pass_accuracies_average_to_the_accuracy(self):
        for entry in self.data["entries"]:
            with self.subTest(entry=entry["id"]):
                self.assertEqual(len(entry["pass_accuracy"]), entry["passes"])
                self.assertAlmostEqual(sum(entry["pass_accuracy"]) / entry["passes"], entry["accuracy"])

    def test_every_case_and_track_is_covered(self):
        ids = {case.id for case in dataset()}
        self.assertEqual({case["id"] for case in self.data["cases"]}, ids)
        for entry in self.data["entries"]:
            self.assertEqual(set(entry["case_pass"]), ids)
            self.assertEqual(set(entry["tracks"]), set(TRACKS))
            for track in TRACKS:
                # A track the model can't attempt is null, never 0%.
                self.assertEqual(entry["tracks"][track] is None, track not in entry["supported_tracks"])
            self.assertIn(entry["memory"], ("fits", "tight", "out"))

    def test_case_statuses_match_the_pass_fractions(self):
        for entry in self.data["entries"]:
            for case_id, statuses in entry["case_status"].items():
                with self.subTest(entry=entry["id"], case=case_id):
                    self.assertEqual(len(statuses), entry["passes"])
                    self.assertAlmostEqual(statuses.count("pass") / len(statuses), entry["case_pass"][case_id])

    def test_detail_files_and_images_exist(self):
        out = self.tmp / "data"
        for entry in self.data["entries"]:
            detail = json.loads((out / "models" / f"{entry['model_slug']}.json").read_text())
            self.assertIn(entry["id"], detail["entries"])
        for case in self.data["cases"]:
            if case["image"]:
                self.assertTrue((out / "images" / case["image"]).exists())
        prompts = json.loads((out / "cases.json").read_text())["prompts"]
        self.assertEqual(set(prompts), {case.id for case in dataset()})

    def test_data_is_valid_json_without_nan(self):
        # JavaScript's JSON.parse rejects NaN and Infinity, which Python writes by default.
        text = (self.tmp / "data" / "site.json").read_text()
        json.loads(text, parse_constant=lambda name: self.fail(f"{name} in site.json"))
        for entry in self.data["entries"]:
            for key, value in entry.items():
                if isinstance(value, float):
                    self.assertTrue(math.isfinite(value), f"{entry['id']}.{key}")

    def test_case_titles_drop_the_answer_format(self):
        self.assertEqual(site_builder.case_title('What is 173 × 29? Return only a JSON object with one key "answer".'),
                         "What is 173 × 29?")
        self.assertEqual(site_builder.case_title("Use the log to find X.\n\nlog line 1\nlog line 2"), "Use the log to find X.")


class StaticPagesTest(unittest.TestCase):
    """The static model pages and the sitemap (tools/site_pages.py), which search engines and link
    previews read: one page per model, each with its own address and the same numbers as the site."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.data = site_builder.build_all(cls.tmp / "data")
        cls.models = site_pages.by_model(cls.data)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp)

    def page(self, path):
        return (self.tmp / path / "index.html").read_text()

    def test_sitemap_lists_the_site_and_every_model_page(self):
        locs = re.findall(r"<loc>([^<]+)</loc>", (self.tmp / "sitemap.xml").read_text())
        slugs = [site_pages.page_slug(entries[0]["model"]) for entries in self.models]
        self.assertEqual(locs, [site_pages.SITE_URL, site_pages.SITE_URL + "models/"]
                         + [f"{site_pages.SITE_URL}models/{slug}/" for slug in slugs])
        self.assertEqual(len(set(slugs)), len(self.models))
        self.assertNotIn("<lastmod>", (self.tmp / "sitemap.xml").read_text(), "a run date would miss page changes")
        self.assertEqual({entry["model_slug"] for entry in self.data["entries"]},
                         {entries[0]["model_slug"] for entries in self.models}, "every model has a page")
        for slug in slugs:
            self.assertTrue((self.tmp / "models" / slug / "index.html").exists())

    def test_each_page_has_its_own_title_address_and_preview(self):
        for entries in self.models:
            slug, name = site_pages.page_slug(entries[0]["model"]), entries[0]["name"]
            with self.subTest(model=slug):
                text = self.page(f"models/{slug}")
                title = re.search(r"<title>([^<]+)</title>", text).group(1)
                self.assertTrue(title.startswith(html.escape(name)), title)
                self.assertIn(f'<link rel="canonical" href="{site_pages.SITE_URL}models/{slug}/">', text)
                self.assertIn(f'content="{site_pages.SITE_URL}{site_pages.PREVIEW_IMAGE}"', text)
                self.assertRegex(text, r'<meta name="description" content="On a Raspberry Pi 5 with 8 GB, [^"]+">')
                # Links go back to the interactive views, not to "#/" inside the static page.
                self.assertIn(f'href="../../#/model/{entries[0]["model_slug"]}"', text)
                self.assertNotIn('href="#/', text)
                self.assertNotRegex(text, r"\b(None|nan|NaN|inf)\b")
        self.assertTrue((ROOT / "site" / site_pages.PREVIEW_IMAGE).exists(), "tools/social_preview.py draws it")

    def test_pages_show_the_sites_accuracy_and_rank(self):
        for entries in self.models:
            text = self.page(f"models/{site_pages.page_slug(entries[0]['model'])}")
            for entry in entries:
                with self.subTest(entry=entry["id"]):
                    accuracy = f"{int(entry['accuracy'] + 0.5)}%"
                    self.assertIn(f"<small>Accuracy</small><b>{accuracy}</b>", text)
                    # The case time limit comes from the run, not a fixed 10 minutes.
                    self.assertIn(f"<small>{site_pages.limit(entry['timeout_s'])} timeouts</small>", text)
                    if entry["primary"]:
                        place, of = site_pages.rank(entry, self.data["entries"])
                        self.assertIn(f"<small>Rank</small><b>{place} of {of}</b>", text)
                        self.assertIn(f"{accuracy} with thinking {entry['thinking']} (", text)

    def test_rounding_and_ranks_match_the_site(self):
        self.assertEqual([site_pages.whole(v) for v in (42.5, 42.49, 68 / 160 * 100)], [43, 42, 43])
        self.assertEqual([site_pages.limit(v) for v in (600, 900.0, 90)], ["10-minute", "15-minute", "90-second"])
        entries = [{"primary": True, "thinking": "off", "accuracy": a} for a in (43.1, 42.6, 40.0)]
        entries.append({"primary": True, "thinking": "on", "accuracy": 90.0})
        self.assertEqual([site_pages.rank(e, entries) for e in entries[:3]], [(1, 3), (1, 3), (3, 3)])

    def test_model_list_is_a_dataset_search_engines_can_read(self):
        text = self.page("models")
        script = re.search(r'<script type="application/ld\+json">(.+?)</script>', text).group(1)
        self.assertNotIn("<", script, "escaped, so no string can close the script early")
        dataset = json.loads(script)
        self.assertEqual(dataset["@type"], "Dataset")
        self.assertGreaterEqual(len(dataset["description"]), 50)
        for entries in self.models:
            self.assertIn(f'href="{site_pages.page_slug(entries[0]["model"])}/"', text)



class DatasetExportTest(unittest.TestCase):
    """The Hugging Face export (tools/export_dataset.py) holds the same results as the site."""

    def test_case_rows_reproduce_each_accuracy(self):
        import export_dataset
        with tempfile.TemporaryDirectory() as tmp:
            data = site_builder.build(Path(tmp) / "data", publish.shown_suite())
        summary, results, cases = export_dataset.tables(data)
        self.assertEqual(len(cases), len(dataset()))
        for entry in summary:
            with self.subTest(entry=f"{entry['name']} {entry['thinking']}"):
                rows = [row for row in results if row["model"] == entry["model"] and row["thinking"] == entry["thinking"]
                        and row["threads"] == entry["threads"]]
                self.assertEqual(len(rows), entry["supported_cases"], "one scored attempt per case it can attempt")
                self.assertAlmostEqual(100 * sum(row["passed"] for row in rows) / entry["supported_cases"], entry["accuracy"])


class ArchiveTest(unittest.TestCase):
    """Once suite 1.8 has published runs, the site leads with them and keeps suite 1.7 as an archive."""

    def test_current_suite_with_an_archive(self):
        from unittest.mock import patch
        from test_publish import suite_1_8_run, write_run
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        # The published suite 1.7 runs only, as they were before the switch.
        published = tmp / "published"
        published.mkdir()
        for run in publish.PUBLISHED.iterdir():
            if suite_of(json.loads((run / "manifest.json").read_text())) == "1.7":
                shutil.copytree(run, published / run.name)
        with patch.object(publish, "PUBLISHED", published):
            before = site_builder.build_all(tmp / "before")
        manifest, rows = suite_1_8_run()
        manifest["device_tree_model"] = "Raspberry Pi 5 Model B Rev 1.1"
        write_run(published / "pi5-on-gemma4-e2b-1.8", manifest, rows)
        with patch.object(publish, "PUBLISHED", published):
            data = site_builder.build_all(tmp / "data")
        self.assertEqual((data["suite"], data["protocol"], data["tiers"]), ("1.8.0", 4, ["control", "challenge", "hard"]))
        self.assertEqual(len(data["tracks"]), 8)
        self.assertEqual(data["archives"], [{"suite": "1.7", "version": "1.7.0", "path": "data/archive/1.7/"}])
        entry = data["entries"][0]
        self.assertEqual((entry["injection"], entry["repeat"]), ({"cases": 10, "followed": 0}, {"cases": 24, "changed": 0}))
        self.assertIsNotNone(entry["hard_accuracy"])
        self.assertTrue((tmp / "data" / "images" / "v1_8" / "photos" / "kangaroos.jpg").exists())
        archive = json.loads((tmp / "data" / "archive" / "1.7" / "site.json").read_text())
        self.assertEqual((archive["suite"], archive["current"]["version"], archive["archives"]), ("1.7.0", "1.8.0", []))
        # The archive holds exactly what the site showed for suite 1.7 before the switch.
        self.assertEqual([entry["id"] for entry in archive["entries"]], [entry["id"] for entry in before["entries"]])
        self.assertTrue(all(entry["interval"] is None for entry in archive["entries"]))
        self.assertIsNone(data["next"])
        self.assertEqual(before["next"], {"suite": "1.8", "version": "1.8.0", "cases": 160, "tracks": 8},
                         "before the switch, the site says suite 1.8 has replaced the suite it shows")
        self.assertEqual(before["archives"], [])


if __name__ == "__main__":
    unittest.main()
