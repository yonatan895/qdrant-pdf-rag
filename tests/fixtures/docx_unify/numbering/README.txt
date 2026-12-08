README - numbering/ fixtures for the Word (.docx) reading tool
==============================================================

What this is
------------
14 small synthetic packages (n01 .. n14), one list-numbering construct family
each, plus one <case>.expect.json per package. All text is invented
(fictional data-centre operations, English and Hebrew). Every phrase is unique
within its package and no phrase is a substring of another.

Layout
------
<case>/                 package parts exactly as they sit in the zip:
                        [Content_Types].xml, _rels/.rels, word/document.xml,
                        word/_rels/document.xml.rels, word/styles.xml,
                        word/numbering.xml (no docProps, settings, headers,
                        footers or media)
<case>.expect.json      expectations (schema from the task brief)

No .docx files are written here. ../handwritten/pack.py only packs
directories named docNN, so it does not pick these up; zip with the same rules
([Content_Types].xml first, then _rels/.rels, then sorted parts).

How they were written
---------------------
* Written blind: no reader code, tests, prototypes or tool output were opened
  or run. Expectations come only from ECMA-376 Part 1, MS-OI29500, the review
  comment and the tool's output contract in the brief.
* Every part is a literal XML string emitted by a stdlib-only Python script
  kept outside the repository (session scratchpad,
  docx1fix-numbering-gen.py). The namespace list and package boilerplate were
  copied from ../handwritten/doc01, cut down to the parts these packages ship.
* One w:r/w:t per non-empty paragraph; no text anywhere else. styles.xml and
  numbering.xml carry no character data (level text sits in the w:lvlText/@val
  attribute). The census is therefore {"word/document.xml": number of
  non-empty paragraphs} in every case. It was counted by hand and checked by
  an element walk that applies the brief's rule (own character data not
  whitespace-only, minus the listed non-text carriers).
* Every part was parsed with xml.dom.minidom (well-formed). Every
  numId/abstractNumId reference resolves, except the one deliberate missing
  numId in n13.
* Every level has an explicit w:start, because 17.9.25 says an omitted start
  is 0. n07's "decimal from 0" uses an explicit w:start 0.
* Value jumps (hebrew1 100/115, the range edges in n07) use separate
  abstractNums with w:start, not startOverride, so that no value depends on
  how startOverride interacts with a shared count.

Label conventions in the expect files
-------------------------------------
* word_label follows the output contract: the level text with each %n
  replaced by that level's number, trimmed. Punctuation in the level text is
  kept ("I.", "a)", "1.1"). This is NOT the stripped convention of
  ../handwritten/README.txt.
* word_label is what the spec says Word prints. expect comes from the tool's
  claimed format table. The two are independent: lowerRoman 4000 has
  word_label "mmmm." from the ECMA rule and expect "flag" from the table.
* U+200F (RIGHT-TO-LEFT MARK) is written as the JSON escape \u200f. It is
  part of the hebrew2 labels and must survive trimming: Python's str.strip()
  does not remove it (category Cf, not whitespace).
* format is the level's numFmt. n10 has no numFmt element, and its format is
  given as "decimal", the default that 17.9.17 assigns. In n13 the item with
  no level and the item with no w:num have format "" (there is no level to
  read it from).
* Spec quotes are verbatim except for these normalisations: section signs are
  dropped, en dashes are written as ASCII hyphens, and a Hebrew glyph inside a
  quote is replaced by its code point or a bracketed name ([tav]).

Sources
-------
* ECMA-376 Part 1, 5th edition (December 2016), "Fundamentals And Markup
  Language Reference" PDF, downloaded from ecma-international.org.
  Sections used: 17.3.1.19, 17.9 (intro), 17.9.3, 17.9.4, 17.9.5, 17.9.6,
  17.9.8, 17.9.10, 17.9.11, 17.9.15, 17.9.17, 17.9.18, 17.9.21, 17.9.23,
  17.9.25, 17.9.26, 17.9.27, and 17.18.59 ST_NumberFormat.
* [MS-OI29500] v20260519 PDF (officeprotocoldoc). Notes used: 2.1.50
  (17.3.1.19), 2.1.278 (17.9.4 isLgl), 2.1.279/2.1.280 (lvl), 2.1.282 (17.9.10
  lvlRestart), 2.1.283 (17.9.11 lvlText), 2.1.286 (17.9.17 numFmt), 2.1.288
  (17.9.21), 2.1.292 (17.9.25 start), 2.1.548 (17.18.59 ST_NumberFormat,
  notes a-cc).
