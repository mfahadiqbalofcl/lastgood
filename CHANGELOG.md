# Changelog

## 0.1.0 (not released yet)

First version.

- Finds the release that removed a name, the last good version and the install command.
- Checks whether a newer release of the importing package already copes.
- Commands: `lastgood`, `lastgood run`, `lastgood check`, `lastgood scan`.
- `scan` reads the dependency files of a project, so it uses the right package and respects its version limits.
- Works from AI agents: a skill (`lastgood setup`) and an MCP server (`lastgood mcp`).
- Learns about new Python versions from typeshed, without an update of lastgood.
- Follows packages that were split into parts, such as fastmcp and fastmcp-slim.
- JSON output with a schema number.
