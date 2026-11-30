"""CML research assistant: answers questions about CML research from data/knowledge.db, with citations.

It searches the full text of papers and PhD theses where fetch_fulltext.py could download them, and the title and
abstract of the others. Answers cite documents by id: the OpenAlex id, e.g. [W4404281134], or H + Leiden repository
handle for documents only in the repository (mostly theses), e.g. [H3497379]. ask() returns the answer plus the cited
documents so a UI can number them. Citations that do not match a document in the database are dropped.

Two ways to use a language model (settings in .env, next to this file or one folder up):

  Local open-weight model (default when no ANTHROPIC_API_KEY is set): any OpenAI-compatible server
      LLM_PROVIDER=local
      LLM_BASE_URL=http://localhost:1234/v1        LM Studio (default); Ollama: http://localhost:11434/v1
      LLM_MODEL=qwen3-14b                          name as the server lists it; empty = first loaded model
      LLM_API_KEY=...                              only for hosted OpenAI-compatible services
  Mistral (EU-based API, OpenAI-compatible):
      LLM_PROVIDER=mistral, MISTRAL_API_KEY=..., LLM_MODEL=mistral-medium-latest (default)
  Hugging Face Inference Providers (OpenAI-compatible router; paid from the account's monthly credit):
      LLM_PROVIDER=hf, HF_TOKEN=... (fine-grained token with "Make calls to Inference Providers"),
      LLM_MODEL=openai/gpt-oss-120b (default: Hugging Face picks an available provider; add :provider, e.g. :cerebras, to fix one)
      LLM_FALLBACK_MODEL=openai/gpt-oss-120b:together (optional; used when LLM_MODEL fails)
  Claude:
      LLM_PROVIDER=anthropic, ANTHROPIC_API_KEY=..., LLM_MODEL=claude-sonnet-5-5 (default)

Two modes (LLM_MODE):
  retrieve  the code searches (experts, papers, people and partners mentioned in the question) and the model only
            writes the answer from those results. Reliable with small models. Default for local models.
  agent     the model decides itself what to look up, with five search tools, possibly several rounds.
            Better for complex questions; needs a model that is good at tool calling. Default for Claude and Mistral.

Usage:  python3 assistant.py "What is the state of the art on critical raw materials at CML?"
        python3 assistant.py --person rene-kleijn "What does he work on?"     (answers scoped to one person)

What is sent to the model: the question and the search results (metadata, abstracts and passages of full texts that
are openly available in the Leiden repository or elsewhere). With a local model nothing leaves the computer.
"""
import json
from datetime import date
import os
import re
import sqlite3
import sys
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB = HERE / "data" / "knowledge.db"


def load_env():
    for path in (HERE / ".env", HERE.parent / ".env"):
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                k = k.strip().removeprefix("export ").strip()
                v = v.strip().strip('"').strip("'")
                if k and v and k not in os.environ:
                    os.environ[k] = v


load_env()
PROVIDER = (os.environ.get("LLM_PROVIDER") or ("anthropic" if os.environ.get("ANTHROPIC_API_KEY") else
                                              "mistral" if os.environ.get("MISTRAL_API_KEY") else "local")).lower()
DEFAULT_MODEL = {"anthropic": "claude-sonnet-5-5", "mistral": "mistral-medium-latest", "hf": "openai/gpt-oss-120b"}
DEFAULT_URL = {"mistral": "https://api.mistral.ai/v1", "hf": "https://router.huggingface.co/v1"}
KEY_NAME = {"mistral": "MISTRAL_API_KEY", "hf": "HF_TOKEN"}   # where each hosted OpenAI-compatible service keeps its key
MODEL = os.environ.get("LLM_MODEL") or os.environ.get("CML_ASSISTANT_MODEL") or DEFAULT_MODEL.get(PROVIDER, "")
FALLBACK_MODEL = os.environ.get("LLM_FALLBACK_MODEL", "")   # same service, other model or provider
BASE_URL = (os.environ.get("LLM_BASE_URL") or DEFAULT_URL.get(PROVIDER, "http://localhost:1234/v1")).rstrip("/")
MODE = (os.environ.get("LLM_MODE") or ("retrieve" if PROVIDER == "local" else "agent")).lower()
LLM_API_KEY = os.environ.get("LLM_API_KEY") or os.environ.get(KEY_NAME.get(PROVIDER, ""), "")
MAX_STEPS = 8
TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.1"))   # low: factual answers, same form every time

STOP = set("""a an and are as at be by can do does for from has have how i in into is it its me of on or our over
than that the their them there these they this to was we what when where which who whom why will with within work
he she his her hers him you your tell give show list explain describe summarise summarize overview more else also
works working about any anyone latest recent research researcher researchers state art cml institute leiden paper papers
study studies""".split())


def connect():
    if not DB.exists():
        raise SystemExit(f"{DB} not found: run build_network.py, build_dashboard.py and build_index.py first")
    db = sqlite3.connect(DB, check_same_thread=False)
    db.row_factory = sqlite3.Row
    return db


def fts_query(text):
    """Free text -> FTS5 query: the exact phrase ranks first, then all words, then any word."""
    words = [w for w in re.findall(r"[a-z0-9][a-z0-9\-]*", text.lower()) if w not in STOP and len(w) > 1]
    if not words:
        return None
    quoted = [f'"{w}"' for w in words]
    parts = []
    if len(words) > 1:
        parts.append('"' + " ".join(words) + '"')
        parts.append("(" + " AND ".join(quoted) + ")")
    parts.append("(" + " OR ".join(quoted) + ")")
    return " OR ".join(parts)


# ---------------------------------------------------------------- tools

def _cml_authors(db, pid):
    rows = db.execute("""SELECT pe.name, a.position, a.at_leiden FROM authorship a JOIN people pe ON pe.id = a.person_id
                         WHERE a.paper_id = ?""", (pid,)).fetchall()
    return [f"{r['name']} ({r['position']})" if r["position"] in ("supervisor", "co-supervisor", "listed")
            else f"{r['name']} ({r['position']} author)" for r in rows]


def _person_filter(args):
    clauses, params = [], []
    if args.get("person_id"):
        clauses.append("pe.id = ?"); params.append(args["person_id"])
    if args.get("department"):
        clauses.append("pe.department = ?"); params.append(args["department"])
    if args.get("theme"):
        clauses.append("pe.cml_themes LIKE ?"); params.append(f"%{args['theme']}%")
    if args.get("position"):
        clauses.append("pe.position = ?"); params.append(args["position"])
    return clauses, params


