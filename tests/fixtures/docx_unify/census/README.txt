README - census fixtures for the .docx reading tool
=====================================================

What this is
------------
20 small hand-written WordprocessingML packages (one construct family each)
plus one expectation file per package. They test the reading tool's output
contract (lines in reading order, carried header/footer phrases, image markers,
flags) and its text-element census. All text is invented (fictional data-centre
operations, English and some Hebrew). There are no real companies, products,
people or credentials.

Layout
------
cNN-<name>/            package parts exactly as they sit in the zip
cNN-<name>.expect.json expectations (schema from the task brief)
README.txt             this file

No .docx files are stored here. Zip a directory with [Content_Types].xml first,
then _rels/.rels, then the other parts (the handwritten/pack.py rules), or let
the test zip it.

How the files were written
--------------------------
- The XML was written as literal strings by a small stdlib Python script. The
  script is kept outside the repository, in the session scratchpad, as
  docx1fix-census-gen.py.
- Namespace lists, content types, relationship types and the footnote, comment
  and settings boilerplate were copied from tests/fixtures/docx_unify/handwritten/
  (doc05, doc06, doc08, doc11, doc12).
- No reader or converter code was opened or run. The expectations come only from
  the spec texts listed below, the review comment, and the output contract.
- The only binary part is c05's word/media/image1.png, a 1x1 PNG built with
  struct and zlib.

Checks the script ran on every package (mechanically, not by Word)
------------------------------------------------------------------
- Every .xml, .rels and .htm part parses (xml.dom.minidom).
- Every part has a content type (an Override, or a Default by extension), and
  every Override names an existing part.
- The main part is /word/document.xml with ...document.main+xml.
- Every internal relationship target exists, and every non-empty attribute in
  the r: namespace resolves in that part's .rels.
