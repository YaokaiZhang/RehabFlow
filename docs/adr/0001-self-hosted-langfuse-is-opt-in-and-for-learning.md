# ADR 0001: Self-hosted Langfuse is opt-in and kept for learning

- Status: Accepted
- Date: 2026-12-11

## Context

RehabFlow traces LLM calls (router, consultant, reviewers, memory and compaction
agents) to Langfuse. Until now `./start-dev.sh` and `./start-dev-apptainer.sh`
started a self-hosted Langfuse by default. Langfuse v3 needs its own Postgres,
ClickHouse, Redis, MinIO, a web container and a worker: seven extra containers
next to an application that itself needs only PostgreSQL, Qdrant, the API and
the Product app.

At RehabFlow's scale (one developer, a demo dataset, a few doctors) that stack
is not justified by need. Hosted Langfuse Cloud, or structured JSON logs, would
give the same traces with no infrastructure to run.

## Decision

- Self-hosted Langfuse stays in the repository **as a learning exercise**. I
  set it up to understand LLM observability end to end: how traces, spans,
  prompt versions and evaluation scores are stored, and what it takes to run
  that stack (ClickHouse for events, MinIO for blobs, a queue worker). It is not
  a recommendation for how RehabFlow should be deployed.
- Both launchers start it only with `--langfuse`. Without the flag the backend
  sends no traces to a local Langfuse.
- To trace without running anything locally, point the backend at Langfuse
  Cloud in `.env`: `LANGFUSE_ENABLED=true`, `LANGFUSE_BASE_URL` (or
  `LANGFUSE_HOST`), `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`.
- The eval harness's optional Langfuse reporting works the same way against
  either target.

## Consequences

- A default start brings up four services instead of eleven.
- Trace-based debugging needs one extra flag or Cloud keys.
- If RehabFlow ever ran for real patients, the observability choice would be
  revisited with data residency in mind (health data cannot go to an arbitrary
  SaaS region). That is a separate decision, not this one.
