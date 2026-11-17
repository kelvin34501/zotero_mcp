"""Identifier lookup and explicit enrichment previews; never writes by itself."""

import json
import re
from urllib.parse import quote, urlencode
import xml.etree.ElementTree as ET

from .client import ZoteroError
from .public_http import PublicHTTP, public_url


def identifier(kind, value):
    value = value.strip()
    if kind == "doi":
        value = re.sub(r"^(?:https?://(?:dx\.)?doi.org/|doi:\s*)", "", value, flags=re.I)
        valid = len(value) <= 512 and re.fullmatch(r"10\.[0-9]{4,9}/[^\s<>]+", value)
        value = value.lower()
    elif kind == "isbn":
        value = re.sub(r"[-\s]", "", value).upper()
        valid = (bool(re.fullmatch(r"[0-9]{9}[0-9X]", value)) and
                 sum((10-i) * (10 if n == "X" else int(n)) for i, n in enumerate(value)) % 11 == 0)
        if re.fullmatch(r"[0-9]{13}", value):
            valid = sum(int(n) * (1 if i % 2 == 0 else 3) for i, n in enumerate(value)) % 10 == 0
    elif kind == "pmid":
        valid = re.fullmatch(r"[1-9][0-9]{0,9}", value)
    elif kind == "arxiv":
        value = re.sub(r"^(?:arxiv:|https?://arxiv.org/abs/)", "", value, flags=re.I)
        valid = re.fullmatch(r"(?:[0-9]{4}\.[0-9]{4,5}|[a-zA-Z-]+(?:\.[A-Z]{2})?/[0-9]{7})(?:v[0-9]{1,3})?", value)
    else:
        valid = False
    if not valid:
        raise ZoteroError("Invalid DOI, ISBN, PMID, or arXiv identifier.")
    return value


def candidates(text):
    patterns = {"doi": r"10\.[0-9]{4,9}/[^\s<>\"\x00]+",
                "arxiv": r"(?:arXiv:\s*)([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?)",
                "isbn": r"ISBN(?:-1[03])?\s*:?\s*([0-9Xx][0-9Xx -]{8,22}[0-9Xx])"}
    result = []
    for kind, pattern in patterns.items():
        for match in re.finditer(pattern, text, re.I):
            value = (match[1] if match.lastindex else match[0]).rstrip(".,;)]}")
            try:
                value = identifier(kind, value)
            except ZoteroError:
                continue
            row = {"kind": kind, "identifier": value, "confidence": "candidate"}
            if row not in result:
                result.append(row)
            if len(result) >= 20:
                return result
    return result


def text(value, maximum=10000):
    if isinstance(value, list):
        value = value[0] if value else ""
    return " ".join(str(value or "").split())[:maximum]


def safe_link(value):
    try:
        parsed = public_url(value)
        return str(parsed) if not parsed.query else None  # Never expose token-bearing provider URLs.
    except (ZoteroError, TypeError):
        return None