- Every pStyle, rStyle, tblStyle and basedOn value names a style in styles.xml.
- The hand-written census numbers in each expect.json equal an independent count
  made with the definition in the brief:
  - elements whose own .text is not whitespace-only, minus wp:posOffset,
    wp:align, wp14:pctWidth, wp14:pctHeight, c:f and c:formatCode;
  - plus 1 per w:altChunk;
  - plus 1 per v:textpath whose string attribute is not blank;
  - over every part except [Content_Types].xml, *.rels, docProps/* and
    customXml/*.
  - The packages have no docProps and no customXml/ parts.
- Every carried phrase occurs exactly once in the concatenated w:t text of a
  single w:p, ignoring w:t inside mc:Fallback.
- Every carried phrase has no leading, trailing or double spaces.
- Every must_not_appear phrase is present somewhere in the package (as element
  text or an attribute value) and is not a substring of any carried phrase.
- Paragraphs that hold both a carried phrase and a must_not_appear phrase were
  reviewed by hand. They are the four intended mixes: c08 hidden runs (3) and
  the c11 placeholder.
- Mandated copies are present exactly twice in the package:
  - c04: both text-box texts (mc:Choice plus the VML mc:Fallback);
  - c05: the callout text (Choice plus Fallback);
  - c06: the three node texts (data part plus diagram drawing part).
- must_not_appear cannot express "exactly once", so the test has to assert that
  these phrases come out once.
- The word "password" and similar words do not occur.

Census per case (word/document.xml unless stated)
-------------------------------------------------
- c01 10; c02 8; c03 12; c04 7 (2 of them Fallback copies); c05 5 (1 Fallback copy).
- c06: document 3, diagrams/data1.xml 3, diagrams/drawing1.xml 3. layout1,
  quickStyle1 and colors1 hold no text elements (as real ones normally don't), so
  they are 0 and not listed.
- c07: 3 (2 w:t + 1 altChunk). See the afchunk.htm note below.
- c08 14; c09 5 (4 w:t + 1 instrText); c10 8 (2 of them Fallback); c11 8 (1 placeholder).
- c12 14.
- c13: document 9, footnotes 2 (one unreferenced), endnotes 1, comments 1,
  header1 4 (2 w:t + instrText " PAGE " + cached result "2"), footer1 2.
- c14 8 (2 w:t + 1 m:t inline + 3 m:t display, with 2 more w:t).
- c15: document 3, charts/chart1.xml 3 (title a:t, category c:v, value c:v "23";
  c:f and c:formatCode excluded).
- c16 5 (fx:note included); c17 6.
- c18: document 2, glossary/document.xml 2.
- c19 4 (3 w:t + 1 v:textpath with string; the shapetype's v:textpath has no string).
- c20: document 2, word/fieldnotes.xml 2.

Expectation conventions
-----------------------
- Phrases follow the brief: exact, case-sensitive, inside one paragraph or one
  table cell, and never across a tab, line break, note mark or label.
- Phrases do cross run, inline content-control, run-level customXml and
  run-level mc:AlternateContent boundaries. Examples: c03 "Run level custom
  element holds rack C12 in the middle.", c10 "Run level choice: cold aisle
  reading ends the line.", c11 "Rack under inspection: rack B7 north".
- labels is [] everywhere: no case uses numbering.
- needs_person is true exactly when flags is non-empty.
- must_not_appear reflects the maintainer's decisions in the brief, not
  necessarily what Word displays. In c06, c07, c14, c15, c18 and c19 Word would
  show the text on the page, but the decision is "counted (and flagged where
  listed), not carried".

Sources used (quotes in each expect.json "spec")
------------------------------------------------
- ECMA-376 Part 1, 5th edition (2016). It prints Strict (purl.oclc.org) URIs.
  The fixtures use the Transitional URIs, taken from ECMA-376 Part 4, 5th
  edition, clauses 9.2 and 12.2.
- ECMA-376 Part 3, 5th edition (2015): Markup Compatibility.
- ECMA-376 Part 4, 5th edition (2016): VML.
- [MS-OI29500] v20260519 (PDF).
- [MS-DOCX] repeatingSectionItem (web page).
- [MS-ODRAWXML] "Diagram Layout" (the diagram drawing part; web page).
- The spec PDFs were downloaded to the session scratchpad and converted to text
  there; clause numbers and quotes come from those texts.

Where I am unsure (none of this was opened in Word)
----------------------------------------------------
c01:
- MS-DOCX says a repeatingSectionItem sdt "MUST be contained within a
  repeatingSection" sdt and may be row-level. So I used two row-level sdt
  layers (section, then item) around each w:tr.
- 17.5.2.30 says a row-level sdt is "around a single table row". Here the outer
  repeating-section sdt wraps two item sdts, and so two rows. The schema's row
  content model allows several, but the prose does not.
- I do not know whether Word also writes w15:dataBinding or other properties
  here.

c03, c11 (custom XML):
- Following MS-OI29500 2.1.188-2.1.191, the customXml uri is declared by
  w:attachedSchema in settings.xml. No schemaLibrary entry was added.
- Current Word builds remove customXml markup when they open a file, but keep
  its content. So the text is shown either way. This is from memory, not a
  quoted source.

c04, c05: the reading order of a group's boxes is XML order (per the brief).
  The VML fallback group skeleton (v:group coordsize, shapetype 202 / 75 / 61
  with simplified paths and no v:formulas) is hand-made. It is not Word's
  output.

c05: the brief does not say whether the image marker sits inside the anchor
  paragraph's line or on its own line. Only image_markers = 1 and the phrase
  order are asserted. The VML fallback also holds v:imagedata, so a reader that
  counts Fallback pictures would report 2.

c06:
- ECMA-376-1 21.4.3.8 says of dgm:t: "There should be a signle paragraph and no
  text runs. Any runs in the first paragraph and paragraphs in addition to the
  first are ignored." Word nevertheless stores node text as a:r runs in dgm:pt.
  I followed Word. Read literally, the spec would make the data-part text
  ignored.
- The data model is minimal: a doc point, 3 nodes, and their parTrans/sibTrans
  points and connections. It has no presentation points, no sampData and no
  theme part. Word may rebuild such a diagram, or refuse to.
- The drawing part's relationship comes from document.xml.rels, and
  dsp:dataModelExt relId names it. That is my understanding of Word's layout.

c07 (afchunk.htm):
- Its content type is text/html and its extension is .htm, so I treated it as
  NOT an "XML part" and it is not in the census.
- If the tool counts it as XML (it is well-formed XHTML), word/afchunk.htm adds
  2: the two <p> elements. html and body have no non-blank own text.
- There is no DOCTYPE.
- ECMA says imported content "should appear" in the document; the expectation
  follows the maintainer decision (imported_chunks, not carried).

c08:
- ECMA 17.7.3 combines the toggle across levels by XOR. MS-OI29500 2.1.258 and
  2.1.246(b) say Word instead resets the value at the paragraph-style and
  table-style levels.
- Every case here gives the same result under both rules:
  - The toggle paragraph (paragraph style plus character style, both vanish)
    has no table style. XOR gives visible. Word gives: reset to true, then the
    character style toggles to false, so visible.
  - The table case has no paragraph or character style vanish.
- I found no MS-OI29500 toggle note for character styles (2.1.260 covers only
  rPr children).
- vanish is not in docDefaults, and no style in the basedOn chain sets
  w:val="0".
- In the toggle paragraph, the plain run is hidden by the paragraph style alone,
  so it is in must_not_appear.
- The hidden paragraph's mark is also hidden (it inherits the style), so Word
  would join it visually to the next paragraph. That does not change any
  phrase.
- The toggle paragraph sets w:vanish w:val="0" on its paragraph mark, to keep
  its boundary.
- Whether hidden text is displayed also depends on an application setting
  (17.3.2.41 note). The expectation is the normal display.

c09:
- This is the one case where the expectation may disagree with the maintainer's
  list. The brief files "a complex field begin with no separate/end" under
  COUNTED AND FLAGGED. Elsewhere (c06, c07, c14, c15, c19) I read that as "not
  carried".
- Here the two following paragraphs are expected CARRIED, because they are not
  the field's own text and the spec says so. The alternative reading moves
  "First paragraph after the open field names the north chiller." and "Second
  paragraph after the open field names the south chiller." from
  carried_in_order to must_not_appear.
- 17.16.23 (instrText) says field codes outside a complex field "should be
  treated as regular text". That pulls against the 17.16.18 parenthetical ("the
  contents of all field code run content shall not be displayed"). I followed
  17.16.18, the more specific clause, so DOCPROPERTY is in must_not_appear.
- The spec settles this case (17.16.18). An unclosed field generates no field,
  its field code is not displayed, and later runs show as literal text. So the
  two following paragraphs are CARRIED, and DOCPROPERTY / CoolingStatus must
  not appear.
- The flag unterminated_field_text is the maintainer's decision. Which text
  element it is counted against (I assume the instrText) is up to the tool.

c10: assumes the reader's "application configuration" understands w14, so
  mc:Choice is selected, as the brief says ("mc:Choice read").

c12:
- The wps boxes are plain w:drawing with no mc:AlternateContent wrapper, so
  each text exists once. Word always wraps wps in AlternateContent.
- An inline (wp:inline) wps text box is unusual in Word.
- The nested text box is NON-CONFORMANT. ECMA-376-1 20.4.2.38 bars "Additional
  txbxContent elements (as part of nested DrawingML objects)", and MS-OI29500
  2.1.1779 says "Word does not allow textbox content inside ... other
  textboxes".
- The task required the nested box in c12. Its texts are expected CARRIED, by
  the never-lose-text contract and not by Word: outer box text, then inner box
  text, because the inner box is anchored in the outer box's paragraph. If the
  maintainer prefers another treatment, only "Inner box: never open during a
  mount" changes.

c13:
- The PAGE field is alone in its own tab field: running head
  "Hall C cooling notes<TAB>Night shift binder<TAB>{PAGE}".
- The cached result "2" is counted but not listed in must_not_appear, because
  a bare digit is too generic.
- Body phrases are split at the footnote mark, the endnote mark and the comment
  reference mark. The brief does not say what a comment mark does to a line,
  so "Report faults on the alarm board" and "within ten minutes." are separate
  phrases.
- "PAGE" is listed in must_not_appear. It must not appear in any carried line,
  including header lines.
- The spec does not say whether an unreferenced footnote is shown; the decision
  says it is not carried.
- Word prints endnotes at the end of the document. The brief places the endnote
  body after the paragraph that refers to it, and the expectation follows the
  brief.

c14: m:t strings are in must_not_appear per the decision (math_text, not
  carried). If the tool later renders linear math, this expectation changes.

c15: the chart has no embedded workbook (c:externalData is omitted). Word would
  show the cached values, or might complain. The value c:v "23" is counted but
  not listed.

c16: under MCE (Part 3 9.2), a non-understood element of an ignorable namespace
  is ignored, so Word would not show "Rack seal number checked twice". The
  expectation (counted, flagged unknown_element_text, not carried) agrees.

c17:
- 17.13.5.15 says a deleted paragraph mark combines the paragraph "with the
  following paragraph". Neither the last paragraph of a cell nor the last body
  paragraph has a following paragraph inside its container: not defined.
- The text itself is not deleted ("those contents shall not automatically be
  marked as deleted"), so every phrase is carried. Only presence and order are
  asserted, not where the line breaks fall.
- From memory, Word's UI does not let a user delete those final marks.

c18: the glossary has no relationships part of its own and no styles; the
  body does not use its entries.

Extra cases beyond the requested list (they cover two closed flags that no
listed case reached):
- c19: VML WordArt (v:textpath string), flagged wordart_text.
- c20: an XML part that no relationship targets but that holds text, flagged
  unknown_part_text. OPC/ECMA do not say how a consumer treats such a part.

General:
- No docProps, theme, fontTable or webSettings parts.
- Paragraphs carry no w14:paraId or rsid attributes.
- Element child order was checked by hand against the schema order I know. It
  was not validated against the XSD.
- The Hebrew phrases were written by a non-native author and have not been
  proof-read.
- The census definition counts element.text only, so the newlines between block
  elements (whitespace-only text of w:body, w:tbl, w:tr and w:sdtContent) are
  never counted.

Second set (field kinds, overrides at every level)
==================================================

What this is
------------
Ten more packages, c21 .. c30, for fields and for the value units held in
form-field and content-control properties. Same layout and JSON schema as
c01 .. c20, plus one new key, "census_values": {part: count} of value units
({} when there are none).

How the files were written
--------------------------
- Written blind from ECMA-376 Part 1 (17.16 fields, 17.5.2 content controls),
  ECMA-376 Part 4 (14.10.5 and 14.10.6 fldData) and the field contract in the
  task brief. No reader code, tests, prototypes or tool output were opened or
  run.
- Every part is a literal XML string written by a stdlib-only script kept
  outside the repository, in the session scratchpad: docx1fix2-gen-fields.py.
  It reads the namespace header of c09's document.xml, c13's header1.xml and
  c09's styles.xml and settings.xml. Heading 1, Header, TOC 1, TOC 2,
  Hyperlink and Placeholder Text styles were added, copied from
  ../handwritten/doc02, doc08 and doc10.
- Each paragraph's expected line was written by hand from the contract (the
  "lines" list in the script). Each carried phrase is a substring of exactly
  one such line, and the phrases are in line order.

Census definitions used
-----------------------
- Text units ("census"): as before, but w:fldData is now excluded too.
- Value units ("census_values"), counted per part:
  - a w:fldSimple whose w:instr is not blank;
  - a w:textInput/w:default whose w:val is not blank;
  - each w:ddList/w:listEntry whose w:val is not blank;
  - each w:ffData/w:checkBox;
  - each w:listItem under w:sdtPr/w:dropDownList or w:sdtPr/w:comboBox whose
    w:displayText or w:value is not blank;
  - a w:sdtPr/w:date whose w:fullDate is not blank;
  - a w14:checkbox under w:sdtPr.
- Both numbers were written by hand per paragraph in the script. The script
  stops if an independent element walk does not give the same numbers.
- The same walk over c01 .. c20 and n01 .. n14 finds 0 value units in every
  package, and text-unit counts equal to their committed "census". Those
  files have no "census_values" key; {} is the correct value for each.

Mechanical checks (run by the script on every package)
------------------------------------------------------
- Every part parses (xml.dom.minidom).
- Every part has a content type, and every Override names an existing part.
- Every relationship target exists, and every r:id in document.xml resolves.
- Every pStyle, rStyle and basedOn value names a style in styles.xml.
- Census and census_values: the hand numbers equal the element walk.
- Every must_not_appear phrase occurs exactly once among the package's element
  texts and attribute values. It is not inside any expected line, and not
  inside the document id "SITE-" + the upper-cased case name.
- No listed phrase is a substring of another, and no phrase repeats.
- No credential-like word and no issue-style number appears in any part.

Census and value units per case (word/document.xml unless stated)
------------------------------------------------------------------
- c21: 35 / 1. c22: 16 / 0. c23: 11 / 2. c24: 22 / 1. c25: 24 / 15.
- c26: 13 / 8. c27: 27 / 2. c28: 21 / 2.
- c29: document 23 / 1, header1.xml 3 / 0. c30: 12 / 9.

Cases
-----
- c21-result-fields-positions (flags none): fields whose cached result is
  shown, in every position:
  - own paragraph (DOCPROPERTY);
  - start of a Heading 1 (DOCVARIABLE);
  - mid-paragraph (REF);
  - a MERGEFIELD nested in an IF instruction;
  - an INCLUDETEXT result that spans two paragraphs and holds a nested
    DOCPROPERTY;
  - a w:fldSimple DOCPROPERTY, an "= 7 + 5" formula, and HYPERLINK.
- c22-toc-cached-result (flags none):
  - words precede the TOC begin in its first (TOC 1) paragraph;
  - the cached result has three entries with nested PAGEREF fields and one
    nested MACROBUTTON;
  - the end mark starts a Heading 1 paragraph that has its own words.
- c23-instruction-shown-carried (flags none): MACROBUTTON and GOTOBUTTON
  carried as field-argument-2:
  - complex, with the instruction split over two instrText runs and extra
    spaces;
  - complex, in its own paragraph;
  - complex, at the start of a heading;
  - w:fldSimple, mid-paragraph and in its own paragraph.
- c24-instruction-shown-flagged (field_shown_not_carried): MACROBUTTON or
  GOTOBUTTON with:
  - a double quote (complex and w:fldSimple);
  - a backslash switch;
  - a nested DOCPROPERTY in the instruction;
  - a non-empty result;
  - an instruction that spans two paragraphs.
- c25-form-fields-carried (flags none):
  - FORMTEXT with a result and a default;
  - w:fldSimple FORMTEXT;
  - FORMDROPDOWN selected by w:result 2, by w:default 1 only, and by neither
    (entry 0);
  - FORMCHECKBOX checked by an empty w:checked; checked by w:default 1 only;
    not checked by w:checked w:val="0" over w:default 1; not checked with
    neither element.
- c26-form-fields-flagged (field_shown_not_carried):
  - FORMDROPDOWN with w:result 5 of 3 entries;
  - FORMDROPDOWN with w:default 7 of 2 entries;
  - FORMDROPDOWN with result text;
  - FORMCHECKBOX with result text.
- c27-not-shown-fields (flags none): XE, TC, ASK with a result, PRIVATE with
  w:fldData (complex and w:fldSimple), SET with a nested REF in its result, SET
  with a nested DOCPROPERTY in its instruction, and a w:fldSimple XE.
- c28-computed-fields (field_shown_not_carried):
  - LISTNUM with cached result "1)";
  - AUTONUM with no result;
  - w:fldSimple SYMBOL with a cached result;
  - EQ with a nested SEQ in its instruction;
  - a SYMBOL nested in a HYPERLINK result;
  - w:fldSimple AUTONUMLGL.
- c29-unknown-and-unterminated (unknown_field_text, unterminated_field_text):
  - unknown kinds: complex; empty instruction with a result; w:fldSimple;
    nested in a DOCPROPERTY result; and an unknown field with a nested
    DOCPROPERTY in its instruction;
  - the header story ends inside a DOCVARIABLE field that has a separator and
    a result but no end.
- c30-content-control-values (flags none): inline content controls:
  - a drop-down list;
  - a combo box with typed text that matches no item;
  - a date picker with w:fullDate;
  - a w14 check box showing U+2612;
  - a drop-down list showing its placeholder.

Points where the specification did not settle the expectation
-------------------------------------------------------------
Contract over spec. Where the two differ, the expectation follows the
contract:
- FORMDROPDOWN index out of range (c26):
  - 17.16.28 and 17.16.11 say the bad index "can be ignored" and the default
    or entry 0 is shown. Word would show "Filters in stock" and "Bay clear".
  - The contract flags all entries instead.
- FORMCHECKBOX: Word draws a box. The contract text "[check box: checked]" or
  "[check box: not checked]" is not Word's output.
- MACROBUTTON and GOTOBUTTON:
  - 17.16.5.34 and 17.16.5.23 give a two-argument grammar. The contract
    carries everything after the first argument, whitespace collapsed
    (c23 "Begin the west pump check").
  - Quote, backslash, nested-field, result and two-paragraph instruction
    cases are flagged by the contract, not by the spec. The spec's own example
    'GOTOBUTTON "f 2" Footnote' would be flagged.
- A GOTOBUTTON's first argument equals a bookmark name in c23, so those names
  occur twice in the package and are not listed in must_not_appear.

Unusual markup (not what Word writes):
- A FORMDROPDOWN or FORMCHECKBOX with result text (c26). The 17.16.28 example
  has no separator.
- An instruction that spans two paragraphs (c24).
- A MACROBUTTON inside a TOC result (c22).
- A w:fldSimple FORMTEXT with no w:ffData (c25).

TOC (c22):
- The cached entries do not match the headings ("stale" TOC). This keeps
  every phrase unique.
- Word normally puts the end mark in a paragraph of its own and no words
  before the begin. The layout follows the brief.

Text that is not shown:
- IF (c21): the comparison branches are in the instruction, so "use the north
  door" occurs twice in the package (instruction and result). Only the line is
  listed as carried. The losing branch and the nested MERGEFIELD result are in
  must_not_appear.
- Not-shown fields (c27): 17.16.5 says "Field Value: None" for XE, TC, ASK and
  SET. Their results here (ASK, SET) are invented cached text, counted as
  hidden_field_result.

w:fldData (c27):
- It exists only in the Transitional schema: Part 4 14.10.5 and 14.10.6, and
  the Part 4 CT_FldChar and CT_SimpleField. Part 1 (Strict) lists it as
  removed.
- It sits on PRIVATE fields, as in the Part 4 examples.
- It is excluded from the census, so the census does not change if a tool
  ignores it. One base64 string is listed in must_not_appear.

Computed fields (c28):
- The SYMBOL cached results (U+00D8, U+2713) are invented. They are not the
  glyphs that Wingdings 216 or Webdings 252 give.
- AUTONUM and AUTONUMLGL have no result, so their paragraphs start with a
  space run. The phrases avoid that space.

Fields with no defined kind or no end (c29):
- The empty instruction is an "unknown" kind (contract).
- The unterminated field has a separator. 17.16.18 says its result text is
  "displayed as literal text", so the header line carries it.
- It is the last thing in its story, so no later field can be read as nested
  in it.

Content controls (c30):
- The w14:checkbox content (U+2612) is ordinary content and carried.
- The placeholder drop-down list still counts its two list items as value
  units (contract). Its placeholder text is not carried (as c11).

Readings chosen where the contract is silent:
- c26: when a FORMDROPDOWN or FORMCHECKBOX has stale result text, only that
  text is flagged. The shown entry ("Roof access closed") and the check-box
  text are still carried in place of the field.
- HYPERLINK targets (c21 ValveAnnexF, c28 DashboardAnchor) are not listed in
  must_not_appear. A markdown writer may legitimately emit a link target, and
  the contract does not say whether it may.

Whitespace:
- Where a flagged field is dropped between two runs that both have spaces
  (c24, c26), the line has a double space. The phrases are split around the
  field, so whitespace handling does not matter.

Positions:
- The formula is written "= 7 + 5", with a space, so its first word is "=".
- Nested-in-result positions take the inner field's class (c21, c28, c29),
  except inside the TOC result (c22) and a not-shown result (c27).

Sources
-------
- ECMA-376 Part 1, 5th edition (2016): 17.5.2.5, 17.5.2.7, 17.5.2.15,
  17.5.2.21, 17.5.2.39, 17.10.4, 17.16.5 (ASK, DOCVARIABLE, GOTOBUTTON, IF,
  INCLUDETEXT, LISTNUM, MACROBUTTON, PAGEREF, PRIVATE, REF, SET, SYMBOL, TC,
  TOC, XE), 17.16.7-17.16.12, 17.16.17-17.16.19, 17.16.23, 17.16.25, 17.16.28.
- ECMA-376 Part 4, 5th edition (2016): 14.10.5 and 14.10.6 fldData, and the
  Transitional schema.
- The field contract in the task brief, including the coordinator's
  correction to the check-box text.
