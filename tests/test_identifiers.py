"""Identifier-shape tests: one shared regex serves ingest payloads and query parsing.

The classic 3-letter form missed DFH cards without severity, bare DFS codes and
4-letter prefixes. Bare completion codes (0C4) need an adjacent code phrase, while S0C4, X'0C4',
U4038 and "wait state 064" carry their own context, so hex-looking prose words do not route as identifiers.
"""

import random
import re
import time

from mainframe_rag.regexes import find_members, find_message_ids, find_system_codes
from mainframe_rag.retrieve.filters import parse_query, query_kind
from tests.fakes import iter_golden_queries

CLASSIC = re.compile(r"\b([A-Z]{3}\d{2,5}[A-Z])\b")


def test_message_id_families() -> None:
    assert find_message_ids("What does IEA500I mean?") == ["IEA500I"]
    assert find_message_ids("CAS2180I and CAS2181I") == ["CAS2180I", "CAS2181I"]
    # CICS DFH cards without severity; x-placeholder family bookmarks are not codes.
    assert find_message_ids("DFHAC2006 transaction abend") == ["DFHAC2006"]
    assert find_message_ids("reply to DFH0690") == ["DFH0690"]
    assert find_message_ids("DFHACxxxx messages") == []
    # IMS DFS bare forms; module names (letters after DFS) are not codes.
    assert find_message_ids("DFS058 alongside DFS058I") == ["DFS058", "DFS058I"]
    assert find_message_ids("DFS554 and DFS555A") == ["DFS554", "DFS555A"]
    assert find_message_ids("DFSCLMR0 called the generator") == []
    assert find_message_ids("What does DSNA670I mean?") == ["DSNA670I"]
    assert find_message_ids("TSSC001E security violation") == ["TSSC001E"]
    assert find_message_ids("HASP310I checkpoint") == ["HASP310I"]
    # Documented limitation: 5-letter prefixes stay out until measured.
    assert find_message_ids("ABCDE1234F happened") == []


def test_query_kind_flips_only_for_real_identifiers() -> None:
    assert parse_query("What does DFHAC2006 indicate?").has_identifiers
    assert parse_query("What does DSNT500I mean?").has_identifiers
    assert parse_query("How do I issue DISPLAY THREAD with LUWID options?").has_identifiers is False
    assert parse_query("What does abend S0C4 mean?").has_identifiers
    assert parse_query("abend 0C4").has_identifiers
    assert parse_query("wait state 064").has_identifiers
    assert parse_query("The value is 0C4 in hex").has_identifiers is False


def test_golden_sweep_flips_are_real_codes() -> None:
    # Any other query gaining message_ids vs the classic shape is a precision regression.
    expected = {
        "A CICS TS 3.1 transaction abended and DFHAC2006 is in the message log. What does the message te": ["DFHAC2006"],
        "DFHAP0001 was issued on CICSP1. What does the message indicate and where are the dump/take-acti": ["DFHAP0001"],
        "What does DFHAC2006 indicate for a CICS TS 3.1 transaction?": ["DFHAC2006"],
        "Queue manager CSQ1 is in restart-recovery after CSQW100I-class log messages. What documented re": ["CSQW100I"],
        "DSNT500I came back from a DB2 10 BIND with a resource-unavailable reason code. What structure d": ["DSNT500I"],
        "Look up CSQJ001I for IBM MQ for z/OS. What startup or log-manager condition does it report?": ["CSQJ001I"],
        "What does message HASP310I report after a JES2 checkpoint reconfiguration?": ["HASP310I"],
    }
    for name, query in iter_golden_queries():
        old = sorted(set(CLASSIC.findall(query)))
        new = find_message_ids(query)
        if new != old:
            assert expected.get(query[:95]) == new, f"{name}: {query[:95]} -> {new}"


def test_syscode_self_contexting_forms_are_normalized() -> None:
    # S-prefix and X'..' stripped to canonical hex; case-insensitive.
    assert find_system_codes("What does abend S0C4 mean?") == ["0C4"]
    assert find_system_codes("s0c4") == ["0C4"]
    assert find_system_codes("X'0c4'") == ["0C4"]
    assert find_system_codes("X'0C4AB'") == []  # 5-hex-digit literal is not a 3-hex code
    # U + 4 digits is unambiguous on its own; wait state gets a W prefix.
    assert find_system_codes("U4038") == ["U4038"]
    assert find_system_codes("user completion code U4038") == ["U4038"]
    assert find_system_codes("wait state 064") == ["W064"]
    assert find_system_codes("W064") == []
    assert find_system_codes("What causes abend SB37?") == ["B37"]
    assert find_system_codes("abend SD37") == ["D37"]
    assert find_system_codes("abend S80A") == ["80A"]


