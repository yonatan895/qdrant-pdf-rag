README - handwritten .docx hold-out set
========================================

What this is
------------
12 synthetic Word documents (doc01 .. doc12) that imitate messy site operating
procedures, plus one hand-written expectation file per document. All content is
invented (fictional data-centre operations); there are no real companies,
products, people or credentials. The one credentials-like line
(user=upsoper PASSWORD=Example123 in doc03) is a deliberate fake literal.

Layout
------
docNN/                package parts exactly as they sit in the zip
docNN.docx            built by pack.py from docNN/
docNN.expect.json     author's-intent expectations (schema from the brief)
MANIFEST.txt          one line per document: constructs it contains
pack.py               /usr/bin/python3 pack.py [docNN ...]  (stdlib only)
SHA256SUMS            sha256 of every .docx and .expect.json + UTC timestamp

pack.py writes [Content_Types].xml first, then _rels/.rels, then the other
parts sorted; every entry deflated; fixed 1980-01-01 timestamps, so repacking
reproduces the same bytes.

How the XML was written
-----------------------
No document library was used and no reader/converter code was consulted. Every
paragraph, run, table, field, revision and drawing was written out as literal
OOXML. Purely repetitive scaffolding was expanded from hand-written snippets
instead of being retyped: the root-element namespace list, the plain
"<w:r><w:t>" wrapper (xml:space="preserve" is added only where Word adds it),
the inline-picture / text-box / VML-picture skeletons, the complex-field
begin/separate/end runs, base style definitions, and the package boilerplate
(content types, relationships, docProps, settings). doc11 is a byte copy of
doc10 with exactly two binary edits. The PNGs are tiny valid images produced
once with struct+zlib. Revision ids in doc06 and doc12 were renumbered
mechanically so that they are unique.

Conventions used in the expectation files (read before scoring)
----------------------------------------------------------------
* Everything describes the document AFTER accepting all tracked changes.
* Phrases are exact substrings of the logical text: runs joined, w:tab = TAB,
  w:br = newline, field results kept (except the TOC result), field codes
  dropped, deleted / moved-from / hidden text dropped, mc:Choice read and
  mc:Fallback ignored. Phrases never cross a tab, a line break, a footnote
  reference, a w:sym or a result-less field. Phrases DO cross run
  boundaries of every kind, and also w:hyperlink, w:smartTag, inline content
  controls, cached field results and subscript runs (doc01 "operations
  wiki", doc10 "storage forms page", doc08 date and time, doc09 "step 11",
  doc12 step 1.3): strip any link or markup syntax your reader adds before
  comparing. Each phrase occurs once in the main story + text boxes (a title
  may also be repeated in the header).
* Compare case-sensitively, with one exception: the doc10/doc11 warning is
  stored in lower case and printed in capitals through w:caps; compare that
  phrase case-insensitively.
* label = the marker a human sees on paper, without trailing "." ")" ":".
  "1." -> "1", "2)" -> "2", "Step 3:" -> "Step 3", "a)" -> "a", "%1.%2" ->
  "2.1", hebrew1 -> the Hebrew letter. Sub-steps carry their own printed
  marker ("a", not "3.a") except where the list itself prints the full path
  ("2.1"). For typed numbers the label is the source text verbatim, including
  author errors (repeats, gaps). A bulleted item would be "•" (no step in this
  set is a bullet; bullets are only used for preconditions). Automatic labels
  were computed by hand and cross-checked by a private numbering simulation,
  never by Word.
* Procedure "name" is the heading text without automatic or typed heading
  numbers. Names, table cells in header/row_samples, and some decoys are
  shorter than 3 words because the source text is; they are still exact.
* decoys_not_headings: where only a label is bold ("WARNING:"), the phrase
  includes a few following words so that it is unique. Ordinary section
  headings that are not procedures (Overview, Scope, Records ...) are NOT
  listed as decoys; only two heading-styled paragraphs are: "Contents" in
  doc02 (TOC Heading style) and the warning styled Heading 3 in doc12.
* warnings also holds cautions and notes. step_index is the 0-based index in
  the procedure's top-level steps array of the step the remark applies to.
* in_table is true whenever the step physically lives in a table row.
* has_image is true when a picture is in the step's own paragraph (or row).
* tables are in document order, a nested table right after its parent;
  rows = w:tr after accepting changes, cols = w:gridCol count; header is the
  first row's cell texts or null when the first row is not a header.
* images.total counts picture objects in the main story (DrawingML and VML,
  inline and floating; text-box shapes are not pictures).
  with_alt_text = pictures with a non-empty descr/title/alt.
  without_any_text = pictures with no alt text whose own paragraph holds no
  text. A picture with no alt text that shares its paragraph with text would
  be in neither count (none exists here).
* must_not_appear cannot express "the same string twice". Three cases are
  therefore only in notes: text-box text (Choice + Fallback), moved text
  (moveFrom + moveTo) and TOC entries that equal live headings must each come
  out exactly once.
* Hyperlink target URLs that live only in relationship parts are not listed
  in must_not_appear (emitting a link target as metadata is legitimate);
  URLs inside field codes are.

