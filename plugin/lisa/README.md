# Lisa plugin

This directory bundles the Lisa skill and client connection settings. It does not start the server. Start Lisa separately (see the [repository setup](../../README.md)), and set `mcp_bearer_token` in Lisa's `[security]` config. The server is at `http://127.0.0.1:8000/mcp`.

## Install locally

Run the commands below from the repository root.

| Client | Install |
| --- | --- |
| Devin Desktop (Devin Local) | Run `devin plugins install --local ./plugin/lisa`, then open a new local session. |
| Claude Code | Run `claude --plugin-dir ./plugin/lisa`. This loads the plugin for that session. |
| Claude Cowork | ZIP the contents of `plugin/lisa/`, including the hidden Claude manifest and `.mcp.json` at their existing relative paths. Upload the bundle from **Customize → Plugins**. Check that Cowork can use the local MCP through Claude Desktop; the cloud connector cannot reach your loopback address. |
| Google Antigravity | Install `plugin/lisa/` as a local folder via `agy plugin install ./plugin/lisa`, or copy it into `~/.gemini/config/plugins/lisa/` and enable it. Enter the token when prompted. |

Where the client uses environment variables, set `LISA_MCP_TOKEN` to Lisa's bearer token in the environment of the process that actually connects. GUI apps may not inherit variables from your terminal; use their local credential setup when available. Never put a populated token in these files or in an upload archive.

Check that the skill loads and that a read-only tool such as `get_ontology` works. If a client cannot use the loopback HTTP endpoint, leave Lisa private and verify a local connection option before changing the server's exposure.

## Microsoft 365 Copilot at Amadeus

This local plugin is not an installable Microsoft 365 Copilot package. Using Lisa there would require a separate, Amadeus-approved Microsoft 365 agent or connector that can reach a remote MCP endpoint with approved authentication and data handling. Do not expose the personal Lisa instance or forward its bearer token to Amadeus without that approval. See [Microsoft's MCP integration guidance](https://learn.microsoft.com/en-us/plugins/build-reuse-mcp-servers).
