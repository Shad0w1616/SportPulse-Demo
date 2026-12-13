from datetime import date, datetime, time

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "pk": "pk_%(table_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        }
    )


class PublicationRead(Base):
    __tablename__ = "publication_reads"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    publication_id: Mapped[int] = mapped_column(
        ForeignKey("news_publications.id", ondelete="CASCADE"), primary_key=True
    )
    read_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class FavoritePublication(Base):
    __tablename__ = "favorite_publications"
    __table_args__ = (
        UniqueConstraint("user_id", "publication_id"),
        Index("ix_favorite_publications_user_id_id", "user_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    publication_id: Mapped[int] = mapped_column(
        ForeignKey("news_publications.id", ondelete="CASCADE")
    )


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'admin')", name="ck_users_role"),
        CheckConstraint(
            "(email_verified_at IS NULL) = (password_hash IS NULL)",
            name="ck_users_verified_credentials",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    password_hash: Mapped[str | None] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(8), server_default="user")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NotificationPreference(Base):
    __tablename__ = "notification_preferences"
    __table_args__ = (
        CheckConstraint(
            "period_hours BETWEEN 1 AND 168", name="ck_notification_preferences_period"
        ),
        CheckConstraint(
            "EXTRACT(SECOND FROM local_time) = 0",
            name="ck_notification_preferences_minute",
        ),
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    email_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    telegram_enabled: Mapped[bool] = mapped_column(server_default=text("false"))
    local_time: Mapped[time] = mapped_column(
        Time(timezone=False), server_default="09:00"
    )
    timezone: Mapped[str] = mapped_column(String(100), server_default="UTC")
    period_hours: Mapped[int] = mapped_column(server_default="24")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class DigestRun(Base):
    __tablename__ = "digest_runs"
    __table_args__ = (
        UniqueConstraint("user_id", "channel", "local_date"),
        UniqueConstraint("id", "user_id", "channel"),
        CheckConstraint(
            "channel IN ('email', 'telegram')", name="ck_digest_runs_channel"
        ),
        CheckConstraint(
            "status IN ('pending','leased','retry','sent','empty','cancelled','expired','review','failed')",
            name="ck_digest_runs_status",
        ),
        CheckConstraint(
            "window_start < window_end AND window_end = scheduled_at",
            name="ck_digest_runs_window",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_digest_runs_attempts"),
        CheckConstraint(
            "link_origin IS NULL OR channel = 'telegram'",
            name="ck_digest_runs_link_channel",
        ),
        CheckConstraint(
            "(lease_token IS NULL) = (lease_until IS NULL) AND (status = 'leased') = (lease_token IS NOT NULL)",
            name="ck_digest_runs_lease",
        ),
        Index("ix_digest_runs_queue", "status", "next_attempt_at", "id"),
        Index("ix_digest_runs_user_channel_end", "user_id", "channel", "window_end"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    channel: Mapped[str] = mapped_column(String(16))
    bot_key: Mapped[str | None] = mapped_column(String(64))
    recipient_version: Mapped[str | None] = mapped_column(String(36))
    link_origin: Mapped[str | None] = mapped_column(String(512))
    local_date: Mapped[date]
    timezone: Mapped[str] = mapped_column(String(100))
    local_time: Mapped[time] = mapped_column(Time(timezone=False))
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    idempotency_key: Mapped[str] = mapped_column(String(36), unique=True)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(server_default="0")
    lease_token: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"
    __table_args__ = (
        UniqueConstraint("run_id", "number"),
        CheckConstraint("number > 0", name="ck_delivery_attempts_number"),
        CheckConstraint(
            "status IN ('prepared','sending','sent','retry','failed','unknown','cancelled')",
            name="ck_delivery_attempts_status",
        ),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("digest_runs.id", ondelete="CASCADE")
    )
    number: Mapped[int]
    lease_token: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(40))
    payload_hash: Mapped[str | None] = mapped_column(String(64))


class DigestEntry(Base):
    __tablename__ = "digest_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "user_id", "channel"],
            ["digest_runs.id", "digest_runs.user_id", "digest_runs.channel"],
            ondelete="CASCADE",
        ),
        Index("ix_digest_entries_run_id", "run_id"),
    )
    user_id: Mapped[int] = mapped_column(primary_key=True)
    channel: Mapped[str] = mapped_column(String(16), primary_key=True)
    publication_id: Mapped[int] = mapped_column(
        ForeignKey("news_publications.id"), primary_key=True
    )
    run_id: Mapped[int]


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(league_id, team_id, person_id) = 1",
            name="ck_subscriptions_one_target",
        ),
        UniqueConstraint("user_id", "league_id"),
        UniqueConstraint("user_id", "team_id"),
        UniqueConstraint("user_id", "person_id"),
        Index("ix_subscriptions_user_id_id", "user_id", "id"),
        Index("ix_subscriptions_league_id", "league_id"),
        Index("ix_subscriptions_team_id", "team_id"),
        Index("ix_subscriptions_person_id", "person_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    league_id: Mapped[int | None] = mapped_column(ForeignKey("leagues.id"))
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("persons.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class UserSession(Base):
    __tablename__ = "user_sessions"
    __table_args__ = (
        Index("ix_user_sessions_user_id", "user_id"),
        Index("ix_user_sessions_expires_at", "expires_at"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramBinding(Base):
    __tablename__ = "telegram_bindings"
    __table_args__ = (
        UniqueConstraint("bot_key", "chat_id"),
        CheckConstraint(
            "chat_id > 0 AND chat_id < 4503599627370496",
            name="ck_telegram_bindings_private_chat",
        ),
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    bot_key: Mapped[str] = mapped_column(String(64))
    chat_id: Mapped[int] = mapped_column(BigInteger)
    version: Mapped[str] = mapped_column(String(36))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    blocked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TelegramLinkChallenge(Base):
    __tablename__ = "telegram_link_challenges"
    __table_args__ = (UniqueConstraint("user_id"),)
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    session_hash: Mapped[str] = mapped_column(
        ForeignKey("user_sessions.token_hash", ondelete="CASCADE")
    )
    bot_key: Mapped[str] = mapped_column(String(64))
    candidate_chat_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TelegramUpdate(Base):
    __tablename__ = "telegram_updates"
    bot_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EmailToken(Base):
    __tablename__ = "auth_email_tokens"
    __table_args__ = (
        CheckConstraint(
            "purpose IN ('verify', 'reset')", name="ck_auth_email_tokens_purpose"
        ),
        Index("ix_auth_email_tokens_user_purpose", "user_id", "purpose"),
        Index("ix_auth_email_tokens_expires_at", "expires_at"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    purpose: Mapped[str] = mapped_column(String(8))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AuthRateLimit(Base):
    __tablename__ = "auth_rate_limits"
    __table_args__ = (Index("ix_auth_rate_limits_expires_at", "expires_at"),)

    action: Mapped[str] = mapped_column(String(16), primary_key=True)
    scope: Mapped[str] = mapped_column(String(8), primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    attempts: Mapped[int]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Sport(Base):
    __tablename__ = "sports"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))


class Country(Base):
    __tablename__ = "countries"
    __table_args__ = (CheckConstraint("code ~ '^[A-Z]{2}$'", name="ck_countries_code"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(2), unique=True)
    name: Mapped[str] = mapped_column(String(200))


class League(Base):
    __tablename__ = "leagues"
    __table_args__ = (
        UniqueConstraint("sport_id", "slug"),
        UniqueConstraint("id", "sport_id"),
        Index("ix_leagues_country_sport", "country_id", "sport_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sport_id: Mapped[int] = mapped_column(ForeignKey("sports.id"))
    country_id: Mapped[int] = mapped_column(ForeignKey("countries.id"))
    slug: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))


class Season(Base):
    __tablename__ = "seasons"
    __table_args__ = (
        ForeignKeyConstraint(
            ["league_id", "sport_id"], ["leagues.id", "leagues.sport_id"]
        ),
        UniqueConstraint("league_id", "slug"),
        UniqueConstraint("id", "sport_id"),
        CheckConstraint("ends_on > starts_on", name="ck_seasons_dates"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    league_id: Mapped[int]
    sport_id: Mapped[int]
    slug: Mapped[str] = mapped_column(String(100))
    starts_on: Mapped[date]
    ends_on: Mapped[date]


class Team(Base):
    __tablename__ = "teams"
    __table_args__ = (
        UniqueConstraint("sport_id", "slug"),
        UniqueConstraint("id", "sport_id"),
        CheckConstraint("kind IN ('club', 'national')", name="ck_teams_kind"),
        Index("ix_teams_country_sport_kind", "country_id", "sport_id", "kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    sport_id: Mapped[int] = mapped_column(ForeignKey("sports.id"))
    country_id: Mapped[int] = mapped_column(ForeignKey("countries.id"))
    slug: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(16))


class LeagueParticipation(Base):
    __tablename__ = "league_participations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["season_id", "sport_id"], ["seasons.id", "seasons.sport_id"]
        ),
        ForeignKeyConstraint(["team_id", "sport_id"], ["teams.id", "teams.sport_id"]),
        Index("ix_league_participations_team", "team_id"),
    )

    season_id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(primary_key=True)
    sport_id: Mapped[int]


class Person(Base):
    __tablename__ = "persons"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    local_only: Mapped[bool] = mapped_column(server_default=text("false"))


class RosterSnapshot(Base):
    __tablename__ = "roster_snapshots"
    __table_args__ = (
        UniqueConstraint("source_key", "team_id", "observed_on", "checksum"),
        Index("ix_roster_snapshots_team_observed", "team_id", "observed_on", "id"),
    )
    id: Mapped[int] = mapped_column(primary_key=True)
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    source_key: Mapped[str] = mapped_column(String(100))
    source_url: Mapped[str] = mapped_column(String(2000))
    observed_on: Mapped[date]
    checksum: Mapped[str] = mapped_column(String(64))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class RosterEntry(Base):
    __tablename__ = "roster_entries"
    __table_args__ = (
        Index("ix_roster_entries_name", "name_key"),
        Index("ix_roster_entries_external", "external_id"),
        Index("ix_roster_entries_person", "person_id"),
    )
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("roster_snapshots.id", ondelete="CASCADE"), primary_key=True
    )
    person_id: Mapped[int] = mapped_column(ForeignKey("persons.id"), primary_key=True)
    name_key: Mapped[str] = mapped_column(String(200))
    external_id: Mapped[str | None] = mapped_column(String(100))


class RosterRefreshState(Base):
    __tablename__ = "roster_refresh_states"
    source_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), server_default="pending")
    last_error: Mapped[str | None] = mapped_column(String(100))
    resolution_pending: Mapped[bool] = mapped_column(server_default=text("false"))


class PersonAlias(Base):
    __tablename__ = "person_aliases"
    __table_args__ = (
        CheckConstraint("btrim(alias) <> ''", name="ck_person_aliases_not_blank"),
        Index(
            "ix_person_aliases_lookup",
            text("lower(btrim(alias))"),
            "person_id",
            unique=True,
        ),
        Index("ix_person_aliases_person", "person_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("persons.id"))
    alias: Mapped[str] = mapped_column(String(200))


class LeagueAlias(Base):
    __tablename__ = "league_aliases"
    __table_args__ = (
        CheckConstraint("btrim(alias) <> ''", name="ck_league_aliases_not_blank"),
    )

    league_id: Mapped[int] = mapped_column(
        ForeignKey("leagues.id", ondelete="CASCADE"), primary_key=True
    )
    alias: Mapped[str] = mapped_column(String(200), primary_key=True)


class TeamAlias(Base):
    __tablename__ = "team_aliases"
    __table_args__ = (
        CheckConstraint("btrim(alias) <> ''", name="ck_team_aliases_not_blank"),
    )

    team_id: Mapped[int] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True
    )
    alias: Mapped[str] = mapped_column(String(200), primary_key=True)


class TeamMembership(Base):
    __tablename__ = "team_memberships"
    __table_args__ = (
        # The composite FK applies only when season_id is provided.
        ForeignKeyConstraint(
            ["season_id", "team_id"],
            ["league_participations.season_id", "league_participations.team_id"],
        ),
        UniqueConstraint("person_id", "team_id", "role", "starts_on"),
        CheckConstraint(
            "ends_on IS NULL OR ends_on > starts_on", name="ck_team_memberships_dates"
        ),
        CheckConstraint(
            "role <> '' AND role = lower(btrim(role))", name="ck_team_memberships_role"
        ),
        Index("ix_team_memberships_team_start", "team_id", "starts_on"),
        Index("ix_team_memberships_person_start", "person_id", "starts_on"),
        Index("ix_team_memberships_season_team", "season_id", "team_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("persons.id"))
    team_id: Mapped[int] = mapped_column(ForeignKey("teams.id"))
    season_id: Mapped[int | None]
    role: Mapped[str] = mapped_column(String(100))
    starts_on: Mapped[date]
    ends_on: Mapped[date | None]


class NewsSource(Base):
    __tablename__ = "news_sources"
    __table_args__ = (
        CheckConstraint(
            "approval IN ('APPROVED', 'LOCAL_ONLY', 'HOLD', 'REJECTED')",
            name="ck_news_sources_approval",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(100), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    license_note: Mapped[str] = mapped_column(Text)
    approval: Mapped[str] = mapped_column(String(16), server_default="HOLD")
    allow_fetch: Mapped[bool] = mapped_column(server_default=text("false"))
    allow_store: Mapped[bool] = mapped_column(server_default=text("false"))
    allow_display: Mapped[bool] = mapped_column(server_default=text("false"))
    allow_delivery: Mapped[bool] = mapped_column(server_default=text("false"))


class NewsCollectorState(Base):
    __tablename__ = "news_collector_states"

    source_id: Mapped[int] = mapped_column(
        ForeignKey("news_sources.id"), primary_key=True
    )
    config_key: Mapped[str] = mapped_column(String(64))
    etag: Mapped[str | None] = mapped_column(String(512))
    last_modified: Mapped[str | None] = mapped_column(String(100))
    cursor: Mapped[str | None] = mapped_column(String(1000))
    failures: Mapped[int]
    next_poll_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class NewsPublication(Base):
    __tablename__ = "news_publications"
    __table_args__ = (
        UniqueConstraint("source_id", "provider_id"),
        UniqueConstraint(
            "source_id", "canonical_url", name="uq_news_publications_source_url"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("news_sources.id"))
    provider_id: Mapped[str | None] = mapped_column(String(512))
    canonical_url: Mapped[str] = mapped_column(String(2000))
    original_url: Mapped[str] = mapped_column(Text)
    headline: Mapped[str] = mapped_column(String(500))
    summary: Mapped[str | None] = mapped_column(String(1000))
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    timestamp_kind: Mapped[str] = mapped_column(String(16))
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    origin: Mapped[str] = mapped_column(String(2000))
    permission_ref: Mapped[str] = mapped_column(String(200))
    is_synthetic: Mapped[bool]
    local_only: Mapped[bool] = mapped_column(server_default=text("true"))


class NewsPublicationContent(Base):
    __tablename__ = "news_publication_contents"

    publication_id: Mapped[int] = mapped_column(
        ForeignKey("news_publications.id", ondelete="CASCADE"), primary_key=True
    )
    attachments: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    text: Mapped[str] = mapped_column(Text)
    permission_ref: Mapped[str] = mapped_column(String(200))
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NewsPublicationResolution(Base):
    __tablename__ = "news_publication_resolutions"
    __table_args__ = (
        UniqueConstraint("publication_id", "sport_id", "rules_version"),
        CheckConstraint(
            "status IN ('MATCHED', 'REVIEW_REQUIRED', 'NO_MATCH', 'OUT_OF_SCOPE')",
            name="ck_news_publication_resolutions_status",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    publication_id: Mapped[int] = mapped_column(
        ForeignKey("news_publications.id", ondelete="CASCADE")
    )
    sport_id: Mapped[int] = mapped_column(ForeignKey("sports.id"))
    rules_version: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24))
    review_evidence: Mapped[list] = mapped_column(JSONB)
    resolved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class NewsPublicationMatch(Base):
    __tablename__ = "news_publication_matches"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(league_id, team_id, person_id) = 1",
            name="ck_news_publication_matches_one_target",
        ),
        CheckConstraint(
            "confidence BETWEEN 1 AND 100",
            name="ck_news_publication_matches_confidence",
        ),
        UniqueConstraint("resolution_id", "league_id"),
        UniqueConstraint("resolution_id", "team_id"),
        UniqueConstraint("resolution_id", "person_id"),
        Index("ix_news_publication_matches_league", "league_id"),
        Index("ix_news_publication_matches_team", "team_id"),
        Index("ix_news_publication_matches_person", "person_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    resolution_id: Mapped[int] = mapped_column(
        ForeignKey("news_publication_resolutions.id", ondelete="CASCADE")
    )
    league_id: Mapped[int | None] = mapped_column(ForeignKey("leagues.id"))
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("persons.id"))
    confidence: Mapped[int]
    evidence: Mapped[list] = mapped_column(JSONB)


class NewsStory(Base):
    __tablename__ = "news_stories"
    __table_args__ = (UniqueConstraint("id", "sport_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sport_id: Mapped[int] = mapped_column(ForeignKey("sports.id"))
    is_synthetic: Mapped[bool]


class NewsStoryPublication(Base):
    __tablename__ = "news_story_publications"
    __table_args__ = (
        ForeignKeyConstraint(
            ["story_id", "sport_id"], ["news_stories.id", "news_stories.sport_id"]
        ),
        CheckConstraint(
            "duplicate_of_id <> publication_id",
            name="ck_news_story_publications_duplicate",
        ),
        Index("ix_news_story_publications_story_id", "story_id"),
        Index("ix_news_story_publications_duplicate_of_id", "duplicate_of_id"),
    )

    publication_id: Mapped[int] = mapped_column(
        ForeignKey("news_publications.id", ondelete="CASCADE"), primary_key=True
    )
    sport_id: Mapped[int] = mapped_column(primary_key=True)
    story_id: Mapped[int]
    duplicate_of_id: Mapped[int | None] = mapped_column(
        ForeignKey("news_publications.id", ondelete="SET NULL")
    )
    duplicate_basis: Mapped[str | None] = mapped_column(String(24))


class NewsStoryDecision(Base):
    __tablename__ = "news_story_decisions"
    __table_args__ = (
        CheckConstraint(
            "action IN ('assign', 'merge', 'split', 'undo')",
            name="ck_news_story_decisions_action",
        ),
        Index("ix_news_story_decisions_story_id", "story_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    story_id: Mapped[int] = mapped_column(ForeignKey("news_stories.id"))
    action: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(String(100))
    reason: Mapped[str] = mapped_column(String(500))
    rules_version: Mapped[str] = mapped_column(String(32))
    evidence: Mapped[dict] = mapped_column(JSONB)
    reverts_id: Mapped[int | None] = mapped_column(
        ForeignKey("news_story_decisions.id"), unique=True
    )
    decided_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class NewsPipelineTask(Base):
    __tablename__ = "news_pipeline_tasks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'ok', 'deferred', 'retry', 'review', 'disabled')",
            name="ck_news_pipeline_tasks_status",
        ),
    )

    is_synthetic: Mapped[bool] = mapped_column(primary_key=True)
    task_key: Mapped[str] = mapped_column(String(160), primary_key=True)
    status: Mapped[str] = mapped_column(String(16))
    attempts: Mapped[int]
    failures: Mapped[int]
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(100))
    last_result: Mapped[dict] = mapped_column(JSONB)
    totals: Mapped[dict] = mapped_column(JSONB)


class NewsItem(Base):
    __tablename__ = "news_items"
    __table_args__ = (UniqueConstraint("sport_id", "title_key", "event_day"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    sport_id: Mapped[int] = mapped_column(ForeignKey("sports.id"))
    title_key: Mapped[str] = mapped_column(String(500))
    event_day: Mapped[date]
    category: Mapped[str] = mapped_column(String(50))


class NewsArticle(Base):
    __tablename__ = "news_articles"
    __table_args__ = (
        Index("ix_news_articles_item", "item_id"),
        Index("ix_news_articles_source", "source_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("news_items.id", ondelete="CASCADE")
    )
    source_id: Mapped[int] = mapped_column(ForeignKey("news_sources.id"))
    fixture_id: Mapped[str] = mapped_column(String(100))
    headline: Mapped[str] = mapped_column(String(500))
    original_url: Mapped[str] = mapped_column(Text)
    canonical_url: Mapped[str] = mapped_column(String(2000), unique=True)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class NewsEntity(Base):
    __tablename__ = "news_entities"
    __table_args__ = (
        CheckConstraint(
            "num_nonnulls(league_id, team_id, person_id) = 1",
            name="ck_news_entities_one_target",
        ),
        CheckConstraint(
            "confidence BETWEEN 1 AND 100", name="ck_news_entities_confidence"
        ),
        UniqueConstraint("item_id", "league_id"),
        UniqueConstraint("item_id", "team_id"),
        UniqueConstraint("item_id", "person_id"),
        Index("ix_news_entities_league", "league_id"),
        Index("ix_news_entities_team", "team_id"),
        Index("ix_news_entities_person", "person_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    item_id: Mapped[int] = mapped_column(
        ForeignKey("news_items.id", ondelete="CASCADE")
    )
    league_id: Mapped[int | None] = mapped_column(ForeignKey("leagues.id"))
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("persons.id"))
    confidence: Mapped[int]


class CatalogImportPermission(Base):
    __tablename__ = "catalog_import_permissions"

    source_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    permission_ref: Mapped[str] = mapped_column(String(100), primary_key=True)
    input_origin: Mapped[str] = mapped_column(String(32))
    is_active: Mapped[bool]
    namespaces: Mapped[dict] = mapped_column(JSONB)


class ImportSnapshot(Base):
    __tablename__ = "catalog_import_snapshots"
    __table_args__ = (
        ForeignKeyConstraint(
            ["source_id", "permission_ref"],
            [
                "catalog_import_permissions.source_id",
                "catalog_import_permissions.permission_ref",
            ],
        ),
        UniqueConstraint("source_id", "dataset_key", "snapshot_key"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(String(100))
    permission_ref: Mapped[str] = mapped_column(String(100))
    dataset_key: Mapped[str] = mapped_column(String(100))
    snapshot_key: Mapped[str] = mapped_column(String(100))
    digest: Mapped[str] = mapped_column(String(64))
    manifest: Mapped[dict] = mapped_column(JSONB)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    retrieved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    staged_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class ImportReview(Base):
    __tablename__ = "catalog_import_reviews"

    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("catalog_import_snapshots.id"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(primary_key=True)
    decisions: Mapped[dict] = mapped_column(JSONB)


class ImportPreview(Base):
    __tablename__ = "catalog_import_previews"
    __table_args__ = (Index("ix_catalog_import_previews_snapshot_id", "snapshot_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("catalog_import_snapshots.id"))
    review_revision: Mapped[int]
    plan: Mapped[dict] = mapped_column(JSONB)


class ImportApplication(Base):
    __tablename__ = "catalog_import_applications"

    id: Mapped[int] = mapped_column(primary_key=True)
    snapshot_id: Mapped[int] = mapped_column(
        ForeignKey("catalog_import_snapshots.id"), unique=True
    )
    preview_id: Mapped[int] = mapped_column(ForeignKey("catalog_import_previews.id"))
    applied_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    rolled_back_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    changes: Mapped[list] = mapped_column(JSONB)
    observations: Mapped[list] = mapped_column(JSONB)
    dependencies: Mapped[list] = mapped_column(JSONB)


class ExternalIdentity(Base):
    __tablename__ = "catalog_external_identities"
    __table_args__ = (
        CheckConstraint(
            "(entity_kind = 'team' AND team_id IS NOT NULL AND person_id IS NULL) OR "
            "(entity_kind = 'person' AND person_id IS NOT NULL AND team_id IS NULL)",
            name="ck_catalog_external_identities_target",
        ),
        Index("ix_catalog_external_identities_team", "team_id"),
        Index("ix_catalog_external_identities_person", "person_id"),
    )

    source_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    namespace: Mapped[str] = mapped_column(String(100), primary_key=True)
    entity_kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    external_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    team_id: Mapped[int | None] = mapped_column(ForeignKey("teams.id"))
    person_id: Mapped[int | None] = mapped_column(ForeignKey("persons.id"))
    snapshot_id: Mapped[int] = mapped_column(ForeignKey("catalog_import_snapshots.id"))
    record_id: Mapped[str] = mapped_column(String(100))
    review_revision: Mapped[int | None] = mapped_column(Integer)
