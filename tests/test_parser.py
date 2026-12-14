#!/usr/bin/env python3
"""Dependency-free regression tests for layout heuristics in parse_pdf.py."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("research_pdf_parser", ROOT / "scripts" / "parse_pdf.py")
assert SPEC and SPEC.loader
parser = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = parser
SPEC.loader.exec_module(parser)


def make_line(identifier: str, text: str, y: float, x0: float = 50.0, x1: float = 300.0,
              source: str | None = None) -> object:
    word = parser.Word(text=text, bbox=(x0, y, x1, y + 8.0))
    return parser.Line(id=identifier, page=1, words=[word], source_block=source or identifier)


class FigureRegionTests(unittest.TestCase):
    def test_caption_anchored_labels_become_figure_content(self) -> None:
        table_caption = make_line("table-caption", "Table 1. Example", 50, 50, 400, "table-caption")
        labels = [
            make_line(f"label-{index}", text, 80 + index * 18, 50 + (index % 3) * 100,
                      100 + (index % 3) * 100, f"chart-{index}")
            for index, text in enumerate(["60", "50", "40", "30", "20", "10", "iter", "layer"])
        ]
        figure_caption = make_line("figure-caption", "Figure 1. Training curves", 250, 50, 400,
                                   "figure-caption")
        page = parser.Page(number=1, width=500, height=800,
                           lines=[table_caption, *labels, figure_caption])
        # Avoid the first-page front-matter guard in this synthetic page by using page 2.
        page.number = 2
        for line in page.lines:
            line.page = 2
        parser.detect_figure_regions([page])
        self.assertTrue(all(line.region == "figure" for line in labels))
        self.assertEqual(table_caption.region, "body")
        self.assertEqual(figure_caption.region, "body")
        self.assertTrue(figure_caption.caption_verified)
        caption_block = parser.Block(id="caption", page=2, lines=[figure_caption])
        parser.classify_block(caption_block, 8.0, False)
        self.assertEqual(caption_block.kind, "caption")
        self.assertFalse(parser.looks_tabular(labels))
        block = parser.Block(id="figure", page=2, lines=labels)
        parser.classify_block(block, 8.0, False)
        self.assertEqual(block.kind, "figure_content")

    def test_body_figure_reference_does_not_create_region(self) -> None:
        body = [
            make_line(f"body-{index}",
                      "This is a normal body paragraph line with enough words to describe scientific results.",
                      50 + index * 18, 50, 450, "body")
            for index in range(8)
        ]
        reference = make_line("reference", "Fig. 4. First, the situation is reversed in this analysis.",
                              240, 50, 450, "reference")
        page = parser.Page(number=2, width=500, height=800, lines=[*body, reference])
        for line in page.lines:
            line.page = 2
        parser.detect_figure_regions([page])
        self.assertTrue(all(line.region == "body" for line in page.lines))
        self.assertFalse(reference.caption_verified)
        block = parser.Block(id="body-reference", page=2, lines=[reference, *body[:7]])
        parser.classify_block(block, 8.0, False)
        self.assertEqual(block.kind, "paragraph")
        self.assertIn("figure_reference_not_caption", block.flags)

    def test_short_unverified_figure_caption_is_candidate(self) -> None:
        caption = make_line("short-caption", "Figure 2. Training curves", 300, 50, 400, "caption")
        block = parser.Block(id="short-caption", page=2, lines=[caption])
        parser.classify_block(block, 8.0, False)
        self.assertEqual(block.kind, "caption_candidate")
        self.assertIn("figure_caption_unverified", block.flags)

    def test_aligned_short_rows_remain_table_without_figure_anchor(self) -> None:
        rows = []
        for row in range(4):
            for column in range(3):
                rows.append(make_line(f"cell-{row}-{column}", f"{row + column}",
                                      50 + row * 15, 50 + column * 100, 80 + column * 100))
        self.assertTrue(parser.looks_tabular(rows))


if __name__ == "__main__":
    unittest.main()
