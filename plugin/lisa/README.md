# Lisa plugin

This directory bundles the Lisa skill and client connection settings. It does not start the server.
Start Lisa separately (see the [repository quickstart](../../README.md#quickstart)). The plugin
connects to `http://127.0.0.1:8000/mcp`.

## Generate and configure a bearer token

```bash
openssl rand -hex 32
```

Save the value as `mcp_bearer_token` under `[security]` in `$LISA_DATA_DIR/config/config.toml`,
or set it in the [web configuration](http://127.0.0.1:8080/config). Run `./lisa stop` and
`./lisa start` to apply the change. Use that same value for `LISA_MCP_TOKEN` in each option below.

A bearer token is **optional for local connections**, but recommended: without it, any program
on your computer can use Lisa's tools. To run without authentication, leave `mcp_bearer_token`
empty and remove the `Authorization` header from a private copy of the plugin's MCP config
(`.mcp.json` for Devin and Claude; `mcp_config.json` for Antigravity, where you also remove the
`LISA_MCP_TOKEN` entry in `variables`).

## 1. Set up the plugin from the command line

Run the commands below from the repository root. For clients that use the environment, enter the
token in Bash without typing it into your shell history:

```bash
read -rsp 'Lisa bearer token: ' LISA_MCP_TOKEN; printf '\n'
export LISA_MCP_TOKEN
```

- **Devin Desktop (Devin Local) or Devin CLI:** Run `devin plugins install --local ./plugin/lisa`,
  then open a new local session. Make sure the process running the session can read
  `LISA_MCP_TOKEN`; an already-running GUI app may not inherit variables from your terminal.
- **Claude Code:** Run `claude --plugin-dir ./plugin/lisa` in the same shell to load the plugin
  for that session with `LISA_MCP_TOKEN` set.
- **Google Antigravity:** Run `agy plugin install ./plugin/lisa`. In **Plugins → Installed**
  (or `/plugin`), enable **Lisa** and enter your token when prompted for `LISA_MCP_TOKEN`.
- **Claude Cowork:** There is no Cowork CLI install step; use the manual upload below.

## 2. Set up the plugin manually

- **Devin Desktop (Devin Local) or Devin CLI:** Register a local folder with the command above.
  If you need to edit the connection settings, update `.mcp.json` in that folder, keeping
  `Authorization: Bearer ${LISA_MCP_TOKEN}` as a variable reference. Supply the token in the
  environment of the local session rather than putting it in the file.
- **Claude Code:** To load Lisa without passing a flag each time, add
  `export CLAUDE_CODE_PLUGIN_DIRS="/absolute/path/to/lisa/plugin/lisa"` to the shell startup
  file used to launch Claude Code (such as `~/.bashrc`). Start Claude Code with
  `LISA_MCP_TOKEN` set; the plugin's `.mcp.json` uses it in the bearer header.
- **Claude Cowork:** ZIP the contents of `plugin/lisa/`, keeping the hidden Claude manifest
  and `.mcp.json` at their existing relative paths. Upload the bundle from **Customize → Plugins**.
  Make `LISA_MCP_TOKEN` available to the local process that connects to Lisa. Verify that your
  Cowork session can use the local MCP through Claude Desktop; a cloud connector cannot reach
  your loopback address.
- **Google Antigravity:** Copy the folder to `~/.gemini/config/plugins/lisa/`. The bundled
  `mcp_config.json` declares the bearer token variable. Enable **Lisa** under **Plugins → Installed**
  and enter your token when prompted for `LISA_MCP_TOKEN`.

Never put a populated token in the plugin files or in an upload archive. For clients that can't
load this bundle, see [MCP-only setup](../../README.md#mcp-clients).

Check that the skill loads and that a read-only tool such as `get_ontology` works. If a client cannot use the loopback HTTP endpoint, leave Lisa private and verify a local connection option before changing the server's exposure.

## Microsoft 365 Copilot at Amadeus

This local plugin is not an installable Microsoft 365 Copilot package. Using Lisa there would require a separate, Amadeus-approved Microsoft 365 agent or connector that can reach a remote MCP endpoint with approved authentication and data handling. Do not expose the personal Lisa instance or forward its bearer token to Amadeus without that approval. See [Microsoft's MCP integration guidance](https://learn.microsoft.com/en-us/plugins/build-reuse-mcp-servers).
