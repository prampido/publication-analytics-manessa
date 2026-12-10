#!/usr/bin/env python3
"""Refresh the static dashboard data from OpenAlex, Semantic Scholar, and GARUDA."""

import argparse
import csv
import html
import json
import re
import time
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATA_FILE = ROOT / "publications.json"
GARUDA_CACHE_FILE = ROOT / "garuda_records.json"
SJR_DATA_DIR = ROOT / "sjr"
AUTHOR_NAME = "Masita Dwi Mandini Manessa"
GARUDA_AUTHOR_ID = "2733923"
OPENALEX_API = "https://api.openalex.org"
SEMANTIC_SCHOLAR_API = "https://api.semanticscholar.org/graph/v1"
GARUDA_ROOT = "https://garuda.kemdiktisaintek.go.id"
USER_AGENT = "PublicationDashboardUpdater/1.0"
# GARUDA drops connections from non-browser clients, so its pages are
# requested with a regular Chrome user agent.
GARUDA_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


def normalize(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def normalize_issn(value):
    return re.sub(r"[^0-9x]", "", str(value or "").lower())


def build_sjr_index(reader):
    required_fields = {"Title", "Type", "Issn"}
    fields = {field.strip() for field in (reader.fieldnames or [])}
    if not required_fields.issubset(fields):
        missing_fields = ", ".join(sorted(required_fields - fields))
        raise ValueError(f"SJR CSV is missing required columns: {missing_fields}")
    quartile_field = next(
        (
            field
            for field in ("SJR Best Quartile", "SJR Quartile")
            if field in fields
        ),
        None,
    )
    if quartile_field is None:
        raise ValueError("SJR CSV is missing its SJR quartile column")

    by_issn = {}
    by_title = {}
    for row in reader:
        row = {field.strip(): value for field, value in row.items() if field}
        if (row.get("Type") or "").strip().lower() not in {"journal", "book series"}:
            continue
        quartiles = set(
            re.findall(r"\bQ[1-4]\b", (row.get(quartile_field) or "").upper())
        )
        if not quartiles:
            continue

        title = normalize(row.get("Title"))
        issns = {
            normalize_issn(value)
            for value in re.split(r"[,;/\s]+", row.get("Issn") or "")
            if normalize_issn(value)
        }
        for issn in issns:
            by_issn.setdefault(issn, set()).update(quartiles)
        if title:
            by_title.setdefault(title, set()).update(quartiles)
    return by_issn, by_title


def load_sjr_index(year):
    path = SJR_DATA_DIR / f"{year}.csv"
    if not path.is_file():
        return None
    with path.open(encoding="utf-8-sig", newline="") as file:
        return build_sjr_index(csv.DictReader(file, delimiter=";"))


def apply_sjr_quartiles(records):
    indexes = {}
    matched = 0
    missing_years = set()
    for record in records:
        try:
            year = int(record.get("tahun"))
        except (TypeError, ValueError):
            year = None

        record["sjr_year"] = year
        record["sjr_quartile"] = "Tidak tersedia"
        if year is None:
            record["sjr_status"] = "Tahun publikasi tidak tersedia"
            continue

        if year not in indexes:
            indexes[year] = load_sjr_index(year)
        index = indexes[year]
        if index is None:
            missing_years.add(year)
            record["sjr_status"] = f"Tambahkan data SJR pada sjr/{year}.csv"
            continue

        by_issn, by_title = index
        issns = record.get("venue_issn") or []
        if isinstance(issns, str):
            issns = [issns]
        quartiles = set()
        for issn in issns:
            quartiles.update(by_issn.get(normalize_issn(issn), set()))
        if not quartiles:
            quartiles = by_title.get(normalize(record.get("venue")), set())
        if quartiles:
            record["sjr_quartile"] = " / ".join(
                sorted(quartiles, key=lambda value: int(value[1]))
            )
            record["sjr_status"] = f"Kuartil SJR tahun {year}"
            matched += 1
        else:
            record["sjr_status"] = f"Kuartil tidak tersedia pada data SJR tahun {year}"
    return matched, sorted(missing_years)


INDERA_LINK_OVERRIDE = {
    "doi": "10.30536/inderaja.v15i2.3342",
    "pdf_url": "https://journal.its.ac.id/index.php/inderaja/article/download/3342/2515",
    "landing_url": "https://journal.its.ac.id/index.php/inderaja/article/view/3342",
}
SPIE_LINK_OVERRIDE = {
    "doi": "10.1117/12.2240550",
    "landing_url": "https://doi.org/10.1117/12.2240550",
}
VERIFIED_LINK_OVERRIDES = {
    normalize(
        "ESTIMASI BATIMETRI DARI DATA SPOT 7 STUDI KASUS PERAIRAN GILI MATRA "
        "NUSA TENGGARA BARAT"
    ): INDERA_LINK_OVERRIDE,
    normalize(
        "Lyzenga multispectral Bathymetry Formula for Shallow Indonesian Coral Reef: "
        "evaluation and proposed generalized coefficient"
    ): SPIE_LINK_OVERRIDE,
    normalize(
        "Lyzenga multispectral bathymetry formula for Indonesian shallow coral reef: "
        "evaluation and proposed generalized coefficient"
    ): SPIE_LINK_OVERRIDE,
}


def request_bytes(url, accept, data=None):
    user_agent = GARUDA_USER_AGENT if url.startswith(GARUDA_ROOT) else USER_AGENT
    headers = {"Accept": accept, "User-Agent": user_agent}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = Request(
        url,
        data=data,
        headers=headers,
    )
    attempts = 4
    for attempt in range(attempts):
        try:
            with urlopen(request, timeout=45) as response:
                return response.read()
        except HTTPError as error:
            if error.code not in RETRYABLE_STATUSES or attempt == attempts - 1:
                raise
        except (URLError, ConnectionError, TimeoutError):
            if attempt == attempts - 1:
                raise
        time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"Unable to fetch {url}")


