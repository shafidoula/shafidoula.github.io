"""Refresh public bibliographic records without changing the edited case studies."""
import json
import re
import unicodedata
from datetime import date
from html.parser import HTMLParser
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from render import DATA, read_json

PROFILE = read_json(DATA / "profile.json")
ORCID = PROFILE["links"]["ORCID"].split("/")[-1]
CACHE = DATA / "publication_updates.json"
CROSSREF = "https://api.crossref.org/works"
# See docs/publication-evidence.md. Scholar still lists this withdrawn preprint twice.
EXCLUDED = {"10.48550/arxiv.2609.14159"}
INVALID = re.compile(r"\b(withdrawn|retracted|retraction|withdrawal)\b", re.I)
SOURCE_ERRORS = (URLError, OSError, ValueError, KeyError, IndexError, TypeError)


def key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def author_name(name, orcids=()):
    # Prefer an explicit identifier over even a full-name match.
    if ORCID in orcids:
        return PROFILE["name"]
    if key(name) in ("mdshafiuddoula", "doulamdshafiud"):
        return None if orcids else PROFILE["name"]
    return name


def fetch(url, accept="application/json"):
    req = Request(url, headers={"Accept": accept, "User-Agent": "PortfolioPublications/1.0 (+%s)" % PROFILE["baseUrl"]})
    with urlopen(req, timeout=50) as response:
        raw = response.read(8_000_001)
        if len(raw) > 8_000_000:
            raise ValueError("Oversized response")
        if accept == "text/html":
            return raw.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
        return json.loads(raw)


class Scholar(HTMLParser):
    """Read just the public profile's first page. Never follow search or pagination links."""
    def __init__(self):
        super().__init__()
        self.rows = []
        self.name = ""
        self.row = self.field = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = attrs.get("class", "").split()
        if attrs.get("id") == "gsc_prf_in":
            self.field = "name"
        elif "gsc_a_tr" in classes:
            self.row = {"title": "", "info": "", "count": ""}
        elif self.row is not None:
            for cls, field in [("gsc_a_at", "title"), ("gs_gray", "info"), ("gsc_a_ac", "count")]:
                if cls in classes:
                    self.field = field

    def handle_data(self, data):
        if self.field == "name":
            self.name += data
        elif self.row is not None and self.field:
            self.row[self.field] += data

    def handle_endtag(self, tag):
        if tag in ("a", "div", "td"):
            self.field = None
        if tag == "tr" and self.row is not None:
            if self.row["title"].strip():
                self.rows.append(self.row)
            self.row = None


def scholar():
    page = Scholar()
    page.feed(fetch(PROFILE["links"]["Google Scholar"] + "&sortby=pubdate", "text/html"))
    if key(page.name) != key(PROFILE["name"]) or not page.rows:
        raise ValueError("Missing or unexpected Scholar profile")
    return page.rows


def record(doi, title, authors, year, kind, venue):
    doi = doi.strip().lower()
    title = " ".join(title.split())
    if (doi in EXCLUDED or not re.fullmatch(r"10\.\d{4,9}/[a-z0-9._;()/:-]+", doi)
            or not kind or not venue or not title or INVALID.search(title)
            or not 1900 <= int(year) <= date.today().year + 1):
        return None
    if not all(authors) or PROFILE["name"] not in authors:
        return None
    return dict(doi=doi, title=title, authors=authors, year=int(year), type=kind, venue=venue)


def crossref(item):
    kind = {"journal-article": "journal", "proceedings-article": "conference"}.get(item["type"])
    if not kind or item.get("update-to") or any(
        INVALID.search(u.get("type", "")) for u in item.get("updated-by", [])
    ):
        return None
    names = []
    for author in item.get("author", []):
        oid = author.get("ORCID", "").split("/")[-1]
        name = author.get("name") or (author.get("given", "") + " " + author.get("family", "")).strip()
        names.append(author_name(name, [oid] if oid else []))
    return record(item["DOI"], item["title"][0], names, item["published"]["date-parts"][0][0],
                  kind, item["container-title"][0])


def researchgate():
    # DataCite holds ResearchGate-issued DOI metadata. No requests to ResearchGate.
    query = 'creators.name:"Md Shafi Ud Doula" OR creators.name:"Doula, Md Shafi Ud" OR creators.nameIdentifiers.nameIdentifier:"https://orcid.org/' + ORCID + '"'
    params = {"prefix": "10.13140", "query": query, "page[size]": 100}
    works = []
    for entry in fetch("https://api.datacite.org/dois?" + urlencode(params))["data"]:
        a = entry["attributes"]
        if not a["doi"].startswith("10.13140/") or a["state"] != "findable":
            continue
        if a["types"]["resourceTypeGeneral"] not in ("Text", "Preprint", "JournalArticle", "ConferencePaper"):
            continue
        names = []
        for creator in a["creators"]:
            ids = [i["nameIdentifier"].split("/")[-1] for i in creator.get("nameIdentifiers", [])
                   if i.get("nameIdentifierScheme") == "ORCID"]
            names.append(author_name(creator["name"], ids))
        works.append(record(a["doi"], a["titles"][0]["title"], names, a["publicationYear"],
                            "researchgate", "ResearchGate"))
    return works


