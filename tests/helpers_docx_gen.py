"""Synthetic .docx documents for the docx_unify tests (standard library only; original invented
content). 8 style families x 6 variants, each with a model-level oracle (the expect dict): a
family is consistent within itself and differs from the others in how headings, steps,
warnings and the title are made. Also a small package builder for one-rule cases."""

from __future__ import annotations

import base64
import json
import random
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as esc

NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
      'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
      'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
      'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
      'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
      'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
      'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
      'xmlns:v="urn:schemas-microsoft-com:vml"')
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
CORE_REL = "http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"

SYSTEMS = ["Halden batch scheduler", "Corvin tape pool", "Merrow print spooler", "Tessel message broker",
           "Ardent backup catalog", "Lowen job queue", "Pallas report server", "Quill archive volume",
           "Sable transfer gateway", "Brant monitoring agent", "Orrin license server", "Vesper log collector"]
ACTIONS = ["Restart", "Fail over", "Rotate", "Drain", "Restore", "Patch", "Verify", "Rebuild", "Suspend",
           "Resume", "Archive", "Reset", "Extend", "Migrate"]
HE_ACTIONS = ["הפעלה מחדש של", "העברה לאתר הגיבוי של", "החלפה של", "ריקון של", "שחזור של", "עדכון של",
              "בדיקה של", "בנייה מחדש של", "השהיה של", "חידוש פעולה של", "גניזה של", "איפוס של", "הרחבה של",
              "הסבה של"]
HE_OBJ = ["מתזמן האצוות", "מאגר הקלטות", "מנהל ההדפסות", "מתווך ההודעות", "קטלוג הגיבויים", "תור העבודות",
          "שרת הדוחות", "כרך הארכיון", "שער ההעברות", "סוכן הניטור", "שרת הרישוי", "אוסף היומנים"]
ROLES = ["shift lead", "storage manager", "security officer", "change board", "duty manager", "network supervisor"]
GENERIC = ["Confirm that the job queue is empty", "Notify the operations desk by phone",
           "Record the time in the shift log", "Wait five minutes before you continue",
           "Check that no alert is open on the main board"]
HE_GENERIC = ["ודא שתור העבודות ריק לפני שממשיכים", "הודע למוקד התפעול בטלפון", "רשום את השעה ביומן המשמרת",
              "המתן חמש דקות ואז בדוק את מצב המערכת", "בדוק שאין התראה פתוחה בלוח הראשי"]
HE_LETTERS = "א ב ג ד ה ו ז ח ט י יא יב יג יד טו טז יז יח יט כ כא כב כג כד כה כו כז כח כט ל"
HE_NUM = dict(enumerate(HE_LETTERS.split(), 1))
HE_ROLES = ["ראש המשמרת", "מנהל האחסון", "קצין האבטחה", "ועדת השינויים"]

FAMILIES: dict[str, dict[str, Any]] = {
    "F1styled": {"heading": "builtin", "steps": "numpr", "warn": "bold_label", "title": "prop", "sections": True},
    "F2custom": {"heading": "custom", "steps": "stylenum", "warn": "plain", "title": "prop", "sections": True},
    "F3local": {"heading": "localized", "steps": "numpr", "warn": "box", "title": "header", "sections": False},
    "F4bold": {"heading": "bold", "steps": "typed_dot", "warn": "bold_label", "title": "first_bold", "sections": False},
    "F5caps": {"heading": "size", "steps": "typed_step", "warn": "box", "title": "stale_prop", "sections": True},
    "F6table": {"heading": "bold", "steps": "table", "warn": "plain", "title": "textbox", "sections": False},
    "F7hebrew": {"heading": "builtin", "steps": "numpr", "warn": "bold_label", "title": "prop", "sections": False,
                 "he": True},
    "F8hebbold": {"heading": "bold", "steps": "typed_dot", "warn": "plain", "title": "header", "sections": False,
                  "he": True},
}


