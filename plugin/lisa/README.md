# Connect an AI assistant to Lisa

Start Lisa first (see the [quickstart](../../README.md#quickstart)). The default MCP endpoint is
`http://127.0.0.1:8000/mcp` and uses Streamable HTTP. The bundled plugin reads the endpoint from
`LISA_MCP_URL`. It must be reachable from the machine or cloud session running the assistant,
not just from your workstation.

## 1. Decide whether to use a bearer token

- **Same machine, loopback only (`127.0.0.1`): No bearer token is needed.** The AI client and
  the MCP server must both run on that machine, and the server must be reachable only over
  loopback. Without a token, other programs on the same machine can also use Lisa's tools.
- **Anything else: Use a named bearer token per client.** Configure
  [named clients and tool permissions](../../README.md#mcp-clients) before connecting a remote
  client. Give each client only the tools it needs.

If you choose not to use a token, leave `mcp_bearer_token` empty and follow the MCP-only commands
below without the `--header` or `-H` option, or without the `headers` property in the VS Code command.
The bundled plugin configurations expect a token.

To configure a token:

1. Generate a token:

   ```bash
   openssl rand -hex 32
   ```

2. Save the value as `token` in that client's `[mcp_clients.<name>]` table in
   `$LISA_DATA_DIR/config/config.toml` (default: `./lisa-data/config/config.toml`).
   For legacy local-only use without any named clients, you can instead set
   `mcp_bearer_token` under `[security]` or on the web UI's `/config` page.
   Run `./lisa stop` and `./lisa start` to apply the change.
3. In Bash, enter the client's token when prompted and export it as `LISA_MCP_TOKEN`.
   This keeps the value out of shell history.

   ```bash
   read -rsp 'Lisa bearer token: ' LISA_MCP_TOKEN; printf '\n'
   export LISA_MCP_TOKEN
   ```

   Make the variable available to the process that connects to Lisa. An already-running
   desktop app may not inherit it from your terminal. Don't commit the token or include
   it in a plugin bundle.

## 2. Set up from the command line (preferred)

Prefer the plugin when supported: it bundles the Lisa skill and its MCP connection. Run
commands that use `./plugin/lisa` from the repository root. The MCP-only commands register
the server without the skill. Choose one method per assistant. For MCP-only commands, replace
the example URL with your actual endpoint if it differs.

For the bundled plugin, set `LISA_MCP_URL` alongside `LISA_MCP_TOKEN` in the assistant's
environment (or in the plugin's settings if it prompts for variables):

```bash
export LISA_MCP_URL='http://127.0.0.1:8000/mcp'
# For a cloud client, use a reachable HTTPS endpoint instead:
# export LISA_MCP_URL='https://lisa-mcp.tameye.org/mcp'
```

### Devin Desktop (Devin Local) or Devin CLI

Plugin (recommended): install directly from GitHub without cloning the repository.

```bash
devin plugins install SylvainRoy/lisa#plugin/lisa
```

Devin loads the installed Lisa skill at startup. Open a new local session with
`LISA_MCP_URL` and `LISA_MCP_TOKEN` in its environment.

To install from a local checkout instead:

```bash
devin plugins install --local ./plugin/lisa
```

MCP only:

```bash
devin mcp add --scope user --header "Authorization: Bearer $LISA_MCP_TOKEN" \
  lisa http://127.0.0.1:8000/mcp
```

Devin cloud sessions cannot reach the loopback endpoint on your machine. If the Lisa plugin
is installed in a cloud session, set both variables there, using the reachable HTTPS URL and
an individual named-client token. Variables in your local shell do not carry over.

### Claude Code

Plugin (loads for the current session):

```bash
claude --plugin-dir ./plugin/lisa
```

MCP only:

```bash
claude mcp add --transport http lisa http://127.0.0.1:8000/mcp \
  --header "Authorization: Bearer $LISA_MCP_TOKEN"
```

### Claude Desktop and Claude Cowork

The Claude Code commands do not register Lisa with Claude Desktop or Cowork. These surfaces
do not have a corresponding CLI setup for Lisa.

### Google Antigravity

Plugin:

```bash
agy plugin install ./plugin/lisa
```

In **Plugins → Installed** (or `/plugin`), enable **Lisa** and provide `LISA_MCP_URL` and
`LISA_MCP_TOKEN` when prompted.

MCP only:

```bash
agy mcp add --type http -H "Authorization: Bearer $LISA_MCP_TOKEN" lisa http://127.0.0.1:8000/mcp
```

### GitHub Copilot

MCP only, for GitHub Copilot CLI or the native Copilot configuration in VS Code:

```bash
copilot mcp add --transport http --header 'Authorization: Bearer ${LISA_MCP_TOKEN}' \
  lisa http://127.0.0.1:8000/mcp
```

If you use VS Code's editor-managed MCP configuration instead:

```bash
code --add-mcp '{"name":"lisa","type":"http","url":"http://127.0.0.1:8000/mcp","headers":{"Authorization":"Bearer ${env:LISA_MCP_TOKEN}"}}'
```

After connecting, try a read-only Lisa tool such as `get_ontology`.