class Arxiv(HTMLParser):
    def __init__(self):
        super().__init__()
        self.fields = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and "name" in attrs:
            self.fields.setdefault(attrs["name"], []).append(attrs.get("content", ""))


def resolve(row):
    """Require an independent title and author match before adding a Scholar result."""
    match = re.search(r"arxiv:\s*(\d{4}\.\d{4,5})", row["info"], re.I)
    if match:
        ident = match[1]
        doi = "10.48550/arxiv." + ident
        if doi in EXCLUDED:
            return None
        source = fetch("https://arxiv.org/abs/" + ident, "text/html")
        if re.search(r"withdrawn|withdrawal|retracted", source, re.I):
            return None
        parser = Arxiv()
        parser.feed(source)
        fields = parser.fields
        work = record(doi, fields["citation_title"][0], [author_name(n) for n in fields["citation_author"]],
                      fields["citation_date"][0][:4], "preprint", "arXiv:" + ident)
        if work and key(work["title"]) == key(row["title"]):
            return work
        return None
    params = {"query.title": row["title"], "query.author": PROFILE["name"], "rows": 5}
    for item in fetch(CROSSREF + "?" + urlencode(params))["message"]["items"]:
        if item.get("title") and key(item["title"][0]) == key(row["title"]):
            work = crossref(item)
            if work:
                return work
    return None


def sync(curated, previous):
    works = []
    counts = {}
    titles = {}
    dois = set()
    for paper in curated:
        titles[key(paper["title"])] = paper["id"]
        if paper.get("doi"):
            dois.add(paper["doi"].lower())

    def add(work):
        if not work or work["doi"] in dois or work["doi"] in EXCLUDED:
            return
        title = key(work["title"])
        if title not in titles:
            titles[title] = work["doi"]
            dois.add(work["doi"])
            works.append(work)

    for work in previous["works"]:
        add(work)
    counts.update((k, v) for k, v in previous["citations"].items() if k in titles.values())

    failures = []

    def attempt(name, action):
        try:
            result = action()
            print(f"{name}: {len(result)} records")
            return result
        except SOURCE_ERRORS as exc:
            failures.append(name)
            print(f"::warning::{name} unavailable ({type(exc).__name__}). Keeping saved data.")
            return []

    rows = attempt("Google Scholar", scholar)
    params = urlencode({"filter": "orcid:" + ORCID, "rows": 100})
    items = attempt("Crossref by ORCID", lambda: fetch(CROSSREF + "?" + params)["message"]["items"])
    rg = attempt("ResearchGate via DataCite", researchgate)
    if len(failures) == 3:
        raise RuntimeError("No publication sources available")
    for item in items:
        try:
            if item["DOI"].lower() not in dois:
                add(crossref(item))
        except SOURCE_ERRORS:
            print("::warning::Skipped incomplete Crossref record")
    for work in rg:
        add(work)

    grouped = {}
    for row in rows:
        title = key(row["title"])
        grouped.setdefault(title, []).append(row)
    for title, matches in grouped.items():
        if title not in titles:
            row = matches[0]
            if not INVALID.search(row["title"]):
                try:
                    add(resolve(row))
                except SOURCE_ERRORS as exc:
                    print(f"::warning::Could not verify Scholar record ({type(exc).__name__})")
        if title not in titles:
            print("Skipped unverified or excluded Scholar record:", repr(matches[0]["title"]))
            continue
        # Duplicate Scholar entries can cite the same papers. Never sum their counts.
        values = [r["count"].strip().replace(",", "") for r in matches]
        numbers = [int(v) for v in values if v.isascii() and v.isdigit()]
        if numbers:
            counts[titles[title]] = {"count": max(numbers), "month": date.today().strftime("%Y-%m")}
    return {"works": sorted(works, key=lambda w: (-w["year"], w["doi"])), "citations": counts}


if __name__ == "__main__":
    result = sync(read_json(DATA / "papers.json"), read_json(CACHE))
    CACHE.write_text(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(f"{len(result['works'])} additional publications, {len(result['citations'])} citation counts")
