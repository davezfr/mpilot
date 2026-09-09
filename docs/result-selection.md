# Binding a release choice to its result set

Search responses with release choices include `query_id` and `snapshot_version`.
Save both with the displayed one-based `index`. Each search appends a new version,
including empty results. A later season search or complementary search makes the
previous version stale; refresh the choices and ask the user to select again.
MPilot never falls back to an older nonempty result set.

MCP `acquisition_download` accepts:

```json
{"query_id":"saved-query-id","snapshot_version":2,"result_index":1}
```

Use the binding in `agent_clarify.response_mapping` (also included in API
`choice_buttons`). For a confirmed episode bundle, pass the same `query_id` and
`snapshot_version` for each index in `result_indexes`. Numeric choices without a
version are rejected with a refresh-and-reselect error. Do not infer the version
from the current snapshot after the user has selected an older displayed list.

The REST `POST /download` endpoint accepts the same three fields. The API client
and CLI preserve the binding:

```sh
mpilot acquisition download --query-id saved-query-id --snapshot-version 2 --result-index 1
```

MCP resolves the private download URL from the authorized snapshot, then forwards
the version with that URL. REST checks the version again before accepting the
selection, so a search between MCP resolution and the download request cannot
silently change the selected release. Ownership and release identity checks
still apply. Missing, stale, or invalid numbered selections are client errors;
they do not enqueue a torrent.

Low-level callers may continue to send `download_link` directly, optionally with
`query_id` for the existing context and identity validation. A supplied
`snapshot_version` restricts that link to the current matching result set. Passing
both `download_link` and `result_index` directly to REST or MCP is rejected.
