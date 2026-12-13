"""Serve the portfolio demo on localhost using the standard library."""

import argparse
import json
import mimetypes
import re
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

UI = Path(__file__).resolve().parent / "backend/app/dashboard_ui"
FAVORITES = "/api/v1/me/news/favorites"
SUBSCRIPTIONS = "/api/v1/me/subscriptions"
PUBLISHED = "2026-11-23T12:00:00Z"
TEAMS = {1: "Северные ветры", 2: "Волжские огни"}
PLAYERS = {101: "Роман Ледов", 102: "Денис Кромкин"}
TARGETS = {"team": TEAMS, "person": PLAYERS, "league": {10: "Демо-лига"}}
SOURCES = [
    {"id": 1, "slug": "fixture-league", "name": "Лига · демо", "kind": "league"},
    {
        "id": 2,
        "slug": "fixture-press",
        "name": "Хоккейный обзор · демо",
        "kind": "news",
    },
]
CATALOG = {
    "catalog": {
        "clubs": [
            {"slug": f"club-{key}", "name": name, "country": "RU", "aliases": []}
            for key, name in TEAMS.items()
        ],
        "countries": {"RU": "Россия"},
        "season": {"slug": "2026–27"},
    },
    "public": True,
    "observations": {
        "observed_on": PUBLISHED[:10],
        "clubs": [
            {
                "slug": f"club-{key}",
                "roster_observation": {
                    "observed_on": PUBLISHED[:10],
                    "players": [{"person_id": key + 100, "name": PLAYERS[key + 100]}],
                },
            }
            for key in TEAMS
        ],
    },
    "subscription_targets": {
        "teams": {f"club-{key}": key for key in TEAMS},
        "leagues": {"khl": 10},
    },
}
LEAD = {
    "id": 1,
    "headline": "«Северные ветры» выиграли дома в овертайме",
    "published_at": PUBLISHED,
    "url": "#source/fixture-league",
    "content": {
        "available": True,
        "has_more": True,
        "preview": "Роман Ледов забросил решающую шайбу на второй минуте овертайма.",
    },
}
ENTITIES = [
    {"kind": "team", "id": 1, "slug": "club-1", "name": TEAMS[1]},
    {"kind": "team", "id": 2, "slug": "club-2", "name": TEAMS[2]},
    {"kind": "person", "id": 101, "name": PLAYERS[101]},
]
CARD = {"posts": [LEAD], "sources": SOURCES, "entities": ENTITIES}
STORY = {
    "id": 1,
    "published_at": PUBLISHED,
    "category": "other",
    "publications": [LEAD],
    "sources": SOURCES,
    "entities": ENTITIES,
}
FEED = {"items": [CARD], "channels": SOURCES, "next_offset": None}


def demo_page():
    html = (UI / "index.html").read_text(encoding="utf-8")
    return (
        html.replace('<a class="api-link" href="/docs">API ↗</a>', "")
        .replace('<a href="#preferences">Уведомления</a>', "")
        .replace('<script src="/dashboard/assets/account.js" defer></script>', "")
        .replace(
            'id="open-account" type="button">Войти',
            'id="open-account" type="button" disabled>Демо-профиль',
        )
        .replace(
            '<main class="shell"',
            '<p class="shell meta" role="note">Учебные команды '
            'и новости. Изменения сбрасываются при перезапуске.</p><main class="shell"',
        )
        .encode()
    )


