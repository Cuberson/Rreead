# Rreead

This repository contains **selective-context**, a Claude Code plugin that keeps the live conversation lean while preserving searchable detail in a local SQLite archive. It adds on-demand retrieval, safe tool-output trimming, durable memory, compaction checkpoints, and focused subagents.

## Install

```text
/plugin install selective-context --marketplace Cuberson/Rreead
```

Or run it directly from a checkout:

```bash
claude --plugin-dir ./selective-context
```

See [the plugin README](selective-context/README.md) for setup, commands, state location, privacy controls, optional offline semantic search, and limitations. Run `make test` for the dependency-free test suite and `make validate` with Claude Code installed for strict plugin and marketplace validation.
