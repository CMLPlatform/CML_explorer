"""Turn the downloaded PDFs into clean text, split by page, and cut that text into passages for the search index.

    python3 extract_fulltext.py          after fetch_fulltext.py; resumes, only new PDFs are read
    python3 extract_fulltext.py --redo   read all PDFs again (e.g. after installing PyMuPDF)

Writes data/fulltext/text/<id>.json: the text of each page, with the file label (theses: one file per chapter).
Uses PyMuPDF when installed (faster, better word spacing: pip install pymupdf), otherwise pypdf.
PDFs without a text layer (scanned) are marked, so the report can list them; the assistant then uses the abstract.

build_index.py calls passages() to cut the text into ~300-word passages, each with its section and page.
"""
import argparse
import json
import os
import re
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "data" / "fulltext"
TEXT = OUT / "text"
PASSAGE_WORDS = 300      # target length of a passage
OVERLAP_WORDS = 40       # words repeated from the end of the previous passage, so no statement is cut in two
MIN_CHARS_PER_PAGE = 300 # less than this on average: no usable text layer (scanned PDF)


# ---------------------------------------------------------------- PDF -> page texts

def _pages_pymupdf(path):
    import pymupdf
    with pymupdf.open(path) as doc:
        return [page.get_text("text", sort=True) for page in doc]


def _pages_pypdf(path):
    import logging
    logging.getLogger("pypdf").setLevel(logging.ERROR)   # damaged-but-readable PDFs are common; do not flood the screen
    from pypdf import PdfReader
    reader = PdfReader(path)
    out = []
    for page in reader.pages:
        try:
            out.append(page.extract_text() or "")
        except Exception:   # one broken page should not lose the document
            out.append("")
    return out


try:
    import pymupdf  # noqa: F401
    ENGINE = "pymupdf"
    read_pages = _pages_pymupdf
except ImportError:
    ENGINE = "pypdf"
    read_pages = _pages_pypdf


def _repeated_lines(pages):
    """Running headers and footers: short lines that recur at the top or bottom of many pages."""
    if len(pages) < 4:
        return set()
    seen = Counter()
    for p in pages:
        lines = [l.strip() for l in p.splitlines() if l.strip()]
        for l in set(lines[:3] + lines[-3:]):
            key = re.sub(r"\d+", "#", l)
            if len(key) < 120:
                seen[key] += 1
    return {k for k, n in seen.items() if n >= max(3, len(pages) * 0.3)}


def clean_pages(pages):
    """Remove headers, footers, page numbers and line-end hyphenation; keep paragraph breaks."""
    rep = _repeated_lines(pages)
    out = []
    for p in pages:
        lines = []
        for l in p.splitlines():
            s = l.strip()
            if not s:
                lines.append("")
                continue
            if re.sub(r"\d+", "#", s) in rep or re.fullmatch(r"[\divxlcIVXLC\-–| ]{1,8}", s):
                continue
            lines.append(s)
        t = "\n".join(lines)
        t = re.sub(r"(\w)[\-‐]\n(\w)", r"\1\2", t)           # hyphenated word across a line break
        t = t.replace("­", "").replace("ﬁ", "fi").replace("ﬂ", "fl")
        t = re.sub(r"[ \t]+", " ", t)
        t = re.sub(r"\n{3,}", "\n\n", t)
        out.append(t.strip())
    return out


def extract(doc_id, files):
    """files: [{"path", "label"}] relative to data/fulltext. Returns the cache record."""
    pages, notes = [], []
    for f in files:
        try:
            raw = read_pages(str(OUT / f["path"]))
        except Exception as e:
            notes.append(f"{f['label']}: could not be read ({type(e).__name__})")
            continue
        for n, t in enumerate(clean_pages(raw), 1):
            pages.append({"file": f["label"], "page": n, "text": t})
    chars = sum(len(p["text"]) for p in pages)
    ok = bool(pages) and chars / max(len(pages), 1) >= MIN_CHARS_PER_PAGE
    if pages and not ok:
        notes.append("no text layer (scanned PDF?)")
    return {"id": doc_id, "engine": ENGINE, "ok": ok, "pages": pages if ok else [], "n_pages": len(pages),
            "chars": chars, "note": "; ".join(notes)}


