-- SurAgil.pm en Netlify: mismo esquema que la versión local (SQLite), en Postgres.
-- Las fechas son segundos desde 1970 (como en la versión local) para poder importar datos.
CREATE TABLE users (
  id SERIAL PRIMARY KEY,
  email TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  salt TEXT NOT NULL,
  pass_hash TEXT NOT NULL,
  is_admin INTEGER NOT NULL DEFAULT 0,
  created DOUBLE PRECISION,
  username TEXT NOT NULL DEFAULT '',
  job TEXT NOT NULL DEFAULT '',
  company TEXT NOT NULL DEFAULT '',
  bio TEXT NOT NULL DEFAULT '',
  avatar TEXT NOT NULL DEFAULT '',
  prefs TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE sessions (
  token TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created DOUBLE PRECISION
);
CREATE TABLE projects (
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL,
  color TEXT,
  description TEXT NOT NULL DEFAULT '',
  owner_id INTEGER NOT NULL,
  created DOUBLE PRECISION,
  method TEXT NOT NULL DEFAULT 'kanban',
  stages TEXT NOT NULL DEFAULT '',
  wip INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE tasks (
  id SERIAL PRIMARY KEY,
  project_id INTEGER NOT NULL,
  title TEXT NOT NULL,
  descr TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'todo',
  prio TEXT NOT NULL DEFAULT 'media',
  start TEXT NOT NULL DEFAULT '',
  due TEXT NOT NULL DEFAULT '',
  labels TEXT NOT NULL DEFAULT '[]',
  checklist TEXT NOT NULL DEFAULT '[]',
  "time" DOUBLE PRECISION NOT NULL DEFAULT 0,
  assignee TEXT NOT NULL DEFAULT '',
  created DOUBLE PRECISION,
  updated DOUBLE PRECISION,
  est INTEGER NOT NULL DEFAULT 0,
  milestone TEXT NOT NULL DEFAULT '',
  imp INTEGER NOT NULL DEFAULT 0,
  urg INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE comments (
  id SERIAL PRIMARY KEY,
  task_id INTEGER NOT NULL,
  user_id INTEGER NOT NULL,
  text TEXT NOT NULL,
  created DOUBLE PRECISION
);
CREATE TABLE members (
  id SERIAL PRIMARY KEY,
  scope TEXT NOT NULL,
  scope_id INTEGER NOT NULL,
  email TEXT NOT NULL,
  role TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pendiente',
  token TEXT UNIQUE,
  invited_by INTEGER,
  created DOUBLE PRECISION,
  UNIQUE (scope, scope_id, email)
);
CREATE TABLE activity (
  id SERIAL PRIMARY KEY,
  task_id INTEGER,
  project_id INTEGER,
  user_id INTEGER,
  text TEXT,
  created DOUBLE PRECISION
);
CREATE TABLE invite_links (
  id SERIAL PRIMARY KEY,
  project_id INTEGER NOT NULL,
  role TEXT NOT NULL,
  token TEXT UNIQUE NOT NULL,
  created_by INTEGER,
  created DOUBLE PRECISION,
  expires DOUBLE PRECISION,
  max_uses INTEGER NOT NULL DEFAULT 0,
  uses INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE pw_resets (
  email TEXT PRIMARY KEY,
  code_hash TEXT NOT NULL,
  expires DOUBLE PRECISION,
  attempts INTEGER NOT NULL DEFAULT 0,
  sent DOUBLE PRECISION
);
CREATE TABLE settings (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE rate_hits (
  key TEXT NOT NULL,
  at DOUBLE PRECISION NOT NULL
);
CREATE INDEX ix_tasks_p ON tasks (project_id);
CREATE INDEX ix_mem_e ON members (email);
CREATE INDEX ix_comments_t ON comments (task_id);
CREATE INDEX ix_activity_t ON activity (task_id);
CREATE INDEX ix_rate ON rate_hits (key, at);