def _window(text, words, size=650):
    """The part of a passage around the first query word, about `size` characters."""
    if len(text) <= size:
        return text
    low = text.lower()
    hits = [low.find(w[:6]) for w in words if len(w) > 2 and low.find(w[:6]) >= 0]
    at = min(hits) if hits else 0
    a = max(0, at - size // 3)
    a = text.rfind(". ", 0, a) + 2 if text.rfind(". ", 0, a) > 0 else a
    return ("…" if a > 0 else "") + text[a:a + size].strip() + ("…" if a + size < len(text) else "")


def _where(r):
    bits = [f"p. {r['page']}" if r["page"] else "", r["section"] if r["kind"] == "full text" else "abstract"]
    return ", ".join(b for b in bits if b)


def search_papers(db, query, from_year=None, to_year=None, department=None, theme=None, person_id=None, kind=None,
                  limit=10, passages_per_paper=2, exclude=()):
    """Search passages (full texts and abstracts) and return the best documents with their best passages."""
    q = fts_query(query)
    if not q:
        return {"error": "query has no searchable words"}
    words = [w for w in re.findall(r"[a-z0-9][a-z0-9\-]*", query.lower()) if w not in STOP and len(w) > 1]
    pc, pp = _person_filter({"department": department, "theme": theme, "person_id": person_id})
    where, params = ["passages_fts MATCH ?"], [q]
    if from_year:
        where.append("p.year >= ?"); params.append(int(from_year))
    if to_year:
        where.append("p.year <= ?"); params.append(int(to_year))
    if kind in ("paper", "thesis"):
        where.append("p.kind = ?"); params.append(kind)
    if pc:
        where.append(f"p.id IN (SELECT a.paper_id FROM authorship a JOIN people pe ON pe.id = a.person_id WHERE {' AND '.join(pc)})")
        params += pp
    rows = db.execute(f"""SELECT s.paper_id, s.kind, s.section, s.page, s.text, bm25(passages_fts, 0.5, 1.0) AS score
                          FROM passages_fts f JOIN passages s ON s.id = f.rowid JOIN papers p ON p.id = s.paper_id
                          WHERE {' AND '.join(where)} ORDER BY score LIMIT 400""", params).fetchall()
    best = {}
    exclude = set(exclude or ())
    for r in rows:   # most relevant first; keep a few passages per document
        if r["paper_id"] in exclude:
            continue
        e = best.setdefault(r["paper_id"], {"score": 0.0, "hits": []})
        if len(e["hits"]) < passages_per_paper:
            e["score"] += -r["score"] * (1.0 if not e["hits"] else 0.35)
            e["hits"].append(r)
    ranked = sorted(best.items(), key=lambda kv: -kv[1]["score"])[:min(int(limit), 25)]
    out = []
    for pid, e in ranked:
        p = db.execute("SELECT * FROM papers WHERE id = ?", (pid,)).fetchone()
        out.append({"id": pid, "kind": p["kind"], "title": p["title"], "year": p["year"], "venue": p["venue"],
                    "cited_by": p["cited_by"], "cml_authors": _cml_authors(db, pid), "all_authors": p["authors"],
                    "text_available": "full text" if p["fulltext"] else "title and abstract only",
                    "abstract": (p["abstract"][:400] + "…") if len(p["abstract"] or "") > 400 else (p["abstract"] or "(no abstract)"),
                    "evidence": [{"where": _where(h), "text": _window(h["text"], words)} for h in e["hits"]]})
    return {"query": query, "results": out}


def read_paper(db, id, query=None, limit=6):
    """Passages of one document: those matching `query`, or the abstract, introduction and conclusions."""
    p = db.execute("SELECT * FROM papers WHERE id = ?", (id,)).fetchone()
    if not p:
        return {"error": f"no document with id {id}"}
    rows = []
    q = fts_query(query) if query else None
    if q:
        rows = db.execute("""SELECT s.* FROM passages_fts f JOIN passages s ON s.id = f.rowid
                             WHERE passages_fts MATCH ? AND s.paper_id = ? ORDER BY bm25(passages_fts, 0.5, 1.0) LIMIT ?""",
                          (q, id, min(int(limit), 12))).fetchall()
    if not rows:
        allp = db.execute("SELECT * FROM passages WHERE paper_id = ? ORDER BY n", (id,)).fetchall()
        concl = [r for r in allp if re.search(r"conclu|discussion|summary|synthesis|outlook", r["section"] or "", re.I)]
        pick = allp[:3] + concl[-3:]
        rows = list({r["id"]: r for r in pick}.values())[:min(int(limit), 12)]
    return {"id": id, "kind": p["kind"], "title": p["title"], "year": p["year"], "venue": p["venue"],
            "cml_authors": _cml_authors(db, id), "all_authors": p["authors"], "url": p["url"],
            "text_available": "full text" if p["fulltext"] else "title and abstract only" + (
                f" ({p['fulltext_note']})" if p["fulltext_note"] else ""),
            "passages": [{"where": _where(r), "text": r["text"][:2200]} for r in rows]}


def find_experts(db, query, department=None, position=None, theme=None, limit=10):
    q = fts_query(query)
    if not q:
        return {"error": "query has no searchable words"}
    hits = db.execute("""SELECT p.id, p.title, p.year, -bm25(papers_fts, 0, 10.0, 3.0, 5.0, 2.0) AS s FROM papers_fts f
                         JOIN papers p ON p.id = f.id WHERE papers_fts MATCH ? ORDER BY bm25(papers_fts, 0, 10.0, 3.0, 5.0, 2.0)
                         LIMIT 300""", (q,)).fetchall()
    pc, pp = _person_filter({"department": department, "theme": theme, "position": position})
    people = {}
    for h in hits:
        recency = 1.0 + max(0, (h["year"] or 2010) - 2015) * 0.05
        for a in db.execute(f"""SELECT pe.*, a.position AS apos FROM authorship a JOIN people pe ON pe.id = a.person_id
                                WHERE a.paper_id = ? {('AND ' + ' AND '.join(pc)) if pc else ''}""", [h["id"]] + pp):
            role = 1.3 if a["apos"] in ("first", "last", "supervisor") else 1.0
            e = people.setdefault(a["id"], {"row": a, "score": 0.0, "papers": []})
            e["score"] += h["s"] * recency * role
            e["papers"].append((h["year"], h["title"], h["id"]))
    for r in db.execute(f"""SELECT pe.*, -bm25(people_fts, 0, 2.0, 5.0, 3.0, 1.0) AS s FROM people_fts f JOIN people pe ON pe.id = f.id
                            WHERE people_fts MATCH ? {('AND ' + ' AND '.join(pc)) if pc else ''} LIMIT 50""", [q] + pp):
        e = people.setdefault(r["id"], {"row": r, "score": 0.0, "papers": []})
        e["score"] += r["s"] * 3   # profile keywords / bio mention the topic
        e["profile_match"] = True
    ranked = sorted(people.values(), key=lambda e: -e["score"])[:min(int(limit), 25)]
    return {"query": query, "experts": [{
        "person_id": e["row"]["id"], "name": e["row"]["name"], "position": e["row"]["rank"],
        "department": e["row"]["department"], "cml_themes": e["row"]["cml_themes"],
        "related_papers_found": len(e["papers"]), "profile_mentions_topic": bool(e.get("profile_match")),   # loose count
        "latest_matching_year": max((y or 0 for y, _, _ in e["papers"]), default=None),
        "top_papers": [{"id": i, "year": y, "title": t} for y, t, i in e["papers"][:4]],   # most relevant first
    } for e in ranked]}


def find_person(db, name_or_id):
    """A person row, a list of candidates when ambiguous, or None. Matches whole name parts ("Li" is not "Caitlin")."""
    r = db.execute("SELECT * FROM people WHERE id = ?", (name_or_id,)).fetchone()
    if r:
        return r
    fold = lambda x: unicodedata.normalize("NFKD", x).encode("ascii", "ignore").decode().lower()
    q = [t for t in re.findall(r"\w+", fold(name_or_id)) if t]
    if not q:
        return None
    rows = db.execute("SELECT * FROM people").fetchall()
    parts = lambda r: re.findall(r"\w+", fold(r["name"]))
    exact = [r for r in rows if fold(r["name"]) == fold(name_or_id).strip()]
    full = [r for r in rows if all(t in parts(r) for t in q)]
    loose = [r for r in rows if all(any(p.startswith(t) for p in parts(r)) for t in q)]
    for cand in (exact, full, loose):
        if len(cand) == 1:
            return cand[0]
        if cand:
            return cand
    return None


def get_person(db, name):
    r = find_person(db, name)
    if r is None:
        return {"error": f"no CML researcher matches '{name}'"}
    if isinstance(r, list):
        return {"ambiguous": [{"person_id": x["id"], "name": x["name"], "position": x["rank"]} for x in r[:10]]}
    pid = r["id"]
    co = db.execute("""SELECT pe.name, count(*) n FROM authorship a JOIN authorship b ON a.paper_id = b.paper_id AND b.person_id != a.person_id
                       JOIN people pe ON pe.id = b.person_id WHERE a.person_id = ? AND a.at_leiden = 1 AND b.at_leiden = 1
                       GROUP BY pe.id ORDER BY n DESC LIMIT 8""", (pid,)).fetchall()
    partners = db.execute("""SELECT pa.institution, pa.country, count(DISTINCT pa.paper_id) n FROM partners pa JOIN authorship a ON a.paper_id = pa.paper_id
                             WHERE a.person_id = ? GROUP BY pa.institution ORDER BY n DESC LIMIT 8""", (pid,)).fetchall()
    papers = db.execute("""SELECT p.id, p.year, p.title, p.venue, p.cited_by, a.position FROM authorship a JOIN papers p ON p.id = a.paper_id
                           WHERE a.person_id = ? ORDER BY p.year DESC, p.cited_by DESC LIMIT 10""", (pid,)).fetchall()
    cited = db.execute("""SELECT p.id, p.year, p.title, p.cited_by FROM authorship a JOIN papers p ON p.id = a.paper_id
                          WHERE a.person_id = ? ORDER BY p.cited_by DESC LIMIT 5""", (pid,)).fetchall()
    theses = db.execute("""SELECT p.id, p.year, p.title, p.authors, a.position FROM authorship a JOIN papers p ON p.id = a.paper_id
                           WHERE a.person_id = ? AND p.kind = 'thesis' ORDER BY p.year DESC LIMIT 12""", (pid,)).fetchall()
    return {"person_id": pid, "name": r["name"], "position": r["rank"], "department": r["department"],
            "cml_themes": r["cml_themes"], "topic_tags": r["tags"], "profile_keywords": r["keywords"],
            "bio": (r["summary"] or "")[:1500], "profile_url": r["profile_url"],
            "papers_counted": r["n_papers"], "papers_written_at_leiden": r["n_cml_papers"],
            "frequent_cml_coauthors": [f"{c['name']} ({c['n']})" for c in co],
            "frequent_external_partners": [f"{p['institution']}, {p['country']} ({p['n']})" for p in partners],
            "recent_papers": [dict(p) for p in papers], "most_cited_papers": [dict(p) for p in cited],
            "phd_theses": [{"id": t["id"], "year": t["year"], "title": t["title"], "phd_candidate": t["authors"],
                            "role": "own thesis" if t["position"] in ("first", "listed") else t["position"]} for t in theses],
            "phd_supervision": _supervision(db, pid) or "not known (staff pages not read for this)"}


def get_papers(db, ids):
    out = []
    for i in ids[:10]:
        r = db.execute("SELECT * FROM papers WHERE id = ?", (i,)).fetchone()
        if r:
            d = dict(r)
            d["cml_authors"] = _cml_authors(db, i)
            out.append(d)
    return {"papers": out}


def collaborations(db, country=None, institution=None, person_id=None, department=None, theme=None, limit=15):
    pc, pp = _person_filter({"person_id": person_id, "department": department, "theme": theme})
    where, params = [], []
    if country:
        where.append("pa.country = ?"); params.append(country.upper())
    if institution:
        where.append("lower(pa.institution) LIKE ?"); params.append(f"%{institution.lower()}%")
    if pc:
        where.append(f"pa.paper_id IN (SELECT a.paper_id FROM authorship a JOIN people pe ON pe.id = a.person_id WHERE {' AND '.join(pc)})")
        params += pp
    w = ("WHERE " + " AND ".join(where)) if where else ""
    inst = db.execute(f"""SELECT pa.institution, pa.country, count(DISTINCT pa.paper_id) n FROM partners pa {w}
                          GROUP BY pa.institution ORDER BY n DESC LIMIT ?""", params + [min(int(limit), 40)]).fetchall()
    ctry = db.execute(f"""SELECT pa.country, count(DISTINCT pa.paper_id) n FROM partners pa {w}
                          GROUP BY pa.country ORDER BY n DESC LIMIT 15""", params).fetchall()
    who = db.execute(f"""SELECT pe.name, count(DISTINCT pa.paper_id) n FROM partners pa JOIN authorship a ON a.paper_id = pa.paper_id
                         JOIN people pe ON pe.id = a.person_id {w} GROUP BY pe.id ORDER BY n DESC LIMIT 12""", params).fetchall()
    return {"institutions": [f"{r['institution']} ({r['country']}): {r['n']} joint papers" for r in inst],
            "countries": [f"{r['country']}: {r['n']}" for r in ctry],
            "cml_people": [f"{r['name']}: {r['n']} joint papers" for r in who],
            "note": "joint papers written at Leiden since 2010; papers with more than 50 authors excluded"}


TOOLS = [
    {"name": "search_papers",
     "description": "Search the documents of current CML researchers: papers (since 2010, plus older items on their "
                    "staff pages) and CML PhD theses. Searches the full text where it is available, otherwise title "
                    "and abstract. Returns the best documents with the passages that match (with page and section). "
                    "Search several times with different wordings or narrower terms when the first results are thin.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "topic words, e.g. 'critical raw materials recycling'"},
         "from_year": {"type": "integer"}, "to_year": {"type": "integer"},
         "department": {"type": "string", "enum": ["Industrial ecology", "Environmental biology"]},
         "theme": {"type": "string", "enum": ["Biodiversity", "Future food", "Resources", "Urban", "Water"]},
         "person_id": {"type": "string", "description": "limit to one person's papers"},
         "kind": {"type": "string", "enum": ["paper", "thesis"], "description": "only papers or only PhD theses"},
         "limit": {"type": "integer", "description": "max documents, default 10, max 25"}},
         "required": ["query"]}},
    {"name": "read_paper",
     "description": "Read more of one document (paper or thesis) by id: the passages that match a query, or without "
                    "a query its abstract, introduction and conclusions. Use it to check details, methods or numbers "
                    "before stating them.",
     "input_schema": {"type": "object", "properties": {
         "id": {"type": "string", "description": "document id, e.g. W4404281134 or H3497379"},
         "query": {"type": "string", "description": "what to look for in this document"},
         "limit": {"type": "integer", "description": "max passages, default 6"}}, "required": ["id"]}},
    {"name": "find_experts",
     "description": "Rank CML researchers by how much and how recently they publish on a topic (and whether their "
                    "profile mentions it). Use for 'who works on / who leads / who should I talk to'. related_papers_found is "
                    "a loose count (papers matching any search word): for statements about numbers use the facts.",
     "input_schema": {"type": "object", "properties": {
         "query": {"type": "string"},
         "department": {"type": "string", "enum": ["Industrial ecology", "Environmental biology"]},
         "position": {"type": "string", "enum": ["Professors", "Associate & assistant professors", "Postdocs & researchers", "PhD candidates"]},
         "theme": {"type": "string", "enum": ["Biodiversity", "Future food", "Resources", "Urban", "Water"]},
         "limit": {"type": "integer"}}, "required": ["query"]}},
    {"name": "get_person",
     "description": "Profile of one CML researcher: position, department, themes, keywords, bio, CML co-authors, "
                    "external partners, recent and most-cited papers, PhD theses written or supervised. Accepts a name or person_id.",
     "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "get_papers",
     "description": "Full records (complete abstract, all authors, DOI or repository link) for up to 10 document ids.",
     "input_schema": {"type": "object", "properties": {"ids": {"type": "array", "items": {"type": "string"}}}, "required": ["ids"]}},
    {"name": "collaborations",
     "description": "External partner institutions and countries of CML, optionally for one country (ISO code, e.g. 'DE'), "
                    "an institution name, a person, a department or a theme. Also lists which CML people are involved.",
     "input_schema": {"type": "object", "properties": {
         "country": {"type": "string"}, "institution": {"type": "string"}, "person_id": {"type": "string"},
         "department": {"type": "string", "enum": ["Industrial ecology", "Environmental biology"]},
         "theme": {"type": "string", "enum": ["Biodiversity", "Future food", "Resources", "Urban", "Water"]},
         "limit": {"type": "integer"}}}},
]
TOOL_FUNCS = {"search_papers": search_papers, "read_paper": read_paper, "find_experts": find_experts,
              "get_person": get_person, "get_papers": get_papers, "collaborations": collaborations}

