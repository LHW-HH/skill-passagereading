#!/usr/bin/env python3
"""Parse a scientific PDF into ordered, source-located structural blocks.

Only Python's standard library is required. Poppler's pdftotext is required;
pdftoppm and Tesseract are optional and used only for pages with little/no text.
The parser does not infer scientific meaning or silently repair unreadable text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import statistics
import subprocess
import sys
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Sequence

SCHEMA_VERSION = "research-pdf-structure/v1"
CAPTION_RE = re.compile(
    r"^\s*(?:Figure|Fig\.?|Table|Scheme|Chart|图|表)\s*[A-Za-z0-9IVXivx]+(?:[-.:]\d+)*\b",
    re.IGNORECASE,
)
FIGURE_ANCHOR_RE = re.compile(r"^\s*(?:Figure|Fig\.?)\s*\d+\s*[.:]", re.IGNORECASE)
FIGURE_PREFIX_RE = re.compile(r"^\s*(?:Figure|Fig\.?)\s*\d+\b", re.IGNORECASE)
HEADING_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)(?:[.)])\s*(\S.*)$")
ROMAN_HEADING_RE = re.compile(r"^\s*([IVX]+)[.)]\s+(\S.*)$", re.IGNORECASE)
APPENDIX_HEADING_RE = re.compile(r"^\s*([A-Z])[.)]\s+([A-Z].*)$")
COMMON_HEADINGS = {
    "abstract", "summary", "introduction", "background", "methods",
    "materials and methods", "methodology", "experiments", "experiment",
    "results", "discussion", "conclusion", "conclusions", "acknowledgments",
    "acknowledgements", "references", "bibliography", "appendix", "supplementary material",
    "摘要", "引言", "方法", "实验", "结果", "讨论", "结论", "参考文献", "附录",
}
REFERENCE_START_RE = re.compile(r"^\s*(?:\[\d+\]|\d+[.)])\s+")
EQUATION_NUMBER_RE = re.compile(r"\((\d+(?:[.-]\d+)*)\)\s*$")
PAGE_NUMBER_RE = re.compile(r"^\s*(?:page\s+)?(?:\d+|[ivxlcdm]+)(?:\s+of\s+\d+)?\s*$", re.IGNORECASE)


@dataclass
class Word:
    text: str
    bbox: tuple[float, float, float, float]

    @property
    def x_min(self) -> float:
        return self.bbox[0]

    @property
    def y_min(self) -> float:
        return self.bbox[1]

    @property
    def x_max(self) -> float:
        return self.bbox[2]

    @property
    def y_max(self) -> float:
        return self.bbox[3]

    @property
    def center_x(self) -> float:
        return (self.x_min + self.x_max) / 2


@dataclass
class Line:
    id: str
    page: int
    words: list[Word]
    role: str = "body"
    source_block: str = ""
    region: str = "body"
    caption_verified: bool = False

    @property
    def text(self) -> str:
        return " ".join(word.text for word in self.words)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return union_boxes(word.bbox for word in self.words)

    @property
    def x_min(self) -> float:
        return self.bbox[0]

    @property
    def y_min(self) -> float:
        return self.bbox[1]

    @property
    def x_max(self) -> float:
        return self.bbox[2]

    @property
    def y_max(self) -> float:
        return self.bbox[3]

    @property
    def height(self) -> float:
        return max(0.1, self.y_max - self.y_min)


@dataclass
class Page:
    number: int
    width: float
    height: float
    lines: list[Line] = field(default_factory=list)

    @property
    def words(self) -> list[Word]:
        return [word for line in self.lines for word in line.words]


@dataclass
class Block:
    id: str
    page: int
    lines: list[Line]
    kind: str = "paragraph"
    section_path: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    text_override: str | None = None

    @property
    def text(self) -> str:
        if self.text_override is not None:
            return self.text_override
        return "\n".join(line.text for line in self.lines)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return union_boxes(line.bbox for line in self.lines)


class ParseFailure(RuntimeError):
    def __init__(self, message: str, exit_code: int = 2):
        super().__init__(message)
        self.exit_code = exit_code


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def union_boxes(boxes: Iterable[Sequence[float]]) -> tuple[float, float, float, float]:
    items = list(boxes)
    if not items:
        return (0.0, 0.0, 0.0, 0.0)
    return (
        min(float(box[0]) for box in items),
        min(float(box[1]) for box in items),
        max(float(box[2]) for box in items),
        max(float(box[3]) for box in items),
    )


def rounded_box(box: Sequence[float]) -> list[float]:
    return [round(float(value), 3) for value in box]


def median(values: Iterable[float], default: float) -> float:
    items = [value for value in values if math.isfinite(value)]
    return statistics.median(items) if items else default


def run_command(args: Sequence[str], timeout: int = 180) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
    except FileNotFoundError as exc:
        raise ParseFailure(f"Executable not found: {args[0]}", 3) from exc
    except OSError as exc:
        raise ParseFailure(f"Cannot execute {args[0]}: {exc}", 3) from exc
    except subprocess.TimeoutExpired as exc:
        raise ParseFailure(f"Command timed out after {timeout}s: {args[0]}", 3) from exc


def executable_path(explicit: str | None, default_name: str) -> str | None:
    if explicit:
        resolved = shutil.which(explicit)
        if resolved is None and Path(explicit).is_file():
            resolved = str(Path(explicit).resolve())
        return resolved
    return shutil.which(default_name)


def tool_version(executable: str | None, args: Sequence[str]) -> str | None:
    if not executable:
        return None
    try:
        result = run_command([executable, *args], timeout=20)
        text = (result.stdout or result.stderr).strip()
        return text.splitlines()[0] if text else "unknown"
    except ParseFailure:
        return None


def portable_command_path(path: Path) -> Path:
    """Prefer an ASCII relative path for Windows Poppler/Tesseract builds."""
    if os.name != "nt" or str(path).isascii():
        return path
    relative = Path(os.path.relpath(path, Path.cwd()))
    if str(relative).isascii():
        return relative
    raise ParseFailure(
        "This Windows PDF build cannot open the non-ASCII path. Run from a parent directory "
        "that makes both input and output ASCII-relative paths, or use an ASCII working directory.", 2)


def external_destination(destination: Path, external_root: Path, name: str) -> tuple[Path, bool]:
    return portable_command_path(destination), False


def extract_xhtml(pdftotext: str, command_pdf: Path, destination: Path,
                  external_root: Path) -> None:
    target, copy_back = external_destination(destination, external_root, "bbox.xhtml")
    result = run_command([
        pdftotext, "-bbox-layout", "-enc", "UTF-8", "-eol", "unix", str(command_pdf), str(target)
    ])
    if result.returncode != 0 or not target.is_file():
        message = (result.stderr or result.stdout).strip()
        if re.search(r"password|encrypted", message, re.IGNORECASE):
            raise ParseFailure(f"PDF is encrypted or requires a password: {message}", 4)
        raise ParseFailure(f"pdftotext -bbox-layout failed ({result.returncode}): {message}", 2)
    if copy_back:
        shutil.copyfile(target, destination)


def extract_layout(pdftotext: str, command_pdf: Path, destination: Path,
                   external_root: Path) -> str | None:
    target, copy_back = external_destination(destination, external_root, "layout.txt")
    result = run_command([
        pdftotext, "-layout", "-enc", "UTF-8", "-eol", "unix", str(command_pdf), str(target)
    ])
    if result.returncode != 0:
        return (result.stderr or result.stdout).strip() or "layout extraction failed"
    if copy_back:
        shutil.copyfile(target, destination)
    return None


def parse_xhtml(path: Path) -> tuple[list[Page], str | None]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
        # Poppler can emit XML-1.0-invalid control bytes for custom PDF glyphs.
        # Control pictures preserve the original code point visibly and explicitly.
        sanitized = "".join(chr(0x2400 + ord(char)) if (ord(char) < 0x20 and char not in "\t\n\r") else char
                            for char in raw)
        root = ET.fromstring(sanitized)
    except (ET.ParseError, OSError) as exc:
        raise ParseFailure(f"Cannot parse Poppler XHTML output: {exc}", 2) from exc
    title_node = root.find(".//{*}title")
    metadata_title = "".join(title_node.itertext()).strip() if title_node is not None else None
    pages: list[Page] = []
    for page_index, page_node in enumerate(root.findall(".//{*}page"), start=1):
        try:
            width = float(page_node.attrib["width"])
            height = float(page_node.attrib["height"])
        except (KeyError, ValueError) as exc:
            raise ParseFailure(f"Page {page_index} lacks valid dimensions", 2) from exc
        page = Page(number=page_index, width=width, height=height)
        line_index = 0
        for block_index, block_node in enumerate(page_node.findall(".//{*}block"), start=1):
            for line_node in block_node.findall("{*}line"):
                words: list[Word] = []
                for word_node in line_node.findall("{*}word"):
                    try:
                        box = tuple(float(word_node.attrib[key]) for key in ("xMin", "yMin", "xMax", "yMax"))
                    except (KeyError, ValueError):
                        continue
                    text = "".join(word_node.itertext())
                    if text:
                        words.append(Word(text=text, bbox=box))
                if words:
                    line_index += 1
                    words.sort(key=lambda word: (word.x_min, word.y_min))
                    page.lines.append(Line(id=f"p{page_index:04d}-l{line_index:04d}", page=page_index,
                                           words=words, source_block=f"p{page_index:04d}-s{block_index:04d}"))
        page.lines.sort(key=lambda line: (line.y_min, line.x_min))
        pages.append(page)
    if not pages:
        raise ParseFailure("No pages were found in the Poppler output", 2)
    return pages, metadata_title or None


def running_text_key(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    normalized = re.sub(r"\d+", "0", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized


def mark_running_furniture(pages: list[Page]) -> list[str]:
    candidates: dict[str, list[tuple[int, str, Line]]] = {}
    for page in pages:
        for line in page.lines:
            zone = None
            if line.y_min <= page.height * 0.08:
                zone = "header"
            elif line.y_max >= page.height * 0.92:
                zone = "footer"
            if zone and PAGE_NUMBER_RE.match(line.text) and len(line.words) <= 4:
                line.role = "page_number"
                continue
            if zone and len(running_text_key(line.text)) >= 3:
                key = f"{zone}:{running_text_key(line.text)}"
                candidates.setdefault(key, []).append((page.number, zone, line))
    threshold = max(3, math.ceil(len(pages) * 0.4))
    repeated: list[str] = []
    for key, occurrences in candidates.items():
        if len({page_number for page_number, _, _ in occurrences}) >= threshold:
            for _, role, line in occurrences:
                line.role = role
            repeated.append(key)
    return repeated


def detect_figure_regions(pages: list[Page]) -> None:
    """Conservatively mark text immediately above figure captions as figure content.

    This recovers a text-label region, not the pixel boundary of an image. Regions
    with substantial body-like text are deliberately left unmarked for review.
    """
    for page in pages:
        lines = [line for line in page.lines if line.role == "body"]
        if not lines:
            continue
        body_x0 = min(line.x_min for line in lines)
        body_x1 = max(line.x_max for line in lines)
        body_width = max(1.0, body_x1 - body_x0)
        body_mid = (body_x0 + body_x1) / 2
        by_source: dict[str, list[Line]] = {}
        for line in lines:
            by_source.setdefault(line.source_block or line.id, []).append(line)

        for anchor in lines:
            if not FIGURE_ANCHOR_RE.match(anchor.text):
                continue
            caption_lines = [line for line in by_source.get(anchor.source_block, [anchor])
                             if line.y_min >= anchor.y_min - 0.5]
            caption_box = union_boxes(line.bbox for line in caption_lines)
            caption_width = caption_box[2] - caption_box[0]
            if caption_width >= body_width * 0.72:
                scope_x0, scope_x1 = body_x0, body_x1
            elif (caption_box[0] + caption_box[2]) / 2 <= body_mid:
                scope_x0, scope_x1 = body_x0, body_mid
            else:
                scope_x0, scope_x1 = body_mid, body_x1
            scope_width = max(1.0, scope_x1 - scope_x0)

            above = [line for line in lines
                     if line.y_max < anchor.y_min - 1 and line.source_block != anchor.source_block
                     and scope_x0 <= (line.x_min + line.x_max) / 2 <= scope_x1]
            straddling_sources = {
                source for source, group in by_source.items()
                if any(line.y_max < anchor.y_min for line in group)
                and any(line.y_min >= anchor.y_min for line in group)
            }
            above = [line for line in above if line.source_block not in straddling_sources]
            if not above:
                continue

            barriers = [line.y_max for line in above
                        if is_caption_text(line.text) or is_structural_heading_text(line.text)]
            for source, group in by_source.items():
                group_above = [line for line in group if line in above]
                if len(group_above) >= 2 and median((len(line.text) for line in group_above), 0.0) >= 40:
                    barriers.append(max(line.y_max for line in group_above))
            top = max(barriers, default=0.0)
            candidates = [line for line in above if line.y_min >= top - 0.5]
            # Do not absorb a first-page title/front matter into a figure merely
            # because the first figure has no earlier caption to act as a barrier.
            if page.number == 1 and lines and any(line.id == lines[0].id for line in candidates):
                continue
            if len(candidates) < 6:
                continue
            short_ratio = sum(len(line.text) <= 45 for line in candidates) / len(candidates)
            long_ratio = sum(len(line.text) > 60 for line in candidates) / len(candidates)
            candidate_box = union_boxes(line.bbox for line in candidates)
            x_span = candidate_box[2] - candidate_box[0]
            y_span = candidate_box[3] - candidate_box[1]
            if (short_ratio >= 0.75 and long_ratio <= 0.15
                    and x_span >= scope_width * 0.2 and y_span >= 25):
                for line in candidates:
                    line.region = "figure"
                for line in caption_lines:
                    line.caption_verified = True


def vertical_gap(lines: list[Line]) -> tuple[float, float] | None:
    words = sorted((word for line in lines for word in line.words), key=lambda word: word.x_min)
    if len(words) < 8:
        return None
    region_width = max(word.x_max for word in words) - min(word.x_min for word in words)
    minimum_gap = max(10.0, region_width * 0.012)
    left_edge = min(word.x_min for word in words)
    right_edge = max(word.x_max for word in words)
    current_right = left_edge
    best: tuple[float, float] | None = None
    for word in words:
        if word.x_min > current_right + minimum_gap:
            gap = word.x_min - current_right
            center = current_right + gap / 2
            if left_edge + region_width * 0.12 < center < right_edge - region_width * 0.12:
                if best is None or gap > best[0]:
                    best = (gap, center)
        current_right = max(current_right, word.x_max)
    if best is None:
        return None
    _, cut = best
    left_words = [word for word in words if word.center_x < cut]
    right_words = [word for word in words if word.center_x >= cut]
    if not left_words or not right_words:
        return None
    if min(len(left_words), len(right_words)) / len(words) < 0.12:
        return None
    left_lines = {line.id for line in lines if any(word.center_x < cut for word in line.words)}
    right_lines = {line.id for line in lines if any(word.center_x >= cut for word in line.words)}
    if len(left_lines) < 2 or len(right_lines) < 2:
        return None
    return best


def horizontal_gap(lines: list[Line]) -> tuple[float, float] | None:
    if len(lines) < 2:
        return None
    ordered = sorted(lines, key=lambda line: (line.y_min, line.x_min))
    line_height = median((line.height for line in ordered), 10.0)
    minimum_gap = max(4.0, line_height * 0.65)
    current_bottom = min(line.y_min for line in ordered)
    best: tuple[float, float] | None = None
    for line in ordered:
        if line.y_min > current_bottom + minimum_gap:
            gap = line.y_min - current_bottom
            if best is None or gap > best[0]:
                best = (gap, current_bottom + gap / 2)
        current_bottom = max(current_bottom, line.y_max)
    return best


def split_vertical(lines: list[Line], cut: float) -> tuple[list[Line], list[Line]]:
    left: list[Line] = []
    right: list[Line] = []
    for line in lines:
        left_words = [word for word in line.words if word.center_x < cut]
        right_words = [word for word in line.words if word.center_x >= cut]
        if left_words:
            left.append(Line(id=line.id, page=line.page, words=left_words, role=line.role,
                             source_block=line.source_block, region=line.region,
                             caption_verified=line.caption_verified))
        if right_words:
            right.append(Line(id=line.id, page=line.page, words=right_words, role=line.role,
                              source_block=line.source_block, region=line.region,
                              caption_verified=line.caption_verified))
    left.sort(key=lambda line: (line.y_min, line.x_min))
    right.sort(key=lambda line: (line.y_min, line.x_min))
    return left, right


def xy_cut(lines: list[Line], depth: int = 0) -> list[list[Line]]:
    if len(lines) <= 1 or depth >= 12:
        return [lines] if lines else []
    if all(line.region == "figure" for line in lines):
        return [lines]
    if looks_tabular(lines) and not any(
            is_caption_text(line.text) or is_structural_heading_text(line.text) for line in lines):
        return [lines]
    v_gap = vertical_gap(lines)
    h_gap = horizontal_gap(lines)
    if v_gap and (not h_gap or v_gap[0] >= max(12.0, h_gap[0] * 1.2)):
        left, right = split_vertical(lines, v_gap[1])
        if left and right:
            return xy_cut(left, depth + 1) + xy_cut(right, depth + 1)
    if h_gap:
        cut = h_gap[1]
        top = sorted((line for line in lines if (line.y_min + line.y_max) / 2 < cut),
                     key=lambda line: (line.y_min, line.x_min))
        bottom = sorted((line for line in lines if (line.y_min + line.y_max) / 2 >= cut),
                        key=lambda line: (line.y_min, line.x_min))
        if top and bottom:
            return xy_cut(top, depth + 1) + xy_cut(bottom, depth + 1)
    return [lines]


def is_caption_text(text: str) -> bool:
    compact = re.sub(r"\s+", " ", text).strip()
    match = CAPTION_RE.match(compact)
    if not match:
        return False
    remainder = compact[match.end():].lstrip()
    if remainder and remainder[0] not in ".:-":
        word = re.match(r"[A-Za-z]+", remainder)
        if word and word.group(0).islower():
            return False
    return True


def math_symbols(text: str) -> list[str]:
    symbols: set[str] = set()
    for char in text:
        code = ord(char)
        if (unicodedata.category(char) == "Sm" or 0x0370 <= code <= 0x03FF
                or 0x1D400 <= code <= 0x1D7FF or 0x2070 <= code <= 0x209F
                or 0x2200 <= code <= 0x22FF):
            symbols.add(char)
    return sorted(symbols)


def line_cell_groups(line: Line) -> list[list[Word]]:
    if not line.words:
        return []
    line_height = line.height
    threshold = max(8.0, line_height * 1.15)
    groups: list[list[Word]] = [[line.words[0]]]
    for previous, word in zip(line.words, line.words[1:]):
        if word.x_min - previous.x_max >= threshold:
            groups.append([word])
        else:
            groups[-1].append(word)
    return groups


def aligned_line_rows(lines: list[Line]) -> list[list[Line]]:
    """Group Poppler line fragments that share a baseline into physical rows."""
    if not lines:
        return []
    tolerance = max(2.0, median((line.height for line in lines), 8.0) * 0.6)
    rows: list[list[Line]] = []
    for line in sorted(lines, key=lambda item: ((item.y_min + item.y_max) / 2, item.x_min)):
        center = (line.y_min + line.y_max) / 2
        if rows:
            current_center = median(((item.y_min + item.y_max) / 2 for item in rows[-1]), center)
            if abs(center - current_center) <= tolerance:
                rows[-1].append(line)
                continue
        rows.append([line])
    for row in rows:
        row.sort(key=lambda item: item.x_min)
    return rows


def looks_tabular(lines: list[Line]) -> bool:
    if len(lines) < 2 or any(line.region == "figure" for line in lines):
        return False
    group_counts = [len(line_cell_groups(line)) for line in lines]
    multi = sum(count >= 2 for count in group_counts)
    if multi >= max(2, math.ceil(len(lines) * 0.5)):
        return True
    rows = aligned_line_rows(lines)
    aligned_rows = [row for row in rows if len(row) >= 2]
    aligned_line_count = sum(len(row) for row in aligned_rows)
    average_words = sum(len(line.words) for line in lines) / len(lines)
    short_line_fraction = sum(len(line.text) <= 45 for line in lines) / len(lines)
    return (len(lines) >= 4 and len(aligned_rows) >= 3
            and aligned_line_count / len(lines) >= 0.75 and average_words <= 6.0
            and short_line_fraction >= 0.75)


def is_structural_heading_text(text: str) -> bool:
    compact = re.sub(r"\s+", " ", text).strip()
    numbered = HEADING_RE.match(compact)
    appendix = APPENDIX_HEADING_RE.match(compact)
    match = numbered or ROMAN_HEADING_RE.match(compact) or appendix
    if match:
        number, title = match.group(1), match.group(2).strip()
        if appendix and ("," in title or len(title.split()) > 8):
            return False
        if numbered:
            first_number = number.split(".")[0]
            if not first_number.isdigit() or not 1 <= int(first_number) <= 30:
                return False
        if len(title) > 60 or compact.endswith((".", ",", "%", "。", "，")):
            return False
        return bool(re.match(r"(?:[A-Z]|[\u4e00-\u9fff])", title))
    return compact.strip(".:： ").casefold() in COMMON_HEADINGS


def is_heading(text: str, lines: list[Line], page_median_height: float) -> bool:
    compact = re.sub(r"\s+", " ", text).strip()
    return bool(compact and len(compact) <= 180 and len(lines) <= 3
                and is_structural_heading_text(compact))


def classify_block(block: Block, page_median_height: float, first_body_block: bool) -> None:
    text = block.text.strip()
    compact = re.sub(r"\s+", " ", text)
    if any(line.region == "figure" for line in block.lines):
        block.kind = "figure_content"
        if not all(line.region == "figure" for line in block.lines):
            block.flags.append("mixed_figure_and_body_requires_review")
        return
    if first_body_block and len(compact) <= 300 and len(block.lines) <= 4:
        block.kind = "title_candidate"
        block.flags.append("layout_heuristic")
        return
    if is_caption_text(compact):
        if FIGURE_PREFIX_RE.match(compact) and not any(line.caption_verified for line in block.lines):
            if len(block.lines) > 4 or len(compact) > 350:
                block.kind = "paragraph"
                block.flags.append("figure_reference_not_caption")
            else:
                block.kind = "caption_candidate"
                block.flags.append("figure_caption_unverified")
            return
        block.kind = "caption"
        return
    if looks_tabular(block.lines):
        block.kind = "table_candidate"
        block.flags.append("table_geometry_heuristic")
        return
    if is_heading(text, block.lines, page_median_height):
        block.kind = "heading"
        return
    symbols = math_symbols(text)
    equation_number = EQUATION_NUMBER_RE.search(compact)
    if symbols and (equation_number or len(block.lines) <= 4):
        block.kind = "formula_candidate"
        if equation_number:
            block.flags.append(f"equation_number:{equation_number.group(1)}")
        return
    block.kind = "paragraph"


def split_structural_lines(lines: list[Line]) -> list[list[Line]]:
    """Separate embedded heading lines and caption starts from surrounding body."""
    segments: list[list[Line]] = []
    current: list[Line] = []
    for line in lines:
        compact = re.sub(r"\s+", " ", line.text).strip()
        is_standalone_heading = is_structural_heading_text(compact)
        if is_standalone_heading:
            if current:
                segments.append(current)
            segments.append([line])
            current = []
        elif is_caption_text(compact) and current:
            segments.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        segments.append(current)
    return [segment for segment in segments if segment]


def split_source_blocks(lines: list[Line]) -> list[list[Line]]:
    if lines and all(line.region == "figure" for line in lines):
        return [lines]
    has_structure = any(is_caption_text(line.text) or is_structural_heading_text(line.text) for line in lines)
    if looks_tabular(lines) and not has_structure:
        return split_structural_lines(lines)
    by_source: dict[str, list[Line]] = {}
    for line in lines:
        by_source.setdefault(line.source_block or line.id, []).append(line)
    ordered_groups = sorted(by_source.values(),
                            key=lambda group: (min(line.y_min for line in group),
                                               min(line.x_min for line in group)))
    return [segment for group in ordered_groups for segment in split_structural_lines(group)]


def make_blocks(pages: list[Page]) -> list[Block]:
    blocks: list[Block] = []
    first_body_block = True
    for page in pages:
        body_lines = [line for line in page.lines if line.role == "body"]
        groups = [segment for group in xy_cut(body_lines) for segment in split_source_blocks(group)]
        page_height = median((line.height for line in body_lines), 10.0)
        for group_index, group in enumerate(groups, start=1):
            if not group:
                continue
            block = Block(id=f"p{page.number:04d}-b{group_index:03d}", page=page.number, lines=group)
            classify_block(block, page_height, first_body_block and page.number == 1)
            if block.kind != "title_candidate" or first_body_block:
                first_body_block = False
            blocks.append(block)
    return blocks


def heading_details(text: str) -> tuple[str | None, int, str]:
    compact = re.sub(r"\s+", " ", text).strip()
    match = HEADING_RE.match(compact)
    if match:
        number = match.group(1)
        return number, number.count(".") + 1, match.group(2).strip() or compact
    match = ROMAN_HEADING_RE.match(compact) or APPENDIX_HEADING_RE.match(compact)
    if match:
        return match.group(1), 1, match.group(2).strip()
    return None, 1, compact.strip(".:： ")


def assign_sections(blocks: list[Block]) -> list[dict]:
    sections: list[dict] = []
    active: list[tuple[int, str]] = []
    in_references = False
    for block in blocks:
        if block.kind == "heading":
            number, level, title = heading_details(block.text)
            while active and active[-1][0] >= level:
                active.pop()
            active.append((level, title))
            block.section_path = [item[1] for item in active]
            sections.append({
                "id": f"section-{len(sections) + 1:03d}", "number": number,
                "title": title, "level": level, "start_block_id": block.id,
                "page": block.page, "bbox": rounded_box(block.bbox),
            })
            in_references = title.casefold() in {"references", "bibliography", "参考文献"}
        else:
            block.section_path = [item[1] for item in active]
            if block.kind == "title_candidate":
                continue
            if in_references and block.kind == "paragraph":
                block.flags.append("reference_entry")
    return sections


def words_text_and_box(words: list[Word]) -> tuple[str, list[float]]:
    return " ".join(word.text for word in words), rounded_box(union_boxes(word.bbox for word in words))


def extract_tables(blocks: list[Block]) -> list[dict]:
    tables: list[dict] = []
    for index, block in enumerate(blocks):
        if block.kind != "table_candidate":
            continue
        matrix: list[list[dict]] = []
        for row_index, physical_row in enumerate(aligned_line_rows(block.lines), start=1):
            words = sorted((word for line in physical_row for word in line.words),
                           key=lambda word: (word.x_min, word.y_min))
            merged_line = Line(id=f"{block.id}-row-{row_index}", page=block.page, words=words)
            row: list[dict] = []
            for column, group in enumerate(line_cell_groups(merged_line), start=1):
                text, box = words_text_and_box(group)
                row.append({"row": len(matrix) + 1, "column": column, "text": text,
                            "bbox": box, "col_span": None, "row_span": None})
            matrix.append(row)
        column_counts = [len(row) for row in matrix]
        variable_columns = len(set(column_counts)) > 1
        header_rows = 0
        if matrix and all(not re.search(r"\d", cell["text"]) for cell in matrix[0]):
            header_rows = 1
        caption = None
        for previous in reversed(blocks[max(0, index - 2):index]):
            if previous.kind == "caption" and re.match(r"^\s*(?:Table|表)\b", previous.text, re.IGNORECASE):
                caption = previous.id
                break
        table_id = f"table-{len(tables) + 1:03d}"
        flags = ["layout_derived", "merged_cells_not_inferred"]
        if variable_columns:
            flags.append("variable_column_counts")
        tables.append({
            "id": table_id, "block_id": block.id, "caption_block_id": caption,
            "page": block.page, "bbox": rounded_box(block.bbox),
            "coordinate_system": "pdf_points_top_left",
            "header_rows": header_rows, "column_count": max(column_counts, default=0),
            "rows": matrix, "needs_review": True, "flags": flags,
        })
    return tables


def block_source(block: Block) -> dict:
    return {"page": block.page, "bbox": rounded_box(block.bbox),
            "coordinate_system": "pdf_points_top_left", "extraction": "pdftotext-bbox-layout"}


def block_to_json(block: Block) -> dict:
    return {
        "id": block.id, "page": block.page, "kind": block.kind,
        "bbox": rounded_box(block.bbox), "text": block.text,
        "line_ids": sorted({line.id for line in block.lines}),
        "section_path": block.section_path, "flags": block.flags,
        "source": block_source(block),
    }


def add_uncertainty(items: list[dict], code: str, detail: str, page: int | None = None,
                    block_id: str | None = None) -> None:
    item = {"code": code, "detail": detail}
    if page is not None:
        item["page"] = page
    if block_id is not None:
        item["block_id"] = block_id
    items.append(item)


def ocr_pages(pages: list[Page], command_pdf: Path, out_dir: Path, external_root: Path,
              args: argparse.Namespace, pdftoppm: str | None, tesseract: str | None,
              blocks: list[Block], uncertainties: list[dict]) -> dict[int, dict]:
    low_pages = [page for page in pages if len(page.words) < args.min_words]
    ocr_records: dict[int, dict] = {}
    if not low_pages:
        return ocr_records
    if args.ocr == "never":
        for page in low_pages:
            add_uncertainty(uncertainties, "insufficient_text_layer",
                            f"Only {len(page.words)} extractable words; OCR disabled.", page.number)
        return ocr_records
    if not pdftoppm or not tesseract:
        for page in low_pages:
            add_uncertainty(uncertainties, "ocr_unavailable",
                            f"Only {len(page.words)} extractable words; pdftoppm/Tesseract not both available.",
                            page.number)
        return ocr_records
    ocr_dir = out_dir / "ocr"
    ocr_dir.mkdir(parents=True, exist_ok=True)
    for page in low_pages:
        prefix = ocr_dir / f"page-{page.number:04d}"
        image = prefix.with_suffix(".png")
        command_prefix, copy_back = external_destination(prefix, external_root, f"ocr-page-{page.number:04d}")
        command_image = command_prefix.with_suffix(".png")
        render = run_command([
            pdftoppm, "-f", str(page.number), "-l", str(page.number), "-r", str(args.dpi),
            "-png", "-singlefile", str(command_pdf), str(command_prefix)
        ], timeout=args.timeout)
        if render.returncode != 0 or not command_image.is_file():
            add_uncertainty(uncertainties, "ocr_render_failed",
                            (render.stderr or render.stdout).strip(), page.number)
            continue
        if copy_back:
            shutil.copyfile(command_image, image)
        recognized = run_command([tesseract, str(command_image), "stdout", "-l", args.lang], timeout=args.timeout)
        text = recognized.stdout.strip()
        text_path = ocr_dir / f"page-{page.number:04d}.txt"
        text_path.write_text(text, encoding="utf-8")
        record = {"status": "success" if text else "empty", "image": str(image.relative_to(out_dir)),
                  "text": str(text_path.relative_to(out_dir)), "language": args.lang, "dpi": args.dpi}
        ocr_records[page.number] = record
        if text:
            words = [Word(text=token, bbox=(0.0, 0.0, 0.0, 0.0)) for token in text.splitlines() if token.strip()]
            if words:
                line = Line(id=f"p{page.number:04d}-ocr", page=page.number, words=words, role="ocr")
                block = Block(id=f"p{page.number:04d}-ocr", page=page.number, lines=[line],
                              kind="ocr_text", flags=["page_level_ocr", "layout_not_recovered"],
                              text_override=text)
                blocks.append(block)
            add_uncertainty(uncertainties, "ocr_without_layout",
                            "OCR recovered page text only; reading order and coordinates require manual review.",
                            page.number)
        else:
            add_uncertainty(uncertainties, "ocr_empty", "Tesseract returned no text.", page.number)
    return ocr_records


def markdown_for_document(document: dict) -> str:
    lines = ["# Structured PDF extraction", "",
             f"- Source: `{document['source']['file_name']}`",
             f"- SHA256: `{document['source']['sha256']}`",
             f"- Status: `{document['status']}`",
             "- Coordinates: PDF points, origin at top-left; bounding boxes are `[x0,y0,x1,y1]`.", ""]
    for block in document["blocks"]:
        source = f"source:{block['id']} | page={block['page']} | bbox={block['bbox']}"
        lines.append(f"<!-- {source} -->")
        text = block["text"]
        if block["kind"] == "heading":
            level = min(6, max(2, len(block.get("section_path", [])) + 1))
            lines.extend([f"{'#' * level} {text}", ""])
        elif block["kind"] == "title_candidate":
            lines.extend([f"# {text}", ""])
        elif block["kind"] in {"table_candidate", "formula_candidate", "figure_content", "ocr_text"}:
            lines.extend([f"```{block['kind']}", text, "```", ""])
        elif block["kind"] == "caption":
            lines.extend([f"**{text}**", ""])
        elif block["kind"] == "caption_candidate":
            lines.extend([f"**Unverified caption candidate:** {text}", ""])
        else:
            lines.extend([text, ""])
    if document["uncertainties"]:
        lines.extend(["## Uncertainties", ""])
        for item in document["uncertainties"]:
            location = f" page {item['page']}" if "page" in item else ""
            lines.append(f"- `{item['code']}`{location}: {item['detail']}")
        lines.append("")
    return "\n".join(lines)


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_document(pdf: Path, out_dir: Path, pages: list[Page], metadata_title: str | None,
                   blocks: list[Block], uncertainties: list[dict], ocr_records: dict[int, dict],
                   running_furniture: list[str], tools: dict) -> dict:
    sections = assign_sections(blocks)
    tables = extract_tables(blocks)
    for table in tables:
        add_uncertainty(uncertainties, "table_structure_heuristic",
                        "Grid cells are derived from geometric gaps; merged cells and multi-line rows require verification.",
                        table["page"], table["block_id"])
    block_json = []
    for block in blocks:
        if block.kind == "ocr_text":
            block_json.append({
                "id": block.id, "page": block.page, "kind": block.kind, "bbox": None,
                "text": block.text, "line_ids": [], "section_path": [], "flags": block.flags,
                "source": {"page": block.page, "bbox": None, "extraction": "tesseract"},
            })
        else:
            block_json.append(block_to_json(block))
    formulas = []
    captions = []
    caption_candidates = []
    references = []
    figure_regions = []
    for block in blocks:
        if block.kind == "figure_content":
            figure_regions.append({"block_id": block.id, "page": block.page,
                                   "bbox": rounded_box(block.bbox), "source": block_source(block),
                                   "scope": "text_labels_only"})
        if block.kind == "formula_candidate":
            compact = re.sub(r"\s+", " ", block.text).strip()
            number_match = EQUATION_NUMBER_RE.search(compact)
            formulas.append({"block_id": block.id, "page": block.page, "bbox": rounded_box(block.bbox),
                             "raw_text": block.text,
                             "equation_number": number_match.group(1) if number_match else None,
                             "special_symbols": math_symbols(block.text), "source": block_source(block)})
        elif block.kind == "caption":
            captions.append({"block_id": block.id, "page": block.page, "bbox": rounded_box(block.bbox),
                             "text": block.text, "source": block_source(block)})
        elif block.kind == "caption_candidate":
            caption_candidates.append({"block_id": block.id, "page": block.page,
                                       "bbox": rounded_box(block.bbox), "text": block.text,
                                       "source": block_source(block), "needs_review": True})
        if "reference_entry" in block.flags:
            entry_lines: list[list[Line]] = []
            current: list[Line] = []
            for line in block.lines:
                if REFERENCE_START_RE.match(line.text) and current:
                    entry_lines.append(current)
                    current = [line]
                else:
                    current.append(line)
            if current:
                entry_lines.append(current)
            if not entry_lines:
                entry_lines = [block.lines]
            for entry_index, lines_for_entry in enumerate(entry_lines, start=1):
                entry_box = union_boxes(line.bbox for line in lines_for_entry)
                references.append({
                    "id": f"{block.id}-r{entry_index:03d}", "block_id": block.id,
                    "page": block.page, "bbox": rounded_box(entry_box),
                    "text": "\n".join(line.text for line in lines_for_entry),
                    "source": {"page": block.page, "bbox": rounded_box(entry_box),
                               "coordinate_system": "pdf_points_top_left",
                               "extraction": "pdftotext-bbox-layout"},
                })
    page_json = []
    for page in pages:
        furniture = [{"line_id": line.id, "role": line.role, "text": line.text,
                      "bbox": rounded_box(line.bbox)} for line in page.lines if line.role != "body"]
        line_json = [{"id": line.id, "bbox": rounded_box(line.bbox), "text": line.text, "role": line.role}
                     for line in page.lines]
        page_json.append({
            "number": page.number, "width": page.width, "height": page.height,
            "word_count": len(page.words), "text_layer_present": bool(page.words),
            "lines": line_json, "running_furniture": furniture,
            "block_ids": [block.id for block in blocks if block.page == page.number],
            "ocr": ocr_records.get(page.number),
        })
    unresolved = [item for item in uncertainties if item["code"] in {
        "insufficient_text_layer", "ocr_unavailable", "ocr_render_failed", "ocr_empty", "ocr_without_layout"
    }]
    status = "partial" if unresolved else "success"
    if not blocks:
        status = "failed"
    document = {
        "schema_version": SCHEMA_VERSION,
        "source": {"file_name": pdf.name, "sha256": sha256_file(pdf), "bytes": pdf.stat().st_size},
        "status": status,
        "metadata": {"page_count": len(pages), "pdf_title": metadata_title,
                     "coordinate_system": "pdf_points_top_left"},
        "tools": tools,
        "pages": page_json,
        "sections": sections,
        "blocks": block_json,
        "captions": captions,
        "caption_candidates": caption_candidates,
        "figure_regions": figure_regions,
        "formulas": formulas,
        "tables": tables,
        "references": references,
        "uncertainties": uncertainties,
        "quality_flags": {
            "running_furniture_patterns": running_furniture,
            "empty_text_pages": [page.number for page in pages if len(page.words) == 0],
        },
    }
    return document


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf", required=True, type=Path, help="Input PDF")
    parser.add_argument("--out", required=True, type=Path, help="Output directory")
    parser.add_argument("--ocr", choices=("auto", "never"), default="auto",
                        help="OCR pages with fewer than --min-words words (default: auto)")
    parser.add_argument("--min-words", type=int, default=10, help="Text-layer threshold per page")
    parser.add_argument("--lang", default="eng", help="Tesseract language(s), e.g. eng or eng+chi_sim")
    parser.add_argument("--dpi", type=int, default=200, help="OCR rendering resolution")
    parser.add_argument("--timeout", type=int, default=180, help="Per-command timeout in seconds")
    parser.add_argument("--pdftotext", help="Explicit pdftotext executable")
    parser.add_argument("--pdftoppm", help="Explicit pdftoppm executable")
    parser.add_argument("--tesseract", help="Explicit tesseract executable")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    started = utc_now()
    pdf = args.pdf.expanduser().resolve()
    out_dir = args.out.expanduser().resolve()
    if not pdf.is_file():
        print(f"error: PDF not found: {pdf}", file=sys.stderr)
        return 2
    if args.min_words < 0 or args.dpi < 72 or args.timeout < 1:
        print("error: invalid --min-words, --dpi, or --timeout", file=sys.stderr)
        return 2
    out_dir.mkdir(parents=True, exist_ok=True)
    intermediate = out_dir / "intermediate"
    intermediate.mkdir(parents=True, exist_ok=True)
    pdftotext = executable_path(args.pdftotext, "pdftotext")
    pdftoppm = executable_path(args.pdftoppm, "pdftoppm")
    tesseract = executable_path(args.tesseract, "tesseract")
    if not pdftotext:
        print("error: pdftotext is required; install Poppler or pass --pdftotext", file=sys.stderr)
        return 3
    tools = {
        "pdftotext": tool_version(pdftotext, ["-v"]),
        "pdftoppm": tool_version(pdftoppm, ["-v"]),
        "tesseract": tool_version(tesseract, ["--version"]),
    }
    external_root = Path.cwd()
    manifest = {"schema_version": "research-pdf-parser-run/v1", "started_at": started,
                "source_pdf": str(pdf), "requested_ocr": args.ocr, "tools": tools,
                "status": "failed", "warnings": []}
    try:
        command_pdf = portable_command_path(pdf)
        xhtml_path = intermediate / "bbox.xhtml"
        extract_xhtml(pdftotext, command_pdf, xhtml_path, external_root)
        layout_warning = extract_layout(pdftotext, command_pdf, out_dir / "layout.txt", external_root)
        if layout_warning:
            manifest["warnings"].append(layout_warning)
        pages, metadata_title = parse_xhtml(xhtml_path)
        running_furniture = mark_running_furniture(pages)
        detect_figure_regions(pages)
        blocks = make_blocks(pages)
        uncertainties: list[dict] = []
        for block in blocks:
            if "\ufffd" in block.text:
                block.flags.append("possible_encoding_issue")
                add_uncertainty(uncertainties, "possible_encoding_issue",
                                "Replacement characters were preserved; no silent repair was attempted.",
                                block.page, block.id)
            if any(0x2400 <= ord(char) <= 0x241F for char in block.text):
                block.flags.append("xml_control_character_mapped")
                add_uncertainty(uncertainties, "xml_control_character_mapped",
                                "XML-invalid PDF controls are shown as Unicode control pictures (e.g. U+0001 as ␁).",
                                block.page, block.id)
        ocr_records = ocr_pages(pages, command_pdf, out_dir, external_root, args, pdftoppm, tesseract, blocks, uncertainties)
        blocks.sort(key=lambda block: (block.page, 1 if block.kind == "ocr_text" else 0, block.id))
        document = build_document(pdf, out_dir, pages, metadata_title, blocks, uncertainties,
                                  ocr_records, running_furniture, tools)
        write_json(out_dir / "document.json", document)
        (out_dir / "document.md").write_text(markdown_for_document(document), encoding="utf-8")
        manifest["status"] = document["status"]
        manifest["page_count"] = len(pages)
        manifest["block_count"] = len(blocks)
        manifest["uncertainty_count"] = len(uncertainties)
        manifest["artifacts"] = ["document.json", "document.md", "layout.txt", "intermediate/bbox.xhtml"]
        manifest["finished_at"] = utc_now()
        write_json(out_dir / "run.json", manifest)
        print(json.dumps({"status": document["status"], "pages": len(pages), "blocks": len(blocks),
                          "uncertainties": len(uncertainties), "out": str(out_dir)}, ensure_ascii=False))
        return 0 if blocks else 5
    except ParseFailure as exc:
        manifest["error"] = str(exc)
        manifest["finished_at"] = utc_now()
        write_json(out_dir / "run.json", manifest)
        print(f"error: {exc}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
