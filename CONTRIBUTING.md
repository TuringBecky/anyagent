# Contributing to btw-memory

Contributions are welcome! `btw-memory` aims to stay fast, auditable, and zero-dependency at runtime.

## Design Principles

1. **Zero third-party runtime dependencies**: Keep `src/btw_memory/` pure Python 3.11+ standard library so lifecycle hooks start in <30ms with no virtualenv or daemon overhead.
2. **Evidence & isolation first**: Every memory write must be backed by verified evidence from the current trusted session; project scope must use canonical `realpath` roots; private/non-persisted sessions must leave zero trace.
3. **Thin host adapters**: Host adapters (Pi, Agy, Claude Code, Codex, etc.) should only translate host events/tools into the standard `btw-memory` bridge/hook/MCP contracts.

## Local Development

```bash
git clone https://github.com/turingbecky/btw-memory.git
cd btw-memory

# Link CLI directly to your checkout
./scripts/install.sh --link

# Run full offline test suite
make test-v
```

## Adding a New CLI Host Adapter

1. Add adapter assets under `src/btw_memory/adapters/<host>/` and register them in `pyproject.toml` `[tool.setuptools.package-data]`.
2. Add hook/bridge translation and `install_host`/`uninstall_host` support in `src/btw_memory/installer.py`.
3. Add sanitized real-session fixtures in `tests/fixtures/` and contract/E2E tests in `tests/`.
4. Verify `btw-memory install --host <host> --dry-run`, `--apply`, and `uninstall` preserve `state.db` by default.
