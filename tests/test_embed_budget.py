"""Worst-case embedded-string budget for the local embed server (--max-model-len 4096 from
QWEN3_EMBED_06B in src/mainframe_rag/serve/profiles.py), so the window cannot silently rot when
constants change.

Qwen3-Embedding-0.6B measured the worst case (4147 chars) at 2043 tokens, so a 2048 window was
rejected; the char budget is (4096 - 512 headroom tokens) x a 1.9 chars/token floor = 6809 chars."""

from __future__ import annotations

from pathlib import Path

import pymupdf

from mainframe_rag.ingest.chrome import strip_chrome
from mainframe_rag.ingest.chunk import (
    SECTION_MAX_CHARS,
    SPLIT_OVERLAP_CHARS,
    make_chunks,
)
from mainframe_rag.ingest.embed_text import build_embed_text
from mainframe_rag.ingest.ibm_pdf import parse_pdf

EMBED_WINDOW_TOKENS = 4096
TOKEN_HEADROOM = 512
MIN_CHARS_PER_TOKEN = 1.9
TOKEN_BUDGET = EMBED_WINDOW_TOKENS - TOKEN_HEADROOM
CHAR_BUDGET = int(TOKEN_BUDGET * MIN_CHARS_PER_TOKEN)

# _split_blocks' worst body: an overlap-seeded block filled to SECTION_MAX_CHARS.
SEPARATOR_LEN = 2  # "\n\n"
MAX_BODY_CHARS = SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS + SEPARATOR_LEN
# Longest stored body measured on a real corpus, with a 15% margin: atomic
# units make the split shape above a non-bound.
OBSERVED_MAX_BODY_CHARS = 4594
BODY_MARGIN = 1.15

# Maximal realistic (not adversarial) header fields, in real manual shapes.
PRODUCT = "z/OS"
VERSION = "3.2"
DOC_ID = "SA23-1380-70"
TITLE = "z/OS MVS Initialization and Tuning Reference for Sysplex and Parallel Sysplex Environments"
HEADING_PATH = (
    "Chapter 1 System parameters > IEASYSxx (system initialization parameters) "
    "> LFAREA (large frame area) > Syntax and parameter values"
)

_UNIT = (
    "IEASYSxx LFAREA=(NNN,K,M),XCFAS=NO,PROGxx=APF ADD DSNAME=SYS1.USER.LINKLST,"
    "VOLUME=VOL123,CSVSYSINFO=YES,ALLOC=(xx),SVC=nnn,GRSCNFxx=CONFLICT,OPI=1,EXIT=01 "
)


def _syntax_dense(length: int) -> str:
    """JCL-like filler, the tokenizer-entropy worst case; no blank lines, so one paragraph."""
    repeated = _UNIT * (length // len(_UNIT) + 1)
    return repeated[:length].rstrip()


def _write_worst_case_pdf(path: Path) -> Path:
    # para1 (3000) accumulates alone; para2 at SECTION_MAX_CHARS flushes it and seeds a block of
    # tail(400) + "\n\n" + para2. Textboxes wrap; single-point insert_text would clip long lines.
    paras = [_syntax_dense(3000), _syntax_dense(SECTION_MAX_CHARS)]

    doc = pymupdf.open()
    for para in paras:
        page = doc.new_page()
        leftover = page.insert_textbox(
            pymupdf.Rect(50, 50, page.rect.width - 50, page.rect.height - 50),
            para,
            fontsize=8,
        )
        assert leftover >= 0, "textbox overflow would silently drop worst-case text"
    doc.set_metadata({"title": TITLE, "author": "pdf-rag test fixture"})
    doc.save(path)
    doc.close()
    return path


def _worst_case_embed_text(tmp_path: Path) -> tuple[str, str]:
    pdf = _write_worst_case_pdf(tmp_path / "SA23-1380-70.pdf")
    parsed = parse_pdf(pdf)
    doc = pymupdf.open(pdf)
    try:
        page_texts = [doc[i].get_text() for i in range(doc.page_count)]
    finally:
        doc.close()
    stripped = strip_chrome(page_texts)
    chunks = make_chunks(parsed, stripped, [None] * parsed.page_count)
    assert chunks, "worst-case PDF must produce chunks"

    longest = max(chunks, key=lambda c: len(c.text))
    embed_text = build_embed_text(PRODUCT, VERSION, DOC_ID, TITLE, HEADING_PATH, longest.text)
    return embed_text, longest.text


def test_worst_case_embed_text_fits_the_embed_window_budget(tmp_path: Path):
    """The PDF must actually reach the worst body size, else the budget asserts
    pass vacuously. Re-measure with the real tokenizer before raising a bound."""
    from mainframe_rag.config import Settings

    embed_text, body = _worst_case_embed_text(tmp_path)
    assert SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS <= len(body) <= MAX_BODY_CHARS
    assert len(embed_text) <= CHAR_BUDGET, (
        f"worst-case embed text is {len(embed_text)} chars; budget is "
        f"{CHAR_BUDGET} ({TOKEN_BUDGET} tokens at {MIN_CHARS_PER_TOKEN} chars/token)."
    )
    # The contextual prefix is capped at context_max_chars: header + max prefix + body must fit.
    with_prefix = build_embed_text(
        PRODUCT, VERSION, DOC_ID, TITLE, HEADING_PATH, body,
        context="x" * Settings(_env_file=None).context_max_chars,
    )
    assert len(with_prefix) <= CHAR_BUDGET
    # Ingest bounds title and heading_path: both at their bound, over the real-corpus body.
    from mainframe_rag.ingest.chunk import HEADING_PATH_MAX_CHARS
    from mainframe_rag.ingest.ibm_pdf import TITLE_MAX_CHARS

    real_body = "b" * max(len(body), int(OBSERVED_MAX_BODY_CHARS * BODY_MARGIN))
    bounded = build_embed_text(
        PRODUCT, VERSION, DOC_ID, "t" * TITLE_MAX_CHARS, "h" * HEADING_PATH_MAX_CHARS, real_body,
        context="x" * Settings(_env_file=None).context_max_chars,
    )
    assert len(bounded) <= CHAR_BUDGET, f"bounded worst case is {len(bounded)} chars"
