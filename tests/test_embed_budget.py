"""Worst-case embedded-string budget for the local embed server.

The local vLLM embed server keeps --max-model-len 4096
(scripts/run_local_vllm.sh embed branch). These hermetic tests pin the worst
case the ingest pipeline can produce, so the window cannot silently rot when
constants change:

  - the real chunker on a generated worst-case split shape must emit a body
    bounded by SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS (+ separator), and the
    test asserts the case actually reaches that bound. That is not a
    corpus-wide cap: an oversize atomic unit (a code statement or table row)
    is emitted whole, so the bounded-metadata check uses the longest body
    measured on a real corpus, with a margin;
  - build_embed_text over that body with a maximal realistic header must stay
    inside a conservative char budget.

Budget derivation: the real Qwen3-Embedding-0.6B tokenizer measured the worst
case (a 3902-char syntax-dense body + maximal header, 4147 chars) at 2043
tokens, about 2 chars/token, too many for a 2048 window, so the server keeps
4096. The char budget uses a 1.9 chars/token floor, below the measured worst
ratio, against the window minus 512 tokens of headroom:
(4096 - 512) x 1.9 = 6809 chars.
"""

from __future__ import annotations

from pathlib import Path

import pymupdf

from mainframe_rag.ingest.chrome import strip_chrome
from mainframe_rag.ingest.chunk import (
    SECTION_MAX_CHARS,
    SPLIT_OVERLAP_CHARS,
    make_chunks,
)
from mainframe_rag.ingest.embed import build_embed_text
from mainframe_rag.ingest.ibm_pdf import parse_pdf

EMBED_WINDOW_TOKENS = 4096
TOKEN_HEADROOM = 512
MIN_CHARS_PER_TOKEN = 1.9
TOKEN_BUDGET = EMBED_WINDOW_TOKENS - TOKEN_HEADROOM
CHAR_BUDGET = int(TOKEN_BUDGET * MIN_CHARS_PER_TOKEN)

# The worst-case chunk body shape produced by _split_blocks: a block seeded
# with the previous block's SPLIT_OVERLAP_CHARS tail, then filled up to
# SECTION_MAX_CHARS, joined by the paragraph separator.
SEPARATOR_LEN = 2  # "\n\n"
MAX_BODY_CHARS = SECTION_MAX_CHARS + SPLIT_OVERLAP_CHARS + SEPARATOR_LEN
# Longest stored body measured on a real corpus, with a 15% margin: atomic
# units make the split shape above a non-bound.
OBSERVED_MAX_BODY_CHARS = 4594
BODY_MARGIN = 1.15

# Maximal REALISTIC header fields (real manual shapes, not adversarial):
# product + version + doc_id line, a long title, a deep heading path.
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
    """Single-paragraph syntax-dense filler: JCL/parmlib-like tokens with
    punctuation — the tokenizer-entropy worst case, not prose. No blank
    lines, so _BLANK_SPLIT_RE keeps it as one paragraph."""
    repeated = _UNIT * (length // len(_UNIT) + 1)
    return repeated[:length].rstrip()


def _write_worst_case_pdf(path: Path) -> Path:
    """Two pages sized to force _split_blocks into its worst shape. Textboxes
    wrap within the page; single-point insert_text would clip long lines."""
    # para1 (3000) accumulates alone; para2 at exactly SECTION_MAX_CHARS
    # forces a flush of para1 and a seeded block of tail(400) + "\n\n" + para2.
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
    # The contextual prefix is capped at context_max_chars, so header + max
    # prefix + worst body must fit too.
    with_prefix = build_embed_text(
        PRODUCT, VERSION, DOC_ID, TITLE, HEADING_PATH, body,
        context="x" * Settings(_env_file=None).context_max_chars,
    )
    assert len(with_prefix) <= CHAR_BUDGET
    # title and heading_path are bounded at ingest, so metadata at both bounds
    # plus the max prefix must fit over the measured real-corpus body too.
    from mainframe_rag.ingest.chunk import HEADING_PATH_MAX_CHARS
    from mainframe_rag.ingest.ibm_pdf import TITLE_MAX_CHARS

    real_body = "b" * max(len(body), int(OBSERVED_MAX_BODY_CHARS * BODY_MARGIN))
    bounded = build_embed_text(
        PRODUCT, VERSION, DOC_ID, "t" * TITLE_MAX_CHARS, "h" * HEADING_PATH_MAX_CHARS, real_body,
        context="x" * Settings(_env_file=None).context_max_chars,
    )
    assert len(bounded) <= CHAR_BUDGET, f"bounded worst case is {len(bounded)} chars"