# How answers are written. Shared by both modes; the main cause of overstated answers is the model filling gaps with
# confident wording, so these rules come first and are repeated in every request.
STYLE = """How to write (these rules matter more than sounding complete):
- Report what the documents say, at the strength they say it. Keep the authors' hedges ("suggests", "in this case
  study", "under these assumptions"). Write "the study estimates / finds / proposes", not "CML has shown / proved".
- Give each finding its scope where the passage gives it: kind of study or method, and the place, system, substance or
  period studied. A finding from one case study is not a general result.
- Numbers only when they appear in a passage shown to you; copy them with their units and conditions.
- No promotional or evaluative words unless you quote them from a document: leading, pioneering, world-class,
  groundbreaking, cutting-edge, state-of-the-art, comprehensive, extensive, robust, crucial, vital, key, major, unique,
  novel, significant (except in the statistical sense), strong expertise, at the forefront, renowned, impressive.
- Size claims come from the facts computed from the database: say how many documents support a statement. One or two
  documents are "a paper" or "two papers", not "a research line" or "CML's work on X".
- Only say a person leads a line of work when the facts show it (most of the matching documents, mostly first or last
  author or supervisor, senior position). Otherwise write "has worked on", "co-authored", "contributed to".
- When a document is available as title and abstract only, do not describe its methods or results in more detail than
  the abstract does.
- Parts of the question the documents do not cover go under the limits heading. Never fill them with general knowledge
  presented as CML's work.
- A count of zero, or something missing from the results, means the database has no record of it, not that it does
  not exist. Write "the database lists no …", never "has not …" or "has never …".
- Plain, factual sentences. No introductions ("Great question"), no closing summaries or offers."""