* MS-OI29500 has no behaviour note for any of these: 17.9.8 lvlOverride,
  17.9.26 startOverride, 17.9.23 pStyle (it has only a length limit),
  decimalZero, lowerLetter/upperLetter, lowerRoman/upperRoman, hebrew1. In
  those places the ECMA text is taken as what Word does.

Cases and every point of doubt
------------------------------
n01-numstylelink-upper-roman
  The paragraphs use numId 2. The chain is: abstractNum 1 has numStyleLink
  OpsOutline; the numbering style OpsOutline has numPr numId 1; numId 1 is
  abstractNum 0, which has styleLink OpsOutline and upperRoman "%1.". Labels
  are I. II. III. Doubt: none in the spec.

n02-lvloverride-and-startoverride
  One abstractNum, decimal "%1." start 1.
  - num 2 overrides level 0 with a whole w:lvl (upperLetter "%1)") and is
    used first: A) B).
  - num 3 has startOverride 5 and is used after num 2: 5. 6.
  Doubts:
  - MS-OI29500 2.1.292b says Word ignores w:start inside an override lvl. The
    override's start is therefore set equal to the abstract's (1), so both
    readings give A).
  - Whether a whole-lvl override num shares its count with other nums of the
    abstractNum is not stated anywhere, so the case is ordered so that no
    value depends on it.
  - "When is startOverride applied": at the first paragraph of that instance,
    per the 17.9.26 example. Returning to an earlier num after an override num
    is deliberately not tested.

n03-empty-numbered-item
  Decimal list 1 2 3, then an empty numbered paragraph, then 5 6. Under
  17.9.17 ("counting the number of paragraphs at this level") and 17.3.1.19
  ("shall have an associated number") the empty paragraph takes 4. Flag:
  empty_numbered_items. Doubt: not compared with Word's rendering.

n04-hebrew1-values
  Values 1..20 (start 1), then 100 and 115 (separate abstractNums). The
  paragraphs are RTL (w:bidi, w:rtl).
  The ECMA rules give, in logical order (thousands, hundreds, tens, ones):
  - 1..9: alef .. tet
  - 10: yod
  - 11..14: yod-alef .. yod-dalet
  - 15: tet-vav; 16: tet-zayin (explicit pairs with code points in order)
  - 17..19: yod-zayin .. yod-tet
  - 20: kaf
  - 100: qof
  - 115: qof-tet-vav
  Expect:
  - label: single letters, the 15/16 pairs, 20 and 100.
  - flag: every other multi-letter value (11-14, 17-19, 115).
  Why those are flagged:
  - The informative example in 17.18.59 is printed (checked from glyph
    x-positions in the PDF) with 17, 18, 19 and 21 ones-letter first, which
    contradicts steps 4-5.
  - Step 6 lets a producer reorder a group ("the number group can be
    rearranged").
  - So the logical letter order of those values is not settled.
  word_label still carries the value the steps give. The spec says nothing
  about geresh/gershayim, so none are expected. MS-OI29500 has no hebrew1
  note.

n05-hebrew2-values
  Values 1..24.
  - 1..22: the 22-letter set of 17.18.59, so 11 = kaf and 12 = lamed (not
    yod-alef/yod-bet, the defect named in the review).
  - MS-OI29500 2.1.548y: Word puts U+200F before every hebrew2 number, so the
    labels are U+200F + letter + ".". expect: label.
  - 23, 24: step 3 says the tav goes "to the right of the first symbol". The
    printed example "alef-tav, bet-tav" puts the tav to the LEFT of the first
    letter (glyph x-positions), so it is read alef-then-tav. The two disagree,
    so these values are flagged. word_label gives the example's logical order
    (U+200F alef tav ".").
  Doubt: exactly where U+200F sits relative to the literal level text (before
  the letter, inside "%1.") follows the wording "before every sequence
  number".

n06-islgl-legal
  Level 0 is upperRoman "%1."; level 1 is decimal with isLgl and "%1.%2".
  Order: I., then 1.1, then II., then 2.1. isLgl turns the level-0 Roman
  number into decimal inside level 1's text. Doubt: MS-OI29500 2.1.278a (isLgl
  also affects the current level) makes no difference, because level 1 is
  decimal anyway.

