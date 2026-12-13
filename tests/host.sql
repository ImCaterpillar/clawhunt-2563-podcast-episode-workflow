CREATE TABLE podcast_episodes (
    id uuid PRIMARY KEY,
    org_id uuid NOT NULL,
    site_id uuid NOT NULL,
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_by uuid NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    deleted_at timestamptz,
    production_stage text CONSTRAINT ck_podcast_episode_production CHECK (
        production_stage IS NULL OR (status = 'draft' AND production_stage IN ('topic', 'inviting', 'recording', 'editing'))
    ),
    status text NOT NULL CHECK (status IN ('draft', 'staff_review', 'guest_confirming', 'ready', 'scheduled',
                                          'published', 'unpublished', 'archived')),
    scheduled_at timestamptz,
    published_at timestamptz
);
