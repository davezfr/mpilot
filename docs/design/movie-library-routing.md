# Primary-theme movie destinations

Movie acquisition can route LGBT-primary works to an independent movie directory.
An LGBT character, incidental subplot, performer or creator is not sufficient.
Age certificates, including R, are not filters. French primary-dialogue movies
have the next routing priority, followed by explicit 4K releases and the normal
movie directory. Plex libraries and their sharing settings remain operator
managed; MPilot does not create them or migrate existing collections.

## Configuration

Set `MPILOT_LGBT_MOVIE_PATH` to enable the feature, and set
`MPILOT_MOVIE_REVIEW_PATH` to a separate directory that Plex does not scan.
Both must be absolute qBittorrent-visible paths, outside the configured movie,
4K and TV roots and outside each other. Leave the LGBT variable unset to retain
the existing acquisition behavior. The normal movie/4K variables remain in use.
The standard Compose file passes these variables from its environment file.
Set `MPILOT_FRENCH_MOVIE_PATH` to enable the French destination. This path must
also be separate from every other configured movie, TV and review directory.

These are qBittorrent paths, which can differ from Plex host paths. Configure
the new Plex library with the corresponding host directory. Do not configure a
shared Plex library to scan a parent containing the private or review directory.
Backend root checks cannot inspect every administrator-managed Plex library.

`MPILOT_LIBRARY_ADMIN_REQUESTERS` is a comma-separated list of trusted requester
IDs allowed to move a movie into the HD, 4K or French destinations. Configure it in
the API process, not through Agent arguments. General bot access does not confer
this permission. Other requesters may choose LGBT or review for their own
registered downloads. Multi-requester torrents cannot be moved by one requester.

## Acquisition and evidence

After a movie's canonical IMDb identity and release are known, an unclassified
download returns `action=classify_movie`. This is an Agent reasoning step, not
a user confirmation. The response retains query ID and version-bound release
selection. MCP fetches bounded IMDb plot evidence via `/movie-library/prepare`.
The Agent calls `acquisition_classify_movie` with the opaque evidence token,
outcome, rationale and exact supporting plot quotations, then resumes the saved
download selection. Notification and subtitle intent must be retained.

The server binds evidence to its requester and exact IMDb ID. Evidence tokens
expire after 30 minutes and permit one classification. A decision is cached per
requester and IMDb identity with its source evidence and policy version. Quotes
prove that the rationale cites fetched text; they do not mechanically prove a
theme is central. Semantic judgment remains the Agent's responsibility.

| Outcome | Destination |
| --- | --- |
| `primary` | Independent LGBT movie directory, including 4K |
| `non_primary`, primary original dialogue `fr` | French directory, including 4K releases |
| `non_primary`, other/unknown dialogue, explicit 4K release | 4K directory |
| `non_primary`, remaining releases | Normal movie directory (HD default) |
| `unknown` | Review directory outside Plex scanning |

Missing, sparse, conflicting or unavailable plots require `unknown`. Direct
movie downloads without a canonical snapshot also go to review. Explicit
`save_path` arguments cannot bypass the enabled movie policy. This is not a
guarantee of perfect thematic recall: source plots and semantic judgment can
still omit or misinterpret a theme. Review and manual correction remain useful.

## Optional correction

The status card includes a language-neutral change-directory button. Leaving
it untouched does not delay download. The button returns eligible configured
movie destinations; a TV library is not an eligible movie destination.
Destination names are metadata; surrounding explanations follow the user's
conversation language.

Moves use qBittorrent's `setLocation`, not filesystem moves. The backend persists
requester-bound, expiring option tokens, reserves an operation before submission
and reconciles ambiguous responses without resubmitting. Refresh the pending
move until qBittorrent reports the chosen save path. Only then is the manual
override saved for that requester and IMDb ID. This confirms qBittorrent's
destination, not completion of a Plex scan. Revoking administrator authority
also disables that requester's cached override to the shared destination.

Existing torrents are never silently moved during enqueue. A returned
`existing_elsewhere` route means the actual destination differs from the
requested route. The Agent must explain that distinction. Old library content
requires a separate, explicitly scoped migration.

French classification uses the first entry in IMDb's ordered original spoken
languages, which IMDb orders by dialogue frequency. It does not use the user's
conversation language, country, subtitle language, a dubbed release label or
French appearing later in the language list. Missing or malformed primary
language data falls through to the resolution/default rule after the theme is
confirmed non-primary. Legacy non-primary theme records without language fields
refresh evidence once when a canonical query is available and French routing is
enabled; existing primary/unknown theme decisions retain their previous priority.

4K routing requires an explicit `2160p`/`2160i` or `4K` release marker. Explicit
other/conflicting dimensions take precedence over source labels, so a
`1080p.UHD.BluRay` or `1080p.4K.Remastered` encode goes to HD. `UHD` alone,
`Remux`, codec, and requested quality are not proof of the selected resolution.

Manual overrides remain higher priority than automatic classification. The HD,
4K and French options have distinct IDs (`movie`, `movie_4k`, `french`) and retain
the exact chosen destination on later requests. An HD override therefore stays
HD even for a subsequent 4K release. Removing a configured destination invalidates
its saved override. The admin permission check covers all three shared targets.

## Host integration

Hermes must bind `acquisition_classify_movie.requester_id` to the current user,
as with acquisition downloads. The private Telegram adapter handles
`dl:<hash>:library` and `dl:<opaque-token>:move` using the current callback user.
Do not infer administrator status from possession of the bot's service API key.
Keep this adapter outside the Hermes checkout and cover its callback contract
with the existing compatibility check when upgrading Hermes.

Verification combines routing/ownership/replay regressions, exact IMDb live
evidence fetches, and a host callback smoke. A simulated callback or mocked
qBittorrent test does not prove a real user's Telegram-to-Plex download.

### Download card presentation

The background progress publisher owns the visible download card when the host
suppresses a duplicate conversational reply. Persist the registered library-control
capability with the notification watch, rather than relying on the Agent to copy
MCP-only buttons. Retain the optional destination control on progress, timeout,
and completed cards, including downloads completed before the first poll.
Callbacks still revalidate requester ownership and destination permissions.

Cards show `📁` followed by the folder name from qBittorrent's current `save_path`.
This is the user's existing folder label, not translated business-logic prose or
a claim that an unverified requested destination was reached. Missing observed
paths are not replaced by the classification's requested path. Progress refreshes
therefore show the current destination after a manual move.
