# Movie resource monitoring

After a confirmed IMDb movie has no results from the primary and complementary
searches, the MCP response includes `resource_watch_offer`. The agent asks whether
the user wants weekly monitoring. Only explicit agreement authorizes
`acquisition_monitor_movie(confirmed=true)`. Refusing creates no subscription.
TV series and failed or unresolved metadata searches do not offer monitoring.
The offer includes an `agent_clarify` consent card with unchanged `✅` / `❌`
choices so chat hosts can validate it as a fresh interactive prompt. Hosts using
Hermes's `questions` array must validate the single nested question, including
its choices, rather than expecting the legacy top-level question fields.

Complementary resource searches reuse complete canonical movie metadata from the
saved IMDb query; only incomplete snapshots require another metadata lookup.

The registration tool reads the saved query, checks its requester ownership,
movie identity and empty search history, and stores a subscription per IMDb ID
and requester. Duplicate registration leaves an active subscription's schedule
unchanged. The agent passes the authenticated original requester, their private
Hermes delivery target, and the current conversation language. Telegram numeric
requesters can only subscribe with their own private Telegram target. As with
other acquisition tools, a shared bot's trusted gateway must supply requester
identity; use requester-bound MCP/API credentials for untrusted clients.

`acquisition_list_movie_monitors` lists the caller's subscriptions;
`acquisition_cancel_movie_monitor` cancels their subscription by IMDb ID.
Monitoring only checks availability. It never queues a download.

## Running the worker

The existing `mpilot-daemon` acquisition step checks due subscriptions. The first
check occurs seven days after registration and subsequent empty checks are seven
days apart. The daemon handles one due subscription per cycle, with a two-minute
search/send deadline. Searches reuse the manual IMDb workflow and its title/year
complementary search. Search and delivery failures retain the subscription and
retry after an hour. Successful delivery ends it. Notifications support the
existing English, Chinese and French language choices and ask the recipient to
search the IMDb link again for current choices.

MCP and daemon must share the same persistent watch file. By default it is
`resource-watches.json` beside the download notification watch file. Set
`MPILOT_RESOURCE_WATCH_STORE_PATH` in both processes to override it. It contains
private requester and delivery data; keep it outside Git. The daemon uses existing
acquisition API credentials and Hermes send configuration. `--no-acquisition`
disables both download notifications and resource monitoring. No Codex scheduled
automation or separate scheduler is required.

Restart the MCP host to discover the new tools and run the updated daemon to
activate polling. Updating source alone does not update already running processes.

The persistent store uses file locking, atomic writes and expiring claims so
restarts preserve schedules and concurrent workers cannot normally claim the same
subscription. Delivery is at least once: a process crash after Hermes accepts a
message but before its receipt is saved can cause a repeated reminder. Cancellation
is checked again before sending; a send already in progress cannot be recalled.