class DemoHandler(BaseHTTPRequestHandler):
    subscriptions: ClassVar[dict] = {
        11: {"id": 11, "kind": "team", "target_id": 1, "name": TEAMS[1]}
    }
    favorites: ClassVar[set[int]] = set()

    def reply(self, body=None, status=200, mime="application/json"):
        payload = (
            body
            if isinstance(body, bytes)
            else json.dumps(body, ensure_ascii=False).encode()
        )
        if status == 204:
            payload = b""
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'"
        )
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_GET(self):
        request = urlsplit(self.path)
        path, query = request.path, parse_qs(request.query)
        if path == "/":
            return self.reply(demo_page(), mime="text/html; charset=utf-8")
        if match := re.fullmatch(r"/dashboard/assets/([\w-]+\.(?:css|js|woff2))", path):
            file = UI / match[1]
            if file.is_file():
                return self.reply(
                    file.read_bytes(),
                    mime=mimetypes.guess_type(file)[0] or "font/woff2",
                )
        if path == "/dashboard/data":
            return self.reply(CATALOG)
        if path == "/dashboard/news":
            sources = [
                item
                for item in SOURCES
                if query.get("kind", [item["kind"]]) == [item["kind"]]
            ]
            visible = any(
                query.get("source", [item["slug"]]) == [item["slug"]]
                for item in sources
            )
            return self.reply(
                FEED | {"items": [CARD] if visible else [], "channels": sources}
            )
        if path == "/api/v1/me/news/stories":
            subscribed = any(
                (entry["kind"], entry["target_id"])
                in {("team", 1), ("team", 2), ("league", 10), ("person", 101)}
                and query.get(f"{entry['kind']}_id", [str(entry["target_id"])])
                == [str(entry["target_id"])]
                for entry in self.subscriptions.values()
            )
            matches = query.get("category", ["other"]) == ["other"]
            return self.reply(
                {
                    "items": [STORY] if subscribed and matches else [],
                    "sources": SOURCES,
                    "next_cursor": None,
                }
            )
        if path == SUBSCRIPTIONS:
            return self.reply({"items": list(self.subscriptions.values())})
        if path == FAVORITES:
            return self.reply(
                {"items": [CARD] if self.favorites else [], "next_before": None}
            )
        if path == FAVORITES + "/status":
            return self.reply(
                {
                    "ids": [1]
                    if self.favorites and "1" in query.get("publication_id", [])
                    else []
                }
            )
        if path == "/api/v1/me/news/publications/1/content":
            return self.reply(
                {
                    "format": "plain",
                    "text": LEAD["content"]["preview"] + "\n\n"
                    "После двух периодов команды шли вровень. В третьем периоде "
                    "вратарь гостей отразил три броска подряд.",
                }
            )
        if re.fullmatch(r"/dashboard/teams/club-[12]/changes", path):
            return self.reply({"since": "2026-06-01", "items": []})
        if match := re.fullmatch(r"/dashboard/profiles/person/(10[12])", path):
            identifier = int(match[1])
            team = identifier - 100
            profile = {
                "id": identifier,
                "name": PLAYERS[identifier],
                "team": {"slug": f"club-{team}", "name": TEAMS[team]},
            }
            return self.reply(
                FEED
                | {"profile": profile, "items": [CARD] if identifier == 101 else []}
            )
        for item in SOURCES:
            if path == f"/dashboard/profiles/source/{item['slug']}":
                return self.reply(FEED | {"profile": {"name": item["name"]}})
        self.reply(status=404)

    def permits_change(self):
        origin = f"http://127.0.0.1:{self.server.server_port}"
        return (
            self.headers.get("Origin") == origin
            and self.headers.get("X-SportsPulse-CSRF") == "1"
        )

    def do_POST(self):
        if not self.permits_change():
            return self.reply(status=403)
        if self.path != SUBSCRIPTIONS:
            return self.reply(status=404)
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024:
                return self.reply(status=400)
            [(field, identifier)] = json.loads(self.rfile.read(length)).items()
            kind = field.removesuffix("_id")
            name = TARGETS[kind][identifier]
        except (ValueError, KeyError, TypeError, AttributeError):
            return self.reply(status=400)
        key = identifier * 10 + {"team": 1, "person": 2, "league": 3}[kind]
        record = {"id": key, "kind": kind, "target_id": identifier, "name": name}
        self.subscriptions[key] = record
        self.reply(record, status=201)

    def do_PUT(self):
        if not self.permits_change():
            return self.reply(status=403)
        if self.path == FAVORITES + "/1":
            self.favorites.add(1)
            return self.reply(status=204)
        self.reply(status=404)

    def do_DELETE(self):
        if not self.permits_change():
            return self.reply(status=403)
        if self.path == FAVORITES + "/1":
            self.favorites.discard(1)
            return self.reply(status=204)
        if match := re.fullmatch(SUBSCRIPTIONS + r"/([0-9]{1,6})", self.path):
            self.subscriptions.pop(int(match[1]), None)
            return self.reply(status=204)
        self.reply(status=404)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    with HTTPServer(("127.0.0.1", args.port), DemoHandler) as server:
        print(f"http://127.0.0.1:{server.server_port}/#news", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
