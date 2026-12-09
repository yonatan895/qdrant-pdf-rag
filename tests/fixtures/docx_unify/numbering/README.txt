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

Second set (field kinds, overrides at every level)
==================================================

What this is
------------
Eight more packages, n15 .. n22: every level 0..8 with no override, with a
startOverride, and with a full level override; lvlRestart values; counts
shared across instances; override conflicts; hebrew ranges; and isLgl at
level 4. Same layout and JSON schema as n01 .. n14, plus "census_values": {}
(these packages have no value units).

How they were written
---------------------
- Written blind, from ECMA-376 Part 1 17.9 and 17.18.59, MS-OI29500, and the
  numbering contract in the task brief.
- A stdlib-only script, docx1fix2-gen-numbering.py (session scratchpad, not in
  the repository), writes the parts. It copies the package boilerplate from
  n09-lvlrestart.
- Labels come from a small model of the contract in the script. Every label
  and every label/flag decision of every case was also written by hand in a
  spot table. The script stops if the model and the table disagree. They
  agreed on the first run.
- Checks:
  - every part parses;
  - every numId and abstractNumId resolves;
  - paragraph texts are unique and none is a substring of another;
  - every word_label is at most 31 characters (MS-OI29500 2.1.283 b);
  - the census element walk equals the number of non-empty paragraphs.
- Every level has an explicit w:start. Each paragraph has one run. The first
  paragraph of each package is an unnumbered title.
- "format" is the effective numFmt of the item's level for its w:num: the
  override's, where there is one.

Cases
-----
- n15-every-level-plain (34 labels, none flagged).
  - One abstractNum with nine levels. Formats: decimal, lowerLetter,
    lowerRoman, upperLetter, decimal, upperRoman, decimalZero, lowerLetter,
    decimal. Texts "%1.", "%2)", "%1.%2.%3", "%4.", "%3-%5", "%6)", "%1.%7",
    "(%8)", "%7.%8.%9".
  - The walk:
    - going down, two items per level (start, continue);
    - going up, for k = 7 .. 0: item k (continue after a deeper level), then
      item k+1 (restart after a higher level).
  - Level 0 cannot restart after a higher level, and level 8 cannot continue
    after a deeper level, so those two steps are absent.
- n16-every-level-startoverride (34, 8 flagged).
  - The n15 levels, all with start 1. One w:num has a startOverride on every
    level: 3, 5, 4, 2, 6, 9, 7, 26, 10.
  - The first start of every level begins at the override value; the eight
    restarts on the way up are flagged (see the change below).
  - Level 7 crosses z to aa to bb.
- n17-every-level-full-override (34, none flagged).
  - The abstract levels are decimal "%n.", with starts 1,2,1,3,1,1,2,1,1.
  - The one w:num replaces every level with a whole w:lvl of another format
    and level text, with the same w:start and no lvlRestart.