def make_proc(k: int, he: bool, nsteps: int | None, rng: random.Random) -> dict[str, Any]:
    """One invented procedure as a model: the oracle is this dict."""
    word = SYSTEMS[k % len(SYSTEMS)].split()[0]
    code = 100 + 7 * k
    n = nsteps or rng.randint(5, 8)
    up = word.upper()
    if he:
        name = f"{HE_ACTIONS[(k // 12) % len(HE_ACTIONS)]} {HE_OBJ[k % 12]} {word}"
        spec = [f"פתח את מסוף הבקרה של {word} ובחר בלוח P{code}",
                f"הרץ את הפקודה HX{code} STOP {up} ובדוק שהתקבל קוד 0",
                f"העבר את {word} למצב תחזוקה בעזרת המתג M{code}",
                f"הרץ את הפקודה HX{code} START {up} והמתן להודעה {up}{code}I",
                f"אם מתקבלת שגיאה {up}{code}E עבור לשלב האחרון ודווח",
                f"בדוק בדוח R{code} שכל הרכיבים של {word} פעילים"]
        gen, pre = HE_GENERIC, [f"המערכת {word} חייבת להיות במצב המתנה", f"קיים כרטיס שינוי פתוח מסוג C{code}"]
        warn = f"אזהרה: אין לבצע נוהל זה בזמן חלון האצווה הלילי של {word}"
        swarn = f"זהירות: השלב הבא מנתק משתמשים מ-{word} ויש להודיע להם מראש"
        approver = f"{HE_ROLES[k % len(HE_ROLES)]} מאשר את הנוהל של {word} לפני הביצוע"
        verify = f"הנוהל הושלם כאשר לוח P{code} מציג מצב ירוק"
        subs, pre_label = [f"סמן את התיבה A{code}", f"סמן את התיבה B{code}"], "לפני שמתחילים"
        pad = " ויש לתעד כל חריגה ביומן המשמרת בהתאם להנחיות התפעול הכלליות של האתר"
    else:
        name = f"{ACTIONS[(k // 12) % len(ACTIONS)]} the {SYSTEMS[k % len(SYSTEMS)]}"
        spec = [f"Open the {word} console and select panel P{code}",
                f"Run the command HX{code} STOP {up} and check for return code 0",
                f"Set {word} to maintenance mode with switch M{code}",
                f"Run the command HX{code} START {up} and wait for message {up}{code}I",
                f"If error {up}{code}E appears go to the last step and report it",
                f"Check in report R{code} that every {word} component is active"]
        gen, pre = GENERIC, [f"The {word} system must be in standby state", f"A change ticket of class C{code} is open"]
        warn = f"WARNING: Do not run this procedure during the nightly batch window of {word}"
        swarn = f"CAUTION: The next step disconnects users from {word} so tell them first"
        approver = f"The {ROLES[k % len(ROLES)]} approves the {word} procedure before it starts"
        verify = f"The procedure is complete when panel P{code} shows green status"
        subs, pre_label = [f"Tick box A{code}", f"Tick box B{code}"], "Before you start"
        pad = " and record every deviation in the shift log as the general site operating instructions require"
    texts, gi = [], k
    for i in range(n):
        if i % 2 == 0 and i // 2 < len(spec):
            texts.append(spec[i // 2])
        elif nsteps and i >= 10:
            texts.append((f"בדוק את המונה K{code}-{i} בלוח של {word}" if he else
                          f"Check counter K{code}-{i} on the {word} panel") + pad)
        else:
            texts.append(gen[gi % len(gen)])
            gi += 1
    steps = [{"text": t, "image_only": False, "has_image": False, "substeps": []} for t in texts]
    steps[1]["substeps"] = [{"text": s} for s in subs]
    return {"name": name, "pre_label": pre_label, "preconditions": pre, "approver": approver, "verify": verify,
            "warnings": [{"text": warn, "scope": "procedure", "step_index": None},
                         {"text": swarn, "scope": "step", "step_index": min(3, n - 1)}],
            "steps": steps, "code": code, "word": word}


class Doc:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.body: list[str] = []
        self.nums: list[tuple[int, int, bool]] = []
        self.rels: list[tuple[str, str, str]] = []
        self.media = 0
        self.rtl = bool(spec.get("he"))
        self.comments: list[str] = []
        self.style_offset = 0

    def run(self, text: str, bold: bool = False, size: int | None = None, caps: bool = False) -> str:
        rpr = ("<w:b/>" + ("<w:bCs/>" if self.rtl else "")) if bold else ""
        rpr += f'<w:sz w:val="{size}"/><w:szCs w:val="{size}"/>' if size else ""
        rpr += ("<w:caps/>" if caps else "") + ("<w:rtl/>" if self.rtl else "")
        rpr = f"<w:rPr>{rpr}</w:rPr>" if rpr else ""
        # Word splits runs in the middle of words (spell-check, revision ids)
        cut = len(text) // 2 + (1 if len(text) > 6 else 0)
        parts = [text[:cut], text[cut:]] if len(text) > 6 else [text]
        out = ""
        for j, part in enumerate(parts):
            if part:
                out += f'<w:r w:rsidRPr="00A1{j}F3C">{rpr}<w:t xml:space="preserve">{esc(part)}</w:t></w:r>'
                out += '<w:proofErr w:type="spellStart"/>' if j == 0 and len(parts) > 1 else ""
        return out

    def p(self, text: str = "", style: str | None = None, num: tuple[int, int] | None = None,
          inner: str | None = None, **fmt: Any) -> str:
        ppr = f'<w:pStyle w:val="{style}"/>' if style else ""
        ppr += f'<w:numPr><w:ilvl w:val="{num[1]}"/><w:numId w:val="{num[0]}"/></w:numPr>' if num else ""
        ppr += "<w:bidi/>" if self.rtl else ""
        ppr = f"<w:pPr>{ppr}</w:pPr>" if ppr else ""
        content = inner if inner is not None else (self.run(text, **fmt) if text else "")
        return f'<w:p w:rsidR="00B2{len(self.body) % 10}A11">{ppr}{content}</w:p>'

    def new_list(self, abstract: int = 0) -> int:
        nid = len(self.nums) + 1
        self.nums.append((nid, abstract, True))
        return nid

    def image(self, alt: str | None = None) -> str:
        self.media += 1
        rid = f"rIdImg{self.media}"
        self.rels.append((rid, REL + "image", f"media/image{self.media}.png"))
        return picture(self.media, rid, alt)

    def textbox(self, text: str) -> str:
        return textbox(self.p(text, bold=True))

    def table(self, rows: list[list[str]], header_bold: bool = True, borders: bool = True) -> str:
        return table([[c if c.startswith("<w:p") else self.p(c, bold=header_bold and ri == 0) for c in row]
                      for ri, row in enumerate(rows)], borders)

    def heading(self, text: str, level: int) -> str:
        h = self.spec["heading"]
        if h == "builtin":
            return self.p(text, style=f"Heading{level}")
        if h == "custom":
            return self.p(text, style={1: "SecHead", 2: "ProcTitle"}[level])
        if h == "localized":
            return self.p(text, style={1: "berschrift1", 2: "berschrift2"}[level])
        if h == "bold":
            return self.p(text, bold=True)
        return self.p(text, size=32 if level == 1 else 28, caps=level == 1, bold=level == 2)


def picture(number: int, rid: str, alt: str | None) -> str:
    descr = f' descr="{esc(alt)}"' if alt else ""
    return ('<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0"><wp:extent cx="3000000" '
            f'cy="2000000"/><wp:docPr id="{number}" name="Picture {number}"{descr}/><a:graphic><a:graphicData '
            'uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic><pic:nvPicPr>'
            f'<pic:cNvPr id="{number}" name="image{number}.png"/><pic:cNvPicPr/></pic:nvPicPr><pic:blipFill>'
            f'<a:blip r:embed="{rid}"/></pic:blipFill><pic:spPr/></pic:pic></a:graphicData></a:graphic>'
            "</wp:inline></w:drawing></w:r>")


def textbox(inner: str) -> str:
    """A text box as Word writes it: the wps shape and a VML fallback copy of the same text."""
    return ('<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing><wp:anchor><wp:docPr id="90" '
            'name="Text Box 2"/><a:graphic><a:graphicData uri="http://schemas.microsoft.com/office/word/2010/'
            'wordprocessingShape"><wps:wsp><wps:txbx><w:txbxContent>' + inner + "</w:txbxContent></wps:txbx>"
            "</wps:wsp></a:graphicData></a:graphic></wp:anchor></w:drawing></mc:Choice><mc:Fallback><w:pict>"
            "<v:shape><v:textbox><w:txbxContent>" + inner + "</w:txbxContent></v:textbox></v:shape></w:pict>"
            "</mc:Fallback></mc:AlternateContent></w:r>")


def table(rows: list[list[str]], borders: bool = True) -> str:
    out = "<w:tbl><w:tblPr>" + ('<w:tblBorders><w:top w:val="single"/></w:tblBorders>' if borders else "")
    out += "</w:tblPr>"
    for row in rows:
        out += "<w:tr>" + "".join(f"<w:tc><w:tcPr/>{c}</w:tc>" for c in row) + "</w:tr>"
    return out + "</w:tbl>"


def build(fam: str, j: int, k0: int, outdir: Path) -> str:
    """One generated document and its oracle (<stem>.expect.json)."""
    spec = FAMILIES[fam]
    he = bool(spec.get("he"))
    d = Doc(spec)
    stem = f"SITE-{fam.upper()}-{j + 1:02d}"
    nproc = 3 if j == 3 else (2 if j in (1, 2) else 1)
    seed_j = 0 if j == 5 else j  # variant 6 is a stale near-duplicate of variant 1
    rng = random.Random(f"{fam}-{seed_j}")
    procs = [make_proc(k0 + seed_j * 3 + i, he, 30 if j == 4 else None, rng) for i in range(nproc)]
    title = f"נהלי תפעול {procs[0]['word']} - מסמך {j + 1}" if he else f"{procs[0]['word']} operations handbook part {j + 1}"
    review = "2024-03-01" if j == 5 else "2026-09-01"
    owner = f"בעלים: צוות תפעול; תאריך סקירה {review}" if he else f"Owner: operations team; review by {review}"
    exp: dict[str, Any] = {
        "doc": stem, "family": fam, "variant": j, "language": "he" if he else "en", "title": title,
        "pending_tracked_changes": j == 2, "has_comments": j == 2, "procedures": [], "tables": [],
        "images": {"total": 0, "with_alt_text": 0, "without_any_text": 0}, "must_appear": [owner],
        "must_not_appear": [], "decoys_not_headings": [], "near_duplicate_of": f"SITE-{fam.upper()}-01" if j == 5 else None}
    core_title = {"prop": title, "stale_prop": "Document1"}.get(spec["title"], "")
    if spec["title"] == "textbox":
        d.body.append(d.p(inner=d.textbox(title)))
    if spec["title"] in ("first_bold", "stale_prop"):
        d.body.append(d.p(title, bold=True, size=36))
    d.body.append(d.p(owner))
    if j == 3 and spec["heading"] in ("builtin", "custom", "localized"):
        # a table of contents field with cached entries: never headings or steps
        d.body.append('<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText xml:space="preserve">'
                      ' TOC \\o "1-3" \\h </w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r>'
                      + d.run(procs[0]["name"] + "\t2") + "</w:p>")
        d.body.append("<w:p>" + d.run(procs[1]["name"] + "\t3") + '<w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>')
    for pi, pr in enumerate(procs):
        _procedure(d, exp, spec, pr, pi, j, he)
    write_docx(outdir / f"{stem}.docx", d, core_title, title if spec["title"] == "header" else "")
    (outdir / f"{stem}.expect.json").write_text(json.dumps(exp, ensure_ascii=False, indent=1), encoding="utf-8")
    return stem


def _procedure(d: Doc, exp: dict[str, Any], spec: dict[str, Any], pr: dict[str, Any], pi: int, j: int,
               he: bool) -> None:
    if spec["sections"] and pi == 0:
        sec = "תפעול שוטף" if he else "Routine operations"
        d.body.append(d.heading(sec, 1))
        exp.setdefault("sections", []).append(sec)
    d.body.append(d.heading(pr["name"], 2 if spec["sections"] else 1))
    d.body.append(d.p(pr["approver"]))
    if j == 3 and pi == 0:
        decoy = "קרא את כל השלבים לפני שנוגעים במסוף." if he else "Read every step before you touch the console."
        d.body.append(d.p(inner=d.run("מפעילים נוטים לדלג: " if he else "Operators often skip this: ")
                          + d.run(decoy, bold=True) + d.run(" זה חוסך זמן." if he else " It saves time later.")))
        exp["decoys_not_headings"].append(decoy)
    lab = pr["pre_label"]
    d.body.append(d.p(lab, bold=True) if spec["heading"] != "bold" else d.p(lab + ":"))
    bullets = d.new_list(abstract=1)
    for t in pr["preconditions"]:
        d.body.append(d.p(t, num=(bullets, 0)) if spec["steps"] in ("numpr", "stylenum") else d.p("- " + t))

    def warn(t: str) -> str:
        if spec["warn"] == "box":
            return d.table([[t]], header_bold=False)
        if spec["warn"] == "bold_label":
            label, _, rest = t.partition(":")
            return d.p(inner=d.run(label + ":", bold=True) + d.run(rest))
        return d.p(t)

    d.body.append(warn(pr["warnings"][0]["text"]))
    if j == 3 and pi == 1:  # a layout table: two columns placing text beside text
        la = "פנה למוקד התפעול בשלוחה 4410." if he else "Contact the operations desk on extension 4410."
        lb = "השאר דף זה ליד המסוף." if he else "Keep this page beside the console."
        d.body.append(d.table([[la, lb]], header_bold=False, borders=False))
        exp["must_appear"] += [la, lb]
    kind, steps = spec["steps"], pr["steps"]
    if j == 5:
        steps[2]["text"] += " (שיטה ישנה)" if he else " (old method)"
    img_step = 4 if (j == 1 and pi == 0) else None
    alt_step = 2 if (j == 1 and pi == 0) else None
    wstep = pr["warnings"][1]["step_index"]
    rows = [["שלב", "פעולה", "תוצאה צפויה"] if he else ["Step", "Action", "Expected result"]]
    nid = d.new_list(abstract=2 if (he and kind == "numpr") else 0)
    out_steps = []
    for si, st in enumerate(steps):
        n = si + 1
        if si == wstep:
            if kind == "table":
                rows.append(["", pr["warnings"][1]["text"], ""])
            else:
                d.body.append(warn(pr["warnings"][1]["text"]))
        text = st["text"]
        if si == img_step:
            st["image_only"], st["has_image"], st["text"], text = True, True, "", ""
            exp["images"]["total"] += 1
            exp["images"]["without_any_text"] += 1
        alt = None
        if si == alt_step:
            st["has_image"] = True
            alt = f"Screenshot of panel P{pr['code']} with the Confirm button marked"
            exp["images"]["total"] += 1
            exp["images"]["with_alt_text"] += 1
            exp["must_appear"].append(alt)
        tracked = None
        if j == 2 and pi == 0 and si == 0:  # a tracked insertion and deletion inside a step, and a comment
            ins, dele = (" פעמיים", " פעם אחת") if he else (" twice", " once")
            tracked = (d.run(text) + f'<w:ins w:id="5" w:author="A. Writer">{d.run(ins)}</w:ins>'
                       '<w:del w:id="6" w:author="A. Writer"><w:r><w:delText xml:space="preserve">'
                       f'{esc(dele + " DELETEDMARK")}</w:delText></w:r></w:del><w:commentRangeStart w:id="1"/>'
                       '<w:commentRangeEnd w:id="1"/><w:r><w:commentReference w:id="1"/></w:r>')
            st["text"] = text + ins
            exp["must_not_appear"] += ["DELETEDMARK", "COMMENTMARK"]
            d.comments.append("COMMENTMARK is this still right?")
        image = d.image() if si == img_step else ""
        with_alt = d.image(alt) if si == alt_step else ""
        if kind in ("numpr", "stylenum"):
            label = HE_NUM[n] if (he and kind == "numpr") else str(n + (d.style_offset if kind == "stylenum" else 0))
            content = tracked or ((image or d.run(text)) + with_alt)
            d.body.append(d.p(style="StepPara" if kind == "stylenum" else "ListParagraph",
                              num=None if kind == "stylenum" else (nid, 0), inner=content))
            for qi, sub in enumerate(st["substeps"]):
                d.body.append(d.p(sub["text"], style="ListParagraph", num=(nid, 1)) if kind == "numpr"
                              else d.p(f"{'ab'[qi]}) " + sub["text"]))
                sub["label"] = "ab"[qi]
        elif kind == "table":
            label = str(n)
            cell = d.p(inner=image) if si == img_step else d.p(inner=(tracked or d.run(text)) + with_alt)
            rows.append([label, cell, "OK" if si % 2 else ""])
            for qi, sub in enumerate(st["substeps"]):
                rows.append([f"{n}{'ab'[qi]}", sub["text"], ""])
                sub["label"] = f"{n}{'ab'[qi]}"
        else:
            label = {"typed_dot": f"{n}.", "typed_step": f"Step {n}:"}[kind]
            if si == img_step:
                content = d.run(label + " ") + image
            else:
                content = (d.run(label + " ") + tracked) if tracked else d.run(label + " " + text) + with_alt
            d.body.append(d.p(inner=content))
            for qi, sub in enumerate(st["substeps"]):
                d.body.append(d.p(f"{'ab'[qi]}. " + sub["text"]))
                sub["label"] = "ab"[qi]
        st["label"], st["in_table"] = label, kind == "table"
        out_steps.append({k: st[k] for k in ("label", "text", "image_only", "has_image", "in_table")}
                         | {"substeps": [dict(s) for s in st["substeps"]]})
        if j == 4 and si == 14 and kind != "table":  # a note interrupts the list, then it continues
            note = "הערה: השלבים הבאים דורשים מפעיל שני." if he else "Note: steps after this point need the second operator."
            d.body.append(d.p(note))
            exp["must_appear"].append(note)
    if kind == "stylenum":
        d.style_offset += len(steps)
    if kind == "table":
        d.body.append(d.table(rows))
    d.body.append(d.p(pr["verify"]))
    if j == 2 and pi == 1:  # a wholly deleted paragraph
        d.body.append('<w:p><w:pPr><w:rPr><w:del w:id="9" w:author="A. Writer"/></w:rPr></w:pPr><w:del w:id="10" '
                      'w:author="A. Writer"><w:r><w:delText>DELETEDPARA remove the old cabinet key step</w:delText>'
                      "</w:r></w:del></w:p>")
        exp["must_not_appear"].append("DELETEDPARA")
    d.body.append(d.p(""))
    exp["procedures"].append({"name": pr["name"], "preconditions": pr["preconditions"], "warnings": pr["warnings"],
                              "steps": out_steps, "approver": pr["approver"], "verify": pr["verify"]})


def styles_xml() -> str:
    def st(sid: str, name: str, based: str | None = None, ppr: str = "", rpr: str = "") -> str:
        b = f'<w:basedOn w:val="{based}"/>' if based else ""
        return (f'<w:style w:type="paragraph" w:styleId="{sid}"><w:name w:val="{name}"/>{b}<w:pPr>{ppr}</w:pPr>'
                f"<w:rPr>{rpr}</w:rPr></w:style>")

    return (XML + "<w:styles " + NS + '><w:docDefaults><w:rPrDefault><w:rPr><w:sz w:val="22"/></w:rPr>'
            '</w:rPrDefault></w:docDefaults><w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
            '<w:name w:val="Normal"/></w:style>'
            + st("Heading1", "heading 1", "Normal", '<w:outlineLvl w:val="0"/>', '<w:b/><w:sz w:val="32"/>')
            + st("Heading2", "heading 2", "Normal", '<w:outlineLvl w:val="1"/>', '<w:b/><w:sz w:val="26"/>')
            + st("Heading3", "heading 3", "Normal", '<w:outlineLvl w:val="2"/>', "<w:b/>")
            + st("berschrift1", "heading 1", "Normal", '<w:outlineLvl w:val="0"/>', '<w:b/><w:sz w:val="32"/>')
            + st("berschrift2", "heading 2", "Normal", '<w:outlineLvl w:val="1"/>', '<w:b/><w:sz w:val="26"/>')
            + st("SecHead", "Section Head", "Normal", '<w:outlineLvl w:val="0"/>', '<w:b/><w:sz w:val="30"/>')
            + st("ProcTitle", "Proc Title", "Heading2")
            + st("StepPara", "Step Para", "Normal", '<w:numPr><w:numId w:val="99"/></w:numPr>')
            + st("ListParagraph", "List Paragraph", "Normal", '<w:ind w:left="720"/>')
            + st("Title", "Title", "Normal", "", '<w:sz w:val="40"/>')
            + "</w:styles>")


def numbering_xml(nums: list[tuple[int, int, bool]]) -> str:
    def absn(aid: int, levels: list[tuple[str, str]]) -> str:
        return f'<w:abstractNum w:abstractNumId="{aid}">' + "".join(
            f'<w:lvl w:ilvl="{i}"><w:start w:val="1"/><w:numFmt w:val="{f}"/><w:lvlText w:val="{t}"/></w:lvl>'
            for i, (f, t) in enumerate(levels)) + "</w:abstractNum>"

    out = XML + "<w:numbering " + NS + ">"
    out += absn(0, [("decimal", "%1."), ("lowerLetter", "%2)")]) + absn(1, [("bullet", "")])
    out += absn(2, [("hebrew1", "%1."), ("lowerLetter", "%2)")]) + absn(3, [("decimal", "%1.")])
    for nid, aid, restart in nums:
        ov = '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride>' if restart else ""
        out += f'<w:num w:numId="{nid}"><w:abstractNumId w:val="{aid}"/>{ov}</w:num>'
    # the style-inherited list never restarts (an author error the labels must follow)
    return out + '<w:num w:numId="99"><w:abstractNumId w:val="3"/></w:num></w:numbering>'


def relationships(items: list[tuple[str, str, str]]) -> str:
    return (XML + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="{i}" Type="{t}" Target="{g}"/>' for i, t, g in items) + "</Relationships>")


def content_types() -> str:
    return (XML + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>')


def zip_parts(path: Path, parts: dict[str, str | bytes]) -> Path:
    """A package with fixed timestamps: same parts, same bytes."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in parts.items():
            info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return path


def write_docx(path: Path, d: Doc, core_title: str, header_text: str) -> Path:
    rels = [("rIdS", REL + "styles", "styles.xml"), ("rIdN", REL + "numbering", "numbering.xml"),
            ("rIdH", REL + "header", "header1.xml"), ("rIdC", REL + "comments", "comments.xml"), *d.rels]
    header = (XML + "<w:hdr " + NS + ">" + (d.p(header_text) if header_text else "")
              + '<w:p><w:r><w:t xml:space="preserve">Page </w:t></w:r><w:fldSimple w:instr=" PAGE "><w:r><w:t>1</w:t>'
              "</w:r></w:fldSimple></w:p></w:hdr>")
    comments = XML + "<w:comments " + NS + ">" + "".join(
        f'<w:comment w:id="{i + 1}" w:author="R. Viewer"><w:p><w:r><w:t>{esc(c)}</w:t></w:r></w:p></w:comment>'
        for i, c in enumerate(d.comments)) + "</w:comments>"
    return package(path, "".join(d.body), core_title=core_title, header=header, comments=comments,
                   numbering=numbering_xml(d.nums), rels=rels, media=d.media)


def package(path: Path, body: str, *, core_title: str = "", header: str | None = None, footer: str | None = None,
            comments: str | None = None, numbering: str | None = None, styles: str | None = None,
            footnotes: str | None = None, rels: list[tuple[str, str, str]] | None = None, media: int = 0,
            extra: dict[str, str | bytes] | None = None) -> Path:
    """A .docx from a body fragment and optional parts (the one-rule test cases use this)."""
    rels = list(rels or [])
    known = {r[2] for r in rels}
    for name, xml, kind in (("header1.xml", header, "header"), ("footer1.xml", footer, "footer"),
                            ("comments.xml", comments, "comments"), ("numbering.xml", numbering, "numbering"),
                            ("footnotes.xml", footnotes, "footnotes")):
        if xml is not None and name not in known:
            rels.append((f"rId{kind}", REL + kind, name))
    if "styles.xml" not in known:
        rels.append(("rIdS", REL + "styles", "styles.xml"))
    core = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><cp:coreProperties xmlns:cp="http://schemas.'
            'openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<dc:title>{esc(core_title)}</dc:title><dc:creator>generator</dc:creator></cp:coreProperties>")
    sect = '<w:sectPr><w:headerReference w:type="default" r:id="rIdheader"/></w:sectPr>' if header else ""
    parts: dict[str, str | bytes] = {
        "[Content_Types].xml": content_types(),
        "_rels/.rels": relationships([("rId1", REL + "officeDocument", "word/document.xml"),
                                      ("rId2", CORE_REL, "docProps/core.xml")]),
        "word/document.xml": XML + "<w:document " + NS + "><w:body>" + body + sect + "</w:body></w:document>",
        "word/styles.xml": styles or styles_xml(), "docProps/core.xml": core,
        "word/_rels/document.xml.rels": relationships(rels)}
    for name, xml in (("header1.xml", header), ("footer1.xml", footer), ("comments.xml", comments),
                      ("numbering.xml", numbering), ("footnotes.xml", footnotes)):
        if xml is not None:
            parts["word/" + name] = xml
    for i in range(media):
        parts[f"word/media/image{i + 1}.png"] = PNG
    parts.update(extra or {})
    return zip_parts(path, parts)


def generate(outdir: Path) -> list[str]:
    """All 48 generated documents and their oracles."""
    outdir.mkdir(parents=True, exist_ok=True)
    return [build(fam, j, fi * 20, outdir) for fi, fam in enumerate(FAMILIES) for j in range(6)]
