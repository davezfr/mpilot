# Qbot TV subscriptions

Say “订阅《剧名》” or “Subscribe to the show title” in the configured Qbot private
chat. An IMDb series link makes the choice explicit when several shows match.
When a regular TV lookup resolves to a series listed as running or in
development by TVmaze, Qbot can also ask whether to subscribe. A fresh reply
such as “订阅这部剧” accepts that offer. This keeps subscription consent
distinct from confirming a download in the same conversation.

MPilot finds the series in EpisodeFeed by IMDb ID, verifies that qBittorrent's
existing `Episodes` feed is ready, and saves the show with **New episodes
only** enabled. It keeps the EpisodeFeed account's quality and source defaults.
MPilot then enables a qBittorrent RSS rule named `MPilot TV <IMDb ID>` and
verifies it by reading the rule back. qBittorrent polls RSS and queues matching
new single episodes to the configured MPilot TV directory.

## Host setup

- On the Acquisition API and Qbot MCP hosts, set
  `MPILOT_TV_RSS_OWNER_REQUESTER_ID` to the same authenticated private-chat
  principal. Use the existing Acquisition API key and qBittorrent connection.
  The RSS route requires an API key and the configured owner principal.
- To use the same subscription account from the owner's routed iMessage chat,
  set `MPILOT_TV_RSS_IMESSAGE_OWNER_REQUESTER_ID` to that chat's authenticated
  `imessage:<hash>` requester in the private Qbot profile and pass it into the
  MCP process. The host guard must check this value for iMessage. The original
  requester still owns the query and consent. The RSS operation uses the
  existing Acquisition API owner and needs no NAS configuration change.
- On the Qbot MCP host, set `MPILOT_EPISODEFEED_OPENCLI_PROFILE` to the OpenCLI 2
  Chrome profile where the owner has signed in to EpisodeFeed. The optional
  `MPILOT_EPISODEFEED_OPENCLI_BIN` selects its executable if the Hermes
  launcher does not inherit the OpenCLI path. The profile is reused with a
  short-lived, task-owned browser tab for each operation. The service must be
  able to reach that browser and profile.
- Install the [Hermes requester guard](../integrations/hermes/tv_subscription_guard.py)
  using the [Hermes integration procedure](../integrations/hermes/README.md).
  This binds the subscription tool to the original inbound message, private
  requester, and the most recent offered series.
- On qBittorrent, enable RSS fetching and RSS auto-downloads, with a unique
  `Episodes` feed on the EpisodeFeed HTTPS origin. MPilot verifies that its
  URL matches the signed-in EpisodeFeed account using a digest.

The tool treats EpisodeFeed and qBittorrent as separate verification steps.
After a failure, a new explicit request checks both services again. It reuses
a verified subscription, preserves incompatible manual settings, and reports
an RSS-stage failure if EpisodeFeed has already been saved. A rule stays
disabled when the initial preview or the current cache contains matching
articles. Review that rule in qBittorrent before enabling it manually.
EpisodeFeed's **New episodes only** filter covers episodes the provider first
saw before subscription. qBittorrent may receive fresh feed items between
the preview and the enabling write.

RSS rules match the EpisodeFeed show title followed by a single `SxxEyy`
marker. Feed items with a different title convention will require review.
qBittorrent runs subsequent RSS downloads and duplicate-episode filtering
directly. MPilot's manifest checks, requester tags, and completion
notifications apply to its interactive download queue.
