"""Identifier-shape tests: one shared regex serves ingest payloads and query parsing.

The classic 3-letter form missed DFH cards without severity, bare DFS codes and
4-letter prefixes. Bare completion codes (0C4) need an adjacent code phrase, while S0C4, X'0C4',
U4038 and "wait state 064" carry their own context, so hex-looking prose words do not route as identifiers.
"""

import random
import re
import time

from mainframe_rag.regexes import find_message_ids, find_system_codes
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


def _system_codes_as_before(text: str) -> list[str]:
    from mainframe_rag import regexes as rx

    def letter_code(m: re.Match[str]) -> bool:
        return m.group(0).isupper() and bool(_BEFORE_AS_BEFORE.search(text[: m.start()]))

    codes: set[str] = set()
    text = rx._SYSCODE_MODEL_RE.sub(" ", text)
    for m in rx._SYSCODE_S_RE.finditer(text):
        token = m.group(1).upper()
        if any(ch.isdigit() for ch in token) or letter_code(m):
            codes.add(token)
    for m in rx._SYSCODE_HEX_RE.finditer(text):
        codes.add(m.group(1).upper())
    for m in rx._USERCODE_RE.finditer(text):
        codes.add(f"U{m.group(1)}")
    for m in rx._WAITSTATE_RE.finditer(text):
        codes.add(f"W{m.group(1).upper()}")
    for m in rx._SYSCODE_BARE_RE.finditer(text):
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
