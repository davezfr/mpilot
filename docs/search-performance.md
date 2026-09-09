# Search performance and request telemetry

MPilot keeps successful public IMDb metadata in a small in-process cache. IMDb
title metadata uses a one-hour TTL and at most 256 entries by default. IMDb
season lists use a five-minute TTL and at most 128 entries. Set either TTL or
its `MAX_ENTRIES` value to `0` to disable that cache and its in-flight
coalescing. The values are read when `Settings.from_env()` builds the API
settings:

| Setting | Environment variable | Default |
| --- | --- | ---: |
| IMDb title metadata TTL | `MPILOT_ACQUISITION_IMDB_METADATA_CACHE_TTL_SECONDS` | `3600` |
| IMDb title metadata capacity | `MPILOT_ACQUISITION_IMDB_METADATA_CACHE_MAX_ENTRIES` | `256` |
| IMDb season-list TTL | `MPILOT_ACQUISITION_IMDB_SEASONS_CACHE_TTL_SECONDS` | `300` |
| IMDb season-list capacity | `MPILOT_ACQUISITION_IMDB_SEASONS_CACHE_MAX_ENTRIES` | `128` |

The equivalent `QBITLARR_IMDB_*` names are also accepted. Cache entries hold
only copied public metadata or season numbers. Candidates, authorization
state, and download links are never stored. Expired, empty, failed, or
cancelled lookups are not retained. Concurrent callers for one key share one
loader task per event loop; a cancelled caller does not cancel the shared
lookup, and completed values can be reused by a later event loop.

Search API handlers emit one JSON `search_telemetry` completion event at
`INFO` level. It contains a generated `request_id`, operation, total duration,
phase durations for `metadata`, `indexer`, and `validation`, and counts of
monitored outbound HTTP attempts. Cache events report `hit`, `miss`, and
`coalesced`; a coalesced event is a waiter observing a miss already being
loaded, so it is a subset of miss requests. `upstream_duration_ms` is the sum
of the measured durations of individual attempts and can exceed a parallel
phase's wall-clock duration. Provider and operation names are fixed enums. The
telemetry payload does not contain caller text, title,
magnet, download URL, credentials, or user identity.

The monitored request count covers MPilot's HTTP calls to Plex, Wikidata,
IMDb, Prowlarr search/indexer metadata, and Prowlarr torrent-file validation,
including fallback, retry, redirect, and streaming attempts. It does not count
requests made internally by Prowlarr or the qBittorrent SDK. If a caller is
cancelled while its shared metadata task continues, a separate
`search_request_late_upstream` event records the fixed provider/stage and the
original request ID so the call is not silently lost from observability. Each
late event represents one HTTP attempt that finished after the initiating
request's completion event.

The cache can be cleared in tests or controlled diagnostics with
`mpilot.acquisition.services.metadata_cache.clear_metadata_cache()`; this
does not cancel active shared work.

## HTTP connection reuse and lifetime

The API, MCP server, and acquisition CLI bind one `HttpClientPool` for the
runtime scope they own. The pool creates short-lived request clients over a
bounded set of shared HTTP transports, so concurrent calls can reuse TCP
connections while each request keeps its own headers, authentication, and
cookie jar. A redirect chain can therefore retain its `Set-Cookie` state;
that state is discarded when the request client is returned to the pool and
cannot leak into the next operation.

The FastAPI and MCP lifespan contexts close the pool after active borrowers
drain. CLI commands use the same scope for the command and close it before
exit. A pool is tied to the event loop that created it; using it from another
loop raises an error rather than reusing a client with stale loop state. A
call made outside an owned scope gets the legacy one-request client and is
closed by that call. The pool has a fixed transport bound to prevent a
long-running process from accumulating clients as request parameters change.

The pool preserves HTTPX environment proxy and `NO_PROXY` routing, including
for pooled requests. Explicit timeout, redirect, transport, headers, and
base-URL settings remain request-scoped. Pool shutdown waits for borrowers,
then closes transports even when the caller is cancelled; close failures are
collected for diagnostics.