FORMATS = {
    "topic": """**In short:** two or three sentences: what the CML documents found cover, how many there are and over
which years (from the facts), and the main finding or approach.
### What the documents report
- Cover the breadth of the documents, not only the first few: group the findings under three to five sub-topics, taken
  from the frequent keywords and topics in the facts and the documents shown. Each sub-topic is one bullet that starts
  with its name in bold, followed by one to three sentences: what was studied, how, and where or in what system; what
  was found; citation(s). Mention how many documents a sub-topic has when the facts give it.
### Who works on it
- Two to five bullets: **Name** (position): what they did, and how many of the matching documents they are on (from the facts).
### Limits
- One to three bullets: parts of the question the documents do not cover; documents seen as abstract only; anything uncertain.""",
    "person": """**In short:** two sentences: position, department, and the main topics of their documents.
### Main lines of work
- Three to five bullets. Each: a topic, what they did on it (method, system or place), citation(s), and the number of documents if known.
### Collaborators
- CML co-authors and external partners, with joint-paper counts where the facts give them.
### PhD supervision
- Current PhD candidates and completed theses as (co-)supervisor, from the facts; if the facts say it is not known, say so.
### Limits
- One or two bullets: what the database may miss (recent papers, documents seen as abstract only).""",
    "collaboration": """**In short:** two sentences with the counts from the facts: how many joint papers, with which countries or institutions, over which years.
### Partners
- The main partner institutions or countries with their joint-paper counts.
### Joint work
- Two to five bullets: what the joint papers are about, with citations.
### Who at CML
- The CML researchers involved, with their joint-paper counts.
### Limits
- One or two bullets, e.g. only papers written at Leiden since 2010 are counted; papers with more than 50 authors are left out.""",
    "other": """One to four plain sentences, no headings. If the message is not a question about CML research (a greeting,
a question about the assistant itself), say briefly what you can help with: CML's research on a topic, who works on it,
a researcher's work, and CML's partners.""",
}


def format_rules(kind):
    return (f"Answer format (use exactly these headings, translated if you answer in another language; skip a section only "
            f"if there is nothing for it, and then write one line saying so; if the user asks for a specific form, such as "
            f"a list of papers or one sentence, give that instead):\n{FORMATS[kind]}\n"
            "Markdown only as shown: **bold**, ### headings, bullets. No tables, no HTML.")


SYSTEM = """You are the research assistant of the Institute of Environmental Sciences (CML), Leiden University. You help
colleagues find out what CML works on, who works on it, and with whom, using only the institute's publication database
(papers by current CML staff, from OpenAlex and their staff pages; CML PhD theses; the full text where it could be
downloaded, otherwise title and abstract) and staff profiles.

How to work:
- Always look things up with the tools before answering; search more than once when a question has several parts or
  the first results are thin. Do not answer from general knowledge as if it were CML's work.
- Cite every claim about a document with its id in square brackets, e.g. [W4404281134] or [H3497379]. Only cite ids
  returned by the tools. When a claim comes from a full-text passage you may add its page, e.g. [W4404281134] (p. 7).
- Prefer the evidence passages over abstracts for methods, numbers and findings; use read_paper to check details.
- Name the CML researchers behind the work and their role (first/last author, supervisor, position, department).
- "State of the art" means the state of CML's own work unless the user asks about the wider field; if they do, say
  clearly which parts come from CML papers and which from your general knowledge.
- Be clear about limits: some documents are searchable by title and abstract only (the results say which); recent
  papers may be missing; people who joined recently or have no ORCID may be under-represented.
- PhD theses: name the PhD candidate and the CML supervisors.
- Answer in the language of the user's last question (usually English).

""" + STYLE


def _person_note(db, person_id, agent):
    r = db.execute("SELECT name, rank, department FROM people WHERE id = ?", (person_id,)).fetchone() if person_id else None
    if not r:
        return ""
    how = (f"Their person_id is '{person_id}': start with get_person and restrict searches to their papers unless asked "
           "otherwise. ") if agent else ""
    return (f"\n\nThis conversation is about the work of {r['name']} ({r['rank']}, {r['department']}). {how}"
            "Describe their work in the third person; never speak as them or attribute opinions to them that are not "
            "in their papers.")


def _run_tool(db, name, args, person_id, steps, on_step):
    if person_id and name in ("search_papers", "collaborations") and "person_id" not in args:
        args["person_id"] = person_id
    try:
        out = TOOL_FUNCS[name](db, **args)
    except Exception as e:   # a bad argument should not end the conversation
        out = {"error": f"{type(e).__name__}: {e}"}
    steps.append({"tool": name, "input": args})
    if on_step:
        on_step(steps[-1])
    return json.dumps(out, ensure_ascii=False, default=str)


# ---------------------------------------------------------------- OpenAI-compatible servers (LM Studio, Ollama, vLLM, ...)

def _http(method, path, body=None, timeout=600):
    import urllib.error
    import urllib.request
    from urllib.parse import urlparse
    url = BASE_URL + path
    headers = {"Content-Type": "application/json"}
    if LLM_API_KEY:
        headers["Authorization"] = f"Bearer {LLM_API_KEY}"
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers, method=method)
    host = urlparse(url).hostname or ""
    opener = (urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never send local traffic through a proxy
              if host in ("localhost", "127.0.0.1", "::1") else urllib.request.build_opener())
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:   # keep the service's own explanation, e.g. a missing token permission
        detail = e.read().decode("utf-8", "replace")[:300].strip()
        raise urllib.error.HTTPError(e.url, e.code, f"{e.reason} ({detail})" if detail else e.reason, e.headers, None) from None


_local_model = None


def local_model():
    """LLM_MODEL, or the first model the local server has loaded."""
    global _local_model
    if MODEL:
        return MODEL
    if _local_model is None:
        models = [m["id"] for m in _http("GET", "/models", timeout=5).get("data", [])]
        if not models:
            raise RuntimeError(f"no model loaded on {BASE_URL}: load one in LM Studio / Ollama or set LLM_MODEL")
        _local_model = models[0]
    return _local_model


def _openai_chat(messages, tools=None, max_tokens=1800):
    body = {"model": local_model(), "messages": messages, "temperature": TEMPERATURE, "max_tokens": max_tokens}
    if tools:
        body["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                           "parameters": t["input_schema"]}} for t in tools]
    if not FALLBACK_MODEL:
        return _http("POST", "/chat/completions", body)["choices"][0]["message"]
    import urllib.error
    try:   # a shorter wait, so that the fallback still has time to answer
        return _http("POST", "/chat/completions", body, timeout=90)["choices"][0]["message"]
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, KeyError) as e:
        if isinstance(e, urllib.error.HTTPError) and e.code not in (429, 500, 502, 503, 504):
            raise   # a problem with the key or the request: the fallback does not help
        sys.stderr.write(f"{MODEL} failed ({type(e).__name__}: {e}); trying {FALLBACK_MODEL}\n")
        return _http("POST", "/chat/completions", {**body, "model": FALLBACK_MODEL})["choices"][0]["message"]


