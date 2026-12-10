-- The conductor: ARI routes coding work between Claude Code and Codex.
-- The Execution Fabric ledger stays the record of each task and attempt; these tables
-- add only what the conductor needs on top: one job key, file claims, agent capacity,
-- and what every agent run used.

create table if not exists ari_conductor_tasks (
    task_id text primary key references ari_execution_tasks(task_id),
    work_key text not null,
    kind text not null,
    objective text not null,
    repo_path text not null,
    target_paths_json text not null,
    named_worker text,
    status text not null,
    route_worker text,
    route_rule integer,
    route_reason text,
    built_by text,
    branch text,
    worktree text,
    review_of_task_id text references ari_conductor_tasks(task_id),
    result_json text,
    note text,
    created_at text not null,
    updated_at text not null
);

-- The same job can be entered only once while it is still open.
create unique index if not exists ari_conductor_tasks_open_work_key
    on ari_conductor_tasks(work_key)
    where status in ('queued', 'running', 'built', 'needs_you');

create index if not exists ari_conductor_tasks_status
    on ari_conductor_tasks(status, created_at);

create table if not exists ari_conductor_claims (
    claim_id text primary key,
    resource_key text not null,
    task_id text not null references ari_conductor_tasks(task_id),
    claimed_at text not null,
    released_at text
);

create unique index if not exists ari_conductor_claims_active
    on ari_conductor_claims(resource_key)
    where released_at is null;

create table if not exists ari_conductor_workers (
    worker text primary key,
    state text not null,
    limited_until text,
    reason text,
    updated_at text not null
);

create table if not exists ari_conductor_runs (
    run_id text primary key,
    task_id text not null references ari_conductor_tasks(task_id),
    attempt_id text not null,
    worker text not null,
    mode text not null,
    status text not null,
    started_at text not null,
    ended_at text,
    duration_ms integer,
    exit_code integer,
    input_tokens integer,
    cached_input_tokens integer,
    output_tokens integer,
    api_equivalent_usd real,
    num_turns integer,
    session_ref text,
    limit_message text,
    usage_json text not null default '{}'
);

create index if not exists ari_conductor_runs_worker_time
    on ari_conductor_runs(worker, started_at);
