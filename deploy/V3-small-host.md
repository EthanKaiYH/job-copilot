# Small-host settings

Run one Uvicorn worker. Set `OMP_NUM_THREADS=1` and `OPENBLAS_NUM_THREADS=1` in the process environment before startup on a two-core host. Build the frontend separately. Keep model inference and embeddings remote.

| Setting | Default | Scope |
| --- | ---: | --- |
| CHAT_MAX_CONCURRENCY | 2 | Shared by chat, job analysis, interviews, profiles and resume generation. One slot per ordinary identity |
| TOOL_POOL_SIZE | 3 | Up to two calls per ordinary identity with the default pool size, including timed-out calls until they exit |
| BM25_CACHE_ENTRIES | 4 | Maximum cached conversation indexes |
| BM25_CACHE_TTL_SECONDS | 600 | Idle entries expire on cache access |
| BM25_CACHE_MAX_CHARS | 200000 | Total text characters across cached indexes |
| CONVERSATION_INDEX_CACHE_SIZE | 0 | FAISS object cache disabled |

The cache budget excludes token statistics and temporary allocations. A single large upload can still cause a memory spike. Conversation index writes are serialized. A failed rebuild after document deletion invalidates the old index. The next successful upload triggers a full rebuild. Only documents marked indexed in the database can reach reranking.

## Offline workload

Run the following from the repository root on a Docker host. Each batch creates two sessions and executes five turns per session. The script checks streaming events and persisted message counts. It uses temporary SQLite, synthetic documents, FAISS, BM25 and RRF with simulated model and tool responses.

```sh
docker build -f backend/Dockerfile -t jc-small-host .
docker run --rm --network none --cpus 2 --memory 350m --memory-swap 350m -e OMP_NUM_THREADS=1 -e OPENBLAS_NUM_THREADS=1 jc-small-host python scripts/bench_small_host.py --batches 100
```

Compare Linux process RSS at the same turn counts. Measure HTTP traffic, MySQL, real model calls, file exports and other services separately before setting production capacity.

Add `--accounts` to the offline benchmark to check session ownership and source documents across two synthetic accounts. Use a single worker for in-process limits and guest transfer coordination.