n07-claimed-format-edges
  - lowerLetter: 1, 26, 27 give a. z. aa. (w:lang en-GB in docDefaults). 27
    is "label": 17.18.59 lowerLetter gives normative steps (repeat the letter
    once per subtraction of the set size), and the brief lets 27+ be a label
    when such text exists.
  - upperLetter 2: B.
  - lowerRoman: 1 4 9 14 40 49 90 400 1994 3999 give i. iv. ix. xiv. xl. xlix.
    xc. cd. mcmxciv. mmmcmxcix. (all label).
  - lowerRoman 4000: "mmmm." by the ECMA rule ("m is repeated for the number
    of groups formed"), expect flag per the table. MS-OI29500 2.1.548o hedges
    ("In some cases Word will not display values above a lower value"), so
    what Word really prints for 4000 is unverified.
  - upperRoman 3: III.
  - decimal from start 0: 0. then 1. (MS-OI29500 2.1.292a allows start >= 0).
  - decimalZero: 1, 9, 10 give 01. 09. 10.
  Doubts:
  - The letter alphabet depends on the lang of the "run language". The spec
    does not say which run (paragraph mark, numbering rPr) governs the number.
    All runs here inherit en-GB, so it does not matter in this package.
  - Flag: unrendered_number_format (for 4000).

n08-unclaimed-formats
  ordinal, cardinalText, decimalEnclosedCircle, chineseCounting, two items each
  (start 1, "%1."). All expect flag; flag unrendered_number_format.
  - ordinal and cardinalText: word_label null. The spec defines them only "in
    the language of the lang element" and gives only French and Spanish
    examples, with no English strings.
  - decimalEnclosedCircle: U+2460 and U+2461.
  - chineseCounting: U+4E00 and U+4E8C.

n09-lvlrestart
  - List A: level 1 has lvlRestart 0 ("shall never restart"), so the order is
    1. a) b) 2. c).
  - List B (separate abstractNum, no lvlRestart): 1. a) 2. a).
  Doubt: none. MS-OI29500 2.1.282 only widens the restart trigger to "any
  higher level".

n10-numfmt-omitted
  The level has start 1 and "%1." but no numFmt. 17.9.17 says it is decimal:
  1. 2. 3. No MS-OI29500 note contradicts this.

n11-heading-style-numbering
  - Heading1 has numPr with numId 1 only. Heading2 has numPr with ilvl 1 and
    numId 1. The abstractNum's level 0 has pStyle Heading1 and "%1"; level 1
    has pStyle Heading2 and "%1.%2".
  - The body paragraphs carry only w:pStyle; one plain Normal paragraph sits
    between them.
  - Labels: 1, 1.1, 1.2, 2, 2.1 (level 0 text "%1" has no dot).
  Doubt:
  - The ECMA text (17.3.1.19, 17.9.23) says ilvl in a style's numPr is
    ignored, and the level comes from the lvl whose pStyle names the style.
  - MS-OI29500 2.1.50 says Word "does not ignore this element within a
    paragraph style definition, and will exhibit unpredictable behavior".
  - Heading2's ilvl (1) is therefore set equal to the level its pStyle link
    names, so both readings agree. This is a deliberate departure from the
    17.9.23 example, which writes numId only.

n12-num-instances-share-abstract
  - num 1: 1. 2.
  - An unnumbered paragraph.
  - num 2 (same abstractNum, no override): 3. 4.
  - An unnumbered paragraph.
  - num 3 (startOverride 1): 1. 2.
  Doubt: the normative text never says whether the count belongs to the num
  or to the abstractNum. Continuation rests on:
  - the 17.9.26 startOverride EXAMPLE, which is informative. Its fourth
    paragraph, back on numId 5, "becomes 2", so the two instances share one
    count;
  - 17.9.11's "(sequential or not)".
  Returning to num 1 after num 3 is not tested: the example says it continues
  from the reset value, which is unverified against Word.

n13-missing-level-and-num
  - The abstractNum defines only level 0.
  - "SD-03" uses ilvl 3 of numId 1 (no w:lvl for it).
  - "SD-04" uses numId 9, for which there is no w:num. numId 0 is avoided,
    because 17.9.18 reserves it for removing numbering.
  - The spec does not define what is printed for either: word_label null,
    format "", expect flag.
  - The closed flag list has no "unresolved numbering" name, so
    unrendered_number_format is the expected reason. If the tool reports these
    two under a different reason, needs_person must still be true.
  - SD-01, SD-02 and SD-05 get 1. 2. 3. This assumes the two odd paragraphs do
    not advance level 0 of numId 1: 17.9.17 counts paragraphs "at this level",
    and 17.9.10 restarts only deeper levels.

n14-bullet-and-none (extra)
  - Bullet level (lvlText U+2022): word_label null, expect label.
  - none level with lvlText "%1": nothing is left besides the placeholder, so
    the contract rule gives word_label "", expect label.
  Doubt: MS-OI29500 2.1.286a (bullet lvlText is used literally) does not
  matter here, because the tool holds no label for bullets.

Not done
--------
* No comparison with Word's own rendering. Every Word-behaviour claim above
  rests on ECMA-376 plus MS-OI29500.
* The tool was not run against these packages.