def test_bare_code_needs_an_adjacent_code_phrase() -> None:
    # A code phrase elsewhere in the sentence licenses no hex token; the window is one connector.
    assert find_system_codes("abend 0C4") == ["0C4"]
    assert find_system_codes("system code 0C4") == ["0C4"]
    assert find_system_codes("abend 806") == ["806"]
    assert find_system_codes("completion code 222") == ["222"]
    assert find_system_codes("abend code 0C4") == ["0C4"]
    assert find_system_codes("abend error 0C4") == ["0C4"]
    for query in (
        "0C4",
        "The value is 0C4 in hex",
        "The job abended; read 100 records from the ADD file",
        "abend in the FEE calculation step",
        "abend after 300 seconds",
        "abend for 100 records",
        "abend with a BAD return?",
        "reason code 004 from DYNALLOC",  # reason codes are a different family
    ):
        assert find_system_codes(query) == [], query


def test_codes_are_not_confused_with_words_models_or_doc_numbers() -> None:
    # No English word carries a digit; without the rule S+3hex swallows "safe"/"seed".
    for query in (
        "Is it safe to delete the dataset?",
        "Is it SAFE to IPL now?",
        "How do I seed the random generator in REXX?",
        "Explain S390 channel subsystem architecture",
        "How do S370 and S390 addressing differ?",
    ):
        assert find_system_codes(query) == [], query
        assert parse_query(query).has_identifiers is False
    # Form numbers share the S-family shape; the exclusion is load-bearing.
    for query in ("Identify SC23-6862", "SA23-1380", "What manual is SC23-6846-02", "GC35-0033-41"):
        assert find_system_codes(query) == [], query
        assert parse_query(query).has_identifiers  # doc_ids, not codes


def test_all_letter_codes_need_uppercase_and_adjacency() -> None:
    # Digit-free codes: only uppercase right after the phrase keeps "safe"/"seed" out.
    assert find_system_codes("abend AFB") == ["AFB"]
    assert find_system_codes("abend SAFB") == ["AFB"]
    assert find_system_codes("What does system completion code EFB mean?") == ["EFB"]
    assert query_kind(parse_query("abend SCFB")) == "identifier"
    for query in (
        "Is it SAFE to IPL now?",
        "my job abended bad record",
        "abend afb",  # lowercase: the uppercase rule is the precision guard
        "AFB abend",  # before the phrase, not after it
        "abend after FEE",  # non-code connector
        "reason code AFB",
    ):
        assert find_system_codes(query) == [], query


# How codes were read before the look back at a code became linear: the context before a code was
# a search of the whole prefix with the phrase, blanks and connector anchored at its end, and the
# context after was a search of a copy of the rest (both costs grew with the square of a message
# with many codes). The reader must return exactly what this did for every message.
_BEFORE_AS_BEFORE = re.compile(
    r"(?:abend\w*|(?:completion|system)\s+codes?)\s+(?:(?:codes?|error|status|value|hex)\s+)?$", re.IGNORECASE
)
_AFTER_AS_BEFORE = re.compile(
    r"^\s*(?:(?:codes?|error|status|value|hex)\s+)?(?:abend\w*|(?:completion|system)\s+codes?)\b", re.IGNORECASE
)


# The identifier patterns as they were before their word boundaries became ASCII (Python's \b,
# for which every Unicode letter is a word character). The readers must return exactly what
# these did on every text without a non-ASCII word character beside an ASCII letter or digit.
_MSG_RE_AS_BEFORE = re.compile(
    r"\b([A-Z]{3}\d{2,5}[A-Z]|DFH[A-Z]{0,2}\d{4,5}|DFS\d{3,4}[A-Z]?|[A-Z]{4}\d{2,5}[A-Z])\b"
)
_MEMBER_RE_AS_BEFORE = re.compile(r"\b([A-Z]{3,8}(?:xx|\d{2}))\b")
_MEMBER_QUERY_RE_AS_BEFORE = re.compile(r"\b([A-Za-z]{3,8}(?:[xX]{2}|\d{2}))\b")
_S_AS_BEFORE = re.compile(r"\bS([0-9A-F]{3})\b(?![\d-]*-\d{4})", re.IGNORECASE)
_HEX_AS_BEFORE = re.compile(r"\bX'([0-9A-F]{3})'(?![0-9A-F])", re.IGNORECASE)
_USER_AS_BEFORE = re.compile(r"\bU(\d{4})\b", re.IGNORECASE)
_WAIT_AS_BEFORE = re.compile(r"\bwait\s+state\s+([0-9A-F]{3})\b", re.IGNORECASE)
_BARE_AS_BEFORE = re.compile(r"\b([0-9A-F]{3})\b", re.IGNORECASE)
_MODEL_AS_BEFORE = re.compile(r"\bS(?:370|390)\b", re.IGNORECASE)


