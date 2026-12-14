"""Name -> coordinate extractor class, for the GUI dropdown and config.yaml."""

from pdf.extractors.base import PDFLayoutExtractor
from pdf.extractors.docling_extractor import DoclingLayoutExtractor
from pdf.extractors.plain import PlainLayoutExtractor
from pdf.extractors.pymupdf_layout import PyMuPDFLayoutExtractor

EXTRACTORS: dict[str, type[PDFLayoutExtractor]] = {
    "pymupdf-layout": PyMuPDFLayoutExtractor,
    "plain": PlainLayoutExtractor,
    "docling": DoclingLayoutExtractor,
}

# Accept legacy converter names from older config.yaml files gracefully
_LEGACY_ALIASES: dict[str, str] = {
    "pymupdf4llm": "pymupdf-layout",
}


def resolve_extractor_name(name: str) -> str:
    resolved = _LEGACY_ALIASES.get(name, name)
    if resolved not in EXTRACTORS:
        raise ValueError(f"Unknown pdf extractor {name!r}; choices: {list(EXTRACTORS)}")
    return resolved


def build_extractor(name: str, strip_headers_footers: bool = True) -> PDFLayoutExtractor:
    resolved = resolve_extractor_name(name)
    return EXTRACTORS[resolved](strip_headers_footers=strip_headers_footers)