class MetadataService:
    def __init__(self, http: PublicHTTP):
        self.http = http

    async def lookup(self, kind, value):
        value = identifier(kind, value)
        if kind == "doi":
            url = "https://api.crossref.org/works/" + quote(value, safe="")
        elif kind == "isbn":
            url = "https://openlibrary.org/api/books?" + urlencode({"bibkeys": "ISBN:" + value, "format": "json", "jscmd": "data"})
        elif kind == "pmid":
            url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi?" + urlencode({"db": "pubmed", "id": value, "retmode": "json"})
        else:
            url = "https://export.arxiv.org/api/query?" + urlencode({"id_list": value, "max_results": 1})
        body, _ = await self.http.fetch(url)
        try:
            fields, item_type, links = self._convert(kind, value, body)
        except (ValueError, KeyError, TypeError, AttributeError, ET.ParseError, IndexError):
            raise ZoteroError("Metadata provider returned no matching record or an invalid response.") from None
        return {"kind": kind, "identifier": value, "item_type": item_type,
                "fields": {name: value for name, value in fields.items() if value not in ("", [], None)},
                "provenance": {"provider": {"doi": "Crossref", "isbn": "Open Library", "pmid": "PubMed", "arxiv": "arXiv"}[kind],
                               "identifier": value},
                "paper_urls": [link for link in dict.fromkeys(links) if link],
                "match": "identifier", "review_required": True}

    def _convert(self, kind, value, body):
        links = []
        if kind == "arxiv":
            if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
                raise ValueError
            ns = {"a": "http://www.w3.org/2005/Atom"}
            entry = ET.fromstring(body).find("a:entry", ns)
            entry_id = entry.findtext("a:id", "", ns).rsplit("/abs/", 1)[-1]
            if re.sub(r"v[0-9]+$", "", entry_id) != re.sub(r"v[0-9]+$", "", value):
                raise ValueError
            fields = {"title": text(entry.findtext("a:title", "", ns)),
                      "abstractNote": text(entry.findtext("a:summary", "", ns)),
                      "date": text(entry.findtext("a:published", "", ns))[:10],
                      "archive": "arXiv", "archiveID": entry_id,
                      "url": "https://arxiv.org/abs/" + entry_id,
                      "creators": [{"creatorType": "author", "name": text(a.findtext("a:name", "", ns), 1000)}
                                   for a in entry.findall("a:author", ns)][:200]}
            links = ["https://arxiv.org/pdf/" + entry_id]
            return fields, "preprint", links
        data = json.loads(body)
        if kind == "doi":
            record = data["message"]
            if identifier("doi", record["DOI"]) != value:
                raise ValueError
            creators = []
            for author in record.get("author", [])[:200]:
                creator = {"creatorType": "author"}
                if author.get("family"):
                    creator.update(firstName=text(author.get("given"), 1000), lastName=text(author["family"], 1000))
                elif author.get("name"):
                    creator["name"] = text(author["name"], 1000)
                else:
                    continue
                creators.append(creator)
            item_type = {"book": "book", "book-chapter": "bookSection", "proceedings-article": "conferencePaper"}.get(record.get("type"), "journalArticle")
            fields = {"title": text(record.get("title")), "DOI": value, "creators": creators,
                      "date": "-".join(str(n) for n in record.get("issued", {}).get("date-parts", [[]])[0]),
                      "pages": text(record.get("page")), "url": safe_link(record.get("URL", "")),
                      "abstractNote": text(record.get("abstract"))}
            container = {"journalArticle": "publicationTitle", "bookSection": "bookTitle", "conferencePaper": "proceedingsTitle"}.get(item_type)
            if container:
                fields[container] = text(record.get("container-title"))
            if item_type == "journalArticle":
                fields.update(volume=text(record.get("volume")), issue=text(record.get("issue")), ISSN=text(record.get("ISSN")))
            else:
                fields["publisher"] = text(record.get("publisher"))
            links = [safe_link(row.get("URL", "")) for row in record.get("link", [])[:20]]
            return fields, item_type, links
        if kind == "isbn":
            record = data["ISBN:" + value]
            return {"title": text(record.get("title")), "ISBN": value, "date": text(record.get("publish_date")),
                    "publisher": "; ".join(text(v.get("name")) for v in record.get("publishers", [])[:10]),
                    "numPages": text(record.get("number_of_pages")), "url": safe_link(record.get("url", "")),
                    "creators": [{"creatorType": "author", "name": text(a["name"], 1000)} for a in record.get("authors", [])[:200]]}, "book", []
        record = data["result"][value]
        if str(record["uid"]) != value:
            raise ValueError
        fields = {"title": text(record.get("title")), "publicationTitle": text(record.get("fulljournalname")),
                  "date": text(record.get("pubdate")), "volume": text(record.get("volume")),
                  "issue": text(record.get("issue")), "pages": text(record.get("pages")),
                  "extra": "PMID: " + value, "url": "https://pubmed.ncbi.nlm.nih.gov/" + value + "/",
                  "creators": [{"creatorType": "author", "name": text(a["name"], 1000)} for a in record.get("authors", [])[:200]]}
        for entry in record.get("articleids", []):
            if entry.get("idtype") == "doi":
                fields["DOI"] = identifier("doi", entry["value"])
            if entry.get("idtype") == "pmc" and re.fullmatch(r"PMC[0-9]+", entry.get("value", "")):
                links.append("https://pmc.ncbi.nlm.nih.gov/articles/" + entry["value"] + "/pdf/")
        return fields, "journalArticle", links

    async def enrich(self, library, object_key, server_id, expected_version, kind, value, *, apply=False, fields=None):
        current = await library.checked("items", object_key, server_id, expected_version)
        candidate = await self.lookup(kind, value)
        schema = await library.schema(current["data"]["itemType"], server_id)
        allowed = set(schema["fields"]) | {"creators"}
        proposed = {name: val for name, val in candidate["fields"].items() if name in allowed and current["data"].get(name) != val}
        if fields is not None:
            if not fields or any(name not in proposed for name in fields):
                raise ZoteroError("Selected enrichment fields must be present in the proposed changes.")
            proposed = {name: proposed[name] for name in fields}
        changes = [{"field": name, "before": current["data"].get(name), "after": val} for name, val in proposed.items()]
        result = {"key": object_key, "server_id": server_id, "expected_version": expected_version,
                  "provenance": candidate["provenance"], "changes": changes,
                  "type_mismatch": current["data"]["itemType"] != candidate["item_type"], "applied": False}
        if apply:
            if not fields:
                raise ZoteroError("Applying enrichment requires an explicit list of fields to change.")
            result["write"] = await library.update_item(object_key, proposed, server_id, expected_version)
            result["applied"] = True
        return result