def _system_codes_as_before(text: str) -> list[str]:
    def letter_code(m: re.Match[str]) -> bool:
        return m.group(0).isupper() and bool(_BEFORE_AS_BEFORE.search(text[: m.start()]))

    codes: set[str] = set()
    text = _MODEL_AS_BEFORE.sub(" ", text)
    for m in _S_AS_BEFORE.finditer(text):
        token = m.group(1).upper()
        if any(ch.isdigit() for ch in token) or letter_code(m):
            codes.add(token)
    for m in _HEX_AS_BEFORE.finditer(text):
        codes.add(m.group(1).upper())
    for m in _USER_AS_BEFORE.finditer(text):
        codes.add(f"U{m.group(1)}")
    for m in _WAIT_AS_BEFORE.finditer(text):
        codes.add(f"W{m.group(1).upper()}")
    for m in _BARE_AS_BEFORE.finditer(text):
        token = m.group(1).upper()
        if not any(ch.isdigit() for ch in token):
            if letter_code(m):
                codes.add(token)
            continue
        if _BEFORE_AS_BEFORE.search(text[: m.start()]) or _AFTER_AS_BEFORE.search(text[m.end() :]):
            codes.add(token)
    return sorted(codes)


def test_system_codes_are_read_exactly_as_before_on_every_message_shape() -> None:
    from itertools import product

    words = ("abend", "ABENDED", "code", "Codes", "system", "completion", "error", "hex", "0C4", "AFB", "afb", "S0C4", "x")
    for count in (1, 2, 3):
        for chosen in product(words, repeat=count):
            for sep in (" ", "\n", ""):
                message = sep.join(chosen)
                assert find_system_codes(message) == _system_codes_as_before(message), repr(message)
    blanks = [chr(c) for c in range(0x3001) if chr(c).isspace()]
    pieces = (*words, "status", "value", "SAFB", "X'0C4'", "U4038", "wait state 064", "S390", "reason", "806")
    rng = random.Random(20261209)
    for _ in range(5_000):
        message = "".join(rng.choice(pieces) + rng.choice((*blanks, "", ",", ".", "  ", "\r\n")) for _ in range(rng.randint(1, 12)))
        assert find_system_codes(message) == _system_codes_as_before(message), repr(message)
    for blank in blanks:
        for message in (f"abend{blank}0C4", f"abend{blank}code{blank}0C4", f"0C4{blank}abend", f"system{blank}code{blank}AFB", f"abend {blank}\n0C4"):
            assert find_system_codes(message) == _system_codes_as_before(message), repr(message)


def test_a_message_with_many_codes_is_read_in_linear_time() -> None:
    """Reading every code looked back over the whole message before it, which took seconds on a
    message this long; the look back now covers only the runs next to each code."""
    started = time.perf_counter()
    assert find_system_codes("abend code " + "0C4 " * 16_000) == ["0C4"]
    assert find_system_codes("Abend AFB " * 6_400) == ["AFB"]
    assert time.perf_counter() - started < 1.0


# --- ASCII word boundaries -------------------------------------------------------------------
# A non-ASCII word character directly beside an ASCII letter, digit or underscore: the only place
# where Python's \b and the ASCII boundaries disagree.
_JOIN_RE = re.compile(r"[^\W\x00-\x7f][A-Za-z0-9_]|[A-Za-z0-9_][^\W\x00-\x7f]")
_PIECES = (
    "IEA500I", "DFHAC2006", "DFS058", "TSSC001E", "IEASYS00", "IEASYSxx", "ieasys01", "PROG00",
    "S0C4", "SB37", "S390", "X'0C4'", "U4038", "0C4", "AFB", "abend", "code", "wait state 064",
    "ב", "ה", "של", "קוד", "é", "\u0663", "\u212a", "_", "-", "/02", "SC23-6858-01",
)
_JOINS = ("", "", " ", "-", ",", "\n", "\u200f", "\u05be")