- n18-lvlrestart-values-and-skip (59 labels, 12 flagged).
  - Four lists, each walked 0,1,2,3,3,2,3,1,3,0,3. Level 3 has lvlRestart:
    - 0: level 3 counts a-e;
    - 1: only level 0 restarts it;
    - 2: levels 0-1 restart it;
    - 4 (ilvl+1): its five level-3 items are flagged.
  - The fourth list also walks 8,8,7,8,0,8. Its level 8 has lvlRestart 8
    (above Word's 0-7), so its four level-8 items are flagged.
  - A fifth list goes 0,3,3,1,3,2,3,0,3. Its level-3 text is "%2.%4".
    - The three level-3 items while level 1 is not started are flagged.
    - Levels 1 and 2 restart level 3.
- n19-shared-abstract-startoverride-level2 (19, 3 flagged). numId 11 is
  plain; numId 12 has startOverride 5 on level 2; level 3 has lvlRestart 0.
  numId 12's restarts of level 2 after its first start are flagged.
- n20-override-start-restart-and-mixing (16 labels, 7 flagged):
  - numId 23: override w:start 4 differs from the abstract's start;
  - numId 24: override lvlRestart 0 differs from the abstract's (none);
  - numId 22: a full level-1 override mixed into one level-1 count with
    numId 21, then used alone in a later count.
- n21-hebrew-ranges (41 labels, 19 flagged). hebrew1 values 1..30, 95..101,
  123, 200 and 401, and hebrew2 123.
- n22-islgl-level4 (16, none flagged).
  - Levels 0-3 are upperRoman, upperLetter (start 2), lowerRoman and
    lowerLetter.
  - Level 4 is upperRoman with isLgl and the text "%1.%2.%3.%4.%5".
  - Level 5 has no isLgl and the text "%5-%6".

Change to a committed expectation: n04-hebrew1-values
-----------------------------------------------------
- The "expect" of the items for 11, 12, 13 and 14 changed from "flag" to
  "label". Their word_label and all other fields are unchanged.
- Reason: the coordinator corrected the contract.
  - A hebrew1 value is "settled" when the normative steps of 17.18.59 give it
    and no example in the standard writes that value, or its run of values,
    differently.
  - The 5th-edition enumeration example reverses only 17, 18, 19 and 21 (ones
    letter read first).
  - Per the independent review, the first edition's example writes 11 as
    yod-alef. The first edition was not checked here.
  - So 11-14 (tens letter, then ones letter) are settled.
- 17-19 and 115 stay flagged. n05 (hebrew2 1..24) already agrees with the
  corrected contract: 1-22 label, 23 and 24 flag.

Change to committed expectations: n16 and n19 (a restart under a start override)
--------------------------------------------------------------------------------
- n16 items 19, 21, 23, 25, 27, 29, 31 and 33 and n19 items 11, 12 and 18
  changed from "label" to "flag". Their word_label and all other fields are
  unchanged: the word_label is the first edition's reading.
- Reason: the maintainer approved flagging where the editions disagree.
  - The first edition (2.9.28) restarts a level at the override value
    whenever it restarts for a paragraph of that w:num.
  - The fifth edition's 17.9.26 says only that the override resets the level;
    with 17.9.10 and 17.9.25 a later restart begins at the level's own start.
  - Both agree on the first start after the w:num's first use, so n16 items
    0-17 and n19 items 7 and 9 keep their labels.
- A restarted level stays disputed, with every item that prints its number,
  until it starts again where the readings agree (n19 item 14, a numId 11
  restart). A conservative reading, awaiting a check in Word.

Points where the specification did not settle the expectation
-------------------------------------------------------------
Start values:
- 17.9.25 says the start value is used "when this level initially starts in a
  document, as well as whenever it is restarted via the properties set in the
  lvlRestart element".
- 17.9.26 (5th edition) says only "This value is used to reset the numbering
  in a given level", with the shared-count example.
- Whether a startOverride also applies at a later restart for paragraphs of
  that w:num is open between the editions: those items are flagged (n16,
  n19; see the change above).
- First use of a w:num restarts the overridden level and every deeper level
  (n19 item 7, a level-3 paragraph: "i)" although level 3 never restarts).
  This is the contract, not a quoted rule.
- Counts belong to the abstractNum. Only the informative 17.9.26 example shows
  this. n19 depends on it: numId 12's first level-2 item is "1.a.5", using
  levels 0 and 1 counted by numId 11.

Formats of referenced levels:
- No clause says which format a referenced level (%k) takes in a w:num with
  level overrides. The model uses that w:num's effective format for level k
  (n17, for example "II.b" for "%1.%2" with upperRoman and lowerLetter
  overrides).

Mixed counts (n20):
- "Every item whose label uses that level" is read as the whole count since
  the last restart. That includes numId 21's "2.1", which comes before the
  first numId 22 item in that count.
- If the tool only flags from the point where the mix begins, item 8
  disagrees.

lvlRestart out of range:
- 17.9.10 says "If the specified level is higher than the current level,
  then this element shall be ignored". n18's lvlRestart 4 on level 3 names
  the level itself (1-based 4 = ilvl 3), not a higher one. Whether that
  clause covers it is not explicit. word_label assumes it is ignored (default
  restart: any higher level). The contract flags these items either way.
- Level 8 with lvlRestart 8 is in range for ECMA (levels 0-7 restart it, the
  same as the default). It is above Word's 0-7 (MS-OI29500 2.1.282 a).
- Both are flagged per the contract.

Levels that have not started:
- No clause names the number Word prints for a level that has not started
  (n18). word_label is null. From memory, Word prints the level's start value;
  this is unverified.

Hebrew (n21):
- The hebrew1 and hebrew2 rules are those of the corrected contract.
- word_label always follows the steps: logical order hundreds, tens, ones; 15
  and 16 are tet-vav and tet-zayin.
- hebrew2 123 is U+200F, five tav, then mem, as the contract states for the
  field-switch example.
- The paragraphs are English, not RTL, because the label string does not
  depend on paragraph direction. That is an assumption.

isLgl (n22):
- MS-OI29500 2.1.278 a says isLgl also turns the level's own number decimal
  (level 4 is upperRoman, printed "1").
- isLgl with a referenced level of format none is not tested:
  - MS-OI29500 2.1.278 b speaks of the isLgl level's own format;
  - the contract's parenthetical can be read as the referenced level;
  - the scorer treats an item whose own format is none as no list item.

Sources
-------
- ECMA-376 Part 1, 5th edition: 17.9.4, 17.9.8, 17.9.10, 17.9.11, 17.9.25,
  17.9.26, 17.18.59.
- MS-OI29500 v20260519: 2.1.278, 2.1.282, 2.1.283, 2.1.292, 2.1.548 y.
- The numbering contract in the task brief, as corrected by the coordinator
  (hebrew ranges; start value wording from 17.9.25).

Changed after the first run of the fixed tool
---------------------------------------------
n20, label #7 (the numId 21 level-1 item, word_label "2.1"): expect changed
from flag to label. The brief's sentence "every item whose label uses that
level is flagged" was read as covering the whole count since the last
restart. The item comes before the first numId 22 paragraph, so its number
does not depend on whether numId 22 shares the count (the only point that is
not settled); the specification settles it. word_label is unchanged.

n04 and n21, the items for 12, 13 and 14 (word_label unchanged): expect
changed from label to flag after review of the contract. The first edition's
example settles 11 only; the fifth edition's example writes the next combined
values (17-19, 21) with the ones letter first, so no example settles the
order of 12-14. Printing a number the standard does not settle is the
failure this contract forbids; a flag is not. 11 stays label.
