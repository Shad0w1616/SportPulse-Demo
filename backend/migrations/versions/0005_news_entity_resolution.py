"""Store catalog aliases and versioned publication matches."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for kind in ("league", "team"):
        table = f"{kind}_aliases"
        key = f"{kind}_id"
        op.create_table(
            table,
            sa.Column(key, sa.Integer(), nullable=False),
            sa.Column("alias", sa.String(200), nullable=False),
            sa.CheckConstraint("btrim(alias) <> ''", name=f"ck_{table}_not_blank"),
            sa.ForeignKeyConstraint(
                [key],
                [f"{kind}s.id"],
                name=op.f(f"fk_{table}_{key}_{kind}s"),
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint(key, "alias", name=op.f(f"pk_{table}")),
        )
    op.execute("""
        INSERT INTO team_aliases (team_id, alias)
        SELECT identity.team_id, alias.value
        FROM catalog_external_identities AS identity
        JOIN catalog_import_snapshots AS snapshot ON snapshot.id = identity.snapshot_id
        CROSS JOIN LATERAL jsonb_array_elements(
            snapshot.manifest->'clubs' || jsonb_build_array(snapshot.manifest->'national_team')
        ) AS team(value)
        CROSS JOIN LATERAL jsonb_array_elements_text(team.value->'aliases') AS alias(value)
        WHERE identity.namespace = 'curated.team'
            AND identity.entity_kind = 'team'
            AND snapshot.manifest->>'input_origin' = 'curated_reference'
            AND team.value->>'slug' = identity.record_id
        ON CONFLICT DO NOTHING
    """)
    op.create_table(
        "news_publication_resolutions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("publication_id", sa.Integer(), nullable=False),
        sa.Column("sport_id", sa.Integer(), nullable=False),
        sa.Column("rules_version", sa.String(32), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("review_evidence", JSONB(), nullable=False),
        sa.Column(
            "resolved_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('MATCHED', 'REVIEW_REQUIRED', 'NO_MATCH', 'OUT_OF_SCOPE')",
            name="ck_news_publication_resolutions_status",
        ),
        sa.ForeignKeyConstraint(
            ["publication_id"],
            ["news_publications.id"],
            name=op.f(
                "fk_news_publication_resolutions_publication_id_news_publications"
            ),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["sport_id"],
            ["sports.id"],
            name=op.f("fk_news_publication_resolutions_sport_id_sports"),
        ),
        sa.UniqueConstraint(
            "publication_id",
            "sport_id",
            "rules_version",
            name=op.f(
                "uq_news_publication_resolutions_publication_id_sport_id_rules_version"
            ),
        ),
    )
    op.create_table(
        "news_publication_matches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("resolution_id", sa.Integer(), nullable=False),
        sa.Column("league_id", sa.Integer()),
        sa.Column("team_id", sa.Integer()),
        sa.Column("person_id", sa.Integer()),
        sa.Column("confidence", sa.Integer(), nullable=False),
        sa.Column("evidence", JSONB(), nullable=False),
        sa.CheckConstraint(
            "num_nonnulls(league_id, team_id, person_id) = 1",
            name="ck_news_publication_matches_one_target",
        ),
        sa.CheckConstraint(
            "confidence BETWEEN 1 AND 100",
            name="ck_news_publication_matches_confidence",
        ),
        sa.ForeignKeyConstraint(
            ["resolution_id"],
            ["news_publication_resolutions.id"],
            name=op.f(
                "fk_news_publication_matches_resolution_id_news_publication_resolutions"
            ),
            ondelete="CASCADE",
        ),
        *(
            constraint
            for kind in ("league", "team", "person")
            for constraint in (
                sa.ForeignKeyConstraint(
                    [f"{kind}_id"],
                    [f"{'persons' if kind == 'person' else kind + 's'}.id"],
                    name=op.f(
                        f"fk_news_publication_matches_{kind}_id_{'persons' if kind == 'person' else kind + 's'}"
                    ),
                ),
                sa.UniqueConstraint(
                    "resolution_id",
                    f"{kind}_id",
                    name=op.f(f"uq_news_publication_matches_resolution_id_{kind}_id"),
                ),
            )
        ),
    )
    for kind in ("league", "team", "person"):
        op.create_index(
            f"ix_news_publication_matches_{kind}",
            "news_publication_matches",
            [f"{kind}_id"],
        )


def downgrade() -> None:
    op.drop_table("news_publication_matches")
    op.drop_table("news_publication_resolutions")
    op.drop_table("team_aliases")
    op.drop_table("league_aliases")
