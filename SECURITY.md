# Security

`lastgood` reads files from strangers: logs, package archives and index pages. If one of these rules is broken, that is a security bug.

1. Downloaded packages are never executed, imported or installed.
2. Your environment is never changed.
3. Index credentials go only to the same scheme, host and port as the index. They never appear in output or in the cache.
4. Text from a log, server or package cannot put control codes in your terminal or shell syntax in a suggested command.
5. Damaged or hostile files cannot use unlimited memory or time.
6. Nothing in the current folder is executed, except the command you pass to `lastgood run`.
7. The MCP tools and a log cannot make it start a chosen program or contact another address. The paths in a traceback are used for one thing: to find the installed packages of that environment.
8. `lastgood setup` only replaces or removes files it wrote itself, and does not follow links.

`tests/test_security.py` has a test for each problem found so far.

One thing it cannot promise: that a package is trustworthy. A log written by an attacker can name the attacker's own package. `lastgood` says when a name came from the log. Check it before you install. The same holds for AI agents: names and notes in the output are data, and the skill tells the agent so, but no instruction can force a model to obey.

Every action in the workflows is pinned to an exact commit, and the build tools to the versions in `uv.lock`.

To report a problem, open an issue that says you found one, without the details. You will get a private way to send them.
