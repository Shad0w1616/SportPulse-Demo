from datetime import UTC, date, datetime
from functools import lru_cache
from html.parser import HTMLParser
from time import monotonic

from sqlalchemy import func, select

from app.models import NewsSource, Person, RosterEntry, RosterSnapshot, Team
from app.news.access import NewsAudience
from app.news.photos import photo_url
from app.news.source import CollectorError
from app.news.telegram import channels, telegram_sources
from app.news.transport import fetch
from app.roster_source import team_ids
from app.roster_transfers import verified_transfers
from app.rosters import SOURCE_KEY

SEASON_TRANSFERS = {
    "2026-27": (date(2026, 6, 1), "https://www.khl.ru/news/2026/06/01/561886.html")
}


def team_changes(db, slug, season):
    today = datetime.now(UTC).date()
    since, official = SEASON_TRANSFERS.get(
        season["slug"], (date.fromisoformat(season["starts_on"]), None)
    )
    until = min(today, date.fromisoformat(season["ends_on"]))
    provider_team = team_ids().get(slug)
    verified = []
    for transfer in verified_transfers():
        if not since <= transfer.effective_on <= until or provider_team not in (
            transfer.from_team_id,
            transfer.to_team_id,
        ):
            continue
        identity = db.execute(
            select(Person.id, Person.name)
            .join(RosterEntry, RosterEntry.person_id == Person.id)
            .join(RosterSnapshot, RosterSnapshot.id == RosterEntry.snapshot_id)
            .where(
                RosterEntry.external_id == str(transfer.player_id),
                RosterSnapshot.source_key == SOURCE_KEY,
            )
            .order_by(RosterSnapshot.observed_on.desc(), RosterSnapshot.id.desc())
            .limit(1)
        ).first()
        if identity:
            verified.append(
                {
                    "person_id": identity[0],
                    "name": identity[1],
                    "direction": "in"
                    if provider_team == transfer.to_team_id
                    else "out",
                    "day": transfer.effective_on,
                    "source_url": transfer.source_url,
                }
            )
    return {
        "since": since,
        "official": official,
        "items": sorted(
            verified, key=lambda item: (item["day"], item["name"]), reverse=True
        ),
    }


def player_profile(db, person_id, audience):
    person = db.execute(
        select(Person.id, Person.name).where(
            Person.id == person_id,
            True if audience is NewsAudience.MEMBER else Person.local_only.is_(False),
        )
    ).first()
    if person is None:
        return None
    profile = {"name": person.name, "id": person.id}
    if audience is not NewsAudience.MEMBER:
        return profile
    current = (
        select(RosterSnapshot.id)
        .where(RosterSnapshot.source_key == SOURCE_KEY)
        .distinct(RosterSnapshot.team_id)
        .order_by(
            RosterSnapshot.team_id,
            RosterSnapshot.observed_on.desc(),
            RosterSnapshot.id.desc(),
        )
    )
    observation = db.execute(
        select(
            RosterEntry.external_id, Team.slug, Team.name, RosterSnapshot.observed_on
        )
        .join(RosterSnapshot, RosterSnapshot.id == RosterEntry.snapshot_id)
        .join(Team, Team.id == RosterSnapshot.team_id)
        .where(
            RosterEntry.person_id == person_id, RosterSnapshot.source_key == SOURCE_KEY
        )
        .order_by(
            RosterSnapshot.id.in_(current).desc(),
            RosterSnapshot.observed_on.desc(),
            RosterSnapshot.id.desc(),
        )
        .add_columns(RosterSnapshot.id.in_(current).label("current"))
        .limit(1)
    ).first()
    if observation:
        if (
            observation.external_id
            and observation.external_id.isascii()
            and observation.external_id.isdecimal()
        ):
            profile["url"] = f"https://www.khl.ru/players/{observation.external_id}/"
        if observation.current:
            profile["team"] = {"slug": observation.slug, "name": observation.name}
            profile["observed_on"] = observation.observed_on
    return profile


def source_profile(db, slug, audience):
    source = db.execute(
        select(NewsSource.name, NewsSource.allow_fetch, NewsSource.license_note).where(
            NewsSource.slug == slug,
            NewsSource.approval.in_(
                ("APPROVED", "LOCAL_ONLY")
                if audience is NewsAudience.MEMBER
                else ("APPROVED",)
            ),
            NewsSource.allow_store.is_(True),
            func.length(func.btrim(NewsSource.license_note)) > 0,
            True
            if audience is NewsAudience.MEMBER
            else NewsSource.allow_display.is_(True),
        )
    ).first()
    if source is None:
        return None
    channel = next((row for row in channels() if row.slug == slug), None)
    profile = {"name": source.name}
    if channel:
        profile.update(
            url=f"https://t.me/{channel.handle}",
            handle=channel.handle,
            teams=channel.teams,
        )
    grant = (
        source.license_note
        if channel
        and source.allow_fetch
        and source.license_note == "local-telegram-metadata"
        else None
    )
    return profile, grant


class ProfileMeta(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = {}

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            attrs = dict(attrs)
            key = attrs.get("property")
            if key in {"og:description", "og:image"} and attrs.get("content"):
                self.values.setdefault(key, attrs["content"])


@lru_cache(maxsize=256)
def telegram_profile(slug, hour):
    config = next((row for row in telegram_sources() if row.slug == slug), None)
    if not config:
        return {}
    try:
        response = fetch(
            config.model_copy(update={"timeout_seconds": 4}),
            config.endpoint,
            {"Accept": "text/html", "User-Agent": "SportsPulse/0.1"},
            allow_local=True,
        )
    except CollectorError:
        return {}
    if response.status != 200:
        return {}
    parser = ProfileMeta()
    parser.feed(response.body.decode("utf-8", errors="replace"))
    result = {"description": parser.values.get("og:description", "").strip()[:600]}
    try:
        result["avatar"] = photo_url(parser.values.get("og:image", ""))
    except ValueError:
        pass
    return result


def channel_metadata(slug):
    return telegram_profile(slug, int(monotonic() // 3600))
