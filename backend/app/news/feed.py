from datetime import UTC
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from app.news.normalize import publication_time
from app.news.source import (
    MAX_BODY_BYTES,
    CollectorError,
    ParsedPage,
    Publication,
    SourceConfig,
    source_url,
)

ATOM = "{http://www.w3.org/2005/Atom}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
MAX_ENTRIES = 500
_HIDDEN = {"script", "style", "template"}


class _NoDoctype(ET.TreeBuilder):
    def doctype(self, name, public_id, system_id):
        raise CollectorError("xml_doctype")


class _VisibleText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden: list[str] = []
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.rsplit(":", 1)[-1]
        if tag in _HIDDEN:
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        tag = tag.rsplit(":", 1)[-1]
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _field(node, path: str) -> str:
    return (node.findtext(path) or "").strip()


def _plain(element, limit: int) -> str:
    if element is None:
        return ""
    if len(element):
        markup = (element.text or "") + "".join(
            ET.tostring(child, encoding="unicode") for child in element
        )
    else:
        markup = element.text or ""
    parser = _VisibleText()
    parser.feed(markup)
    parser.close()
    return " ".join(" ".join(parser.parts).split())[:limit].strip()


def _entry(node, source: SourceConfig, atom: bool, base: str) -> Publication:
    timestamp_kind = "published"
    if atom:
        provider_id = _field(node, ATOM + "id")
        published = _field(node, ATOM + "published")
        if not published:
            timestamp_kind = "updated"
            published = _field(node, ATOM + "updated")
        moment = publication_time(published)
        link = next(
            (
                link
                for link in node.findall(ATOM + "link")
                if link.get("rel", "alternate") == "alternate" and link.get("href")
            ),
            None,
        )
        address = link.get("href", "") if link is not None else ""
        base = urljoin(base, node.get(XML_BASE, ""))
        if link is not None:
            base = urljoin(base, link.get(XML_BASE, ""))
        title_element = node.find(ATOM + "title")
        summary_element = node.find(ATOM + "summary")
    else:
        provider_id = _field(node, "guid")
        raw_date = _field(node, "pubDate")
        moment = parsedate_to_datetime(raw_date)
        if moment.utcoffset() is None:
            raise ValueError("RSS date requires a known offset")
        moment = moment.astimezone(UTC)
        address = _field(node, "link")
        title_element = node.find("title")
        summary_element = node.find("description")
    title = _plain(title_element, 500)
    if not address or not title or len(provider_id) > 512:
        raise ValueError("Invalid feed entry")
    original = urljoin(base, address)
    return Publication(
        provider_id=provider_id or None,
        original_url=original,
        canonical_url=source_url(original, source.allowed_hosts),
        headline=title,
        summary=(_plain(summary_element, 1000) or None)
        if source.retain_summary
        else None,
        published_at=moment,
        timestamp_kind=timestamp_kind,
    )


class FeedAdapter:
    key = "rss-atom-v1"
    accept = "application/rss+xml, application/atom+xml, application/xml, text/xml"

    def request_url(self, source: SourceConfig, cursor: str | None) -> str:
        return source.endpoint

    def parse(
        self, body: bytes, source: SourceConfig, cursor: str | None
    ) -> ParsedPage:
        if len(body) > MAX_BODY_BYTES:
            raise CollectorError("body_too_large")
        try:
            root = ET.fromstring(
                body.decode("utf-8-sig"), parser=ET.XMLParser(target=_NoDoctype())
            )
        except (ET.ParseError, UnicodeError):
            raise CollectorError("invalid_xml") from None
        atom = root.tag == ATOM + "feed"
        if atom:
            nodes = root.findall(ATOM + "entry")
        elif root.tag == "rss" and root.find("channel") is not None:
            nodes = root.findall("channel/item")
        else:
            raise CollectorError("unsupported_feed")
        if len(nodes) > MAX_ENTRIES:
            raise CollectorError("too_many_entries")
        base = (
            urljoin(source.endpoint, root.get(XML_BASE, ""))
            if atom
            else source.endpoint
        )
        publications = []
        rejected = 0
        for node in nodes:
            try:
                publications.append(_entry(node, source, atom, base))
            except (ValueError, OverflowError, RecursionError):
                rejected += 1
        return ParsedPage(tuple(publications), rejected)