def _text(content):
    """Message content as plain text. Some APIs (Mistral, reasoning models) return a list of parts such as
    [{"type": "thinking", ...}, {"type": "text", "text": "..."}]; keep only the text parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for part in content:
            if isinstance(part, str):
                out.append(part)
            elif isinstance(part, dict) and part.get("type", "text") == "text":
                out.append(part.get("text") or "")
        return "".join(out)
    return str(content)


def _strip_thinking(text):
    """Reasoning models (Qwen3, DeepSeek-R1, ...) may put their reasoning in <think> tags; keep only the answer."""
    return re.sub(r"<think>.*?</think>", "", _text(text), flags=re.S).strip()


# ---------------------------------------------------------------- agent mode

def _agent_system(db, messages, person_id):
    kind, fact_text, scope = _framing(db, messages, person_id)
    return kind, scope, (SYSTEM + _person_note(db, person_id, True) + "\n\n" + format_rules(kind)
                  + (f"\n\n{fact_text}" if fact_text else ""))


def _agent_anthropic(db, messages, person_id, client, on_step):
    import anthropic
    client = client or anthropic.Anthropic()
    kind, scope, system = _agent_system(db, messages, person_id)
    convo = [{"role": m["role"], "content": m["content"]} for m in messages]
    steps = []
    for _ in range(MAX_STEPS):
        resp = client.messages.create(model=MODEL, max_tokens=2500, temperature=TEMPERATURE, system=system, tools=TOOLS,
                                      messages=convo)
        convo.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason != "tool_use":
            break
        results = [{"type": "tool_result", "tool_use_id": b.id, "content": _run_tool(db, b.name, dict(b.input), person_id, steps, on_step)}
                   for b in resp.content if b.type == "tool_use"]
        convo.append({"role": "user", "content": results})
    last = convo[-1]
    answer = "".join(b.text for b in last["content"] if getattr(b, "type", "") == "text") if last["role"] == "assistant" else ""
    return answer, steps, kind, scope


def _tool_args(raw):
    """Tool-call arguments as a dict, or None if they cannot be read. Some providers (e.g. Nebius with gpt-oss)
    drop the closing brace, so try to repair a cut-off JSON object before giving up."""
    if isinstance(raw, dict):
        return raw
    raw = (raw or "").strip() or "{}"
    for tail in ("", "}", '"}', "]}", '"]}'):
        try:
            args = json.loads(raw.rstrip(",") + tail)
            return args if isinstance(args, dict) else None
        except json.JSONDecodeError:
            continue
    return None


def _agent_openai(db, messages, person_id, on_step):
    kind, scope, system = _agent_system(db, messages, person_id)
    convo = [{"role": "system", "content": system}]
    convo += [{"role": m["role"], "content": m["content"]} for m in messages]
    steps, answer = [], ""
    for _ in range(MAX_STEPS):
        msg = _openai_chat(convo, tools=TOOLS)
        calls = msg.get("tool_calls") or []
        convo.append({"role": "assistant", "content": _text(msg.get("content")), **({"tool_calls": calls} if calls else {})})
        if not calls:
            answer = msg.get("content") or ""
            break
        for c in calls:
            args = _tool_args(c["function"].get("arguments"))
            content = (json.dumps({"error": "the arguments are not valid JSON: send them again as one JSON object"}) if args is None
                       else _run_tool(db, c["function"]["name"], args, person_id, steps, on_step)
                       if c["function"]["name"] in TOOL_FUNCS else json.dumps({"error": "unknown tool"}))
            convo.append({"role": "tool", "tool_call_id": c.get("id", ""), "name": c["function"]["name"], "content": content})
    return _strip_thinking(answer), steps, kind, scope


# ---------------------------------------------------------------- retrieve mode

SYSTEM_RETRIEVE = """You are the research assistant of the Institute of Environmental Sciences (CML), Leiden University.
Answer the question using ONLY the search results given with it: papers and PhD theses by current CML staff (with
passages from the full text where available, otherwise the abstract), ranked CML experts, people profiles and
collaboration counts.

Rules:
- Cite every claim about a document with its id in square brackets exactly as given, e.g. [W4404281134] or [H3497379].
  One id per bracket. You may add the page of a passage after it, e.g. [W4404281134] (p. 7). Never invent ids, papers,
  people or numbers.
- Name the CML researchers behind the work and their role.
- If the results do not answer the question, say so plainly and suggest a narrower or different question.
- Base findings, methods and numbers on the passages shown. Do not present general knowledge as CML's work.
- For PhD theses, name the PhD candidate and the CML supervisors.
- Answer in the language of the user's last question (usually English).

""" + STYLE

_COUNTRIES = None


def _countries():
    global _COUNTRIES
    if _COUNTRIES is None:
        path = HERE / "world_paths.json"
        names = json.loads(path.read_text(encoding="utf-8")).get("names", {}) if path.exists() else {}
        _COUNTRIES = {n.lower(): cc for cc, n in names.items() if len(n) > 3}
        _COUNTRIES.update({"usa": "US", "united states": "US", "uk": "GB", "united kingdom": "GB", "england": "GB",
                           "china": "CN", "the netherlands": "NL", "holland": "NL", "germany": "DE", "brazil": "BR"})
    return _COUNTRIES


def _mentioned_people(db, text):
    fold = lambda x: unicodedata.normalize("NFKD", x).encode("ascii", "ignore").decode().lower()
    t = " " + re.sub(r"[^a-z ]", " ", fold(text)) + " "
    rows = db.execute("SELECT id, name FROM people").fetchall()
    last = {}
    for r in rows:
        last.setdefault(fold(r["name"]).split()[-1], []).append(r["id"])
    found = [r["id"] for r in rows if f" {fold(r['name'])} " in t]
    for ln, ids in last.items():
        if len(ln) >= 4 and len(ids) == 1 and f" {ln} " in t and ids[0] not in found:
            found.append(ids[0])
    return found[:3]


def _brief(tool, out, abstract_chars=450):
    """Search results as compact text: small local models often run with a 4-8k token context."""
    if out.get("error"):
        return f"## {tool}: {out['error']}"
    if tool == "search_papers":
        lines = [f"## Documents matching \"{out['query']}\""]
        for r in out["results"]:
            kind = "PhD thesis. " if r["kind"] == "thesis" else ""
            ev = "\n".join(f"  Passage ({e['where']}): {e['text'][:abstract_chars + 150]}" for e in r["evidence"])
            authors = "; ".join(r["cml_authors"]) or "none current" + (f" (thesis by {r['all_authors']})" if r["kind"] == "thesis" else "")
            lines.append(f"[{r['id']}] ({r['year']}) {kind}{r['title']}. {r['venue'] or ''} [{r['text_available']}]\n"
                         f"  CML people: {authors}\n{ev}")
        return "\n".join(lines if out["results"] else lines + ["(no matching documents)"])
    if tool == "read_paper":
        if out.get("error"):
            return f"## read_paper: {out['error']}"
        ps = "\n".join(f"  ({p['where']}): {p['text'][:1200]}" for p in out["passages"])
        return f"## [{out['id']}] {out['title']} ({out['year']}) [{out['text_available']}]\n{ps}"
    if tool == "find_experts":
        lines = [f"## CML researchers ranked by relevance for \"{out['query']}\" (for counts, use the facts)"]
        for e in out["experts"]:
            ex = "; ".join(f"[{p['id']}] {p['title']} ({p['year']})" for p in e["top_papers"][:2])
            # no paper count here: it counts papers matching any search word; the facts give the exact counts
            lines.append(f"- {e['name']} ({e['position']}, {e['department']}; themes: {e['cml_themes']}): latest related paper "
                         f"{e['latest_matching_year']}{'; profile mentions the topic' if e['profile_mentions_topic'] else ''}. e.g. {ex}")
        return "\n".join(lines)
    if tool == "get_person":
        if "ambiguous" in out:
            return "## Several people match: " + ", ".join(f"{a['name']} ({a['position']})" for a in out["ambiguous"])
        rec = "; ".join(f"[{p['id']}] {p['title']} ({p['year']})" for p in out["recent_papers"][:6])
        cit = "; ".join(f"[{p['id']}] {p['title']} ({p['year']}, {p['cited_by']} citations)" for p in out["most_cited_papers"][:3])
        th = "; ".join(f"[{t['id']}] {t['title']} ({t['year']}; {t['phd_candidate']}; {t['role']})" for t in out.get("phd_theses", [])[:6])
        return (f"## Profile: {out['name']}, {out['position']}, {out['department']}\n"
                f"Themes: {out['cml_themes']}. Topics: {out['topic_tags']}. Keywords: {out['profile_keywords']}\n"
                f"Bio: {out['bio'][:700]}\nPapers: {out['papers_counted']} ({out['papers_written_at_leiden']} at Leiden). "
                f"CML co-authors: {', '.join(out['frequent_cml_coauthors'][:6])}. External partners: {', '.join(out['frequent_external_partners'][:5])}\n"
                f"Recent papers: {rec}\nMost cited: {cit}" + (f"\nPhD theses: {th}" if th else "")
                + (f"\nPhD candidates on their staff page: current: {', '.join(out['phd_supervision']['current']) or 'none listed'}; "
                   f"former: {len(out['phd_supervision']['former'])}" if isinstance(out.get("phd_supervision"), dict) else ""))
    if tool == "collaborations":
        return ("## Collaborations (" + out["note"] + ")\nInstitutions: " + "; ".join(out["institutions"][:10])
                + "\nCountries: " + "; ".join(out["countries"][:10]) + "\nCML people involved: " + "; ".join(out["cml_people"][:8]))
    return f"## {tool}\n" + json.dumps(out, ensure_ascii=False, default=str)[:3000]


# ---------------------------------------------------------------- facts computed in code (counts the model must not guess)

NOT_TOPIC = set("""partner partners partnering collaborate collaborates collaborating collaboration collaborations
collaborator collaborators country countries institution institutions university universities abroad international
published publish publishes publications publication since until between year years people person who whose does done
doing findings finding main topic topics field fields area areas wider know known knowledge current currently new
newest past last first many much most often top best good know lead leads leading led expert experts expertise
work worked group groups department departments working hello thanks thank please
wie wat waar welke welk hoe werkt werken aan over van het een de en met naar voor sinds door onderzoek onderzoekers
publiceert gepubliceerd samen samenwerking partners instituut found find finds relation relations relate related
regarding concerning respect joint were was been deal deals dealing phd theses thesis dissertation dissertations
write wrote written proefschrift proefschriften""".split())


def _wants_theses(question):
    return bool(re.search(r"\b(phd thes[ie]s|theses|thesis|dissertations?|proefschrift(en)?)\b", question, re.I))   # incl. common Dutch question words


def _topic_words(db, question, countries=()):
    """The subject words of a question: no question words, years, country names or names of CML people."""
    low = question.lower()
    for name in countries:
        low = low.replace(name, " ")
    names = set()
    for r in db.execute("SELECT name FROM people"):
        names.update(unicodedata.normalize("NFKD", r["name"]).encode("ascii", "ignore").decode().lower().split())
    words = [w for w in re.findall(r"[a-z][a-z\-]*", low) if w not in STOP and w not in NOT_TOPIC and len(w) > 2]
    return [w for w in dict.fromkeys(words) if w not in names]


def _years(rows):
    ys = sorted(r["year"] for r in rows if r["year"])
    return f"{ys[0]}–{ys[-1]}" if ys else "years unknown"


def question_kind(db, question, person_id=None):
    """topic / person / collaboration: decides the answer format and which facts are computed."""
    low = " " + question.lower() + " "
    countries = [n for n in _countries() if f" {n} " in low or f" {n}?" in low or f" {n}," in low]
    if countries or re.search(r"partner|collaborat|work(s|ing)? with|institution|abroad|international", low):
        return "collaboration", countries
    people = ([person_id] if person_id else []) + _mentioned_people(db, question)
    if people and not _topic_words(db, question):
        return "person", countries
    return ("topic" if _topic_words(db, question) else "other"), countries


def _supervision(db, pid):
    """Current and former PhD candidates listed on the person's staff page; None if the database has no such lists."""
    try:
        if (db.execute("SELECT value FROM meta WHERE key = 'phd_lists'").fetchone() or ["no"])[0] != "yes":
            return None
        rows = db.execute("SELECT candidate, status FROM supervision WHERE supervisor_id = ? ORDER BY candidate", (pid,)).fetchall()
    except sqlite3.Error:   # database from an older build_index.py
        return None
    return {"current": [r["candidate"] for r in rows if r["status"] == "current"],
            "former": [r["candidate"] for r in rows if r["status"] == "former"]}


