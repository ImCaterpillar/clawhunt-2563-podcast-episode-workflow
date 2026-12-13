"""Store episode state and draft production-stage changes."""

from alembic import op
import sqlalchemy as sa


revision = "episode_transitions_2563"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "episode_transitions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("org_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
        sa.Column("episode_id", sa.Uuid(), sa.ForeignKey("podcast_episodes.id"), nullable=False),
        sa.Column("from_status", sa.Text(), nullable=False),
        sa.Column("to_status", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False),
        sa.Column("from_stage", sa.Text()),
        sa.Column("to_stage", sa.Text()),
        sa.CheckConstraint(
            "(action = 'stage_change' AND from_status = 'draft' AND to_status = 'draft'"
            " AND from_stage IS DISTINCT FROM to_stage)"
            " OR (action <> 'stage_change' AND from_stage IS NULL AND to_stage IS NULL)",
            name="ck_episode_transition_stage",
        ),
    )
    op.create_index("ix_episode_transition_history", "episode_transitions",
                    ["org_id", "site_id", "episode_id", "created_at", "id"],
                    postgresql_where=sa.text("deleted_at IS NULL"))
    op.create_index("ix_podcast_episode_schedule", "podcast_episodes",
                    ["org_id", "site_id", "scheduled_at", "id"],
                    postgresql_where=sa.text("status = 'scheduled' AND deleted_at IS NULL"))


def downgrade():
    op.drop_index("ix_podcast_episode_schedule", table_name="podcast_episodes")
    op.drop_table("episode_transitions")
