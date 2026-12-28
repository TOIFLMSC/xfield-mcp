# Working on XField MCP

Use Windows x64, CPython 3.12 and the hash-pinned wheels in requirements-win312.txt. Follow README.md to install and run both acceptance suites in the checkout. Run from its root. No provider, credentials, remote runner or browser is required for those tests.

- Keep simulation as the default. Exercise fixtures in temporary directories. Never provision a real account, make a paid request or enable live mode for verification.
- Keep stdout for MCP frames. Keep prompts, file data, account configuration, paths, process environment, credentials and responses out of diagnostics and version control.
- Approval belongs to the local owner. Keep policy changes and consent outside MCP. Preserve the exact approved request and the shared journal reservation. An uncertain submission must never be retried automatically.
- When changing the tool contract, update the stdio tests and public docs. When changing the panel, test pairing, revocation, disconnection and stale approvals with synthetic data.
- Tests under tests.offline_acceptance must keep the audit hook ahead of site packages. HTTP acceptance permits loopback only. Report skipped tests and distinguish simulated behavior from provider verification.
