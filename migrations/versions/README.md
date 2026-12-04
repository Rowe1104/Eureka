DEV-004 introduces `m001_project_authority` on PostgreSQL 16. Each database has
a restricted kernel role. Empty databases support downgrade to base. Once
authority data exists, preserve it and forward-fix. See the DEV-004 section in
[the development guide](../../docs/development.md).
