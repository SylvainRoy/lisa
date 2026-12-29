# lisa

Standalone local personal knowledge system with MCP, Redis, Neo4j, and Google Workspace.

Lisa mirrors a Google Drive folder into a Markdown git repository, indexes it for full-text and
semantic search, extracts a knowledge graph from it, and exposes all of this, with Gmail, Calendar
and Contacts, to AI agents over MCP. It runs on your machine; document content and queries are
sent to Google (Drive, Workspace, Gemini).

## Architecture

```
Google Drive ──► ingestion ──► markdown git repo ──► Redis (full-text + vectors)
                     │                          └──► Neo4j (graph, personal_life.yaml ontology)
AI agents ──MCP──► mcp ──► Redis, Neo4j, documents, Gmail, Calendar, Contacts, ingestion
Browser ─────────► web ──► configuration, Google login, ingestion, MCP logs
```

| Service | Role | Address on the host |
|---|---|---|
| `web` | Management UI | <http://127.0.0.1:8080> |
| `mcp` | MCP server (Streamable HTTP) | <http://127.0.0.1:8000/mcp> |
| `ingestion` | Ingestion worker | internal only |
| `redis` | Search index, state, logs (RedisInsight) | <http://127.0.0.1:8001> |
| `neo4j` | Knowledge graph (Neo4j Browser) | <http://127.0.0.1:7474>, Bolt 7687 |

All state is in one directory, `LISA_DATA_DIR` (default: `./lisa-data`):

```
config/     config.toml, google_token.json (secrets)
markdown/   your pdftomd git repository, with .pdftomd-manifest.json
ontology/   your ontology git repository, with personal_life.yaml
redis/      Redis data
neo4j/      Neo4j data and logs
```

## Quickstart

Requirements: Linux with `git`, rootless Podman and `podman-compose`. The containers must resolve
each other by name (built in from Podman 4; Podman 3 needs the `dnsname` plugin).

```bash
git clone https://github.com/SylvainRoy/lisa.git && cd lisa
export LISA_DATA_DIR="$HOME/lisa-data"    # keep it set for every command below
git clone <your-pdftomd-markdown-repo> "$LISA_DATA_DIR/markdown"
git clone <your-ontology-repo>         "$LISA_DATA_DIR/ontology"
./lisa start
```

Then:

1. Set up Google (next section) and enter the values at <http://127.0.0.1:8080/config>.
2. Set `drive_root_folder_id`: the end of the folder's URL,
   `https://drive.google.com/drive/folders/<id>`. It must be the folder pdftomd converted.
3. Click **Connect Google Account**.
4. Run the dry-run check (below) before the first ingestion.

`config/config.toml` is generated on first start, with a random `db_password`. Use that password to
log in to Neo4j Browser (user `neo4j`) and RedisInsight (user `default`). Neo4j keeps the password
it was first started with, so changing it in the file alone breaks the connection.

## Google setup