What was verified (mechanically, by the author, not by Word)
-------------------------------------------------------------
Each .docx opens with zipfile (CRC ok, first entry [Content_Types].xml, all
entries deflated); every .xml/.rels part parses with xml.etree; every part has
a content type; every relationship target exists; every r:id / r:embed
resolves; every pStyle / rStyle / tblStyle / basedOn / numId / abstractNumId /
comment id / footnote id resolves; every PNG has a valid signature, chunk
CRCs and pixel-data length; bookmark and move-range pairs match;
revision ids are unique; complex fields are balanced. Every expectation phrase
was checked to be present (and unique) in the accepted text, every
must_not_appear phrase to be absent from it but present somewhere in the
package, every automatic step label against a numbering simulation, every
typed label against the paragraph or row text, table shapes, header cells,
row samples, image counts, in_table / has_image flags and step order. The
checker is deliberately not shipped in this directory so that the hold-out
contains no reader-like code.

Where I am NOT sure this is faithful to Microsoft Word (I cannot open Word)
----------------------------------------------------------------------------
 1. Nothing here was ever opened in Word. Word may repair, complain about or
    silently reinterpret any of these files. Child-element order was checked by
    hand against my memory of the schema (pPr, rPr, tblPr, tcPr, sectPr,
    settings, lvl, style, sdtPr, wp:anchor), not against the XSD.
 2. Parts Word always writes but that are missing: word/theme/theme1.xml,
    word/fontTable.xml, word/webSettings.xml, the glossary document that the
    content-control placeholders point at (doc02, doc08), and for comments
    commentsExtended.xml / commentsIds.xml / people.xml. docDefaults name
    fonts directly instead of theme fonts; latentStyles is cut to six
    exceptions while still declaring w:count="376".
 3. Word writes each part on one line and puts w14:paraId / w14:textId on
    every paragraph; these files have line breaks between block elements and
    no paraId. rsid values are invented, sparse, and only the main ones are
    listed in settings.xml. docProps/app.xml statistics are invented.
 4. Localized style ids are from memory: German (berschrift1, berschrift2,
    Listenabsatz, Tabellenraster, Standard, Absatz-Standardschriftart,
    NormaleTabelle, KeineListe) and Hebrew ("a", "1", "2", "a0".."a7").
 5. Numbering. Labels assume: (a) two w:num that share an abstractNum keep one
    running counter unless a w:startOverride is present (doc02, doc10/11 use
    startOverride to restart, so the expected labels do not depend on it, but
    the mechanism is from memory); (b) style-linked numbering works with numPr
    in the style plus w:pStyle in the level (doc02 Proc Step, doc10 headings;
    the Heading 1 style has numPr without w:ilvl); (c) a paragraph with
    numId 0 shows no number (doc12); (d) w:start=9 on the level starts the
    list at 9 (doc09); (e) hebrew1 prints alef, bet, gimel, dalet followed by
    the "." of lvlText (doc07). nsid/tmpl/tplc values are invented.
 6. Pending tracked changes and numbering: Word in All Markup view still
    numbers deleted and moved-from paragraphs, so the page shows other numbers
    than the accepted state in doc06 and doc12. For the tracked paragraph-mark
    deletion in doc12 I am not sure whose paragraph properties survive after
    accepting (both paragraphs have the same style and list, so the expected
    labels do not depend on it).
 7. Tracked-change markup details: placement and naming of
    moveFromRangeStart/End and moveToRangeStart/End, w:moveFrom / w:moveTo on
    the paragraph mark, w:rsidDel values, deleted / inserted table rows
    (w:trPr/w:del, w:trPr/w:ins) together with deleted cell content, the
    comment anchored around a w:del, and whether revision ids and bookmark ids
    share one id space (here bookmarks count from 0, revisions from 100/200).
 8. Fields: the TOC block (sdt docPartObj wrapper, the \t "Proc Title,2,..."
    switch, hyperlink + PAGEREF per entry, the lone end run in a last
    paragraph, TOC Heading with outlineLvl 9); LISTNUM stored with no
    separate/result (so its number is not in the file); SEQ with \r 14; the
    REF \r cached result written as "11" without a full stop; SAVEDATE,
    FILENAME and NUMPAGES as w:fldSimple; HYPERLINK as a complex field.
 9. Drawings: the wps text box + v:textbox fallback skeleton (attribute sets,
    wp14 ids, shapetype 202, the w14:anchorId on v:shapetype), a text box
    anchored in an empty Heading 2 paragraph, the wp:anchor picture, the
    a14:useLocalDpi extension, the VML picture (shapetype 75 with a shortened
    formula list, a second v:shape reusing the type, o:title holding a file
    stem), arbitrary extents for 16x8-pixel PNGs.
10. Content controls (doc08): w14:checkbox markup, date and drop-down
    properties, and a still-empty text control stored with w:showingPlcHdr and
    a PlaceholderText run. w:smartTag is Word 2003-2007 era markup that modern
    Word drops on save; it stands for a legacy document.
11. Bidi (doc07, doc08): where Word really splits runs between Hebrew, Latin
    and digits; whether every Hebrew run gets rFonts hint="cs"; my use of the
    w:cs toggle on two runs; w:bidi + w:rtlGutter on the section; bidiVisual;
    typed "1. " as an LTR run at the start of an RTL paragraph. The Hebrew
    prose was written by a non-native author; it is meant to be correct, plain
    operational Hebrew but has not been proof-read.
12. Small things: empty <dc:title></dc:title> for a blank title; the
    attachedTemplate relationship written as file:///S:\Templates\... in
    settings.xml.rels; w:sym Wingdings F0FC as the check mark; w:noBreakHyphen
    as its own run; subscript digits as separate runs; w:caps with lower-case
    source text; footnote separators with ids -1 and 0; the same paragraph
    holding text, a w:br and an inline picture.
13. Zip container: Word's own entry order after [Content_Types].xml, its
    version-needed / flag bits and its compression level are not reproduced.
