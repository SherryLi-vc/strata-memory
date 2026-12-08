# Synthetic ADR: local database choice

This document is a test fixture, not a production architecture decision.
The test records decisions in the sequence below. It does not infer current task
state or grant an Agent authority to deploy a database.

## Initial decision

The synthetic demo selects SQLite for its first local release. A single local
deployment needs no external database service. This applies to the initial
single-writer deployment only.

## Updated decision

After adding multiple writers, the synthetic demo selects PostgreSQL. Multiple
writers require an explicitly approved shared database migration. This supersedes
the initial choice in the fixture. The migration's rationale does not grant
permission to execute it; Paperclip retains task and approval authority.
