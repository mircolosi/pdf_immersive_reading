"""Coordinate-preserving sentence segmentation + plain-text segmentation.

Block-aware: joins line-wrapped text within each block first (de-hyphenating
soft line wraps while preserving bounding boxes for both halves of wrapped
words), then runs `pysbd` sentence splitting inside the block.
"""

import re
from html import escape

import pysbd

from models import BBox, PageData, Sentence
from pdf.extractors.base import ExtractedBlock, ExtractedLine, ExtractedPage

_seg = pysbd.Segmenter(language="en", clean=False)

# pysbd's period-then-capital heuristic still splits "et al." when followed by
# a capitalized word (e.g. "Smith et al. In this study..."). Protect the
# period with NUL during segmentation so pysbd cannot split on it.
_ET_AL_RE = re.compile(r"\bet al\.", re.IGNORECASE)
# Protect leading list/section numbers like "1. Introduction" or "a) Item"
_LEAD_MARKER_RE = re.compile(r"^(\s*(?:\d+|[A-Za-z]))\.(\s+)")

# Common English prefixes that legitimately retain their hyphen when wrapped
# across a line break (e.g. "well-\nknown" -> "well-known", whereas
# "immer-\nsive" -> "immersive").
_HYPHEN_KEEP_PREFIXES = frozenset(
    {
        "all",
        "anti",
        "by",
        "co",
        "cross",
        "down",
        "e",
        "end",
        "ex",
        "full",
        "half",
        "high",
        "in",
        "inter",
        "intra",
        "long",
        "low",
        "mid",
        "multi",
        "non",
        "off",
        "on",
        "one",
        "open",
        "out",
        "over",
        "post",
        "pre",
        "pro",
        "pseudo",
        "quasi",
        "re",
        "real",
        "self",
        "semi",
        "short",
        "sub",
        "super",
        "three",
        "to",
        "two",
        "under",
        "up",
        "well",
    }
)


def _protect_for_pysbd(text: str) -> str:
    text = _ET_AL_RE.sub(lambda m: m.group(0)[:-1] + "\x00", text)
    text = _LEAD_MARKER_RE.sub(lambda m: m.group(1) + "\x00" + m.group(2), text)
    return text


def _restore_from_pysbd(text: str) -> str:
    return text.replace("\x00", ".")


def _segment_block_text(block_text: str, block_type: str) -> list[str]:
    if not block_text.strip():
        return []
    if block_type == "heading":
        return [block_text.strip()]
    protected = _protect_for_pysbd(block_text)
    return [_restore_from_pysbd(s.strip()) for s in _seg.segment(protected) if s.strip()]


# ---- Plain-text segmentation (Text Mode) -----------------------------------


def segment_text(text: str, page_no: int = 1) -> list[Sentence]:
    """Segment pasted plain text into sentences without markdown stripping.

    Splits paragraphs on blank lines, joins wrapped lines inside each paragraph,
    and runs pysbd per paragraph so literal characters (`*`, `_`, `[1]`) stay intact.
    """
    paragraphs: list[str] = []
    current: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            if current:
                paragraphs.append(" ".join(current))
                current.clear()
        else:
            current.append(stripped)
    if current:
        paragraphs.append(" ".join(current))

    sentences: list[Sentence] = []
    idx = 0
    for block_index, para in enumerate(paragraphs):
        for piece in _segment_block_text(para, "paragraph"):
            sentences.append(
                Sentence(
                    page_no=page_no,
                    index_in_page=idx,
                    text=piece,
                    block_type="paragraph",
                    heading_level=0,
                    block_index=block_index,
                )
            )
            idx += 1
    return sentences


def wrap_plain_text_words_in_html(text: str) -> str:
    """Wrap whitespace-delimited tokens of plain text in `<span class="word" data-w="N">`."""
    parts: list[str] = []
    cursor = 0
    for w_idx, match in enumerate(re.finditer(r"\S+", text)):
        if match.start() > cursor:
            parts.append(escape(text[cursor : match.start()]))
        parts.append(f'<span class="word" data-w="{w_idx}">{escape(match.group(0))}</span>')
        cursor = match.end()
    if cursor < len(text):
        parts.append(escape(text[cursor:]))
    return "".join(parts)


# ---- Coordinate-preserving PDF segmentation --------------------------------


def _normalize_line_chars(line: ExtractedLine, line_uid: int) -> list[tuple[str, BBox | None, int]]:
    """Trim leading/trailing whitespace and collapse internal whitespace runs."""
    raw = line.chars
    start = 0
    while start < len(raw) and not raw[start][0].strip():
        start += 1
    end = len(raw)
    while end > start and not raw[end - 1][0].strip():
        end -= 1

    out: list[tuple[str, BBox | None, int]] = []
    prev_space = False
    for ch, box in raw[start:end]:
        if not ch.strip():
            if not prev_space:
                out.append((" ", None, -1))
                prev_space = True
        else:
            out.append((ch, box, line_uid))
            prev_space = False
    return out


def _trailing_alpha_word(items: list[tuple[str, BBox | None, int]], stop: int) -> str:
    chars: list[str] = []
    i = stop - 1
    while i >= 0 and items[i][0].isalpha():
        chars.append(items[i][0])
        i -= 1
    return "".join(reversed(chars)).lower()


