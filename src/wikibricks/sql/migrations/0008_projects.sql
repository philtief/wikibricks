CREATE TABLE IF NOT EXISTS projects (
    project_key text PRIMARY KEY,
    label text NOT NULL,
    topic_path text,
    omnigent_server text,
    omnigent_project_id text,
    workspace_root text,
    metadata jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS projects_omnigent_idx
ON projects(omnigent_server, omnigent_project_id)
WHERE omnigent_server IS NOT NULL AND omnigent_project_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS projects_workspace_idx
ON projects(workspace_root)
WHERE workspace_root IS NOT NULL;

CREATE TABLE IF NOT EXISTS session_projects (
    session_id uuid PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    project_key text,
    origin text NOT NULL,
    reason text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS session_projects_key_idx
ON session_projects(project_key)
WHERE project_key IS NOT NULL;