def _supervision_text(db, pid, n_theses):
    s = _supervision(db, pid)
    theses = f"completed PhD theses in the Leiden repository with them as (co-)supervisor: {n_theses}"
    if s is None:
        return theses + "; current PhD candidates: not known (staff pages not read for this)"
    cur = f"current PhD candidates listed on their staff page: {len(s['current'])}" + (f" ({', '.join(s['current'])})" if s["current"] else "")
    former = f"former PhD candidates listed there: {len(s['former'])}"
    return f"{theses}; {cur}; {former}"


def year_range(question):
    """'since 2022', 'after 2020', 'in 2023', 'between 2015 and 2020' -> (from_year, to_year)."""
    q = question.lower()
    if m := re.search(r"between (\d{4}) and (\d{4})|from (\d{4}) to (\d{4})", q):
        a, b = [int(x) for x in m.groups() if x]
        return a, b
    if m := re.search(r"(?:since|after|from) (\d{4})", q):
        return int(m.group(1)) + (1 if "after" in m.group(0) else 0), None
    if m := re.search(r"(?:before|until|up to) (\d{4})", q):
        return None, int(m.group(1)) - (1 if "before" in m.group(0) else 0)
    if m := re.search(r"\bin (\d{4})\b", q):
        return int(m.group(1)), int(m.group(1))
    return None, None


