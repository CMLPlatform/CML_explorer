"""Build data/knowledge.db: a searchable SQLite database of CML people, their papers and theses, for the assistant.

Tables
  people        one row per research staff member (themes, department, keywords, bio) from data/people.json
  papers        papers that count for at least one CML person (same rules as build_network.py), plus the documents
                found by fetch_fulltext.py: items on staff publication pages that OpenAlex lacks, and CML PhD theses
  authorship    paper <-> CML person: author position (first/middle/last), or supervisor / co-supervisor for theses
  partners      paper <-> external institution and country (joint papers written at Leiden)
  passages      the text the assistant searches: per document the title and abstract, and, where the full text was
                downloaded, ~300-word passages of the full text with section and page (reference lists left out)
  papers_fts    full-text index (BM25) over title, abstract, keywords and topics (used to rank experts)
  passages_fts  full-text index over the passages (used to find and quote evidence)
  people_fts    full-text index over name, keywords, themes and bio

Also writes data/knowledge_public.db: the same, but full-text passages only for documents under an open licence
(Creative Commons and similar). deploy_space.py uploads that one, because the Hugging Face Space is public.

Usage:  python3 build_index.py      (after build_network.py and build_dashboard.py; and after fetch_fulltext.py and
                                     extract_fulltext.py for full texts. Standard library only)
"""
import json
import re
import shutil
import sqlite3
from pathlib import Path

import build_network as bn
import extract_fulltext as ef

HERE = Path(__file__).resolve().parent
DB = HERE / "data" / "knowledge.db"
PUBLIC_DB = HERE / "data" / "knowledge_public.db"
PEOPLE = HERE / "data" / "people.json"
FT = HERE / "data" / "fulltext"
OPEN_LICENCE = re.compile(r"\bcc[- ]?(by|0|zero)\b|creative commons|public[- ]domain", re.I)   # may be shared publicly