1. In the [Google Cloud console](https://console.cloud.google.com/), create a project.
2. Enable the **Google Drive**, **Gmail**, **Google Calendar** and **People** APIs.
3. Configure the OAuth consent screen and add yourself as a test user. While the app is in
   "Testing", Google expires the login after 7 days; publish it to avoid that.
4. Create an OAuth client ID of type **Web application** with this authorized redirect URI:
   `http://127.0.0.1:8080/auth/google/callback`
5. Create a **Gemini API key** in [Google AI Studio](https://aistudio.google.com/apikey).
6. Enter `oauth_client_id`, `oauth_client_secret` and `gemini_api_key` in the configuration page.

Lisa asks for read and write access to Drive and Calendar, read access to Contacts, and read and
draft access to Gmail (it has no tool that sends). Lisa uses its direct Drive tools only when you
explicitly request the operation. If you previously connected with read-only Drive access, reconnect
your Google account to grant the new permissions.

## Check before the first ingestion

The first run matches your existing Markdown files to the files in Drive so that they are not
converted again. Verify that match first. The check changes nothing:

```bash
podman-compose exec ingestion python -m lisa.ingestion check
```

or click **Check for new documents** in the web UI. In the `drive` result:

- `up_to_date` should be close to the number of documents;
- `to_convert` should list only what is really new or changed;
- `deleted` should be empty, or list only files you removed from Drive.

**Do not run the ingestion if the result looks wrong.** A wrong folder ID can delete the Markdown
files that match nothing, then commit the deletion.

`index` and `graph` list every document before the first run: each one is then embedded and
analysed with Gemini, which takes time and is billed.

## Commands

```bash
./lisa start            # create the data directories, build and start
./lisa stop
./lisa status
./lisa ingest           # start an ingestion run
./lisa logs [service]   # redis, neo4j, ingestion, mcp, web
./lisa export backup.tar.gz [--force]
./lisa import backup.tar.gz [--yes]  # -y also skips confirmation
./lisa import-graph graph.yaml [--no-mark-head]
./lisa export-graph [graph.yaml]
```

The same with `podman-compose`, from the repository, with `LISA_DATA_DIR` set:

```bash
podman-compose up -d --build     # use ./lisa start the first time
podman-compose down
podman-compose logs -f ingestion
podman-compose restart mcp       # needed after changing mcp_bearer_token
podman-compose exec ingestion python -m lisa.ingestion run
```

After ingestion has finished, backfill missing Drive links from the Markdown manifest:

```bash
podman-compose exec ingestion python -m lisa.ingestion repair-source-urls
```

The repair normalizes the manifest and updates existing Redis chunks and, when enabled,
Neo4j documents. It can be run again safely and does not rename files, generate embeddings
or run graph extraction. Do not run it concurrently with ingestion.

## Import and export the knowledge graph

`import-graph` loads a `PersonalGraph` YAML file (the format of `personal_life.yaml`) into
Neo4j. It can be run again: entities are merged by `id`, and nothing is removed from the graph.
Read the warnings: what does not fit the ontology is left out.

It also records the current Markdown commit as already extracted, so later runs only analyse
documents that change after it. With `--no-mark-head`, the next run analyses them as if nothing
had been imported. A document is linked to its Markdown file by Drive file ID (`source_url` or
`source_id`), else by `markdown_path`.

To index for search without any Neo4j extraction, untick `enable_neo4j` on the Configuration
page (`[ingestion] enable_neo4j = false`). Once it is ticked again, the next run extracts what
changed since the last extraction.

If a linked document later changes and is extracted again, the extraction replaces its evidence
links. Entities and relationships imported from the file stay.

`export-graph` writes the graph back in the same format, to the terminal or to a file.

## Git repositories

Lisa is the source of truth for `markdown/` and `ontology/`: it never pushes or pulls them. Each
ingestion run that changes documents makes a local commit in `markdown/`, which later runs compare
to find what changed. To copy or back up either repository, use git from your computer.

## MCP clients

Lisa serves Streamable HTTP at `http://127.0.0.1:8000/mcp`. The [web dashboard](http://127.0.0.1:8080/#mcp)
also has a connection guide.

### Generate and configure a bearer token

```bash
openssl rand -hex 32
```

Save the generated value as `mcp_bearer_token` under `[security]` in
`$LISA_DATA_DIR/config/config.toml`, or set it in the [web configuration](http://127.0.0.1:8080/config).
Run `./lisa stop` and `./lisa start` to apply the change. Use that same value wherever the examples
refer to `LISA_MCP_TOKEN` or `<token>`. Keep it out of source control and plugin archives.

A bearer token is **optional for local connections**, but recommended: without it, any program
on your computer can use Lisa's tools. To run without authentication, leave `mcp_bearer_token`
empty and omit the authorization header from the client.

For the terminal examples that use `LISA_MCP_TOKEN`, enter the token in Bash without typing it
into your shell history:

```bash
read -rsp 'Lisa bearer token: ' LISA_MCP_TOKEN; printf '\n'
export LISA_MCP_TOKEN
```

### 1. Set up the plugin from the command line

The plugin bundles the Lisa skill and MCP connection settings. From the repository root:

- **Devin Desktop (Devin Local) or Devin CLI:** Run `devin plugins install --local ./plugin/lisa`,
  then open a new local session with `LISA_MCP_TOKEN` available to the client.
- **Claude Code:** Run `claude --plugin-dir ./plugin/lisa` from the shell with `LISA_MCP_TOKEN`
  set. This loads the plugin for that session.
- **Google Antigravity:** Run `agy plugin install ./plugin/lisa`, then enable **Lisa** and enter
  your token when prompted for `LISA_MCP_TOKEN`.
- **Claude Cowork:** There is no Cowork CLI install step. Use the
  [plugin upload instructions](plugin/lisa/README.md#2-set-up-the-plugin-manually) and make the
  token available to the local session.

See the [plugin guide](plugin/lisa/README.md) for manual plugin setup and client limitations.
For clients that can't use this local bundle, use MCP-only setup below.

### 2. Set up only the MCP server from the command line

These commands register the already-running Lisa server, without the Lisa skill.

**Claude Code**

```bash
claude mcp add --transport http lisa http://127.0.0.1:8000/mcp \
  --header "Authorization: Bearer $LISA_MCP_TOKEN"
```

**Devin Desktop (Devin Local) or Devin CLI**

```bash
devin mcp add --scope user --header "Authorization: Bearer $LISA_MCP_TOKEN" \
  lisa http://127.0.0.1:8000/mcp
```

**Google Antigravity**

```bash
agy mcp add --type http -H "Authorization: Bearer $LISA_MCP_TOKEN" lisa http://127.0.0.1:8000/mcp
```

**GitHub Copilot in VS Code** (editor-managed MCP configuration; start VS Code with
`LISA_MCP_TOKEN` in its environment)

```bash
code --add-mcp '{"name":"lisa","type":"http","url":"http://127.0.0.1:8000/mcp","headers":{"Authorization":"Bearer ${env:LISA_MCP_TOKEN}"}}'
```

If you use the native Copilot configuration shared with **GitHub Copilot CLI**, add Lisa there
instead:

```bash
copilot mcp add --transport http --header 'Authorization: Bearer ${LISA_MCP_TOKEN}' \
  lisa http://127.0.0.1:8000/mcp
```

**Claude Desktop**, **Claude Cowork**, and **Devin on the web** do not have a corresponding CLI
command for registering Lisa on those surfaces. See their manual options below.

### 3. Set up manually by editing the client configuration

Merge the `lisa` entry into the client's existing configuration, preserving other entries.
Replace `<token>` with your bearer token where shown, and keep populated files private.

**Claude Code** (project-root `.mcp.json`; launch Claude Code with `LISA_MCP_TOKEN` set)

```json
{
  "mcpServers": {
    "lisa": {
      "type": "http",
      "url": "http://127.0.0.1:8000/mcp",
      "headers": { "Authorization": "Bearer ${LISA_MCP_TOKEN}" }
    }
  }
}
```

**Claude Desktop** (`claude_desktop_config.json`, through the `mcp-remote` bridge, needs Node.js)

```json
{
  "mcpServers": {
    "lisa": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "http://127.0.0.1:8000/mcp",
               "--header", "Authorization: Bearer <token>"]
    }
  }
}
```

**Claude Cowork:** Use the Claude Desktop configuration above if your Cowork session supports
that local MCP connection. A cloud connector cannot reach Lisa's loopback address.

**GitHub Copilot in VS Code** (`.vscode/mcp.json` for editor-managed MCP; start VS Code with
`LISA_MCP_TOKEN` in its environment)

```json
{
  "servers": {
    "lisa": {
      "type": "http",
      "url": "http://127.0.0.1:8000/mcp",
      "headers": { "Authorization": "Bearer ${env:LISA_MCP_TOKEN}" }
    }
  }
}
```

For native **GitHub Copilot** configuration, use `~/.copilot/mcp-config.json` (or
`$COPILOT_HOME/mcp-config.json`) with the same entry under `mcpServers` instead of `servers`,
and use `${LISA_MCP_TOKEN}` in the header instead of `${env:LISA_MCP_TOKEN}`.

**Devin Desktop or Devin CLI** (`~/.config/devin/mcp_config.json`)

```json
{
  "mcpServers": {
    "lisa": {
      "url": "http://127.0.0.1:8000/mcp",
      "transport": "http",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

**Google Antigravity** (`~/.gemini/config/mcp_config.json`)

```json
{
  "mcpServers": {
    "lisa": {
      "serverUrl": "http://127.0.0.1:8000/mcp",
      "headers": { "Authorization": "Bearer <token>" }
    }
  }
}
```

**Devin on the web.** Cloud sessions cannot reach your `127.0.0.1`; they need a public HTTPS tunnel
to port 8000, for example `ngrok http 8000 --host-header=rewrite` (Lisa rejects other host names).
This exposes your documents, mail and calendar to the internet, protected only by the token: set
`mcp_bearer_token` first, close the tunnel when you are done, and on a work computer check that your
company allows it. Then in Devin, open [Customize → MCPs](https://app.devin.ai/customize?tab=mcps),
click **+** then **New MCP**, choose the HTTP transport, set the server URL to
`https://<your-tunnel-host>/mcp`, and add the header `Authorization: Bearer <token>`.

## Move to another machine

Export the entire `LISA_DATA_DIR`, including databases, configuration and hidden files.
Save the archive outside that directory. Use `--force` only if you want to replace an
existing archive.

```bash
./lisa export lisa-data.tar.gz
```

The archive contains your secrets; keep it private. Copy it to the new machine, then run:

```bash
git clone https://github.com/SylvainRoy/lisa.git && cd lisa
export LISA_DATA_DIR="$HOME/lisa-data"
./lisa import /path/to/lisa-data.tar.gz
./lisa start
```

Import **replaces** the entire data directory; it does not merge files. Lisa asks for
confirmation if the destination contains data. Use `--yes` to skip the prompt.
Both commands stop Lisa's services while working and restart them only if they were
running beforehand.

## Development

```bash
uv sync
uv run pytest
uv run ruff check
```

`tests/test_integration.py` runs against real Redis Stack and Neo4j servers when
`LISA_TEST_REDIS_URL`, `LISA_TEST_NEO4J_URI` and `LISA_TEST_DB_PASSWORD` are set.
**It wipes both databases**: never point it at your Lisa data.
