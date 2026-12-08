# Hermes qbot compatibility

### TV subscription guard

Use the [TV subscription setup](../../docs/tv-subscriptions.md) to enable the
Acquisition API and MCP tool for an authenticated private-chat principal.
Copy [tv_subscription_guard.py](tv_subscription_guard.py) beside the private
`qbot-requester-guard` plugin. Load the owner from the private profile
environment and pass the same owner into the configured MPilot MCP process.

Wire one `SubscriptionOffers` instance into the existing guard:

1. In the private Telegram and BlueBubbles `pre_llm_call` hooks, call
   `begin_turn(session_id, requester_id, turn_id)` for the owner on every
   incoming private turn. Get the requester and event from authenticated Hermes
   session context. Give the agent the same turn's `previous_query_id` for a
   generic explicit follow-up.
2. Before the existing platform-specific pre-tool checks, dispatch names in
   `TOOL_NAMES` to `guard_tool_call`. Pass the current gateway event and
   runtime platform, actor, user, session and turn. Leave the owner requester
   empty for group chats or other callers so the guard blocks the call.
3. In the platform result transforms, record the original result using
   `record_result` with that same scope. Use `preserve_offer` when projecting
   a search result. For BlueBubbles render `current_offer` after the ordinary
   search result. Let Telegram complete any open picker before asking for a
   fresh subscription message.

Run the installed-host compatibility probe below against the integrated
profile. Exercise both channels' trusted-event binding, result projection, a
fresh explicit opt-in, unrelated replies, and an expired or other-owner offer
with offline adapters before enabling the tool.

### Installed-host compatibility probe

Keep qbot customizations in the selected Hermes profile's `plugins/` directory.
Hermes loads their `register(ctx)` entrypoints on startup. Updating the Hermes
checkout does not require copying old core files back into it.

Run the offline probe using the installed Hermes Python environment:

```sh
"$HERMES_ROOT/venv/bin/python" -B integrations/hermes/check_compatibility.py \
  --hermes-root "$HERMES_ROOT" --profile-home "$QBOT_PROFILE_HOME"
```

Both paths are explicit. The profile must contain `qbot-download-controls` and
`qbot-requester-guard`. The probe uses the installed host's actual clarify tool,
including argument normalization, checks the guard's matching rules, captures
plugin registration (including native Telegram credential/allowlist metadata),
and verifies custom button rendering and callback dispatch. Batch clarify calls
pass through the installed gateway dispatcher, including its appended skip hint.
It requires Hermes's existing dependencies, not pytest or a package installation.

The probe includes a five-release card plus its complementary-search control.
Hermes's generic clarify tool can cap choices before calling the Telegram adapter;
a two-choice smoke test does not cover this boundary. The profile guard preserves
the complete fresh, requester-bound MPilot card and translates the host request to
an open-ended prompt. The adapter consumes that one-shot card and restores its
exact choices in the pending gateway entry before rendering the buttons. The
native tool result remains open-ended, with the selected MPilot token returned as
`user_response`; inline clarify execution does not run ordinary result-transform
hooks.

This bridge depends on the installed host's inline clarify dispatcher and pending
entry lock/fields. The probe exercises that dispatcher, fifth-item and
complementary-search callbacks, typed selections, ownership, invalid indices,
expired cards and generic open-ended prompts. A card without fresh authorization
must be refused using the host's explicit declined-send disposition: an ordinary
send failure can trigger an unvalidated plain-text retry. The probe checks the
actual delivery disposition and verifies that this fallback is not invoked.

Bootstrap selects the installed dependencies before contract imports switch to
an empty temporary Hermes home and isolated environment. Lazy dependency installs,
subprocess launches, re-execution, bytecode writes, and outbound socket connections
are disabled during the check. The live profile's
configuration and pairing store are not loaded; Telegram sends are mocked. Only
plugin source is loaded from the selected profile. A successful result is an
offline compatibility check, not evidence that a live Telegram delivery works.

The qbot profile plugin's registered Telegram adapter factory runs an adjacent
copy of this probe with the current Hermes interpreter before creating the
adapter. A failed check raises an explicit compatibility error; the registered
adapter is not replaced with Hermes's default UI. Keep the probe beside the
profile plugin as `check_compatibility.py`. The factory invokes it with
`--hermes-root` and `--profile-home` inferred from the installed packages and
plugin location, with a bounded timeout. The probe sets
`MPILOT_HERMES_COMPAT_PROBE=1` only in its isolated child environment to avoid
recursing through that factory during its own registration check. This is a
recursion guard, not a security boundary.

Every gateway start recreates the adapter, so the probe also runs after an update
and restart. No extra scheduled job, post-update source patch, or modified
LaunchAgent is required. Hermes's ordinary start/install commands can regenerate
service launch arguments; putting the check inside the profile plugin avoids
that reset path. Changes take effect after restarting the gateway; updating
files cannot replace modules already loaded in a running process.

On incompatibility, preserve the plugin and repair only the failed host contract.
Do not copy old files into the upstream checkout or silently bypass the guard.
Inspect the gateway's compatibility error and run the command above to reproduce
it without contacting Telegram. A failed check can keep qbot's Telegram adapter
offline until repaired; other profiles are unaffected. Logs report the failure;
this mechanism does not send an out-of-band administrator alert.

When changing this probe, install the tested copy into the profile plugin and
verify its hash. Profile-specific code and secrets remain outside this public
repository. The probe does not claim that every private Hermes dependency is
covered: maintain its cases when new integration dependencies are introduced.
