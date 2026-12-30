"""Offline tests for the scheduled catalogue refresh."""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_publications as pub
from pages import Portfolio

EMPTY = {"works": [], "citations": {}}
NAME = pub.PROFILE["name"]


def profile(*rows):
    return f'<div id="gsc_prf_in">{NAME.upper()}</div>' + "".join(
        f'<tr class="gsc_a_tr"><td><a class="gsc_a_at">{title}</a>'
        f'<div class="gs_gray">{info}</div></td><td><a class="gsc_a_ac gs_ibl">{cites}</a></td></tr>'
        for title, info, cites in rows
    )


class Refresh(unittest.TestCase):
    def setUp(self):
        self.fetch = patch.object(pub, "fetch").start()
        patch("builtins.print").start()
        self.addCleanup(patch.stopall)

    def test_duplicate_and_withdrawn_rows(self):
        self.fetch.side_effect = [
            profile(("Study A", "", "12"), ("Study-A", "", "7"), ("Excluded", "arXiv:2609.14159", "")),
            {"message": {"items": []}}, {"data": []},
        ]
        papers = [{"title": "STUDY A", "id": "a"}]
        self.assertEqual(pub.sync(papers, EMPTY)["citations"]["a"]["count"], 12)
        self.assertEqual(self.fetch.call_count, 3)

    def test_unavailable_or_mismatched_profile_cannot_erase_records(self):
        stored = {"works": [], "citations": {"a": {"count": 3, "month": "2025-01"}}}
        self.fetch.side_effect = ["<html>Challenge</html>", OSError(), {"data": []}]
        self.assertEqual(pub.sync([{"id": "a", "title": "A"}], stored), stored)
        self.fetch.side_effect = OSError()
        with self.assertRaises(RuntimeError):
            pub.sync([], stored)

    def test_new_work_is_verified_and_idempotent(self):
        row = profile(("Tools &amp; Methods", "", "2"))
        item = {"type": "journal-article", "DOI": "10.1234/TEST", "title": ["Tools & Methods"],
                "container-title": ["Journal"], "published": {"date-parts": [[2026]]},
                "author": [{"given": "M.", "family": "Doula", "ORCID": pub.PROFILE["links"]["ORCID"]}]}
        sources = [row, {"message": {"items": []}}, {"data": []}]
        self.fetch.side_effect = sources + [{"message": {"items": [item]}}] + sources
        result = pub.sync([], EMPTY)
        self.assertEqual(result["citations"]["10.1234/test"]["count"], 2)
        self.assertEqual(len(result["works"]), 1)
        self.assertEqual(pub.sync([], result), result)
        self.assertEqual(self.fetch.call_count, 7)
        item["author"] = [{"name": NAME, "ORCID": "another-orcid"}]
        self.assertIsNone(pub.crossref(item))

    def test_arxiv_must_match_title_and_author_and_not_be_withdrawn(self):
        row = {"title": "Example", "info": "arXiv: 2601.12345"}
        meta = ('<meta name="citation_title" content="Example">'
                '<meta name="citation_author" content="Doula, Md Shafi Ud">'
                '<meta name="citation_date" content="2026/01/01">')
        self.fetch.return_value = meta
        self.assertEqual(pub.resolve(row)["type"], "preprint")
        self.assertIsNone(pub.resolve(dict(row, title="Unrelated")))
        self.fetch.return_value = meta + "This submission was withdrawn."
        self.assertIsNone(pub.resolve(row))

    def test_researchgate_doi_and_bilingual_escaping(self):
        attrs = {"doi": "10.13140/RG.2.2.12345.12345", "state": "findable",
                 "titles": [{"title": "Research <example>"}], "publicationYear": 2026,
                 "types": {"resourceTypeGeneral": "Text"}, "creators": [{"name": NAME}]}
        self.fetch.return_value = {"data": [{"attributes": attrs}]}
        work, = pub.researchgate()
        self.assertIn("api.datacite.org", self.fetch.call_args.args[0])
        data = {p.stem: pub.read_json(p) for p in pub.DATA.glob("*.json")}
        data["publication_updates"] = {"works": [work], "citations": {work["doi"]: {"count": 2, "month": "2026-12"}}}
        images = pub.read_json(pub.DATA.parents[1] / "assets/images/index.json")
        for lang, label in (("en", "Cited by 2"), ("ja", "被引用数 2 件")):
            html = Portfolio(lang, data, images).publications()
            self.assertIn(label, html)
            self.assertIn("Research &lt;example&gt;", html)
            self.assertIn('href="https://doi.org/10.13140/rg.2.2.12345.12345"', html)
            self.assertIn('data-type="researchgate"', html)
