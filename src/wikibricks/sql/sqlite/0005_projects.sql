CREATE TABLE IF NOT EXISTS projects (
    project_key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    topic_path TEXT,
    omnigent_server TEXT,
    omnigent_project_id TEXT,
    workspace_root TEXT,
    metadata TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS projects_omnigent_idx
ON projects(omnigent_server, omnigent_project_id)
WHERE omnigent_server IS NOT NULL AND omnigent_project_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS projects_workspace_idx
ON projects(workspace_root)
WHERE workspace_root IS NOT NULL;

CREATE TABLE IF NOT EXISTS session_projects (
    session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
    project_key TEXT,
    origin TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS session_projects_key_idx
ON session_projects(project_key)
WHERE project_key IS NOT NULL;
