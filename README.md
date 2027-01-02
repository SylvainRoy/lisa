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

| Service | Role | Default address on the host |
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

Requirements: Linux with `git`, rootless Podman with `keep-id:uid=...,gid=...` support, and
`podman-compose`. Run Lisa as the owner of `LISA_DATA_DIR` and its Git worktrees; that host
user is mapped to the app containers' non-root user.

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

`config/config.toml` is generated on first start with separate random `redis_password` and
`neo4j_password` values under `[security]`. Existing configs fall back to `db_password` for
each unset password. Use the respective password in RedisInsight (user `default`) and Neo4j
Browser (user `neo4j`). Neo4j keeps its initialized password: change it in Neo4j before changing
the effective password in the file. Restart Lisa after changing a password.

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

## Network configuration

By default, Lisa publishes its services only on `127.0.0.1`. Change the host-side IP address
and ports in the **Network** section of the web configuration or in
`$LISA_DATA_DIR/config/config.toml`. For a new installation the file is created on first start.
The defaults are:

```toml
[network]
bind_ip = "127.0.0.1"
mcp_port = 8000
web_port = 8080
redis_ui_port = 8001
neo4j_http_port = 7474
neo4j_bolt_port = 7687
```

Use a local interface's IPv4 or IPv6 address, without brackets, and decimal port numbers.
After changing the values, run `./lisa stop` and `./lisa start`. The launcher applies the
settings to the published ports; internal container ports stay the same. When using
`podman-compose` directly, either keep the defaults or supply `LISA_BIND_IP` and the
corresponding `LISA_*_PORT` environment variables (bracket an IPv6 address for Compose).
Nonempty environment variables override the file when using `./lisa`.

Update the **URLs** settings to match where your browser actually reaches the web UI,
Neo4j Browser, and RedisInsight. For a DNS name or a wildcard bind address (`0.0.0.0`
or `::`), set `urls.web_ui_url` to the address clients will use; the web UI and MCP
allow its hostname, not arbitrary Host headers. Update the Google OAuth redirect URI
if the web UI address changes.

A non-loopback bind publishes all five ports beyond localhost. The web UI has no login.
Keep these ports on a trusted private network or behind appropriate access controls; don't
publish them directly to the internet. Configure a separate named token for each remote MCP
client, and use TLS where traffic leaves a trusted network.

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

Use `./lisa start` to build and start the stack: it reads the effective DB passwords and
passes only the relevant one to each DB container. Other commands can be run directly with
`podman-compose`, from the repository, with `LISA_DATA_DIR` set:

```bash
podman-compose logs -f ingestion
podman-compose exec ingestion python -m lisa.ingestion run
```

Use `./lisa stop` rather than `podman-compose down` to let ingestion drain before the
databases stop. The worker waits up to 25 seconds for active runs.

After ingestion has finished, backfill missing Drive links from the Markdown manifest:

```bash
podman-compose exec ingestion python -m lisa.ingestion repair-source-urls
```

The repair normalizes the manifest and updates existing Redis chunks and, when enabled,
Neo4j documents. It can be run again safely and does not rename files, generate embeddings
or run graph extraction. Do not run it concurrently with ingestion.

## Import and export the knowledge graph

`import-graph` loads a `PersonalGraph` YAML file (the format of `personal_life.yaml`) into
Neo4j. It can be run again: entities are merged by a matching ontology key or their `id`,
and nothing is removed from the graph.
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

Configure named clients in `$LISA_DATA_DIR/config/config.toml` and restart Lisa:

```toml
[mcp_clients.claude-code]
token = "<unique random token>"

[mcp_clients.devin]
token = "<different random token>"
allowed_tools = ["search_fulltext", "read_document", "update_document"]
```

With no `mode`, omit `allowed_tools` for the default read-only policy, or set an explicit
list to replace that default (`[]` permits no tools). With `mode = "readonly"`,
`allowed_tools` adds to the read-only policy; `mode = "full"` allows all tools.
`denied_tools` always takes precedence. The read-only policy excludes `query_graph`, because it accepts
write-capable Cypher, or tools that change Drive, draft mail, modify Calendar, update documents,
or trigger ingestion. A configured named client requires authentication; when any named
clients exist, the local legacy token is not accepted. Each client sends its own
`Authorization: Bearer <token>` header.

See the [Lisa integration guide](plugin/lisa/README.md) to connect your AI assistant.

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

## Reconcile duplicate entities

Define business identifiers with LinkML `unique_keys` on the relevant ontology classes. Lisa
matches complete keys before graph extraction or import writes an entity, and warns rather than
choosing between multiple existing matches.

To review existing duplicates and property conflicts, run:

```bash
podman-compose exec ingestion python -m lisa.ingestion dedup
```

After reviewing the report and backing up the graph, add `--apply` to merge the duplicates.
Do not run it concurrently with ingestion or other graph writes. Applying merges requires
Neo4j 5.26 or later.

## Development

```bash
uv sync
uv run pytest
uv run ruff check
```

`tests/test_integration.py` runs against real Redis Stack and Neo4j servers when
`LISA_TEST_REDIS_URL`, `LISA_TEST_NEO4J_URI` and `LISA_TEST_DB_PASSWORD` are set.
**It wipes both databases**: never point it at your Lisa data.
