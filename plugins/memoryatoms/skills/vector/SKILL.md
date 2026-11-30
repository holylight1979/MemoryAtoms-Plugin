---
name: vector
description: Vector service management - start/stop/rebuild the local Vector Service (LanceDB + Ollama); a computer connected to a memory server does not keep a local vector store by default and asks the server for semantic search, so this skill only matters while local vectors are on. 向量服務管理：啟動/停止/重建本機 Vector Service
---

# /memoryatoms:vector — Vector service management

> One entry for the memory vector service: status, start/stop, index rebuild, semantic search.
> Global skill; works in any project.
> A computer connected to a memory server does not keep a local vector store by default; semantic search (finding cards by meaning, not by literal words) asks the server instead. Only installs without a server use the local vector service.

---

## Usage

```
/memoryatoms:vector                    # default: show status
/memoryatoms:vector status             # service status + index stats
/memoryatoms:vector start              # start the daemon
/memoryatoms:vector stop               # stop the daemon
/memoryatoms:vector reindex            # full index rebuild
/memoryatoms:vector reindex --incremental  # incremental index
/memoryatoms:vector search keywords    # semantic search (for debugging)
```

---

## Argument parsing

Take the subcommand from `$ARGUMENTS`:
- empty / `status` → status query
- `start` → start
- `stop` → stop
- `reindex [--incremental]` → index rebuild
- `search <query>` → semantic search

---

## Is local vector on (how to read and switch it)

- Setting key `vector_search.client_vector`, three values:
  - `"auto"` (default): local vector is off when a memory server is configured, on when none is.
  - `true`: force local vector on.
  - `false`: force local vector off.
- Where to change it: the factory template is `workflow/config.json` (its `client_vector` key has a `_doc_` note); a local override goes in `workflow/config.local.json`. Settings merge only one level deep, so copy the whole `vector_search` section over and then edit it.
- After changing: restart the session; the memory server does not need a restart.
- While off: session start does not start the local vector service (if an old local service is still alive, start sends it one /shutdown); each prompt's search goes to the server's `/vector/search` (waits 3.0 seconds), and write-time dedupe and conflict detection go to `/vector/similar`; if the server is unreachable it falls back to trigger words plus BM25 (keyword ranking) and records one `remote_fallback`; a short circuit-breaker state is kept in `workflow/vector-breaker.json`. When there is no semantic search, session start prints one line saying why.
- Installs without a server: behave as before; the subcommands below work as usual.

## Which path this computer is on now

- Read the `vector_only` field in `Logs/injection-turns.jsonl`: per prompt, the number of cards found only thanks to vectors (path relative to the data root `~/.claude`).
- Read `remote_fallback` in the embedding stats file `workflow/memory-server/embed-stats.json`: a number there means a query to the server failed and fell back.
- How to read it: local vector off with a low `remote_fallback` is normal server use; a `remote_fallback` that keeps growing means the server path is not working and BM25 plus trigger words are carrying the load.

---

## Subcommands (only meaningful while local vector is on)

The start, stop, reindex and search commands below only matter while local vector is on; while it is off they manage a store nobody is keeping, so check the switch in the section above first.

---

## Subcommand: status (default)

Run with the Bash tool:

```bash
python "${CLAUDE_PLUGIN_ROOT}/tools/rag-engine.py" status
```

Interpret the output and report:
- Whether the service is running (the port follows the data root: `python "${CLAUDE_PLUGIN_ROOT}/tools/memory-vector-service/starter.py" --print-port`)
- Indexed file count / total vector count
- Ollama embedding model status
- Last index time

## Subcommand: start

```bash
python "${CLAUDE_PLUGIN_ROOT}/tools/rag-engine.py" start
```

After starting, run `health` automatically to confirm success.

## Subcommand: stop

```bash
python "${CLAUDE_PLUGIN_ROOT}/tools/rag-engine.py" stop
```

## Subcommand: reindex

```bash
python "${CLAUDE_PLUGIN_ROOT}/tools/rag-engine.py" index [--incremental]
```

- No flag → full rebuild (delete the old index and re-embed every atom)
- `--incremental` → process only added/modified files

Before running, warn that a full rebuild takes a while (depends on the atom count) and confirm the user wants to continue.
Incremental indexing runs directly with no confirmation.

When done, show the index stats.

## Subcommand: search

```bash
python "${CLAUDE_PLUGIN_ROOT}/tools/rag-engine.py" search "query text" --top-k 5
```

Show the results:
- For each result: the atom name, similarity score, and matching snippet
- Purpose: verify vector search quality and debug retrieval problems