def _generated_texts(count: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    return ["".join(rng.choice(_PIECES) + rng.choice(_JOINS) for _ in range(rng.randint(1, 8)))
            for _ in range(count)]


def _spans(pattern: re.Pattern[str], text: str) -> set[tuple[int, int, str]]:
    return {(m.start(), m.end(), m.group(0)) for m in pattern.finditer(text)}


def test_identifiers_are_read_beside_a_hebrew_letter_and_nowhere_new_otherwise() -> None:
    from mainframe_rag import regexes as rx
    from mainframe_rag.retrieve.filters import MEMBER_QUERY_RE

    pairs = (
        (_MSG_RE_AS_BEFORE, rx.MSG_RE), (_MEMBER_RE_AS_BEFORE, rx.MEMBER_RE),
        (_MEMBER_QUERY_RE_AS_BEFORE, MEMBER_QUERY_RE), (_S_AS_BEFORE, rx._SYSCODE_S_RE),
        (_HEX_AS_BEFORE, rx._SYSCODE_HEX_RE), (_USER_AS_BEFORE, rx._USERCODE_RE),
        (_WAIT_AS_BEFORE, rx._WAITSTATE_RE), (_BARE_AS_BEFORE, rx._SYSCODE_BARE_RE),
        (_MODEL_AS_BEFORE, rx._SYSCODE_MODEL_RE),
    )
    joined = 0
    for text in _generated_texts(20_000, 20261209):
        for before, now in pairs:
            old, new = _spans(before, text), _spans(now, text)
            assert old <= new, (before.pattern, text)
            for start, end, _ in new - old:
                assert _JOIN_RE.search(text[max(start - 1, 0): end + 1]), (now.pattern, text)
        found = (find_message_ids(text), find_members(text), find_system_codes(text))
        as_before = (sorted(set(_MSG_RE_AS_BEFORE.findall(text))),
                     sorted(set(_MEMBER_RE_AS_BEFORE.findall(text))), _system_codes_as_before(text))
        if _JOIN_RE.search(text):
            joined += 1
            assert all(set(a) <= set(b) for a, b in zip(as_before, found, strict=True)), text
        else:
            assert found == as_before, text
    assert 2_000 < joined < 18_000  # both kinds of text are exercised
    # Written straight after a one-letter prefix, the identifier is read; written apart, as before.
    assert find_members("משנים את הערך בIEASYS00") == ["IEASYS00"]
    assert find_message_ids("אם מופיעה הודעה הIEA500I") == ["IEA500I"]
    assert find_system_codes("העבודה נכשלה בהS0C4") == ["0C4"]
    assert find_system_codes("רץ על הS390 abend") == []
    assert find_members("בודקים את IEASYS01/02/03") == ["IEASYS01"]
    for written in ("ב-IEASYS00", "ב IEASYS00", "\u200fIEASYS00"):
        assert find_members(written) == _MEMBER_RE_AS_BEFORE.findall(written) == ["IEASYS00"]
    # Doc numbers keep \b: they feed doc ids.
    assert rx.DOCNO_RE.findall("בSC23-6858-01") == []


def test_a_query_with_an_identifier_after_a_hebrew_letter_is_an_identifier_query() -> None:
    ids = parse_query("מה מוגדר בieasys00 ומה אומרת ההודעה הIEA500I?")
    assert (ids.members, ids.message_ids) == (["IEASYS00"], ["IEA500I"])
    assert query_kind(ids) == "identifier"
    assert query_kind(parse_query("מה מוגדר בקובץ הפרמטרים?")) == "nl"


def test_through_the_chunker_only_the_identifiers_written_after_a_hebrew_letter_are_new(tmp_path) -> None:
    """Old against new on the generated documents, through the real parse and chunk step: the
    patterns as before read every chunk's text the same, except the generated procedure's
    identifiers written straight after a one-letter Hebrew prefix, which the chunk now stores."""
    from tests.helpers_generated_documents import HEBREW_GLUED, generated_documents

    new_only: dict[tuple[str, str, int], set[str]] = {}
    for kind, (_, chunks) in generated_documents(tmp_path).items():
        for chunk in chunks:
            for find, before, stored in ((find_message_ids, _MSG_RE_AS_BEFORE, chunk.message_ids),
                                         (find_members, _MEMBER_RE_AS_BEFORE, chunk.members)):
                old, new = set(before.findall(chunk.text)), set(find(chunk.text))
                assert old <= new
                if new - old:
                    assert new - old <= set(stored)
                    new_only.setdefault((kind, chunk.heading_path, chunk.ordinal), set()).update(new - old)
    assert new_only == {("markdown", "הכנות", 0): set(HEBREW_GLUED)}
