# Playground workspaces

Image Prompt Library remains the asset library and the only generation task store.
The gallery, Agent workspace and grouped settings adapt interaction and source
code from [CookSleep/gpt_image_playground](https://github.com/CookSleep/gpt_image_playground),
pinned to `1e9d5af60aadd9117a835cc2da43908b8e3370dd` (2026-10-19).

The source is MIT licensed, copyright 2026 CookSleep; its complete license is
retained in [Playground-MIT.txt](../licenses/Playground-MIT.txt). The existing
Image Prompt Library license and attribution remain in effect.

Adaptations replace the source's browser database, credentials and direct provider
requests with this project's server-side profiles, generation queue and library.
No Playground installer, updater, remote announcement, sponsor configuration or
preconfigured account is included.

The source `virtualGrid.ts` and `useVirtualGrid.ts` are reused for virtual layout
and rectangular selection. Lightbox wheel zoom, pan, pinch, double-tap and swipe
handling comes from `src/components/Lightbox.tsx`, with scoped styles and this
project's focus management. Image dragging outside these controls remains enabled.

The new workspaces require a local backend; the static example site continues to
offer Explore and Library without prompting for provider credentials.

## Using the workspaces

The navigation is **Explore / Library / 画廊 (Gallery) / Agent**. Quick capture and
the settings button remain available without an image or text API account.
Workspace navigation retains the composer, filters, selection and scroll position.
Tasks and conversations live on the server; reopening a page never submits them.
The shared navigation keeps the same layout in every workspace; Library search
and filters sit in its own toolbar. Pure white is the default appearance for a
new browser, while an explicitly saved vermilion, pine or aubergine theme remains
selected. Appearance can be changed in General settings.

In Gallery, enter a prompt, optionally choose Library/history images or upload,
paste or drop image files, and select an API profile. Model ID, pixel size,
quality, background, output format, compression and moderation are separate request settings.
The existing 4K target resolver and prompt variables are retained. A target is
not a promise of the returned resolution; the details view distinguishes the
request, reported response and decoded file. Original image bytes are retained.
URL-only browser drags need an actual downloaded/copied image; they are not
treated as uploaded files.

One submission creates one job or an existing 3/5/10-job generation set. Results
can be selected, downloaded as originals in a ZIP, inspected in the zoomable
lightbox, restored for another request, or saved as a new Library reference or
attached to an existing reference. Clearing a generation result does not delete
an already accepted Library image. Protected Agent references remain usable.
History starts with 48 results. **All states** is the default; choose **In progress**,
**Success**, **Accepted** or **Failed** to narrow the list. Success includes results
already saved to Library. The browser remembers this choice. Cleared results are
hidden from Gallery pages and counts, while their task records and original
requests remain in execution history. Status filtering happens before server
pagination. Text search covers loaded pages, and **Load more** makes older pages
available. Filtering never deletes jobs.

Refreshing the page can display the previous list while checking the server.
This tab-local cache is scoped to the library and filter, expires after 30
minutes and contains bounded display metadata only, without image bytes,
credentials or complete recipes. A failed refresh leaves the cached cards visible
with an error notice. Opening details or restoring a recipe fetches the full job;
a cached card cannot submit a generation request by itself. Clearing/accepting
results invalidates the cache, and submitting shows a queue receipt even when
the chosen filter hides pending jobs.

Compact horizontal task cards show the original image without stretching, the
prompt, actual returned dimensions, state and existing task actions. The results
preview also shows its actual aspect ratio; near-common ratios are marked `≈`
while exact pixels remain visible. Failed tasks use a red alert icon and text.
Task elapsed time runs from the recorded execution start to completion, excluding
queue time and later acceptance or cleanup; running cards show elapsed execution
time. Records without valid timing omit the badge rather than inventing a value.
The selection checkbox sits in the lower-left corner, clear of these badges. The results
list scrolls independently above the composer, so expanding a prompt
or reference images does not cover result cards. Selecting tasks replaces the
search controls within the same toolbar space; it does not move the cards.
Copy success is confirmed briefly on the clicked button. Completion notices
float without changing the list layout, while action errors remain dismissible.
The details dialog separates the original image from the prompt and request
settings, with its main actions at the bottom. Requested/actual output checks,
mismatch warnings, reference images and full request provenance remain available.
Compact parameter pills show
the full model, size, quality and count; **More** groups format, transparency,
moderation and applicable compression. Transparency maps to `auto`, `opaque`
(`false`) or `transparent` (`true`); transparent output requires PNG or WebP.
Moderation offers `auto` and `low`, as defined by the Images
[generation](https://developers.openai.com/api/reference/resources/images/methods/generate)
and [edit](https://developers.openai.com/api/reference/resources/images/methods/edit)
APIs. Old recipes omit this optional parameter until explicitly selected. An API
may reject or ignore a setting; selecting `low` does not guarantee acceptance.

The single size button opens a dialog with **Auto / By ratio / Custom dimensions**.
Auto includes both service-decided `size: auto` and the existing prompt-first 4K
target. By ratio offers 1K/2K/4K presets and common or custom ratios, with a pixel
preview before confirmation (for example, 4K at 2:3 requests 2304×3456). Explicit
historical sizes remain unchanged when reopened; invalid custom dimensions are
reported rather than silently rescaled. Cancel leaves the request unchanged.
These presets only select request dimensions; they never stretch saved images.

The **+** button opens image input options. The top-right history
icon opens the existing work queue, including running tasks and older batches.
Opening a batch scopes the results list to that batch; **Return to all history**
restores the full loaded list. Neither action resubmits a generation request.

Settings are grouped into API, Preferences, Agent, Capture, Data and About. API
profiles retain their stable IDs and independent keys. Copying a profile happens
on the server; keys are never returned to the browser for copying. Reordering
does not change the default. Existing ChatGPT/Codex OAuth, Grok OAuth and the
capture organizer keep their separate credentials and protocols. The organizer
still uses Chat Completions; Agent uses Responses.

The API page has two connection views: API Key profiles and Account connections.
sub2api and other synchronous OpenAI-compatible services are named profiles of
the same protocol; ChatGPT/Codex and Grok account connections retain their own
login flows. Explicit default actions live inside the matching view; browsing
the two views does not change the default. The always-visible profile list shows
the current/default profile and configuration state. Selected fields are fully
expanded: name, base URL and root mode, independent key, model list and default,
timeout, Images streaming, intermediate preview count and optional Base64 request.
The derived Images/Responses endpoint addresses and remembered browser parameters
remain visible. See [API options and streaming](OPENAI_COMPATIBLE.md#optional-image-streaming).
Saving or switching a profile does not test a paid endpoint. Empty key input
preserves the existing key. A separate control can reset the selected profile's
remembered image parameters in this browser without clearing the current prompt,
reference images, other profiles or history.

General preferences apply only to the Gallery and Agent composers, not the
browser capture extension. Input persistence is opt-in and local to this browser.
An unresolved Agent submission always retains its frozen request receipt so
closing the page cannot accidentally turn it into a new paid request.

### Keeping a draft across tabs

With input persistence enabled, Agent saves each conversation separately.
Gallery shares one composer draft across tabs on the same site in the same
browser profile. If two tabs edit the same saved Gallery draft, the first
successful save takes precedence. Agent also checks for competing edits
and uses Web Locks where available. Without Web Locks, two simultaneous
Agent saves can still race. A tab that detects a conflict keeps your input
on screen and warns you. Before reloading, copy any text you need and keep the
original files for any new attachments. Reopen the saved draft and apply
the changes you want to keep. The app does not merge competing edits.

If a Gallery reference cannot load, generation stays blocked. If the file
is still available, reopening the saved draft checks it again. You can also
replace the missing image from the picker or remove it explicitly. A
replacement fills the first missing slot and keeps the other images in order.
If saving fails, keep the page open. The last committed draft remains on
disk and the next edit attempts another local save.

An unresolved generation has its own receipt. Check that receipt before
submitting again. Saving a draft or reopening a tab never retries generation.

### Gallery history refresh

The open Gallery requests `GET /api/generation-jobs` with `gallery=true`
and `prepare_references=false`. The first page includes a short-lived
`gallery_revision`. On the next read of the same library, filters and offset,
the browser may send that value to avoid downloading unchanged completed
records. Pending jobs, failures and jobs with retry parents are read again.
The ordinary endpoint and queue drawer continue to return complete records
and queue summaries.

When `gallery_order` is present and nonempty, use its order to merge returned
jobs by ID with the exact in-memory page. An empty or missing order means the
response is a full page. The browser checks totals, unique IDs and page
boundaries using `gallery_next_id`. On a mismatch it makes one fresh read
without the revision. If that also fails it keeps the last known view and
reports the failure. Retrying this GET never queues work. A browser snapshot
or a page from another library cannot stand in for that in-memory page.

## Agent requests and authorization

Choose a full text model ID and a compatible API profile in Agent settings.
Saving these settings does not test the endpoint or spend model credits.
The Agent header shows the provider and model for the next submission. Each
round's model details retain its requested model and any model IDs reported by
the response, independently of later settings changes. Older records without
returned model metadata remain unknown; a gateway's reported ID does not verify
its internal routing.

Agent chat defaults to **Enter to send**, **Shift+Enter for a new line**, and
clearing the submitted text/references after the local server accepts the round.
Image parameters remain selected. Input method composition never submits, and
failed or uncertain submissions retain their draft. Agent shortcuts and clearing
preferences are independent from Gallery under **Settings → Input and workflow**.

The browser receives durable response progress over a local SSE connection.
If this connection is unavailable, it falls back to read-only polling of the
same request; reconnecting never resends a provider request. The displayed model
step count includes text-only responses and is not a count of tool calls.

The model fields show the saved catalog for each bound profile, including the
profile selected in the workspace when using Current API mode. Opening settings
reads the local cache; **Refresh models** explicitly reads the provider's model
list. Catalog changes never replace a manually entered or historical model ID.
A listed model is not proof of Responses or image-tool compatibility.

- **Hybrid**: Responses text/tool calls use the text profile. Validated
  `generate_image`, `generate_image_batch` and `continue_generation` calls create
  jobs in the existing image queue, using the separately selected image profile.
- **Native**: Responses `image_generation` results enter the same image decoding,
  task and Library acceptance flow. The application does not call Images again
  after receiving a native result. Text and image-tool models remain separate.
- **Current API / independent configuration off**: use the profile explicitly
  selected in the Agent workspace for the native Responses route. A text model
  is still required; an image-model name is not assumed to be a text model.

Image generation is off for a new turn until **Allow images for this turn** is
selected. The turn freezes its image limit and maximum Responses steps; web search
also needs both its configuration switch and explicit turn authorization. These
limits bound the application's dispatches, not a provider's price or billing.
Hybrid text-only turns do not require an image profile. Text and image readiness
are shown separately; an absent image profile blocks image authorization, without
blocking text discussion or silently selecting another provider.

**Turn options → Image generation settings** shows the text route separately
from the image provider and model. In Hybrid mode, the image selection can be
overridden for this draft without changing saved provider defaults. The image
catalog recommends `gpt-image` models while retaining manual and historical
IDs; Native and Current API modes retain their Responses image-tool route.
Size, quality, background, format and moderation use the Gallery controls.
Automatic 4K sizing resolves the current prompt ratio or first reference image
before sending, then stores the concrete dimensions with the request.

**Use Gallery image settings** explicitly copies the current valid Images API
selection and parameters. It leaves both prompts and reference lists unchanged
and does not enable image generation. OAuth and Responses image-tool routes
cannot be substituted by this action. An accepted request freezes this selection;
later configuration changes cannot silently reroute it.

Generated images can be added to the next Agent draft with **Add as a reference**.
Gallery cards and details offer **Continue in Agent**; Agent outputs also identify
their source conversation and round. Returning to the source selects that branch,
while bringing an ordinary Gallery result adds it to the current draft. Existing
text, parameters and attachments are preserved, duplicates are not added, and a
full or unconfirmed draft is not overwritten. These actions never send a message
or generate an image automatically.

Conversation search covers titles, user prompts and assistant text across the
saved history, with pagination. It does not search tool arguments. Background
conversation updates leave the current search pages in place and offer a refresh.
Saved answers support inline `$...$` and block `$$...$$` math; the math formatting
setting controls instructions to the model, while existing formulas remain readable.
Code spans remain literal, and answer text cannot load arbitrary remote images.

Only selected reference images and the selected conversation branch are sent.
`@图1` addresses a current attachment; `@第2轮图1` addresses an output on the
current branch. Editing or regenerating a message creates another branch and
keeps the old one. A missing reference is reported rather than substituted.
Model tool arguments cannot provide arbitrary file paths, URLs, shell commands,
credential changes or asset-deletion instructions.

Stop prevents new calls. An already submitted upstream request may still finish
or be billed. HTTP failures, disconnections and unknown outcomes do not trigger
automatic paid POST retries. Durable request IDs, step claims and tool/job
associations prevent browser reconnection and duplicate events from creating the
same job again. A known-safe interrupted continuation requires an explicit
resume; changed profile identity, deleted conversation or unknown sent step blocks
it. Native results restored from Gallery return to their Agent conversation,
preserving the original route.

The Responses parser accepts JSON and SSE. Text and partial-image events are
progress only; they are not a final successful image. Final images still undergo
real decoding. Empty image output, refusal and interrupted streams remain visible
errors. Provider-origin diagnostics and persisted response fields are sanitized.

## Source adaptation and capability status

| Source area | Integration | Status |
| --- | --- | --- |
| `virtualGrid.ts`, `useVirtualGrid.ts` | Reused measured virtualization and rectangular selection; adapted for hidden workspaces | Local behavior and browser verification |
| `TaskGrid`, `TaskCard`, `InputBar`, `DetailModal` | Adapted layout and operations to existing generation jobs, recipes, profiles and Library acceptance | Local HTTP mock and browser verification |
| `SizePickerModal`, `size.ts` | Adapted three-tab size selection, ratio presets and bounded pixel calculations; retained existing auto-4K resolver | Local parameter tests and browser verification |
| `Lightbox`, `clickSuppression` | Reused zoom, pan, pinch, double-tap, swipe and click suppression; scoped styles/focus handling | Desktop browser verification; physical touch gestures need device acceptance |
| `AgentWorkspace`, conversation/reference/response helpers | Adapted branch, mention, message and tool-result semantics; server-owned request lifecycle | Local HTTP JSON/SSE and browser verification; real providers unverified |
| `SettingsModal`, settings/profile interactions | Grouped dialog, list edit/copy/order, local workflow preferences | Local tests and browser verification |
| Native Responses image tool | Shared result validation and storage, no second Images request | Implemented and mock-tested; real provider support unverified |
| Streaming text / partial images | Server processes SSE and pushes durable progress to the UI, with read-only polling fallback | Mock-tested; real provider streaming unverified |
| Web search | Explicitly authorized Responses built-in tool and citation display | Implemented; no paid search performed |
| Native transparency | Existing background/format parameters and alpha-preserving original/derived files | Local synthetic tests; real provider support unverified |
| Mask editing | Native mask upload/target validation protocol | Backend tests only; source paint/mask editor UI not ported |
| Canvas and comment annotations | — | Not ported in this iteration |
| Multiple prompt batch editor | Existing identical-prompt generation sets; Agent batch tools | Source multi-prompt editor not ported |
| Multiple Gallery favorites/groups | Existing Library Collections remain authoritative | Source separate favorites store not ported |
| Local background removal | — | Not ported; no original is overwritten |
| Asynchronous/custom HTTP providers | — | Not ported; no unsupported switch is exposed |

The source browser IndexedDB asset database, direct provider-key handling and
front-end scheduler are intentionally replaced by the existing backend contracts.
No extra Node service or second asset library is introduced.

## Agent request efficiency

Clear prompt-writing, image reverse-engineering and image-edit tasks receive the
relevant built-in skill sections with the first model request. Ordinary chat
receives only the short catalog; additional sections remain available through the
read-only skill tool. Loading guidance never enables generation or search.

An explicit current-image or historical-image reference narrows the image bytes
sent to the text model. Ambiguous references and comparisons retain the full image
context. Text history, tool results, branch reference IDs and stored originals
remain intact. Available images omitted from a particular request are marked
separately from removed images.

A single image tool can explicitly declare that its images finish the request.
After all results succeed and the tool receipt is saved, Agent can complete
without another text-only summary call. Missing declarations, analysis or
multi-stage requests keep the normal continuation path. Failure and stop states
never become successful completion through this shortcut.

Answer details show reported input/output usage and loaded skills. Missing fields
are hidden, and per-call information and source attribution are expandable.

## Persistence, backups and compatibility

Migration `014_agent_workspaces.sql` incrementally adds Agent config, conversations,
rounds, requests, steps, tool/job links, reference snapshots and resume receipts
to the existing SQLite database. Agent images use the existing generation-reference
and generation-result directories. Portable backups include these rows and files;
restore validates their schema and paths. They do not include external provider,
OAuth, pairing or organizer credentials.

Use the existing `image-prompt-library backup`, `verify-backup` and `restore`
commands. Stop the isolated/application instance before operations requiring its
library lease. Restore to a separate directory first when checking a backup.
Old databases upgrade in place; old application versions are not promised to
understand a newer database or the separately stored multi-profile credential
format. Preserve a pre-upgrade backup and compatible external configuration when
planning a downgrade. Never copy a test library over a daily library.

## Verification boundary

Regression tests use isolated libraries, synthetic images and controllable local
HTTP JSON/SSE responses. They exercise tool dispatch, real image decoding,
idempotency, branch references, limits, stop/restart, archive restore and secret
redaction. Frontend tests cover recipe preservation, draft restoration, navigation,
late responses and submission duplication. Existing capture/extension and installer
checks remain enabled. Test or CI success does not verify a commercial provider,
its content moderation, charges, native image resolution or model identity.

Changing source or merging a PR does not update an installed running application.
Use a separate loopback preview and explicit isolated paths when evaluating these
workspaces; deployment to a daily library is a separate operation.