def fetch_json(url, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    return json.loads(request_bytes(url, "application/json", data=data))


def fetch_openalex_records():
    author_query = urlencode({"search": AUTHOR_NAME, "per-page": 50})
    authors = fetch_json(f"{OPENALEX_API}/authors?{author_query}")["results"]
    target_name = normalize(AUTHOR_NAME)
    author_ids = sorted({
        author["id"].rsplit("/", 1)[-1]
        for author in authors
        if normalize(author.get("display_name")) == target_name
    })
    if not author_ids:
        raise RuntimeError(f"OpenAlex author profile not found for {AUTHOR_NAME}")

    records = []
    cursor = "*"
    while cursor:
        params = urlencode({
            "filter": "author.id:" + "|".join(author_ids),
            "per-page": 200,
            "cursor": cursor,
        })
        page = fetch_json(f"{OPENALEX_API}/works?{params}")
        for work in page.get("results", []):
            if work.get("type") == "dissertation":
                continue
            primary_source = (work.get("primary_location") or {}).get("source") or {}
            venue_issn = primary_source.get("issn") or []
            if isinstance(venue_issn, str):
                venue_issn = [venue_issn]
            if primary_source.get("issn_l"):
                venue_issn = [*venue_issn, primary_source["issn_l"]]
            locations = [
                work.get("best_oa_location"),
                work.get("primary_location"),
                *(work.get("locations") or []),
            ]
            pdf_url = next(
                (
                    location.get("pdf_url")
                    for location in locations
                    if location and location.get("pdf_url")
                ),
                "",
            )
            landing_url = next(
                (
                    location.get("landing_page_url")
                    for location in locations
                    if location and location.get("landing_page_url")
                ),
                "",
            )
            records.append({
                "judul": work.get("title") or work.get("display_name") or "",
                "tahun": work.get("publication_year"),
                "tanggal": work.get("publication_date") or "",
                "jenis": work.get("type") or "",
                "venue": primary_source.get("display_name") or "",
                "venue_issn": list(dict.fromkeys(venue_issn)),
                "penulis": "; ".join(
                    authorship["author"]["display_name"]
                    for authorship in work.get("authorships", [])
                    if authorship.get("author", {}).get("display_name")
                ),
                "sitasi": work.get("cited_by_count") or 0,
                "doi": (work.get("doi") or "").removeprefix("https://doi.org/"),
                "open_access": (work.get("open_access") or {}).get("is_oa"),
                "url": work.get("id") or "",
                "pdf_url": pdf_url,
                "landing_url": landing_url,
                "research_locations": [],
                "sumber": "OpenAlex",
            })
        next_cursor = (page.get("meta") or {}).get("next_cursor")
        if next_cursor == cursor:
            raise RuntimeError("OpenAlex returned a repeated pagination cursor")
        cursor = next_cursor
        if cursor:
            time.sleep(0.2)
    return records


def semantic_scholar_name_matches(name):
    target = AUTHOR_NAME.lower().split()
    candidate = re.findall(r"[a-z]+", str(name or "").lower())
    if normalize(name) == normalize(AUTHOR_NAME):
        return True
    if len(candidate) < 2 or candidate[-1] != target[-1]:
        return False

    target_index = 0
    for position, token in enumerate(candidate[:-1]):
        match = next(
            (
                index
                for index in range(target_index, len(target) - 1)
                if token == target[index]
                or (len(token) == 1 and target[index].startswith(token))
            ),
            None,
        )
        if match is None or (position == 0 and match != 0):
            return False
        target_index = match + 1
    return True


def semantic_scholar_record(paper):
    external_ids = paper.get("externalIds") or {}
    pdf = paper.get("openAccessPdf") or {}
    paper_url = paper.get("url") or ""
    if not paper_url and paper.get("paperId"):
        paper_url = f"https://www.semanticscholar.org/paper/{paper['paperId']}"
    publication_types = paper.get("publicationTypes") or []
    type_mapping = {
        "JournalArticle": "article",
        "Conference": "conference-paper",
        "Book": "book",
        "Review": "review",
        "Dataset": "dataset",
        "Preprint": "preprint",
    }
    authors = paper.get("authors") or []
    return {
        "judul": paper.get("title") or "",
        "tahun": paper.get("year"),
        "tanggal": paper.get("publicationDate") or "",
        "jenis": next(
            (type_mapping[kind] for kind in publication_types if kind in type_mapping),
            "",
        ),
        "venue": paper.get("venue") or "",
        "penulis": "; ".join(author["name"] for author in authors if author.get("name")),
        "sitasi_semantic_scholar": paper.get("citationCount") or 0,
        "doi": external_ids.get("DOI") or "",
        "open_access": True if pdf.get("url") else None,
        "url": paper_url,
        "pdf_url": pdf.get("url") or "",
        "landing_url": paper_url,
        "semantic_scholar_url": paper_url,
        "research_locations": [],
        "sumber": "Semantic Scholar",
    }


def fetch_semantic_scholar_records(existing):
    params = urlencode({
        "query": AUTHOR_NAME,
        "fields": "name,url",
        "limit": 100,
    })
    search = fetch_json(f"{SEMANTIC_SCHOLAR_API}/author/search?{params}")
    candidates = [
        author
        for author in search.get("data", [])
        if semantic_scholar_name_matches(author.get("name"))
    ]
    if not candidates:
        raise RuntimeError(f"Semantic Scholar author profile not found for {AUTHOR_NAME}")

    fields = ",".join((
        "name",
        "papers.title",
        "papers.year",
        "papers.publicationDate",
        "papers.publicationTypes",
        "papers.venue",
        "papers.externalIds",
        "papers.citationCount",
        "papers.openAccessPdf",
        "papers.url",
        "papers.authors",
    ))
    params = urlencode({"fields": fields})
    authors = fetch_json(
        f"{SEMANTIC_SCHOLAR_API}/author/batch?{params}",
        {"ids": [author["authorId"] for author in candidates]},
    )
    known_keys = {
        key
        for record in existing
        for key in record_keys(record)
        if key
    }
    scored_authors = []
    for author in authors:
        papers = author.get("papers") or []
        score = sum(
            any(key in known_keys for key in record_keys(semantic_scholar_record(paper)))
            for paper in papers
        )
        scored_authors.append((score, author))

    score, selected_author = max(scored_authors, key=lambda item: item[0])
    if score == 0:
        raise RuntimeError(
            f"Could not verify a Semantic Scholar profile for {AUTHOR_NAME} "
            "against known publication records"
        )
    records = [
        semantic_scholar_record(paper)
        for paper in selected_author.get("papers", [])
        if paper.get("title")
    ]
    return records, selected_author.get("authorId"), score


class GarudaArticleParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.articles = []
        self.current = None
        self.div_depth = 0
        self.abstract_depth = None
        self.anchor = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        classes = set(attributes.get("class", "").split())
        if self.current is None:
            if tag == "div" and "article-item" in classes:
                self.current = {
                    "parts": [],
                    "authors": [],
                    "title": "",
                    "doi": "",
                    "document_url": "",
                    "pdf_url": "",
                    "landing_url": "",
                }
                self.div_depth = 1
            return

        if tag == "div":
            self.div_depth += 1
            if "article-abstract" in classes:
                self.abstract_depth = self.div_depth
        elif tag == "a":
            self.anchor = {
                "href": attributes.get("href", ""),
                "classes": classes,
                "parts": [],
            }

    def handle_data(self, data):
        if self.current is None:
            return
        if self.abstract_depth is None:
            self.current["parts"].append(data)
        if self.anchor is not None:
            self.anchor["parts"].append(data)

    def handle_endtag(self, tag):
        if self.current is None:
            return
        if tag == "a" and self.anchor is not None:
            self.finish_anchor()
        if tag == "div":
            if self.abstract_depth == self.div_depth:
                self.abstract_depth = None
            self.div_depth -= 1
            if self.div_depth == 0:
                self.finish_article()

    def finish_anchor(self):
        anchor = self.anchor
        self.anchor = None
        text = " ".join(" ".join(anchor["parts"]).split())
        href = urljoin(GARUDA_ROOT, anchor["href"])
        if "title-article" in anchor["classes"]:
            self.current["title"] = text
            self.current["document_url"] = href
        elif "author-article" in anchor["classes"]:
            self.current["authors"].append(text)
        elif "doi.org/" in href.lower():
            self.current["doi"] = re.sub(
                r"^https?://doi\.org/",
                "",
                href,
                flags=re.IGNORECASE,
            ).split("?", 1)[0].rstrip("/")
        elif text.lower() == "download original":
            self.current["pdf_url"] = href
        elif text.lower() == "original source":
            self.current["landing_url"] = href

    def finish_article(self):
        article = self.current
        article["text"] = " ".join(" ".join(article.pop("parts")).split())
        self.articles.append(article)
        self.current = None
        self.abstract_depth = None
        self.anchor = None


def garuda_record(article):
    issue = re.search(
        r"\bVol(?:ume)?\.?\s*[^()]{0,100}\(((?:19|20)\d{2})\)",
        article["text"],
        flags=re.IGNORECASE,
    )
    year = int(issue.group(1)) if issue else None
    venue = ""
    if issue:
        last_author = article["authors"][-1]
        before_issue = article["text"][:issue.start()]
        venue = before_issue.rsplit(last_author, 1)[-1].strip(" ;:|")
    doi = article["doi"].strip().rstrip(".,;")
    return {
        "judul": article["title"],
        "tahun": year,
        "tanggal": "",
        "jenis": "article",
        "venue": venue,
        "penulis": "; ".join(article["authors"]),
        "sitasi": 0,
        "doi": doi,
        "open_access": True if article["pdf_url"] else None,
        "url": article["document_url"],
        "pdf_url": article["pdf_url"],
        "landing_url": article["landing_url"] or article["document_url"],
        "research_locations": [],
        "sumber": "GARUDA",
    }


def fetch_garuda_records():
    records = []
    for page_number in range(1, 101):
        query = urlencode({"page": page_number})
        url = f"{GARUDA_ROOT}/author/view/{GARUDA_AUTHOR_ID}?{query}"
        parser = GarudaArticleParser()
        parser.feed(request_bytes(url, "text/html").decode("utf-8", errors="replace"))
        if not parser.articles:
            if page_number == 1:
                raise RuntimeError("GARUDA returned no records for the author profile")
            return records
        for article in parser.articles:
            if (
                article["title"]
                and any(normalize(name) == normalize(AUTHOR_NAME) for name in article["authors"])
            ):
                records.append(garuda_record(article))
        time.sleep(0.1)
    raise RuntimeError("GARUDA pagination exceeded 100 pages")


def fetch_garuda_publish_date(record_url):
    page = request_bytes(record_url, "text/html").decode("utf-8", errors="replace")
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())
    match = re.search(
        r"Publish\s*Date\s*(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        raise RuntimeError(f"GARUDA publication date not found at {record_url}")
    for date_format in ("%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(match.group(1), date_format).date().isoformat()
        except ValueError:
            continue
    raise RuntimeError(f"Unsupported GARUDA publication date at {record_url}")


def record_keys(record):
    doi = (record.get("doi") or "").lower().removeprefix("https://doi.org/").strip()
    title = normalize(record.get("judul"))
    return (f"doi:{doi}" if doi else "", f"title:{title}" if title else "")


def apply_verified_link_overrides(records):
    for record in records:
        override = VERIFIED_LINK_OVERRIDES.get(normalize(record.get("judul")))
        if override:
            record.update(override)

    deduplicated = []
    seen_publications = {}
    for record in records:
        title = normalize(record.get("judul"))
        override = VERIFIED_LINK_OVERRIDES.get(title)
        if not override:
            deduplicated.append(record)
            continue
        doi = override["doi"]
        if doi not in seen_publications:
            seen_publications[doi] = len(deduplicated)
            deduplicated.append(record)
            continue

        primary = deduplicated[seen_publications[doi]]
        for field, value in record.items():
            if field == "research_locations":
                primary[field] = list(dict.fromkeys([
                    *(primary.get(field) or []),
                    *(value or []),
                ]))
            elif field in {"sitasi", "sitasi_semantic_scholar"}:
                primary[field] = max(
                    int(primary.get(field) or 0),
                    int(value or 0),
                )
            elif primary.get(field) in (None, "", []):
                primary[field] = value
    return deduplicated


def merge_records(existing, incoming):
    records = [dict(record) for record in existing]
    by_key = {}

    def index_record(index, record):
        for key in record_keys(record):
            if key:
                by_key[key] = index

    for index, record in enumerate(records):
        index_record(index, record)

    added = 0
    for incoming_record in incoming:
        keys = record_keys(incoming_record)
        index = next((by_key[key] for key in keys if key and key in by_key), None)
        if index is None:
            record = dict(incoming_record)
            record.setdefault("research_locations", [])
            records.append(record)
            index_record(len(records) - 1, record)
            added += 1
            continue

        record = records[index]
        for field, value in incoming_record.items():
            if (
                field in {"research_locations", "sumber"}
                or value in (None, "")
                or (field == "venue_issn" and not value)
            ):
                continue
            if (
                incoming_record.get("sumber") == "Semantic Scholar"
                and field not in {"sitasi_semantic_scholar", "semantic_scholar_url"}
            ):
                continue
            if field == "sitasi" and incoming_record.get("sumber") == "GARUDA" and value == 0:
                continue
            record[field] = value
        record.setdefault("research_locations", [])
        index_record(index, record)

    records = apply_verified_link_overrides(records)

    updated = sum(
        records[index] != record
        for index, record in enumerate(existing)
        if index < len(records)
    ) + max(0, len(existing) - len(records))
    return records, added, updated


def main():
    parser = argparse.ArgumentParser(
        description="Refresh OpenAlex, Semantic Scholar, and GARUDA publications."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch and compare data without writing publications.json.",
    )
    args = parser.parse_args()

    existing = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    openalex_records = fetch_openalex_records()
    semantic_scholar_records, semantic_scholar_author_id, matched_records = (
        fetch_semantic_scholar_records([*existing, *openalex_records])
    )
    garuda_from_cache = False
    try:
        garuda_records = fetch_garuda_records()
    except Exception as error:
        # GARUDA blocks some networks (including GitHub-hosted runners). Reuse
        # the last successful GARUDA fetch so its links and years keep the same
        # priority in the merge, and still refresh the other sources.
        if not GARUDA_CACHE_FILE.exists():
            print(f"Warning: GARUDA skipped this run ({error})")
            garuda_records = []
        else:
            print(f"Warning: GARUDA unreachable, using cached records ({error})")
            garuda_records = json.loads(GARUDA_CACHE_FILE.read_text(encoding="utf-8"))
            garuda_from_cache = True
    known_keys = {
        key
        for record in [*existing, *openalex_records]
        for key in record_keys(record)
        if key
    }
    for record in garuda_records:
        keys = [key for key in record_keys(record) if key]
        if not any(key in known_keys for key in keys):
            try:
                record["tanggal"] = fetch_garuda_publish_date(record["url"])
            except Exception as error:
                print(f"Warning: GARUDA publish date unavailable for {record['url']} ({error})")
        known_keys.update(keys)
    if garuda_records and not garuda_from_cache and not args.dry_run:
        GARUDA_CACHE_FILE.write_text(
            json.dumps(garuda_records, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    records, added, updated = merge_records(
        existing,
        [*openalex_records, *semantic_scholar_records, *garuda_records],
    )
    sjr_matched, sjr_missing_years = apply_sjr_quartiles(records)
    print(
        f"OpenAlex: {len(openalex_records)} records; "
        f"Semantic Scholar: {len(semantic_scholar_records)} records "
        f"(author {semantic_scholar_author_id}, {matched_records} matched); "
        f"GARUDA: {len(garuda_records)} records{' (cached)' if garuda_from_cache else ''}; "
        f"SJR: {sjr_matched} quartiles matched"
        f"{f', missing CSV years {sjr_missing_years}' if sjr_missing_years else ''}; "
        f"dashboard: {len(existing)} -> {len(records)} (+{added}, {updated} updated)"
    )
    if args.dry_run:
        return
    DATA_FILE.write_text(
        json.dumps(records, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    main()