def short(x):
    return (x or "").rsplit("/", 1)[-1]


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def main():
    people_csv, p_works, p_cml_works, works, _ = bn.counted_works()
    profiles = {p["profile_url"]: p for p in json.loads(PEOPLE.read_text(encoding="utf-8"))} if PEOPLE.exists() else {}
    url_to_id = {p["profile_url"]: p["profile_url"].rstrip("/").rsplit("/staffmembers/", 1)[-1] for p in people_csv}
    aid_to_id = {p["openalex_id"]: url_to_id[p["profile_url"]] for p in people_csv if p["openalex_id"]}
    docs = {d["id"]: d for d in load_json(FT / "documents.json", [])}       # from fetch_fulltext.py
    downloads = load_json(FT / "downloads.json", {})
    items = load_json(FT / "cache" / "items.json", {})                      # repository records

    for path in (DB, PUBLIC_DB):
        if path.exists():
            path.unlink()
    db = sqlite3.connect(DB)
    db.executescript("""
    CREATE TABLE people (id TEXT PRIMARY KEY, name TEXT, rank TEXT, position TEXT, department TEXT,
        cml_themes TEXT, tags TEXT, keywords TEXT, summary TEXT, profile_url TEXT, orcid TEXT,
        openalex_id TEXT, n_papers INTEGER, n_cml_papers INTEGER);
    CREATE TABLE papers (id TEXT PRIMARY KEY, title TEXT, year INTEGER, date TEXT, doi TEXT, venue TEXT, type TEXT,
        cited_by INTEGER, abstract TEXT, keywords TEXT, topics TEXT, oa_url TEXT, n_authors INTEGER, authors TEXT,
        kind TEXT, url TEXT, fulltext INTEGER, fulltext_source TEXT, fulltext_note TEXT, licence TEXT, open_licence INTEGER);
    CREATE TABLE authorship (paper_id TEXT, person_id TEXT, position TEXT, at_leiden INTEGER, corresponding INTEGER);
    CREATE TABLE partners (paper_id TEXT, institution TEXT, country TEXT, type TEXT);
    CREATE TABLE supervision (supervisor_id TEXT, candidate TEXT, candidate_id TEXT, status TEXT, url TEXT);
    CREATE TABLE passages (id INTEGER PRIMARY KEY, paper_id TEXT, n INTEGER, kind TEXT, section TEXT, page INTEGER,
        file TEXT, text TEXT, public INTEGER);
    CREATE INDEX a_paper ON authorship(paper_id); CREATE INDEX a_person ON authorship(person_id);
    CREATE INDEX p_paper ON partners(paper_id); CREATE INDEX p_country ON partners(country);
    CREATE INDEX s_paper ON passages(paper_id);
    CREATE VIRTUAL TABLE papers_fts USING fts5(id UNINDEXED, title, abstract, keywords, topics, tokenize='porter unicode61');
    CREATE VIRTUAL TABLE passages_fts USING fts5(section, text, tokenize='porter unicode61');
    CREATE VIRTUAL TABLE people_fts USING fts5(id UNINDEXED, name, keywords, themes, summary, tokenize='porter unicode61');
    """)

    # people
    known = set()
    for p in people_csv:
        pid, prof = url_to_id[p["profile_url"]], profiles.get(p["profile_url"], {})
        aid = p["openalex_id"]
        row = (pid, p["name"], prof.get("rank", p.get("title", "")), prof.get("position", ""), prof.get("department", ""),
               "; ".join(prof.get("cml_themes", [])), "; ".join(prof.get("tags", [])),
               "; ".join(prof.get("keywords", [])), prof.get("summary", ""), p["profile_url"], p.get("orcid", ""),
               aid, len(p_works.get(aid, ())), len(p_cml_works.get(aid, ())))
        db.execute("INSERT INTO people VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
        db.execute("INSERT INTO people_fts VALUES (?,?,?,?,?)", (pid, p["name"], row[7] + "; " + row[6], row[5], row[8]))
        known.add(pid)

    # PhD candidates listed on staff pages: current (link to their staff page) and former (link to their thesis)
    staff_json = load_json(HERE / "leiden_staff.json", [])
    pid_of = {p["profile_url"].rstrip("/"): url_to_id[p["profile_url"]] for p in people_csv}
    has_phd_field = any("phd_candidates" in p for p in staff_json)
    for p in staff_json:
        sup = pid_of.get((p.get("profile_url") or "").rstrip("/"))
        if not sup:
            continue
        for status, key in (("current", "phd_candidates"), ("former", "former_phd_candidates")):
            for c in p.get(key) or []:
                db.execute("INSERT INTO supervision VALUES (?,?,?,?,?)",
                           (sup, c["name"], pid_of.get(c["url"].rstrip("/")), status, c["url"]))
    if not has_phd_field:
        print("Note: leiden_staff.json has no PhD candidate lists yet: run scrape_staff.py to add them.")
    db.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    db.execute("INSERT INTO meta VALUES ('phd_lists', ?)", ("yes" if has_phd_field else "no",))

    def fulltext_info(wid):
        s = downloads.get(wid) or {}
        if s.get("status") == "downloaded":
            lic = s.get("licence") or ""
            return 1, s.get("source", ""), "", lic, int(bool(OPEN_LICENCE.search(lic)))
        return 0, "", (s.get("reason") or ("not checked" if docs else "")), "", 0

    def repo_record(d):
        return next((items[h] for h in (d or {}).get("handles", []) if h in items and not items[h].get("error")), {})

    # OpenAlex papers, authorship, partners
    counted = {(aid, wid) for aid, ws in p_works.items() for wid in ws}
    for wid, w in works.items():
        auths = w.get("authorships") or []
        loc = w.get("best_oa_location") or {}
        src = ((w.get("primary_location") or {}).get("source") or {}).get("display_name")
        kws = "; ".join(k.get("display_name", "") for k in (w.get("keywords") or []))
        topics = "; ".join(t.get("display_name", "") for t in (w.get("topics") or [])[:3])
        names = [(a.get("author") or {}).get("display_name") or "" for a in auths]
        authors = ", ".join(names[:12]) + (f" … (+{len(names) - 12})" if len(names) > 12 else "")
        d = docs.get(wid)
        rec = repo_record(d)
        abstract = w.get("abstract") or rec.get("abstract") or ""   # the repository sometimes has the abstract OpenAlex lacks
        url = w.get("doi") or (f"https://hdl.handle.net/1887/{d['handles'][0]}" if d and d["handles"] else None)
        db.execute("INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (wid, w.get("title"), w.get("publication_year"), w.get("publication_date"), w.get("doi"), src,
                    w.get("type"), w.get("cited_by_count") or 0, abstract, kws, topics,
                    loc.get("pdf_url") or loc.get("landing_page_url"), len(auths), authors,
                    (d or {}).get("kind") or ("thesis" if w.get("type") == "dissertation" else "paper"), url,
                    *fulltext_info(wid)))
        db.execute("INSERT INTO papers_fts VALUES (?,?,?,?,?)", (wid, w.get("title") or "", abstract, kws, topics))
        cml_here = False
        for a in auths:
            aid = short((a.get("author") or {}).get("id"))
            if (aid, wid) in counted:
                at_leiden = any(short(i.get("id")) == bn.LEIDEN for i in a.get("institutions") or [])
                cml_here = cml_here or at_leiden
                db.execute("INSERT INTO authorship VALUES (?,?,?,?,?)",
                           (wid, aid_to_id[aid], a.get("author_position"), int(at_leiden), int(bool(a.get("is_corresponding")))))
        if cml_here and len(auths) <= bn.MAX_AUTHORS:
            seen = set()
            for a in auths:
                if short((a.get("author") or {}).get("id")) in aid_to_id:
                    continue
                for i in a.get("institutions") or []:
                    if i.get("id") and short(i["id"]) != bn.LEIDEN and i["id"] not in seen:
                        seen.add(i["id"])
                        db.execute("INSERT INTO partners VALUES (?,?,?,?)",
                                   (wid, i.get("display_name"), i.get("country_code"), i.get("type")))

    # documents only found in the Leiden repository (staff publication lists, theses)
    for did, d in docs.items():
        if did in works:
            continue
        rec = repo_record(d) or d.get("meta") or {}   # repository record, or OpenAlex metadata found by DOI
        authors = rec.get("authors") or ([d["thesis_author"]] if d.get("thesis_author") else [])
        # the repository writes "Vijver, M.G."; OpenAlex writes "Martina G. Vijver": use the second form throughout
        authors = [f"{n.split(',', 1)[1].strip()} {n.split(',', 1)[0].strip()}" if "," in n else n for n in authors]
        authors_s = ", ".join(authors[:12]) + (f" … (+{len(authors) - 12})" if len(authors) > 12 else "")
        url = (f"https://doi.org/{d['doi']}" if d.get("doi") else
               f"https://hdl.handle.net/1887/{d['handles'][0]}" if d.get("handles") else None)
        venue = "PhD thesis, Leiden University" if d["kind"] == "thesis" else rec.get("venue") or ""
        kws = "; ".join(rec.get("keywords") or [])
        db.execute("INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (did, rec.get("title") or d["title"], rec.get("year") or d["year"], d.get("defence") or None,
                    url if d.get("doi") else None, venue, rec.get("type") or d.get("type") or "", 0, rec.get("abstract") or "",
                    kws, "", None, len(authors), authors_s, d["kind"], url, *fulltext_info(did)))
        db.execute("INSERT INTO papers_fts VALUES (?,?,?,?,?)", (did, rec.get("title") or d["title"], rec.get("abstract") or "", kws, ""))

    # CML people that fetch_fulltext.py linked to a document but OpenAlex did not (staff pages, thesis supervision)
    have = {(r[0], r[1]) for r in db.execute("SELECT paper_id, person_id FROM authorship")}
    for did, d in docs.items():
        for p in d["people"]:
            if p["id"] in known and (did, p["id"]) not in have:
                role = p["role"] if p["role"] in ("supervisor", "co-supervisor") else (
                    "first" if d["kind"] == "thesis" and p["role"] == "author" else "listed")
                db.execute("INSERT INTO authorship VALUES (?,?,?,?,?)", (did, p["id"], role, 1, 0))
                have.add((did, p["id"]))

    # passages: title + abstract for every document, full-text passages where available
    n_full_docs = n_full = 0
    for r in db.execute("SELECT id, title, abstract, kind, fulltext, open_licence FROM papers").fetchall():
        pid, title, abstract, kind, has_ft, open_lic = r
        rows = [(pid, 0, "abstract", "Title and abstract", None, "", (title or "") + ". " + (abstract or ""), 1)]
        if has_ft:
            text = load_json(FT / "text" / f"{pid}.json", {})
            if text.get("ok"):
                ps = ef.passages(text)
                rows += [(pid, p["n"] + 1, "full text", p["section"], p["page"], p["file"], p["text"], open_lic) for p in ps]
                n_full_docs += bool(ps)
                n_full += len(ps)
            else:
                db.execute("UPDATE papers SET fulltext = 0, fulltext_note = ? WHERE id = ?",
                           (text.get("note") or "PDF downloaded but text not extracted yet: run extract_fulltext.py", pid))
        for row in rows:
            cur = db.execute("INSERT INTO passages (paper_id, n, kind, section, page, file, text, public) VALUES (?,?,?,?,?,?,?,?)", row)
            db.execute("INSERT INTO passages_fts (rowid, section, text) VALUES (?,?,?)", (cur.lastrowid, row[3], row[6]))
    db.execute("UPDATE papers SET fulltext = 0 WHERE fulltext = 1 AND id NOT IN (SELECT paper_id FROM passages WHERE kind = 'full text')")
    db.commit()

    n = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("people", "papers", "authorship", "partners")}
    n_abs = db.execute("SELECT count(*) FROM papers WHERE abstract != ''").fetchone()[0]
    n_th = db.execute("SELECT count(*), sum(fulltext) FROM papers WHERE kind = 'thesis'").fetchone()
    db.close()
    print(f"{DB.name}: {n['people']} people, {n['papers']} documents ({n_th[0]} PhD theses), {n_abs} with abstract, "
          f"{n_full_docs} with full text ({n_full} passages); {n['authorship']} CML authorships, "
          f"{n['partners']} partner links ({DB.stat().st_size // 1024 // 1024} MB)")

    # the public copy for the Hugging Face Space: no full text of documents without an open licence
    shutil.copy(DB, PUBLIC_DB)
    pub = sqlite3.connect(PUBLIC_DB)
    pub.execute("DELETE FROM passages_fts WHERE rowid IN (SELECT id FROM passages WHERE public = 0)")
    pub.execute("DELETE FROM passages WHERE public = 0")
    pub.execute("UPDATE papers SET fulltext = 0 WHERE fulltext = 1 AND id NOT IN (SELECT paper_id FROM passages WHERE kind = 'full text')")
    pub.commit()
    kept = pub.execute("SELECT count(DISTINCT paper_id) FROM passages WHERE kind = 'full text'").fetchone()[0]
    pub.execute("VACUUM")
    pub.close()
    print(f"{PUBLIC_DB.name}: full text kept for {kept} openly licensed documents (for the public Space) "
          f"({PUBLIC_DB.stat().st_size // 1024 // 1024} MB)")


if __name__ == "__main__":
    main()