def _job(args):
    doc_id, files = args
    rec = extract(doc_id, files)
    (TEXT / f"{doc_id}.json").write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")
    return doc_id, rec["ok"], rec["n_pages"], rec["note"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--redo", action="store_true")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    a = ap.parse_args()
    state_path = OUT / "downloads.json"
    if not state_path.exists():
        sys.exit("data/fulltext/downloads.json not found: run fetch_fulltext.py first")
    TEXT.mkdir(parents=True, exist_ok=True)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    jobs = [(i, s["files"]) for i, s in state.items() if s["status"] == "downloaded"
            and (a.redo or not (TEXT / f"{i}.json").exists())]
    print(f"Reading {len(jobs)} PDFs with {ENGINE} ({a.workers} at a time)" + (
        "" if ENGINE == "pymupdf" else "; pip install pymupdf makes this faster and the text cleaner"), flush=True)
    good = bad = 0
    with ProcessPoolExecutor(a.workers) as pool:
        for n, (doc_id, ok, n_pages, note) in enumerate(pool.map(_job, jobs, chunksize=4), 1):
            good += ok
            bad += not ok
            if not ok:
                print(f"    {doc_id}: {note or 'no text'}", flush=True)
            if n % 100 == 0:
                print(f"    {n}/{len(jobs)} PDFs read", flush=True)
    print(f"Done: {good} with text, {bad} without usable text. Next: python3 build_index.py")


# ---------------------------------------------------------------- text -> passages (used by build_index.py)

SECTION = re.compile(
    r"^(?:(?:\d{1,2}(?:\.\d{1,2}){0,2}\.?|[IVX]{1,4}\.)\s+)?"
    r"(abstract|summary|samenvatting|introduction|background|literature review|theory|theoretical framework|"
    r"(?:materials? and )?methods?|methodology|data(?: and methods)?|study (?:area|site)s?|experimental(?: section)?|"
    r"results?(?: and discussion)?|discussion|conclusions?(?: and (?:outlook|recommendations))?|outlook|"
    r"limitations|implications|recommendations|synthesis|general discussion|general introduction|"
    r"acknowledge?ments?|appendix(?: [a-z0-9]+)?|supplementary (?:information|material)|chapter \d+)\b[^\n]{0,80}$", re.I)
NUMBERED = re.compile(r"^\d{1,2}(?:\.\d{1,2}){0,2}\.?\s+[A-Z][^\n]{2,80}$")
REFERENCES = re.compile(r"^(?:\d{1,2}\.?\s+)?(references|bibliography|literature cited|reference list|literatuur|"
                        r"referenties|works cited)\s*$", re.I)
CHAPTER = re.compile(r"^chapter\s+\d+\b", re.I)


def _is_reference_text(text):
    """Bibliography-like text: many years, 'et al.', DOIs or journal volume patterns per word."""
    words = max(len(text.split()), 1)
    hits = (len(re.findall(r"\b(?:19|20)\d{2}[a-z]?\b", text)) + 2 * len(re.findall(r"\bdoi\b|doi\.org", text, re.I))
            + len(re.findall(r"\bet al\.", text)) + len(re.findall(r"\b\d+\s*\(\d+\)\s*[,:]\s*\d+", text)))
    return hits / words > 0.06


def _heading(line):
    if len(line) > 90 or line.endswith((",", ";")):
        return None
    if REFERENCES.match(line):
        return "refs"
    if CHAPTER.match(line):
        return "chapter"
    if SECTION.match(line) or (NUMBERED.match(line) and not line.endswith(".")):
        return "section"
    return None


SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\[])")


def passages(text_rec):
    """Cut the pages of one document into passages: [{"n", "section", "page", "file", "text"}] of about
    PASSAGE_WORDS words, ending at sentence boundaries. Reference lists are left out. For theses the section
    starts with the chapter (from the file label or a "Chapter N" heading)."""
    out = []
    st = {"buf": [], "words": 0, "start": None, "section": "", "chapter": "", "refs": False}

    def flush(keep_tail=True):
        if not st["buf"]:
            return
        if st["start"] is None:   # only the overlap tail of the last passage: no new text, so drop it
            st.update(buf=[], words=0)
            return
        body = " ".join(st["buf"]).strip()
        if len(body.split()) >= 25 and not _is_reference_text(body):
            sec = " – ".join(x for x in (st["chapter"], st["section"]) if x)
            out.append({"n": len(out), "section": sec[:100], "page": st["start"][1], "file": st["start"][0], "text": body})
        tail = " ".join(body.split()[-OVERLAP_WORDS:]) if keep_tail else ""
        st.update(buf=[tail] if tail else [], words=len(tail.split()), start=None)

    def add(text, where):
        for sent in SENTENCE.split(text):
            if st["start"] is None:
                st["start"] = where
            st["buf"].append(sent)
            st["words"] += len(sent.split())
            if st["words"] >= PASSAGE_WORDS:
                flush()

    current_file = object()
    for p in text_rec.get("pages", []):
        where = (p["file"], p["page"])
        if p["file"] != current_file:   # a new file: a thesis chapter, or the first file
            flush(keep_tail=False)
            current_file = p["file"]
            label = re.sub(r"^\d+\s*-\s*", "", p["file"] or "")
            st.update(chapter="" if re.search(r"full ?text", label, re.I) else label, section="", refs=False)
        para = []
        for line in p["text"].split("\n") + [""]:
            line = line.strip()
            kind = _heading(line) if line else None
            if not line or kind:
                if para and not st["refs"]:
                    add(" ".join(para), where)
                para = []
            if not kind:
                if line:
                    para.append(line)
                continue
            flush(keep_tail=False)
            if kind == "refs":
                st["refs"] = True
            elif kind == "chapter":
                st.update(chapter=line[:60], section="", refs=False)
            else:
                st.update(section=line[:70], refs=False)
    flush(keep_tail=False)
    return out


if __name__ == "__main__":
    main()
