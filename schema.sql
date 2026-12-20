-- 每个项目有多次扫描，每次扫描有零到多条文件记录。
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY,
    root TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    scanned_at TEXT NOT NULL,
    UNIQUE(project_id, scanned_at)
);

CREATE TABLE IF NOT EXISTS file_records (
    snapshot_id INTEGER NOT NULL REFERENCES snapshots(id),
    relative_path TEXT NOT NULL,
    size INTEGER NOT NULL CHECK(size >= 0),
    created TEXT NOT NULL,
    modified TEXT NOT NULL,
    kind TEXT NOT NULL,
    sha256 TEXT,
    status TEXT NOT NULL,
    PRIMARY KEY(snapshot_id, relative_path)
);

CREATE INDEX IF NOT EXISTS file_history ON file_records(relative_path, snapshot_id);