def _join_block_lines(
    lines: list[ExtractedLine], start_line_uid: int
) -> tuple[str, list[tuple[BBox | None, int]], int]:
    """Join lines in a block while de-hyphenating soft line wraps and preserving char->bbox metadata."""
    joined: list[tuple[str, BBox | None, int]] = []
    line_uid = start_line_uid

    norm_lines = []
    for line in lines:
        norm = _normalize_line_chars(line, line_uid)
        line_uid += 1
        if norm:
            norm_lines.append(norm)

    for idx, norm in enumerate(norm_lines):
        if idx > 0 and joined:
            last_ch = joined[-1][0]
            next_ch = norm[0][0]
            if last_ch == "\xad" and next_ch.isalpha():
                # Soft hyphen: always drop and join without space
                joined.pop()
            elif last_ch in ("-", "\u2010") and len(joined) >= 2 and joined[-2][0].isalpha() and next_ch.islower():
                prefix = _trailing_alpha_word(joined, len(joined) - 1)
                if prefix in _HYPHEN_KEEP_PREFIXES:
                    # Compound hyphenated word (e.g. well-known): keep '-' and join without space
                    pass
                else:
                    # Line-wrap hyphen (e.g. immer- + sive -> immersive): drop '-' and join without space
                    joined.pop()
            else:
                joined.append((" ", None, -1))
        joined.extend(norm)

    text = "".join(ch for ch, _, _ in joined)
    meta = [(box, uid) for _, box, uid in joined]
    return text, meta, line_uid


def _locate_piece_span(block_text: str, piece: str, cursor: int) -> tuple[int, int]:
    """Locate `piece` in `block_text` starting at `cursor`, with whitespace-tolerant fallback."""
    pos = block_text.find(piece, cursor)
    if pos != -1:
        return pos, pos + len(piece)

    # Fallback: match non-whitespace characters sequentially from cursor
    target = [c for c in piece if not c.isspace()]
    if not target:
        return cursor, cursor
    ti = 0
    start_pos = -1
    i = cursor
    while i < len(block_text) and ti < len(target):
        if block_text[i] == target[ti]:
            if start_pos == -1:
                start_pos = i
            ti += 1
        i += 1
    if ti == len(target) and start_pos != -1:
        return start_pos, i
    return cursor, cursor


def _union_boxes_by_line(meta_slice: list[tuple[BBox | None, int]]) -> list[BBox]:
    """Merge character boxes within each visual line into one rectangle per line in appearance order."""
    by_line: dict[int, list[float]] = {}
    order: list[int] = []
    for box, uid in meta_slice:
        if box is None or uid < 0:
            continue
        if uid not in by_line:
            by_line[uid] = [box[0], box[1], box[2], box[3]]
            order.append(uid)
        else:
            acc = by_line[uid]
            acc[0] = min(acc[0], box[0])
            acc[1] = min(acc[1], box[1])
            acc[2] = max(acc[2], box[2])
            acc[3] = max(acc[3], box[3])
    return [(by_line[uid][0], by_line[uid][1], by_line[uid][2], by_line[uid][3]) for uid in order]


def _build_sentence_from_block(
    page_no: int,
    index_in_page: int,
    block: ExtractedBlock,
    block_index: int,
    piece: str,
    sent_meta: list[tuple[BBox | None, int]],
) -> Sentence:
    word_boxes: list[list[BBox]] = []
    for m in re.finditer(r"\S+", piece):
        word_boxes.append(_union_boxes_by_line(sent_meta[m.start() : m.end()]))
    sentence_boxes = _union_boxes_by_line(sent_meta)
    return Sentence(
        page_no=page_no,
        index_in_page=index_in_page,
        text=piece,
        block_type=block.block_type,
        heading_level=block.heading_level,
        block_index=block_index,
        word_boxes=word_boxes,
        sentence_boxes=sentence_boxes,
    )


def segment_extracted_page(page: ExtractedPage) -> PageData:
    """Convert an ExtractedPage of layout blocks & char bboxes into a PageData of Sentences."""
    sentences: list[Sentence] = []
    idx = 0
    line_uid = 0

    for block_index, block in enumerate(page.blocks):
        block_text, char_meta, line_uid = _join_block_lines(block.lines, line_uid)
        if not block_text.strip():
            continue
        pieces = _segment_block_text(block_text, block.block_type)
        cursor = 0
        for piece in pieces:
            s_start, s_end = _locate_piece_span(block_text, piece, cursor)
            cursor = s_end
            sent_meta = char_meta[s_start:s_end]
            sentences.append(_build_sentence_from_block(page.page_no, idx, block, block_index, piece, sent_meta))
            idx += 1

    return PageData(page_no=page.page_no, width=page.width, height=page.height, sentences=sentences)


def split_for_synthesis(text: str, max_chars: int) -> list[str]:
    """Split a long sentence at clause boundaries for synthesis granularity only —
    the PDF overlay still highlights the full sentence as one unit."""
    if len(text) <= max_chars:
        return [text]

    parts: list[str] = []
    for clause in re.split(r"(?<=[,;:])\s+", text):
        if not parts or len(parts[-1]) + 1 + len(clause) > max_chars:
            parts.append(clause)
        else:
            parts[-1] = parts[-1] + " " + clause
    return parts
