# MPilot project contracts

These are the shared engineering rules for MPilot and its chat integrations.
They supplement the repository's existing execution and publishing rules; they
do not grant permission to deploy, contact users, or publish private runtime data.

## Meaning belongs to the workflow; language belongs to the presentation layer

Business operations describe **what happened, what facts are available, and what
decision is needed**. They must not choose the user's language or assemble
language-specific user-facing sentences.

Use the existing `message_key` + `message_params` and
`agent_clarify.question_key` contracts. Keep status, action, identifiers and
selection mappings structured. The conversational Agent or client renders the
meaning in the user's language. Internal identifiers, diagnostic logs and source
documentation are not user-facing replies and need not be translated.

Language selection belongs to the authenticated conversation:

1. An explicit user instruction about output language.
2. Natural-language text in the current user request.
3. That user's established conversation language, using previous user messages
   or a preference derived from them.
4. Host-provided locale when there is no usable conversation evidence.

An IMDb URL/ID, title, release label, number or emoji is not a language choice.
Assistant prose, English tool documentation and error fallbacks must not overwrite
the user's preference. Chinese, English and French are examples, not a closed
list of supported conversation languages. Do not force a global default in
business logic. If a host needs a last-resort locale, it owns that policy and
must not persist it as an explicit user preference.

Delayed notifications follow the same boundary. Save the original requester and
the relevant language context with the operation. A delivery adapter renders the
semantic event, or delivers text already authored in that user's language by the
Agent. Do not make a background worker guess language from a movie title,
subtitle language or another user's latest message. Rendering failure must not
silently switch languages or mark an undelivered notification delivered.

## Interaction is a versioned contract, not prose parsing

MPilot owns semantic questions, valid choices and their action mappings. The host
owns presentation and platform callbacks. Keep choice tokens and result indices
unchanged; translated prose must not change what a button does.

An interactive card must refer to a fresh result for the current requester.
Accept only the supported host schema and check choices, result tables and
ownership. Do not bypass validation when a host upgrades. A schema or renderer
failure is an integration error, never evidence that a media search returned no
results.

Use supported host plugin registration and keep customizations outside the
upstream checkout. Isolate unavoidable private host APIs in the integration;
cover each dependency with a compatibility check against the installed runtime.
Run those checks before restarting into an updated host. Never automatically
overwrite upstream files with an old copy to repair an unknown API change.

## Identity and evidence remain authoritative

- The trusted host binds requester identity and delivery destination. Model text
  and user-supplied IDs do not establish another user's authority.
- Resolve a title to a canonical identity before release selection. Reuse saved
  complete identity metadata rather than resolving the same title again.
- IMDb-ID matches and title/year-validated candidates are different evidence;
  preserve that distinction in results and automatic-action rules.
- Empty results, unavailable metadata, upstream failure and presentation failure
  are different states. Never replace one with another to simplify a reply.
- Use persisted query IDs and snapshot indices to select releases. Do not expose
  private download URLs or credentials in Agent-facing diagnostics.

## Side effects require explicit intent and durable state

Subscription, cancellation, download and notification actions must follow the
user's accepted intent. A failed search alone does not authorize a subscription.
An availability notice alone does not authorize downloading anything.

Scope persistent records by requester and media identity. Preserve schedules
across restarts, deduplicate repeated requests, distinguish retryable failures
from empty searches, and mark delivery complete only after successful sending.
Document real delivery guarantees: a crash between send and receipt persistence
can produce a duplicate; do not claim exactly-once delivery without support.

## Changes need evidence at their ownership boundary

Keep logic in its existing owner: acquisition identity/search, MCP semantic
adaptation, host presentation, or durable background processing. Fix the narrow
boundary that failed instead of duplicating policy across these layers.

For changes to user interactions, test both meaningful acceptance and rejection:
fresh vs stale choice, owner vs another requester, opt-in vs refusal, empty vs
error. For language changes, cover Chinese, English, French and language-neutral
input without using assistant output as a preference. Host integration changes
need the actual installed schema and an offline rendering/callback smoke;
unit tests alone do not prove a live Telegram conversation works.

After an authorized deployment, verify running process, protected API behavior
and relevant runtime path. Report simulated checks separately from actual user
delivery. Preserve unrelated work and keep local-only integration credentials,
profile data and machine paths out of public commits.

## Current compliance and migration boundaries

This document defines the intended rule; it does not claim every existing path
has already migrated.

| Area | Current state | Required direction when changing that area |
| --- | --- | --- |
| Acquisition MCP replies and clarify cards | Semantic keys and structured facts; Agent renders prose | Preserve semantic boundary and user-context language |
| REST reply `message` fields | English compatibility fallbacks remain | Clients should render keys; remove fallbacks only through an explicit compatibility change |
| Download/progress notifications | Direct English/Chinese/French templates | Move presentation to an explicit delivery renderer or Agent-authored content |
| Subtitle job notifications | Direct English/Chinese/French templates | Same delivery boundary; subtitle language is not conversation language |
| Movie resource notifications | Direct English/Chinese/French templates | Same delivery boundary; retain retries and requester scoping |
| Private qbot controls/errors | Localized host catalog and shared locale selection | Keep host-owned presentation; do not add language branches to MPilot business logic |

A catalog in a presentation adapter is different from choosing language inside
business logic, but it still has a finite language set. Supporting arbitrary
languages for unattended notifications requires an explicit renderer and its
availability/failure policy. Do not silently add an LLM call or new dependency
to every background notification as part of unrelated feature work.

Keep this table synchronized when a listed boundary changes. Keep Hermes runtime
compatibility procedures with the integration's own documentation rather than
duplicating mutable version claims here.
