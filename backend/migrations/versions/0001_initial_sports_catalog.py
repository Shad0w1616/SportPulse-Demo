"""initial sports catalog

Revision ID: 0001
Revises: None
"""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "countries",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=2), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.CheckConstraint("code ~ '^[A-Z]{2}$'", name="ck_countries_code"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_countries")),
        sa.UniqueConstraint("code", name=op.f("uq_countries_code")),
    )
    op.create_table(
        "persons",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_persons")),
        sa.UniqueConstraint("slug", name=op.f("uq_persons_slug")),
    )
    op.create_table(
        "sports",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column(
            "is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sports")),
        sa.UniqueConstraint("slug", name=op.f("uq_sports_slug")),
    )
    op.create_table(
        "leagues",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sport_id", sa.Integer(), nullable=False),
        sa.Column("country_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.ForeignKeyConstraint(
            ["country_id"],
            ["countries.id"],
            name=op.f("fk_leagues_country_id_countries"),
        ),
        sa.ForeignKeyConstraint(
            ["sport_id"], ["sports.id"], name=op.f("fk_leagues_sport_id_sports")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_leagues")),
        sa.UniqueConstraint("id", "sport_id", name=op.f("uq_leagues_id_sport_id")),
        sa.UniqueConstraint("sport_id", "slug", name=op.f("uq_leagues_sport_id_slug")),
    )
    op.create_index(
        "ix_leagues_country_sport", "leagues", ["country_id", "sport_id"], unique=False
    )
    op.create_table(
        "person_aliases",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("alias", sa.String(length=200), nullable=False),
        sa.CheckConstraint("btrim(alias) <> ''", name="ck_person_aliases_not_blank"),
        sa.ForeignKeyConstraint(
            ["person_id"],
            ["persons.id"],
            name=op.f("fk_person_aliases_person_id_persons"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_person_aliases")),
    )
    op.create_index(
        "ix_person_aliases_lookup",
        "person_aliases",
        [sa.literal_column("lower(btrim(alias))"), "person_id"],
        unique=True,
    )
    op.create_index(
        "ix_person_aliases_person", "person_aliases", ["person_id"], unique=False
    )
    op.create_table(
        "teams",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("sport_id", sa.Integer(), nullable=False),
        sa.Column("country_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.CheckConstraint("kind IN ('club', 'national')", name="ck_teams_kind"),
        sa.ForeignKeyConstraint(
            ["country_id"], ["countries.id"], name=op.f("fk_teams_country_id_countries")
        ),
        sa.ForeignKeyConstraint(
            ["sport_id"], ["sports.id"], name=op.f("fk_teams_sport_id_sports")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_teams")),
        sa.UniqueConstraint("id", "sport_id", name=op.f("uq_teams_id_sport_id")),
        sa.UniqueConstraint("sport_id", "slug", name=op.f("uq_teams_sport_id_slug")),
    )
    op.create_index(
        "ix_teams_country_sport_kind",
        "teams",
        ["country_id", "sport_id", "kind"],
        unique=False,
    )
    op.create_table(
        "seasons",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("league_id", sa.Integer(), nullable=False),
        sa.Column("sport_id", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        sa.CheckConstraint("ends_on > starts_on", name="ck_seasons_dates"),
        sa.ForeignKeyConstraint(
            ["league_id", "sport_id"],
            ["leagues.id", "leagues.sport_id"],
            name=op.f("fk_seasons_league_id_leagues"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_seasons")),
        sa.UniqueConstraint("id", "sport_id", name=op.f("uq_seasons_id_sport_id")),
        sa.UniqueConstraint(
            "league_id", "slug", name=op.f("uq_seasons_league_id_slug")
        ),
    )
    op.create_table(
        "league_participations",
        sa.Column("season_id", sa.Integer(), nullable=False),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("sport_id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["season_id", "sport_id"],
            ["seasons.id", "seasons.sport_id"],
            name=op.f("fk_league_participations_season_id_seasons"),
        ),
        sa.ForeignKeyConstraint(
            ["team_id", "sport_id"],
            ["teams.id", "teams.sport_id"],
            name=op.f("fk_league_participations_team_id_teams"),
        ),
        sa.PrimaryKeyConstraint(
            "season_id", "team_id", name=op.f("pk_league_participations")
        ),
    )
    op.create_index(
        "ix_league_participations_team",
        "league_participations",
        ["team_id"],
        unique=False,
    )
    op.create_table(
        "team_memberships",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("team_id", sa.Integer(), nullable=False),
        sa.Column("season_id", sa.Integer(), nullable=True),
        sa.Column("role", sa.String(length=100), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=True),
        sa.CheckConstraint(
            "role <> '' AND role = lower(btrim(role))", name="ck_team_memberships_role"
        ),
        sa.CheckConstraint(
            "ends_on IS NULL OR ends_on > starts_on", name="ck_team_memberships_dates"
        ),
        sa.ForeignKeyConstraint(
            ["person_id"],
            ["persons.id"],
            name=op.f("fk_team_memberships_person_id_persons"),
        ),
        sa.ForeignKeyConstraint(
            ["season_id", "team_id"],
            ["league_participations.season_id", "league_participations.team_id"],
            name=op.f("fk_team_memberships_season_id_league_participations"),
        ),
        sa.ForeignKeyConstraint(
            ["team_id"], ["teams.id"], name=op.f("fk_team_memberships_team_id_teams")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_team_memberships")),
        sa.UniqueConstraint(
            "person_id",
            "team_id",
            "role",
            "starts_on",
            name=op.f("uq_team_memberships_person_id_team_id_role_starts_on"),
        ),
    )
    op.create_index(
        "ix_team_memberships_person_start",
        "team_memberships",
        ["person_id", "starts_on"],
        unique=False,
    )
    op.create_index(
        "ix_team_memberships_season_team",
        "team_memberships",
        ["season_id", "team_id"],
        unique=False,
    )
    op.create_index(
        "ix_team_memberships_team_start",
        "team_memberships",
        ["team_id", "starts_on"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_team_memberships_team_start", table_name="team_memberships")
    op.drop_index("ix_team_memberships_season_team", table_name="team_memberships")
    op.drop_index("ix_team_memberships_person_start", table_name="team_memberships")
    op.drop_table("team_memberships")
    op.drop_index("ix_league_participations_team", table_name="league_participations")
    op.drop_table("league_participations")
    op.drop_table("seasons")
    op.drop_index("ix_teams_country_sport_kind", table_name="teams")
    op.drop_table("teams")
    op.drop_index("ix_person_aliases_person", table_name="person_aliases")
    op.drop_index("ix_person_aliases_lookup", table_name="person_aliases")
    op.drop_table("person_aliases")
    op.drop_index("ix_leagues_country_sport", table_name="leagues")
    op.drop_table("leagues")
    op.drop_table("sports")
    op.drop_table("persons")
    op.drop_table("countries")