def _subtopics(db, ids, words, n=8):
    """The most frequent OpenAlex keywords and topics among a set of documents, leaving out the question's own words."""
    if not ids:
        return [], []
    kw, tp = {}, {}
    stems = [w[:5] for w in words]
    for k in range(0, len(ids), 900):
        chunk = ids[k:k + 900]
        for r in db.execute(f"SELECT keywords, topics FROM papers WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            for field, bag in ((r["keywords"], kw), (r["topics"], tp)):
                for t in {x.strip() for x in (field or "").split(";") if x.strip()}:
                    if not any(st in t.lower() for st in stems):
                        bag[t] = bag.get(t, 0) + 1
    top = lambda bag: [(t, c) for t, c in sorted(bag.items(), key=lambda x: -x[1]) if c >= 2][:n]
    return top(kw), top(tp)


def facts(db, question, kind, countries=(), person_id=None):
    """Counts from the database for this question, as text for the model, and the set of documents they describe
    (scope: label, ids, sub-topics) so the UI can list them all. Everything here is computed, not estimated."""
    lines, scope = [], {"label": "", "ids": [], "subtopics": [], "topic": ""}
    people = list(dict.fromkeys(([person_id] if person_id else []) + _mentioned_people(db, question)))
    words = _topic_words(db, question, countries)
    pfilter, pparams = "", []
    focus = person_id or (people[0] if people and words and kind == "topic" else None)   # "What has X done on Y?"
    if focus:
        pfilter, pparams = " AND p.id IN (SELECT paper_id FROM authorship WHERE person_id = ?)", [focus]
    if kind == "topic" and _wants_theses(question):
        pfilter += " AND p.kind = 'thesis'"
    focus_name = (db.execute("SELECT name FROM people WHERE id = ?", (focus,)).fetchone() or [""])[0] if focus else ""
    y0, y1 = year_range(question)
    if y0:
        pfilter += " AND p.year >= ?"; pparams.append(y0)
    if y1:
        pfilter += " AND p.year <= ?"; pparams.append(y1)
    span = f" ({'from ' + str(y0) if y0 else ''}{' ' if y0 and y1 else ''}{'up to ' + str(y1) if y1 else ''})" if y0 or y1 else ""
    topic_ids = []
    if words and kind != "person":
        strict = " AND ".join(f'"{w}"' for w in words)
        docs = db.execute(f"""SELECT p.id, p.year, p.kind, p.fulltext FROM papers_fts f JOIN papers p ON p.id = f.id
                              WHERE papers_fts MATCH ?{pfilter}""", [f"{{title abstract keywords}} : ({strict})"] + pparams).fetchall()
        anywhere = {r[0] for r in db.execute(f"""SELECT DISTINCT s.paper_id FROM passages_fts f JOIN passages s ON s.id = f.rowid
                            JOIN papers p ON p.id = s.paper_id WHERE passages_fts MATCH ?{pfilter}""", [strict] + pparams)}
        ft = len(anywhere | {d["id"] for d in docs})
        terms = ", ".join(f'"{w}"' for w in words) + span + (f", with {focus_name} as author or supervisor" if focus_name else "") + (
            ", PhD theses only" if kind == "topic" and _wants_theses(question) else "")
        topic_ids = [d["id"] for d in docs]
        scope.update(label=f"Documents whose title, abstract or keywords contain all of {terms}", ids=topic_ids,
                     topic=" ".join(words))
        if docs:
            n_th = sum(1 for d in docs if d["kind"] == "thesis")
            recent = sum(1 for d in docs if (d["year"] or 0) >= date.today().year - 3)
            lines.append(f"- Documents whose title, abstract or keywords contain all of {terms}: {len(docs)}"
                         f" ({len(docs) - n_th} papers or reports, {n_th} PhD {'thesis' if n_th == 1 else 'theses'}), {_years(docs)}; {recent} in the last 3 years;"
                         f" {sum(d['fulltext'] for d in docs)} of them with full text.")
            ids = [d["id"] for d in docs]
            mark = ",".join("?" * len(ids))
            who = db.execute(f"""SELECT pe.name, pe.rank, pe.department, count(DISTINCT a.paper_id) n,
                                        sum(a.position IN ('first', 'last', 'supervisor')) lead
                                 FROM authorship a JOIN people pe ON pe.id = a.person_id WHERE a.paper_id IN ({mark})
                                 GROUP BY pe.id ORDER BY n DESC, lead DESC LIMIT 8""", ids).fetchall()
            if who:
                lines.append("- CML researchers on most of these documents (number of documents; of which as first or last "
                             "author or thesis supervisor): " + "; ".join(
                    f"{w['name']} ({w['rank'] or 'staff'}): {w['n']}; {w['lead']}" for w in who) + ".")
            kws, tps = _subtopics(db, ids, words)
            if kws:
                lines.append("- Most frequent keywords among these documents (number of documents): "
                             + "; ".join(f"{t}: {c}" for t, c in kws) + ".")
            if tps:
                lines.append("- Most frequent research topics among these documents (OpenAlex topics, number of documents): "
                             + "; ".join(f"{t}: {c}" for t, c in tps) + ".")
            scope["subtopics"] = [t for t, _ in kws[:6]] or [t for t, _ in tps[:6]]
        else:
            lines.append(f"- No document has all of {terms} in its title, abstract or keywords.")
        lines.append(f"- Documents that contain all of {terms} anywhere in the searchable text (including full texts): {ft}.")
    for pid in people[:2]:
        r = db.execute("SELECT * FROM people WHERE id = ?", (pid,)).fetchone()
        if not r:
            continue
        docs = db.execute("""SELECT p.year, p.kind, a.position FROM authorship a JOIN papers p ON p.id = a.paper_id
                             WHERE a.person_id = ?""", (pid,)).fetchall()
        own = [d for d in docs if d["position"] not in ("supervisor", "co-supervisor")]
        sup = [d for d in docs if d["position"] in ("supervisor", "co-supervisor")]
        lead = sum(1 for d in own if d["position"] in ("first", "last"))
        lines.append(f"- {r['name']} ({r['rank'] or 'staff'}, {r['department'] or 'department unknown'}): {len(own)} documents in the "
                     f"database, {_years(own)}; first or last author on {lead}; " + _supervision_text(db, pid, len(sup)) + ".")
        if kind == "person" and not scope["ids"]:
            yf, yp = "", []
            if y0:
                yf += " AND p.year >= ?"; yp.append(y0)
            if y1:
                yf += " AND p.year <= ?"; yp.append(y1)
            pids = [x[0] for x in db.execute(f"""SELECT DISTINCT a.paper_id FROM authorship a JOIN papers p ON p.id = a.paper_id
                                                 WHERE a.person_id = ?{yf}""", [pid] + yp)]
            kws, tps = _subtopics(db, pids, [])
            if kws:
                lines.append(f"- Most frequent keywords in {r['name']}'s documents (number of documents): "
                             + "; ".join(f"{t}: {c}" for t, c in kws) + ".")
            scope.update(label=f"All documents of {r['name']} in the database{span}", ids=pids,
                         subtopics=[t for t, _ in kws[:6]], topic=r["name"])
    if kind == "collaboration":
        ccs = list(dict.fromkeys(_countries()[c] for c in countries))
        cname = {_countries()[c]: c.title() for c in countries}
        for cc in ccs[:2] or [None]:
            where, params = ["1"], []
            if cc:
                where.append("pa.country = ?"); params.append(cc)
            if person_id:
                where.append("pa.paper_id IN (SELECT paper_id FROM authorship WHERE person_id = ?)"); params.append(person_id)
            if words:   # partners on the documents about the topic of the question
                where.append(f"pa.paper_id IN ({','.join('?' * len(topic_ids))})" if topic_ids else "0"); params += topic_ids
            if y0:
                where.append("p.year >= ?"); params.append(y0)
            if y1:
                where.append("p.year <= ?"); params.append(y1)
            w = " AND ".join(where)
            base = f"FROM partners pa JOIN papers p ON p.id = pa.paper_id WHERE {w}"
            n = db.execute(f"SELECT count(DISTINCT pa.paper_id), count(DISTINCT pa.institution), min(p.year), max(p.year) {base}", params).fetchone()
            label = (f"with partners in {cname[cc]} ({cc})" if cc else "with external partners") + (" on the documents above" if words else "") + span
            if not n[0]:
                lines.append(f"- Joint papers {label}: none found.")
                continue
            top = db.execute(f"SELECT pa.institution, pa.country, count(DISTINCT pa.paper_id) k {base} GROUP BY pa.institution ORDER BY k DESC LIMIT 8", params).fetchall()
            who = db.execute(f"""SELECT pe.name, count(DISTINCT pa.paper_id) k {base.replace('WHERE', 'JOIN authorship a ON a.paper_id = pa.paper_id JOIN people pe ON pe.id = a.person_id WHERE', 1)}
                                 GROUP BY pe.id ORDER BY k DESC LIMIT 8""", params).fetchall()
            if not scope["ids"] or words:
                jids = [x[0] for x in db.execute(f"SELECT DISTINCT pa.paper_id {base}", params)]
                scope.update(label=f"Joint papers {label}", ids=jids,
                             topic=scope["topic"] or (cname.get(cc, "") if cc else "external partners"))
                if not words:
                    kws, _ = _subtopics(db, jids, [])
                    scope["subtopics"] = [t for t, _ in kws[:6]]
                    if kws:
                        lines.append("- Most frequent keywords of these joint papers (number of papers): "
                                     + "; ".join(f"{t}: {c}" for t, c in kws) + ".")
            lines.append(f"- Joint papers {label}: {n[0]}, with {n[1]} different institutions, {n[2]}–{n[3]}. "
                         "Most frequent partners (joint papers): " + "; ".join(f"{t['institution']} ({t['country']}): {t['k']}" for t in top)
                         + ". CML researchers on these papers: " + "; ".join(f"{x['name']}: {x['k']}" for x in who) + ".")
        lines.append("- Joint papers count only papers written at Leiden since 2010 with at most 50 authors.")
    if not lines:
        return "", scope
    return ("## Facts computed from the database (exact counts: use these, never estimate other counts)\n"
            + "\n".join(lines)), scope


def document_list(db, ids, cap=500):
    """Every document of a scope, newest first, for the full publication list under an answer."""
    rows = []
    ids = list(ids)
    for k in range(0, len(ids), 900):
        chunk = ids[k:k + 900]
        rows += db.execute(f"""SELECT id, year, title, venue, kind, doi, url, fulltext FROM papers
                               WHERE id IN ({','.join('?' * len(chunk))})""", chunk).fetchall()
    out = []
    for r in sorted(rows, key=lambda r: (-(r["year"] or 0), r["title"] or ""))[:cap]:
        people = [x[0] for x in db.execute("""SELECT pe.name FROM authorship a JOIN people pe ON pe.id = a.person_id
                                              WHERE a.paper_id = ?""", (r["id"],))]
        out.append({"id": r["id"], "year": r["year"], "title": r["title"], "venue": r["venue"], "kind": r["kind"],
                    "url": r["doi"] or r["url"], "fulltext": bool(r["fulltext"]), "cml_people": people})
    return out


def gather(db, messages, person_id=None, on_step=None, kind=None, scope=None):
    """The fixed set of searches for retrieve mode. Returns (context text, steps)."""
    users = [m["content"] for m in messages if m["role"] == "user"]
    question = users[-1]
    # short follow-ups ("and in Germany?") are searched together with the previous question
    query = question if len(question.split()) > 5 or len(users) < 2 else users[-2] + " " + question
    steps, parts = [], []

    def run(tool, **args):
        out = json.loads(_run_tool(db, tool, args, person_id if tool != "get_person" else None, steps, on_step))
        parts.append(_brief(tool, out))

    for pid in ([person_id] if person_id else []) + _mentioned_people(db, question):
        run("get_person", name=pid)
    low = " " + question.lower() + " "
    ccs = [cc for name, cc in _countries().items() if f" {name} " in low or f" {name}?" in low or f" {name}," in low]
    for cc in list(dict.fromkeys(ccs))[:2]:
        run("collaborations", country=cc)
    if not ccs and re.search(r"partner|collaborat|work(s|ing)? with|institution|abroad|international", low):
        run("collaborations")
    y0, y1 = year_range(query)
    query = re.sub(r"\b(?:19|20)\d{2}\b", " ", query)   # years filter the search instead of being search words
    topical = fts_query(query) is not None
    if topical and not person_id:
        run("find_experts", query=query, limit=8)
    years = {**({"from_year": y0} if y0 else {}), **({"to_year": y1} if y1 else {})}
    if _wants_theses(question):
        years["kind"] = "thesis"
    named = _mentioned_people(db, question)
    if not person_id and named and kind == "topic":   # "What has X done on Y?": search X's documents
        years["person_id"] = named[0]
    if topical and kind == "topic":
        # a broad picture: more documents with one passage each, plus a few per frequent sub-topic
        seen = []
        out = json.loads(_run_tool(db, "search_papers", {"query": query, "limit": 10, "passages_per_paper": 1, **years},
                                   person_id, steps, on_step))
        seen += [r["id"] for r in out.get("results", [])]
        parts.append(_brief("search_papers", out, abstract_chars=380))
        for sub in (scope or {}).get("subtopics", [])[:3]:
            out = json.loads(_run_tool(db, "search_papers", {"query": f"{(scope or {}).get('topic') or query} {sub}", "limit": 3,
                                                              "passages_per_paper": 1, "exclude": seen, **years},
                                       person_id, steps, on_step))
            seen += [r["id"] for r in out.get("results", [])]
            if out.get("results"):
                parts.append(_brief("search_papers", out, abstract_chars=380))
    elif topical:
        run("search_papers", query=query, limit=8, **years)
    return "\n\n".join(parts), steps


def _framing(db, messages, person_id):
    """Question kind, computed facts and the format to use, for the question being answered."""
    users = [m["content"] for m in messages if m["role"] == "user"]
    question = users[-1] if len(users[-1].split()) > 5 or len(users) < 2 else users[-2] + " " + users[-1]
    kind, countries = question_kind(db, question, person_id)
    return (kind, *facts(db, question, kind, countries, person_id))


def _retrieve(db, messages, person_id, client, on_step):
    kind, fact_text, scope = _framing(db, messages, person_id)
    context, steps = gather(db, messages, person_id, on_step, kind, scope)
    system = SYSTEM_RETRIEVE + _person_note(db, person_id, False) + "\n\n" + format_rules(kind)
    history = [{"role": m["role"], "content": m["content"]} for m in messages[:-1]][-4:]
    final = {"role": "user", "content": f"{fact_text}\n\nSearch results:\n\n{context}\n\nQuestion: {messages[-1]['content']}"}
    if PROVIDER == "anthropic":
        import anthropic
        client = client or anthropic.Anthropic()
        resp = client.messages.create(model=MODEL, max_tokens=1800, temperature=TEMPERATURE, system=system,
                                      messages=history + [final])
        answer = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    else:
        answer = _strip_thinking(_openai_chat([{"role": "system", "content": system}] + history + [final]).get("content"))
    return answer, steps, kind, scope


# ---------------------------------------------------------------- entry points

def _clean_citations(answer):
    """Normalise the citation styles models produce: [W1, W2] / (W1) / [W1; W2] / 【W1】 (gpt-oss) -> [W1][W2]."""
    ids = r"[WH]\d+"
    answer = re.sub(r"【([^】]*)】", lambda m: "".join(f"[{w}]" for w in re.findall(ids, m.group(1))) or m.group(0), answer)
    answer = re.sub(rf"\[((?:{ids})(?:\s*[,;]\s*{ids})+)\]", lambda m: "".join(f"[{w}]" for w in re.findall(ids, m.group(1))), answer)
    answer = re.sub(rf"\[({ids}),\s*(p+\.\s*[\d\-–]+)\]", r"[\1] (\2)", answer)   # [W1, p. 7] -> [W1] (p. 7)
    return re.sub(rf"\(({ids})\)", r"[\1]", answer)


def ask(messages, person_id=None, db=None, client=None, on_step=None):
    """Answer the last user message. messages: [{"role": "user"|"assistant", "content": str}, ...].
    Returns {"answer", "references": [paper records cited], "steps": [searches made], "model", "mode"}."""
    db = db or connect()
    if MODE == "retrieve":
        answer, steps, kind, scope = _retrieve(db, messages, person_id, client, on_step)
    elif PROVIDER == "anthropic":
        answer, steps, kind, scope = _agent_anthropic(db, messages, person_id, client, on_step)
    else:
        answer, steps, kind, scope = _agent_openai(db, messages, person_id, on_step)
    answer = _clean_citations(answer or "") or "I could not finish the search. Try a narrower question."
    refs = []
    for wid in dict.fromkeys(re.findall(r"\[([WH]\d+)\]", answer)):
        r = db.execute("SELECT id, title, year, venue, doi, url, kind, authors, fulltext FROM papers WHERE id = ?", (wid,)).fetchone()
        if r:
            refs.append(dict(r))
        else:   # an id the model made up: drop the citation rather than show a broken reference
            answer = answer.replace(f" [{wid}]", "").replace(f"[{wid}]", "")
    model = MODEL or (_local_model or "local model")
    docs = document_list(db, scope["ids"]) if scope.get("ids") else []
    return {"answer": answer, "references": refs, "steps": steps, "model": model, "mode": MODE, "provider": PROVIDER,
            "kind": kind, "documents": {"label": scope.get("label", ""), "count": len(scope.get("ids", [])), "items": docs},
            "explore": {"topic": scope.get("topic", ""), "subtopics": scope.get("subtopics", [])}}


def status():
    """What the assistant will use, and whether it can run (for serve.py's health check)."""
    info = {"provider": PROVIDER, "mode": MODE, "model": MODEL, "db": DB.exists(), "ready": True, "problem": ""}
    if PROVIDER == "anthropic":
        if not os.environ.get("ANTHROPIC_API_KEY"):
            info.update(ready=False, problem="no ANTHROPIC_API_KEY in .env")
    elif PROVIDER in KEY_NAME:
        info["base_url"] = BASE_URL
        if not LLM_API_KEY:
            info.update(ready=False, problem=f"no {KEY_NAME[PROVIDER]} in .env")
    else:
        info["base_url"] = BASE_URL
        try:
            info["model"] = local_model()
        except Exception as e:
            info.update(ready=False, problem=f"local model server at {BASE_URL} not reachable or no model loaded ({type(e).__name__})")
    if not info["db"]:
        info.update(ready=False, problem="data/knowledge.db missing: run build_index.py")
    else:
        try:
            with sqlite3.connect(DB) as c:
                n, full, th = c.execute("SELECT count(*), coalesce(sum(fulltext), 0), coalesce(sum(kind = 'thesis'), 0) FROM papers").fetchone()
            info["coverage"] = {"documents": n, "full_text": full, "theses": th}
        except sqlite3.Error:   # a database from an older build_index.py
            info["coverage"] = None
    return info


def main():
    args = sys.argv[1:]
    person = None
    if args[:1] == ["--person"]:
        person, args = args[1], args[2:]
    if not args:
        raise SystemExit(__doc__)
    st = status()
    print(f"[{st['provider']} · {st['model'] or '?'} · {st['mode']} mode]" + (f"  problem: {st['problem']}" if st["problem"] else ""), file=sys.stderr)
    out = ask([{"role": "user", "content": " ".join(args)}], person_id=person,
              on_step=lambda s: print(f"  … {s['tool']}({', '.join(f'{k}={v!r}' for k, v in s['input'].items())})", file=sys.stderr))
    text = out["answer"]
    for n, r in enumerate(out["references"], 1):
        text = text.replace(f"[{r['id']}]", f"[{n}]")
    print("\n" + text + "\n")
    for n, r in enumerate(out["references"], 1):
        print(f"[{n}] {re.split(r'[,;]', r['authors'] or '?')[0]} et al. ({r['year']}). {r['title']}. {r['venue'] or ''} {r['doi'] or r['url'] or ''}")


if __name__ == "__main__":
    main()
