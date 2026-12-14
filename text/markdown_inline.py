"""Inline markdown (bold/italic/code/links) — stripped for speech, rendered
as HTML for display. Block-level markup (#, -, *) is handled separately in
segmenter.py; this only deals with markers that can appear inside one line.
"""

import re
from html.parser import HTMLParser

from markdown_it import MarkdownIt


def _link_open(self, tokens, idx, options, env):
    tokens[idx].attrSet("target", "_blank")
    tokens[idx].attrSet("rel", "noopener")
    return self.renderToken(tokens, idx, options, env)


_MD = MarkdownIt("commonmark", {"html": False})
_MD.add_render_rule("link_open", _link_open)

# Inline tags can wrap text mid-word ("water<sup>2</sup>O"), so they vanish
# without a trace, taking the whitespace on their *inner* side with them
# ("note<sup> 2 </sup>." -> "note2."). Every other tag is treated as block
# level and leaves one space behind, so dropping a "</td><td>" or a "<br>"
# can't fuse the words on either side of it into one.
_INLINE_TAGS = frozenset(
    [
        "a",
        "abbr",
        "b",
        "big",
        "cite",
        "code",
        "del",
        "em",
        "font",
        "i",
        "ins",
        "kbd",
        "mark",
        "q",
        "s",
        "samp",
        "small",
        "span",
        "strong",
        "sub",
        "sup",
        "tt",
        "u",
        "var",
        "wbr",
    ]
)


class _HTMLStripper(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.strip_lead = False

    def handle_starttag(self, tag, attrs):
        if tag.lower() in _INLINE_TAGS:
            self.strip_lead = True
        else:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag.lower() in _INLINE_TAGS:
            self.strip_lead = False
            if self.parts:
                self.parts[-1] = self.parts[-1].rstrip(" \t")
        else:
            self.parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        if tag.lower() not in _INLINE_TAGS:
            self.parts.append(" ")

    def handle_data(self, data):
        if self.strip_lead:
            data = data.lstrip(" \t")
            self.strip_lead = False
        self.parts.append(data)


def strip_html_tags(text: str) -> str:
    """Drop HTML markup, keep its content — "<sup> 2 </sup>" -> "2". Entities
    are resolved to the character they stand for, so "&amp;" reaches TTS as
    "&" rather than as the literal word "amp"."""
    parser = _HTMLStripper()
    parser.feed(text)
    parser.close()
    cleaned = "".join(parser.parts).replace("\xa0", " ")  # non-breaking space -> plain space
    return re.sub(r"[ \t]{2,}", " ", cleaned)


def strip_inline_markdown(text: str) -> str:
    """Plain speakable text — markup removed, visible content kept."""
    tokens = _MD.parseInline(text, {})
    children = tokens[0].children if tokens else None
    if not children:
        return ""
    parts = []
    for tok in children:
        if tok.type in ("text", "code_inline", "image"):
            parts.append(tok.content)
        elif tok.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts)


# One alternative per group: a tag, a run of non-space non-tag text, or
# whitespace. Matching tags explicitly is what lets the word wrapper step over
# them instead of splitting them in half.
_HTML_PIECE = re.compile(r"(<[^>]+>)|([^<\s]+)|(\s+)")


def wrap_words_in_html(html: str) -> str:
    """Wrap every visible word of already-rendered inline HTML in a
    `<span class="word" data-w="N">`, leaving tags untouched.

    Word spans have to be present from the first render, before any audio
    exists, or the panel changes shape mid-playback when timings arrive. They
    can't be produced by splitting the *markdown* on whitespace either, since
    that cuts delimiters in half ("**two words**" -> "**two" + "words**"), so
    the markdown is rendered first and the words are wrapped in the output.
    Emphasis spanning several words simply nests: "<strong><span
    class="word">two</span> <span class="word">words</span></strong>".

    Index N counts *whitespace-delimited* words in document order — the same
    way `align_timings_to_words` numbers them — so the client matches a timing
    to its span by index alone. A tag boundary inside a word ("`code_x`," ->
    "<code>code_x</code>,") necessarily produces two spans, and both carry the
    same index rather than consuming two: the index has to track the spoken
    word, and one span can't swallow the tag pair without breaking nesting
    when emphasis runs across several words.
    """
    parts = []
    index = 0
    started = False  # has any word been emitted yet
    after_space = False
    for tag, word, space in _HTML_PIECE.findall(html):
        if tag:
            parts.append(tag)
        elif space:
            parts.append(space)
            after_space = True
        else:
            if started and after_space:
                index += 1
            started, after_space = True, False
            parts.append(f'<span class="word" data-w="{index}">{word}</span>')
    return "".join(parts)


def render_inline_html(text: str) -> str:
    """HTML-safe rendering of the same markup, for display."""
    return _MD.renderInline(text)
