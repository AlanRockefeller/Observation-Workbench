# Observation Workbench

# By Alan Rockefeller - May 2, 2026

Desktop app for learning from iNaturalist expert identifications. Can also be used as an identify interface which shows full resolution images quickly - or to automatically identify observations with provisional species names, with human oversight.

Use `./start.sh` from the repo root to launch it. That is the recommended entry point because it picks the local virtual environment when available and applies the Qt flags this app expects.

## What It Does

- Study a specific identifier's work, or load an iNaturalist observations or project URL directly
- Browse results with keyboard navigation, image prefetching, and disk caching
- Open the current observation or image in the browser
- Inspect a live taxon summary panel for the current query
- Sign in to iNaturalist and post agreements from inside the app
- Supervise bulk provisional-name agreements with pause, skip, and review controls
- Work through an iNaturalist Identify query in a dedicated window with large photos
- Bulk-disagree to a coarser taxon, or apply MycoMap's autovalidated sequence IDs
- Identify DNA-barcoded observations where the barcode is a close match and MycoMap Vision finds its name likely, on iNaturalist or Mushroom Observer, while you watch
- Edit the `Provisional Species Name` and `Species Name Override` observation fields in bulk
- Discover and durably record DNA-barcode links between observations
- Find DNA-barcoded observations whose identification votes deserve a second look
- Reconcile your Mushroom Observer and iNaturalist records (beta)

### Requirements

- Python 3.11+
- A display (Linux: X11 or Wayland + Qt6 platform plugins)

## Setup

### Prebuilt executables

Tagged releases carry standalone builds for Windows x64, macOS x64, macOS arm64, and
Linux x64, published to the GitHub Release for that tag by
`.github/workflows/build-executables.yml`. Download the zip for your platform, unpack it,
and run `ObservationWorkbench` (`ObservationWorkbench.app` on macOS). No Python
installation is needed for those builds.

Maintainers cut a release with `./build-release.sh`, which creates and pushes the
`v*` tag that triggers the build.

### From source

```bash
cd /path/to/observation-workbench
python -m venv .venv
source .venv/bin/activate        # Linux/macOS
pip install -r requirements.txt
./start.sh
```

Or install as a package:

```bash
pip install -e .
observation-workbench
```

## Working With It

Until you load a search, the main window shows a start page with a large button for each workflow, led by the Identify window. On startup a **Getting started** window explains whether you need to sign in, walks through a first session, and summarizes each feature with an **Open** button. Turn it off with its checkbox; reopen it from **Help -> Getting started...**.


- Enter an identifier username, such as `deniszabin`, in the Identifier / URL field.
- Or paste an iNaturalist `/observations` URL or `/projects/<id-or-slug>` URL. The app uses that query as the base search, including the aggregated observations of umbrella projects.
- For username studies, the Place and Taxon fields autocomplete from the iNat API.
- Press `Load` or `R` to fetch results.
- Double-click a taxon in the Taxon Summary panel to filter by it.

### Filter options

| Field            | Description                                                                                  |
| ---------------- | -------------------------------------------------------------------------------------------- |
| Identifier / URL | iNaturalist username of the person whose IDs to study, or an iNaturalist `/observations` or `/projects/<id-or-slug>` URL |
| Place            | Filter to a geographic place (autocomplete)                                                  |
| Taxon            | Filter to a taxon and all descendants (autocomplete)                                         |
| Leading IDs only | Only show identifications that are currently leading the community ID                        |
| Provisional Name | Client-side filter for taxon names containing an apostrophe                                  |
| Minimum rank     | Limit identifications to a chosen taxonomic rank                                             |
| Exact rank       | Show only identifications at the chosen rank                                                 |
| From / To        | Optional date range filter                                                                   |

When you use an observations URL, its query becomes the base query. A project URL becomes a `project_id` query, which includes the child projects of an umbrella project. The Taxon field adds a `taxon_id` to either URL; for an observations URL that already has `taxon_id`, the selected Taxon replaces it. Username-only controls like Leading IDs only and rank filtering are ignored in URL mode.

Example:
`https://www.inaturalist.org/observations?place_id=14&taxon_id=63421&field:DNA%20Barcode%20ITS=`

Umbrella project example:
`https://www.inaturalist.org/projects/elwha-river-fungal-biodiversity-survey-umbrella-project-bdc`

## Keyboard Shortcuts (Main Window)

| Key                 | Action                              |
| ------------------- | ----------------------------------- |
| `→` / `Space`       | Next observation                    |
| `←` / `Shift+Space` | Previous observation                |
| `↓` / `]`           | Next photo within observation       |
| `↑` / `[`           | Previous photo within observation   |
| `G`                 | Go to a specific result number      |
| `a`                 | Agree with most recent non-self ID  |
| `A`                 | Agree with consensus/community ID   |
| `O`                 | Open current observation in browser |
| `I`                 | Open current image in browser       |
| `L`                 | Toggle fit-to-window / 1:1 zoom     |
| `R`                 | Reload current filters              |
| `F`                 | Focus the Identifier / URL field    |

Navigation shortcuts work globally, except when a text input field is active.

## The Identify Window

Use **Action -> Identify observations...** to open a separate window modelled on
iNaturalist's Identify page, but showing full-resolution photos with the same prefetching
and disk caching as the main window.

The setup dialog starts with **Quick start** buttons:

- **Fungi near *your area* that need ID**, and **Fungi near *your area* identified only as
  "Fungi"**. The first click asks you to pick your area (any iNaturalist place); **Change
  area...** picks another. Signed in, these behave like iNaturalist's Identify page and hide
  observations you have already reviewed.
- **My maverick identifications**: observations where your current ID disagrees with the
  community taxon, newest first.
- **DNA-barcoded observations where others disagree with me**: the "Outvoted" and
  "Contested" results of the DNA-contested scan (see below), most worth a look first. It
  compares your ID with other identifiers' on sequenced observations; it does not read the
  sequence itself.

The two "My..." buttons need you to be signed in, so they know whose identifications to
look up. They use public, read-only requests and look the list up afresh each time.

**Recent searches** remembers your last dozen searches as buttons labelled in plain words,
for example *Fungi · In Mendocino County · Needs ID · Not yet reviewed by you* (hover for
the link; **✕** forgets one). You can still paste any iNaturalist observations or Identify
link underneath.

**Show query details and options** reveals a table of **Parameter / API value / Meaning /
Source**, so you can see exactly what the query asks for. Taxon and place IDs are resolved
to names, and common parameters such as `quality_grade` and `reviewed` are explained. You
can edit values in place, **Add advanced parameter** for anything the link did not carry,
and **Remove selected** to drop one. Taxon and place names are remembered between sessions,
and the several taxa of one parameter are looked up in a single request, so the table
usually fills in instantly.

- **Session limit** caps how many observations the initial search loads.
- **Load photos ahead** (prefetch radius) is how many neighbouring observations to preload
  images for.
- Queries using `reviewed` (or any other viewer-scoped filter) require authentication,
  because unauthenticated they would quietly return different results. The dialog says so
  and pairs `reviewed` with the `viewer_id` the API requires.

**Start identifying** builds a fixed-order session; the order never changes underneath you
while you work through it. A list of specific observations (`id=...`) keeps the list's own
order. **Show reviewed** toggles whether already-reviewed observations stay visible.
Click **Add observations…** beside it to append observation numbers, individual
links, or the results of a search to the open queue. Existing entries stay in
order and duplicate observations are skipped.

The right-hand pane has an **Info** tab with the observation's identifications, comments,
and fields. The **Suggestions**, **Annotations**, and **Data Quality** tabs are placeholders
and are not implemented yet. The refresh button in the tab corner re-reads the current
observation from iNaturalist, which picks up changes you made in a web browser.

The toolbar posts **Add ID**, **Agree**, **Comment**, **Reviewed**, and **Favorite**, and a
**Captive/Cultivated** button below the photo casts that Data Quality vote.

### Identify write safety

Identify writes go through a durable journal. Intent is written to SQLite before the request
leaves the machine, requests are serialized, and each one needs an explicit authorization
for the current account. An identification you post appears immediately in the header as an
optimistic placeholder. Real data replaces it once a confirmed refresh comes back, and it is
reverted with a notice if the write definitely failed or came back ambiguous.

If an action didn't finish (for example, the app closed while it was being sent), it stays
paused when the app next starts. At startup the app first checks iNaturalist (read-only) for
any whose outcome is uncertain, and quietly clears those that did go through. If anything is
left, one message lists each action in plain words: what it was, which observation, what
happened, and whether sending it again is harmless. Reviewed, favorite and Captive/Cultivated
changes are harmless; an identification or comment could be posted twice. Nothing is sent
unless you press **Send now**, which sends only the actions the message counts; **Not now**
leaves everything paused until the next start.

Two menu items appear only when they are actually needed:

- **Pending Identify actions...** lists unresolved journal rows. Opening it never resumes them.
- **Retry safe Identify refresh** retries a failed *read* of an observation whose write was
  already confirmed. It never resends the write.

The status bar shows network health, a **Details...** button for recent failures, and a
**Retry details** button when a detail read has failed.

### Identify keyboard shortcuts

| Key                        | Action                                                                       |
| -------------------------- | ---------------------------------------------------------------------------- |
| `←` / `→`                  | Previous / next observation                                                  |
| `↑` / `↓`                  | Previous / next photo                                                        |
| `Alt`/`Cmd` + `←` / `→`    | Previous / next photo                                                        |
| `I`                        | Add an identification                                                        |
| `A`                        | Agree with the observation taxon                                             |
| `Shift` + `C`              | Add a comment                                                                |
| `R`                        | Mark reviewed; advances when reviewed observations are hidden                |
| `F`                        | Add or remove favorite                                                       |
| `X`                        | Change your Captive/Cultivated Data Quality vote                             |
| `V`                        | Ask MycoMap Vision and advance                                                |
| `C`                        | Ask Codex to identify the organism and advance                               |
| `P`                        | Action plan only: open the planned Add ID or Comment, pre-filled             |
| `Z`                        | Toggle fit / 1:1                                                             |
| `Alt`/`Cmd` + `↑` / `↓`    | Adjust brightness                                                            |
| `?`                        | Show this help                                                               |

**Codex** uses the existing sign-in from the Codex CLI on your PATH. Press **C**
or click **Codex** to send the selected photo, up to two other photos, and available
observation context such as approximate public location, date, and notes.
The result is queued just after the observation you're viewing when it arrives.
Use **Apply** to look up the suggested taxon in Add ID. The default comment is a
short note from Codex on how the taxon differs from its local look-alikes, which you
can edit before submitting. You can also copy the full reasoning into an editable
identification comment.

Open **Pop out / chat…** to ask follow-up questions or add details in a floating
window tied to that observation. Codex uses the original photos and conversation
to refine the suggestion. **Sent prompts** shows the exact text sent for each
completed turn. New identifications explicitly use the newest image-capable Sol
model listed in the local Codex catalog, with medium effort when supported.
The chat controls let you change the model and effort for each follow-up.

**Refine ID** in the pop-out checks Codex's suggestion and its look-alikes against
iNaturalist: it counts verifiable observations of each within 100 km of the
observation's public coordinates and lists the most-recorded species of the suggested
genus there. It also crops the full-resolution photos to any close-ups Codex asked
for (such as a stem base or gill edge). Codex then revises the identification and
the default comment using those records and crops. Later chat turns keep the six
most recent close-ups attached; older ones are named in the transcript, and Codex can
ask for them again on the next Refine ID.

### Action plans: reviewed batch identifications

An action plan is a CSV list of identifications and comments to post, for example the
votes a published name change needs. Open one with **Action → Work through an action
plan…**, or with the button of the same name on the Identify start screen. The plan's observations load in the plan's order with
full-size photos, and a banner above the photo shows the planned action for each one.

Nothing is posted automatically. **P** (or **Review and post…**) opens the normal
Add ID or Comment dialog pre-filled with the planned taxon, comment and tags. Check the
photos and the text, then press **Submit** (or **Cancel**). There is no "apply all".
The posts go through the same journal as any other Identify write.

Before opening the dialog, the window re-reads the observation if its details are more
than five minutes old. It then re-checks the row against what is on iNaturalist now:

- It says **Nothing to post** if the observation is already Research Grade at the target,
  you already have that ID, you already posted that comment, or a comment row that tags
  people has nobody left to tag.
- It ticks the explicit-disagreement box only when the target is an ancestor of the
  current taxon.
- It warns you when your ID would knock a Research Grade observation back to Needs ID,
  when nobody else has the target yet, or when your ID replaces one of your own.

Rows that still have something to post are shown even if you have already reviewed the
observation. Reviewed observations with nothing left to post are skipped unless you tick
**Show reviewed**. If a submitted row is cancelled or iNaturalist rejects it, you can post
it from the plan again.

When the plan's taxa are loaded, each is checked against iNaturalist. A plan whose
`taxon_id` is missing, inactive, or doesn't match its `taxon_name` is refused.

| Column           | Meaning                                                                       |
| ---------------- | ----------------------------------------------------------------------------- |
| `observation_id` | Number or observation link (required)                                         |
| `action`         | `identify` (default) or `comment`                                             |
| `taxon_id`       | iNaturalist taxon number; required for `identify`                             |
| `taxon_name`     | Must match the taxon's current name; required for `identify`                  |
| `comment`        | Identification remark or comment text; required for `comment`                 |
| `tag_others`     | `yes` adds @mentions of identifiers whose current ID conflicts with the taxon |
| `note`           | Shown in the banner for your own reference; never posted                      |

Tagging follows **Not tagging certain users** and never tags you.

#### Building plans for a name change

`tools/plan_from_name_changes.py` writes plans for a list of name changes, for example
the new combinations in a paper:

```bash
.venv/bin/python tools/plan_from_name_changes.py name_changes.csv plans/ --login YOUR_LOGIN
```

Each row of `name_changes.csv` gives one new name and has these columns:

- `taxon_id` and `taxon_name`: the new name.
- `field_values`: the field values that tie an observation to the name, separated by `|`.
  These are values of Provisional Species Name, Species Name Override or Barcode Inferred
  Species or Name, such as the temporary code or the basionym. Matches are exact apart
  from case, spacing and quote style.
- `comment`: the comment for sequence-backed IDs.
- `followup_comment`: the comment used where your ID is already present.
- `tag_others`: `no` plans both IDs and follow-up comments without @mentions.
- `photo_ids`: `no` for taxa that can't be told apart from photos.
- `hold`: `number:reason` entries for observations to leave alone. They stay out of every
  plan, whichever row lists them.

Put double quotes around any cell that contains a comma. An observation that matches several
rows is planned for the name its fields support, whatever the order of the rows.

The script only reads public data. It finds observations through those fields and through
identifications of the taxon, and writes four files:

- **`plan_sequence_backed.csv`:** observations whose fields support the change.
  - Each gets an ID with the comment, or, if your ID is already there, a comment tagging
    whoever holds the observation back.
- **`plan_sequence_backed_demotes.csv`:** the same as `plan_sequence_backed.csv`, for
  observations that are Research Grade as another taxon now.
  - Your ID drops these to Needs ID until the tagged identifiers update.
- **`plan_unsequenced.csv`:** observations someone has identified as the taxon, with no
  sequence or name field.
  - Plain IDs, to judge from the photos.
- **`hold.csv`:** observations for you to look at yourself, with the reason. These are:
  - observations whose fields or sequence point elsewhere, including where Provisional Species
    Name and Species Name Override disagree;
  - observations that fit more than one of the name changes equally well;
  - Research Grade observations that a photo-only vote would demote;
  - observers who opted out of community ID, for that observation or their whole account;
  - your `hold` list.

## Authenticated Identification

Use **Action -> Sign in to iNaturalist...** (or the **Sign in...** link in the status bar) to open iNaturalist's API token page, paste the browser token into the app, and validate the login. Tokens expire after about 24 hours; the status bar shows when the saved sign-in has expired. Authenticated actions refresh the observation before posting, and the app avoids duplicate or self agreements.

Single-observation agreements are keyboard-only: press `a` to agree with the most recent non-self ID, or `A` to agree with the consensus/community ID.

The same menu also exposes:

- Agree to provisional IDs, which opens a guided review flow with optional pauses
- Bulk disagree to taxon from URL, which opens a separate supervised corrective-ID workflow
- Apply autovalidated identifications, which posts MycoMap's automated sequence IDs where the consensus differs or the observation is below Research Grade
- Propose a name to observation numbers, for a typed list of observations

### Automatic Provisional Identifications

Use **Action -> Agree to provisional IDs...** after loading a query and authenticating. The app scans the current results for the most recent current non-self identification with an apostrophe in the taxon name, then builds a candidate list.

The setup dialog enables **Only agree when needed** by default. With this option enabled, observations that are already Research Grade with the proposed provisional taxon as their community taxon are skipped, and the same check is repeated immediately before each identification is posted.

You get a preview first. If there are more than five candidates, type `AGREE` to enable **Start** since this can potentially add thousands of identifications. After that, each observation is shown one at a time in a supervised progress dialog.

The progress dialog buttons do this:

- **Cancel** stops the whole run
- **Pause** and **Resume** toggle the countdown
- **Skip this ID** skips the current observation once
- **Skip forever** skips the current observation and remembers it for future bulk runs. Use this if someone proposed a provisional name, but then someone else proposed a scientific name and you think the scientific name is better.
- **Post now / skip delay** posts immediately instead of waiting for the countdown

The dialog can also stop for human review before the countdown starts. Those checks are optional and can be turned off with the checkboxes at the top of the dialog:

- Most recent identification is not provisional (could be that a scientific name is the best name)
- Comments have been added since the provisional name was proposed (maybe people are arguing about the provisional name - better check the comments before deciding on an ID)

When either check is enabled and the condition is met, the run pauses and waits for you to review the observation before continuing. The app also refreshes each observation again right before posting, so it can stop if the target changed in the meantime. It is careful to not add duplicate ID's - for example if you view the observation in a web browser and click agree on the provisional, it won't add that ID again.

iNaturalist doesn't allow automated identifications, so each observation, its comments, previous ID's and photos are displayed in the main window while the run works through them. Watch that window as it goes, or use the Browse feature from the plan dialog to vet the observations before you turn it loose.

#### Optional AI consistency screening

The provisional-agreement preview and **Apply Autovalidated Identifications** preview can
ask a locally installed Codex CLI for an advisory consistency screen. Install Codex, make
sure `codex` is on `PATH`, and run `codex login` once in a terminal; the app reuses those
credentials and does not ask for an API key. The four preview actions can run Luna or Sol,
compare Luna with Sol on the same evidence, or compare text-only results with results that
also include public observation photos. Runs may cover every candidate, currently risky
candidates, selected rows, or a stable sample. Candidates are sent in small batches.

Text evidence includes the proposed name, raw ITS value and basic sequence metrics,
observation fields, identifications, comments, date, and public place description. Account
names in structured fields are replaced with consistent roles, while free text is sent as
written and may contain usernames; exact coordinates are omitted. Full evidence adds one
labeled contact sheet containing up to six public photos. The confirmation dialog lists
what will be sent before each run. Codex runs ephemerally in a temporary directory with a
read-only sandbox and its shell, browser, app, plugin, and multi-agent tools disabled.

AI output never chooses a replacement name or authorizes a write. It only marks a candidate
for human review. Marked, insufficient, and unavailable results sort to the top of the
preview and force the supervised execution flow to pause on that observation. Comparison
results remain inactive until you choose one side or the conservative union; their redacted
summary can optionally be exported as CSV. After a run, a findings dialog shows the verdict,
confidence, suspicious signals, and full explanation for every analyzed observation; use
**Review AI findings…** to open it again. The photo browser repeats those details on each
observation card. A flag requires a concrete contradiction or anomaly in the supplied
evidence—routine uncertainty or lack of external reference data is not itself a reason to
flag an observation.

### Bulk Disagree to Taxon from URL

Use **Action -> Bulk disagree to taxon from URL...** after authenticating. Paste an iNaturalist observations URL. If it contains exactly one numeric `taxon_id`, that URL taxon becomes the source/current taxon safety check. A URL with no `taxon_id` (for example one filtered by an observation field such as `field:Provisional Species Name=...`) is also accepted; in that case there is no source-taxon safety check and the target identification is posted to every matching observation. A URL with more than one `taxon_id`, or a non-numeric one, is rejected as ambiguous. Then select the target taxon from autocomplete, enter the identification comment, preview candidates, and supervise one observation at a time.

The workflow posts a coarser ancestor target as an explicit disagreement, so an ancestor ID can move the community ID back from species to genus when iNaturalist accepts the disagreement. If the target taxon is not an ancestor of the source taxon, the setup dialog shows a strong warning and posts a normal conflicting ID instead of iNaturalist's explicit ancestor-disagreement flag, which supports same-rank corrections such as synonym-style species changes. It refreshes full observation details before preview and refreshes each observation again immediately before posting. It skips observations when the DNA Barcode ITS field is present by default, when you already have a current ID at the target taxon, when the source taxon no longer matches, or when the observation is on this workflow's permanent skip list.

After planning, the preview dialog includes **Browse photos...** for fast visual triage. The browser shows large photos for the planned observations, lets you skip candidates for the current run, permanently skip candidates for future bulk disagree runs, or immediately post an alternate ID with its own comment. Alternate IDs are refreshed before posting, can optionally be posted as explicit disagreements, and remove that observation from the planned bulk disagreement run after a successful post. Dry runs disable alternate-ID posting.

The workflow also skips observations where you already have a current ID at the selected target taxon, so running the same disagreement workflow again will not add duplicate genus disagreements. The DQA checkbox can also vote "ID is already as good as it can be." That vote is only attempted after the identification post succeeds and a refresh shows the community taxon now matches the selected target taxon, falling back to the current observation taxon only when no community taxon exists. If the observation stays at species level while the target is genus, the ID is counted separately and the DQA vote is skipped. If your existing "ID is already as good as it can be" vote is visible in the refreshed observation details, the workflow will not post it again. Dry runs never post identifications or DQA votes.

### MycoMap Vision Bulk Identify

Choose **Action → MycoMap Vision Bulk Identify** after signing in and adding
your token under **Settings → MycoMap Vision**. Revisit fungi you have
identified or paste an iNaturalist observations or Identify URL. Your fungal
identification history starts with your earliest IDs, including withdrawn
ones. URL searches start with the newest observations. Each search and
direction has its own resume position. Uncheck **Continue where I left off**
to start at the beginning again while still skipping reviewed observations.
For a newest-first search, this lets you pick up new arrivals. Choose
**Auto (20–30)** or a batch size from 8 to 60. Matching IDs are hidden,
so the number of visible cards can be smaller.

Vision ranks each batch by confidence. It hides an observation if your current
ID matches or falls within Vision’s main answer or top species. For example,
a current ID of *Boletus edulis grandedulis* is hidden when Vision suggests
*Boletus edulis*. The local iNaturalist taxonomy links older names to a single current
taxon when available. Ambiguous splits stay visible for review.
Several historical IDs can refer to one observation, which gets one card.
Click a photo to inspect the observation in Identify. **Clicking a suggested
name queues that identification without a comment.** The app checks for an
exact fungal taxon match and refreshes the observation before posting.
Use **Pending actions** to review queued or failed submissions.

**Next batch** and **Finish** remember the batch for your account across
searches on this computer, leaving failed Vision lookups eligible for another
pass. Resume returns to the earliest batch with a failed lookup or
unconfirmed selection. Once a selection is confirmed, it is remembered
even if you closed the grid. If the taxon relationship changes, click
**Reload** before choosing again. **Skip batch** remembers the whole batch, including unfinished lookups.
Closing the window preserves unfinished work for later. Hidden matches and
confirmed identifications are remembered automatically.

The upper-right **Prefetch** control sets how many batches to analyze ahead
(default 1, maximum 10). Set it to 0 to turn it off. Background requests
use your Vision allowance even if you stop early. Prefetching alone never
marks an observation reviewed or posts an ID.

### A local copy of Vision

If you have a copy of MycoMap Vision on your computer, put its folder under **Settings →
MycoMap Vision → Local copy of Vision**. `V` and MycoMap Vision Bulk Identify then ask it
first, which uses no allowance, and ask vision.mycomap.org only when it can't answer. The
Vision panel says “answered on this computer” when it did.

- The folder needs `serve_local.py` (Vision's API v1 on `127.0.0.1`, at the port in the
  `PORT` variable), its `.venv/bin/python`, and `local-api.key`.
- The app starts it at the first question, and vision.mycomap.org answers until it has
  loaded. It takes about 10 GB of memory, so the app stops it after 20 minutes without
  questions and on exit. If it is already running, the app uses it and leaves it running.
- **Observations with a DNA barcode always go to vision.mycomap.org**, as do those the
  local copy refuses because they have other DNA data or may be going to be sequenced.
  DNA + Vision ID therefore never uses the local copy.
- Bulk Identify asks the local copy every two seconds, because each question reads the
  observation from iNaturalist.

### DNA + Vision ID

**Action → DNA + Vision ID…** (or its card on the start page) looks through
observations that have an ITS barcode: the `DNA Barcode ITS` field on
iNaturalist, or a sequence on Mushroom Observer. For each one it

1. names the barcode by comparing it with MycoMap's validated sequences,
2. asks MycoMap Vision what the photos show, and
3. scores from 0 to 100 how sure it is that the barcode's name belongs there.

When the barcode's name matches another specimen at 99.5% or better and Vision gives that
name at least 10%, whether or not it is Vision's first choice, **it posts the
identification without asking and without a comment**, unless something in the table below
holds it back. The score is shown but doesn't decide. The photos,
the score with its reasons, and everyone's IDs and comments are on screen while the ID is
being posted, and the next observation appears once the site has confirmed it, so that is
your time to object. The others are set aside. After the number of automatic IDs you
chose, a sound plays and the ones set aside come up for you to decide.

A run starts with the review list: observations there that look good enough by now are read
and judged again, and posted before any new ones. They count toward the number you chose.
One whose ID failed to post, or was taken back, is always left to you.

Each site gets its own spelling of a variety or form: *Amanita muscaria guessowii* on
iNaturalist, *Amanita muscaria* var. *guessowii* on Mushroom Observer. When iNaturalist has
a species and a complex with the same name, such as *Tubaria furfuracea*, the species is used.

| Key | Action |
| --- | --- |
| `Space` | Pause or continue; after a run, identify more |
| `Enter` | Accept the barcode's name for an observation that needs review |
| `I` | Use another name, or correct an ID that was posted |
| `S` | Skip an observation that needs review |
| `Del` | Delete your ID |
| `O` | Open the observation in the browser |
| `L` | Post the ID on the linked record of the other site, when it wasn't done automatically |
| `R` / `Esc` | After an ID couldn't be posted: try again / leave it |
| `←` / `→` | Previous / next photo |

Click an entry on the left to go back to it. The run pauses while you look and goes on
when you have corrected it or press `Space`; nothing is posted unseen. Correcting an ID
less than 24 hours old **deletes** it and posts the new one, so the mistake leaves no
trace. An older one is superseded and shows as withdrawn.

**Working ahead.** Up to ten observations are prepared in the background, three at a time:
barcode, Vision, linked record, score and photos. That goes on while you review, pause or
correct something, but nothing is ever posted from the background: only the observation on
screen is identified. Working ahead uses your Vision allowance early, not more of it, as
the answers are kept. While no run is going, at most 20 more are prepared.

**When Vision can't be reached**, for example while its server restarts, the app tries again
for about two and a half minutes. If that isn't enough, the run stops once what was already
prepared is posted. Press `Space` to go on; no observation is passed over.

**When an ID can't be posted**, the run stops with an alarm and shows the observation with
a red bar that says what went wrong. `R` tries again, `Esc` leaves it on the review list
and goes on, and any other choice (another name, skip) settles it too.

**Linked records.** When an iNaturalist observation has a `Mushroom Observer URL`
field, or a Mushroom Observer record has an iNaturalist link, the same ID is made there
at the same time, on Mushroom Observer with an “I'd Call It That” vote. A link can be wrong, so Vision
looks at that record's own photos first, and they appear after the observation's own to
compare. If Vision gives the barcode's name less than 10% there, if the dates are more than a day apart,
or if you called it something else there, the observation waits for you. Accepting it then
identifies the linked record only if Vision saw the same fungus in both; `L` does it
anyway. Correcting or deleting the ID does the same on both sites. If the other site
doesn't have the name, only the first is identified. This needs accounts on both sites:
enter your Mushroom Observer key in the setup even for an iNaturalist run. Each linked
record takes a Vision lookup of its own, once. URLs in notes don't count as links, and
with several links none is identified.

**The score** shows how strong the evidence is; only “always reviewed” below keeps an
observation from being identified automatically. When the barcode's name is Vision's first
choice, it starts at 100 and Vision's doubt takes off up to 40: at 80% confidence 92 is
left, at 60% 84, at 30% 72. The number is green when the observation qualifies.

| What | Effect |
| --- | --- |
| Vision is less sure of the linked record's photos | the lower of the two counts |
| Best match with another specimen is 99.5–99.8% | −6 to −12 |
| Best match is below 99.5% | −30, always reviewed |
| Some close matches have another name | up to −12 |
| Only one other specimen has the name | −8 |
| The barcode matches several names, or the 5.8S gene isn't found | −30 / −25, always reviewed |
| Vision lists the barcode's name, but not first | starts at 45 to 70 instead of 100 |
| Vision gives the barcode's name less than 10% or doesn't list it, here or on the linked record | always reviewed |
| Someone questions the sequence (mismatch, contamination, swapped tube…), here or on the linked record | −45, always reviewed |
| Someone proposed another name after the autovalidation comment, or after the sequence was added on Mushroom Observer | −35, always reviewed |
| `ID Update Needed` is Yes | −40, always reviewed |
| A name field on the observation has another name | −25, always reviewed |
| Vision can't confirm a fungus, the barcode's name isn't a species, or another ITS sequence here has a different name | always reviewed |
| You already identified it as something else | always reviewed |
| The name isn't on the site, or would disagree with a more specific ID | always reviewed |

An observation's own record in MycoMap never counts as a match, nor does its linked
record on the other site.

**Is it ITS?** A Mushroom Observer sequence can have any label, so the bases decide: a
sequence counts as ITS when it contains part of the 5.8S gene, which lies between ITS1
and ITS2. A match alone isn't enough, because many references run on into LSU.
A Mushroom Observer sequence that gives only a GenBank or ENA accession is read from NCBI
and kept, and goes through the same check. UNITE accessions are left alone.

**What is remembered.** iNaturalist and Mushroom Observer each have a permanent list of
what was identified, skipped or passed over, per account, in `dna_vision.db` beside the
app's other databases. Those are never looked at again, and Vision is never asked twice
about an observation. Observations you have already given the barcode's name are passed
over before Vision is asked. Observations still waiting for your review stay on the left
the next time you open the window. Failed lookups aren't listed, so a later run tries
them again. Each run starts from the newest, so barcodes added since are found.

**MycoMap's sequences** are searched on your computer; the barcode isn't sent anywhere.
The first run downloads them (about 45 MB) and, unless it is installed or
facebook-vision already fetched it, NCBI BLAST+ (about 300 MB, of which two programs are
kept). They are refreshed weekly in the background. On Windows, install BLAST+ first.

**Mushroom Observer** needs your username and an API key. The app votes “I'd Call It
That” for the name, proposing it first if nobody has, and gives the barcode and Vision
under “Used references”. Mushroom Observer asks for five seconds between requests. Records
are therefore read many at a time, and an ID never waits behind a background read, but
posting there can still take several seconds.

### Visual Bulk Identify

Use **Action -> Visual bulk identify from URL...** (or the **Visual bulk identify**
card on the start page) to correct a widespread misidentification by eye. For
example, paste the URL for observations of *Dictyonema* (`taxon_id=128050`), choose
*Coenogonium* (132205) as the identification, and click every thumbnail that is
really *Coenogonium*.

**Setup.** Paste an iNaturalist observations or Identify URL, pick the target taxon
from autocomplete (recent targets are one click away), and optionally enter or pick
a recent identification comment. Options:

- **Exclude observations I have already identified** hides observations where you
  have any current identification. Tiles you identified from this grid keep their
  place and status, so the grid's own history stays visible.
- **DNA barcode protection** is on by default. Clicking an observation that has a
  DNA Barcode ITS field opens a warning asking whether you are sure (No is the
  default). Only a Yes identifies that one observation. In select mode the
  question comes when you select the tile.
- **Skip if the taxon no longer matches the URL's taxon** is on by default when the
  URL has a single `taxon_id` or a Provisional Species Name filter.
- **Clicking a thumbnail** either posts immediately or only selects, so you can
  review a selection and press **Submit selected** (Ctrl+Enter).

URLs, targets, comments and options are remembered.

**The grid.** A maximized window shows a dense, scrollable grid. Thumbnails keep
the photo's aspect ratio inside each cell, and the cells stretch to fill the window
width. Drag **Size** (100-500 px, Ctrl+= / Ctrl+-) to change the cell size.
Thumbnails load in the background from the shared image cache. Only the visible
part of the grid, plus a little ahead, is fetched, and decoded thumbnails are
memory-bounded, so sessions with thousands of observations stay responsive.
Further pages load as you scroll.

- **Left-click** queues the identification and comment for that one observation,
  with no confirmation dialog. Only observations you click are ever identified.
- **Right-click** opens the observation in the full Identify viewer, with every
  photo, identification, comment, observation field and metadata.
- **Middle-click** opens the observation on iNaturalist.
- **Hover** shows taxon, community taxon, observer, date, place, current IDs, the
  DNA flag and the status.

Status is shown by border colour and a corner icon. **Amber …** is queued, a
**dashed orange Ⅱ** is queued but paused, **blue ↑** is posting, **green ✓** is
posted and verified, **grey ⦸** is skipped (the hover says why), **red ✗** is
failed, **purple ?** means the outcome is unknown, and **↶** means withdrawn.
Tiles never move. **Hide completed** blanks out the tiles that are finished at
that moment, without rearranging the grid; toggle it again to refresh. The
toolbar shows how many observations are loaded, posted, pending, skipped and
failed, plus the shared journal queue length.

**Controls.**

- **Pause / Resume** stops or restarts posting from this grid. The post already in
  flight finishes, and clicks made while paused wait for Resume.
- **Undo** (Ctrl+Z) reverses the most recent click. A queued identification is
  cancelled. A posted one can be withdrawn after you confirm. Withdrawing does not
  restore an earlier identification of yours.
- **Retry failed** re-queues definite failures.
- **Verify uncertain** re-reads iNaturalist for writes whose outcome is unknown.
  Those are never re-posted automatically.
- **Cancel pending** cancels everything that has not been posted.

**Write safety.** Every identification goes through the same durable Identify
action journal and manager as the Identify window. That means it gets the
journal-before-send step, the account preflight, one write at a time through the
rate-limited client, verification after posting, ambiguous-write handling, and an
entry in **Pending Identify actions**. Each identification also carries a
write-time guard in its journal row. Immediately before posting, the observation
is re-read, and the write is skipped (shown as ⦸, never retried) when any of these
is true:

- you already have a current identification of the target;
- it gained a DNA Barcode ITS field after you clicked it (click it again to see
  the warning and confirm);
- its taxon no longer matches the URL's source taxon;
- the observation moved so that the identification type would change.

The type is a normal conflicting identification when the target is not an ancestor
of the observation's taxon, and an explicit disagreement when it is. The guard is
checked again after a pause, a resume or a restart. The grid posts only as the
account that opened it. Signing in as someone else, or an expired sign-in, blocks
clicks and offers to sign in again.

**Stable paging and resuming.** Observations are paged in ascending ID order with
an `id_above` cursor instead of page numbers. Observations that leave the URL's
results because you just identified them therefore cannot cause others to be
skipped. Grid order, the paging cursor, each tile's journal action, skips and the
scroll position are saved per account, URL and target taxon. Reopening the same
combination after a restart restores the grid. Identifications that were still
queued come back paused until you press **Resume**.

### Apply Autovalidated Identifications

Use **Action -> Apply autovalidated identifications...** after authenticating. MycoMap's
sequence autovalidator writes the identification it inferred into an observation field and
leaves a fixed comment from `@stevilkinevil`, but it never posts an identification, so the
community consensus often lags behind the autovalidated name. This workflow finds those
observations and lets you post the missing identifications. By default, it also
includes matching observations below Research Grade that can receive a supporting
identification. Check **Skip observations that already match the autovalidated name**
to skip matches at any quality grade. Each checkbox setting keeps its own scan
position and pending reviews.

Discovery filters on the `ID Update Needed` observation field, which the autovalidator sets
on every record it processes and which the observer flips to `Yes` to contest the automated
call. The iNaturalist observations API cannot filter by commenter, and observations the
observer contested are excluded. You can paste an optional observations URL to narrow the
search by place, taxon, or observer; the autovalidation filters are always applied on top, so
a URL can never widen the search. Observations are scanned in ascending observation-ID order.
**Continue next batch** remembers the last scanned ID separately for your account and search
filters, so you can keep the same batch size each time rather than increasing it. Each run
also restores up to one batch of pending reviews from fresh, batched API reads. Only IDs and
scan metadata are saved; closing the preview, deferring an observation, using dry run, or
encountering a failed read does not lose that work. Successfully posted or already-satisfied
observations leave the queue, and unresolved names remain available to retry.

Use **Retry pending reviews and unresolved names only** to revisit unfinished work without
scanning new observations. **Check for new or changed observations (restart scan)** restarts
the search without clearing pending reviews; continue subsequent batches to revisit the
full search. This can discover older observations that acquired autovalidation later, as
well as changed observations. Pending retries rotate through the queue so unresolved items
do not prevent later reviews from being reached.

The autovalidated name is read from `Provisional Species Name`, falling back to
`Species Name Override` when only that is set, and is matched to an iNaturalist taxon **by
exact name only**. Autocomplete's near misses are never accepted, because a wrong match
would post a wrong identification. Varieties and forms are looked up as iNaturalist
spells them (*Amanita muscaria guessowii*, without "var."), and when a species and a
complex have the same name, the species is used. A name with no matching taxon usually means the
provisional name has not been created on iNaturalist yet. Those observations can never be
posted to, and the **Skip observations whose autovalidated name is not on iNaturalist yet**
checkbox controls whether they are skipped quietly or listed afterwards so the missing names
can be created.

Each candidate carries its own target taxon. The identification is posted as an explicit
disagreement only when the autovalidated name is a strict ancestor of the current consensus;
refining to a descendant, or a same-rank correction, is posted as a plain ID. Preview,
photo browsing, per-observation skipping, the permanent skip list, delays, and dry run all
work exactly as in the bulk disagree workflow. Immediately before each post, the observation
is refreshed and re-checked: it must still carry a DNA Barcode ITS sequence and the
autovalidation comment, its autovalidated name must still be the one planned, and
matching observations must still qualify under the selected checkbox setting and
quality grade. An observer changing `ID Update Needed` to `Yes` also
excludes a pending observation when it is restored or refreshed before posting.

During execution, observations with later human discussion or a later, still-current
identification at a different taxon are moved to the end of the queue and paused for human
review. Both guards are enabled by default. The progress dialog can copy or open the current
observation, or open and skip every remaining observation that needs review; skipped items
remain pending so a later scan can re-check their live state.

### Propose a Name to Observation Numbers

Use **Action -> Propose a name to observation numbers...** after authenticating when you
already know which observations you want to identify. Enter observation numbers separated
by spaces, commas, or new lines (pasted iNaturalist observation URLs are also accepted),
then pick the name to propose from autocomplete and write the identification comment.

Because the observations are typed in rather than discovered from a query, there is no
source taxon and no source-taxon safety check. Each observation is refreshed from
iNaturalist before its identification is posted, and the explicit disagreement flag is set
per observation: only when the proposed name differs from that observation's current taxon.
An identification that agrees with the current taxon is posted as a plain ID.

**Tag users who proposed a different identification** appends a blank line and @-mentions of
the identifiers whose current ID differs from the name you are proposing. Preview, delays,
and **Preview only / dry run** work as in the bulk disagree workflow.

### Not tagging certain users

Bulk workflows that @-mention other identifiers read an opt-out list from a
`users_not_to_tag.txt` file in the application data directory, one login per line. On Linux
that is `~/.local/share/ObservationWorkbench/Observation Workbench/`, with the platform
equivalent elsewhere. A commented example file ships in the repo root; copy it into that
directory to start using it. Anyone listed there is never tagged, and you are never tagged
in your own runs. The file is re-read whenever it changes, so you do not have to restart the
app after editing it.

## Observation Field Editing

Three workflows edit observation fields rather than posting identifications. All of them
require authentication, plan before they write, and show you the plan first.

### Provisional Name Swap

Use **Action -> Provisional Name Swap...** to search for one `Provisional Species Name`
field value across iNaturalist and replace it with another. Use it after a provisional name
is superseded or corrected: search the old value, review the list of observations carrying
it, and swap the matching values in place. Field values that have disappeared since the
search are counted and reported rather than silently skipped.

### Update Species Name Override and Update Provisional Species Name

**Action -> Update Species Name Override...** and **Action -> Update Provisional Species
Name...** are the same workflow pointed at two different fields (`Species Name Override`
and `Provisional Species Name`).

Find the observations either by an existing provisional name or by pasting observation IDs
and URLs. **Only update observations matching genus:** narrows the selection further, which
matters when a provisional epithet is shared across genera. The plan dialog lists what will
change, and a photo browser lets you look at the observations before committing.

## DNA Barcode Linking

### Link Observations to DNA Barcodes

Use **Action -> Link observations to DNA barcodes...**. Some observations carry a `DNA
Barcode ITS` sequence while a *different* observation of the same physical organism does
not, often the same collection photographed twice, or a specimen posted by a second person.
This workflow finds those pairs and writes a link into the barcode-less observation's `DNA
Barcode ITS` field pointing at the observation that holds the sequence:

```
DNA barcode for this observation is in https://www.inaturalist.org/observations/<id>
```

Discovery is unauthenticated and read-only. The setup dialog takes:

- **Source observations URL**: the query for observations that already carry a sequence
- **Candidate username (optional)**: restrict candidate matches to one observer
- **Candidate radius**: how close a candidate has to be geographically
- **Time window (each side)**: how far apart the observation dates may be
- **Field-bearing source rows per chunk**: discovery batch size

Candidates are scored on coordinates and time, and a qualifying sequence is at least 120
nucleotide characters. Progress is shown as it scans and **Cancel safely** stops it without
losing what it has found.

Review is one pair at a time with photos side by side and **Open photo** for the full-size
image: **Same organism** records the link, **Not the same** rejects the pair, **Skip for
now** defers it. **History...** shows past decisions, reopens a pair you decided wrongly,
and can restart source discovery.

Writes are journaled to a dedicated SQLite database before they are sent. If an existing
value is already present in the destination field, the app shows it and asks rather than
overwriting it, and it will not write over a field that already contains a real sequence.

### Recover Uncertain DNA-Link Writes

Use **Action -> Recover uncertain DNA-link writes...** if a write's outcome was never
confirmed, meaning the request went out but the network failed before the answer came back.
**Verify Again** re-reads the observation field from iNaturalist and settles the journal
entry against what is actually there. Nothing is re-sent blindly.

### Review DNA-Contested Identifications

Use **Action -> Review DNA-contested identifications...**. iNaturalist does not expose when
an observation field was added, so this workflow uses a simple premise: if an observation
carries a qualifying `DNA Barcode ITS` sequence *and* its current identifications disagree,
the disagreement was probably driven by that sequence.

The whole workflow is read-only and unauthenticated. It never posts anything; it hands
observations off to iNaturalist in a browser. Set a **Username** (blank means anyone), an
optional **Restrict to URL**, and how many **Observations to scan**. The observations index
refuses to page past 10,000 results.

Findings are grouped by kind, most worth revisiting first:

| Finding                          | Meaning                                            |
| -------------------------------- | -------------------------------------------------- |
| Contested                        | Your identification is actively disputed           |
| Outvoted                         | The community moved away from your identification  |
| Others are more specific         | Someone has proposed a finer identification        |
| Identifiers disagree             | The identifiers have not converged                 |
| Consensus needs one more vote    | One more agreement would settle it                 |

Filter the results table by kind, **Open in browser**, or **Copy visible URLs** to work
through them elsewhere.

## Reconcile Mushroom Observer and iNaturalist (beta)

> **Beta.** This workflow works, but it is not fully tested. Review every preview carefully
> before confirming anything, and expect rough edges.

Use **Action -> Reconcile Mushroom Observer ↔ iNaturalist...** to compare your records on
both sites. First set up a profile: your iNaturalist login (taken from the authenticated
session) and your Mushroom Observer username, then **Resolve exact accounts** so both are
pinned to numeric account IDs rather than name strings. Profiles are stored per account, and
the MO API key is entered separately with **MO API key...**. **Field bindings...** maps which
observation fields on each side hold which data.

**Refresh inventory** does an incremental scan; **Full inventory** rebuilds it. The main
list pairs MO and iNat observations, and you confirm or reject each proposed pair with `C`
to confirm and `X` to reject. There is also **Undo last pair decision**, **Compare photos
(read-only)...**, and buttons to exclude a record, ignore an issue, or mark one confirmed
missing.

Every write is a separate, explicitly confirmed action behind its own preview:

- **Preview link repairs...** adds or fixes the reciprocal links between the two sites
- **Compare ITS...** compares and synchronizes ITS sequence data and accessions
- **Compare coordinates...** compares coordinates and privacy state, and copies them
- **Preview photo synchronization...** transfers photos, with per-upload confirmation
- **Create missing observation...** creates an iNaturalist observation that only exists on MO
- **Consolidate duplicate observations...** merges a duplicate set onto one canonical record
- **View consolidation history...** shows what was consolidated, and when
- **Propose name...** proposes an identification across the pair

Consolidation is non-destructive: it links and supersedes, and never deletes, hides,
withdraws, or edits the donor observation. Donor deletion is a separate reviewed step
(**Review donor deletion...**), and remains blocked pending live acceptance. Interrupted
actions can be picked up again with **Resume / verify journal action** or cancelled with
**Cancel pending journal action**.

Raw sequences, notes, coordinates, and field values are kept out of the local database, the
logs, and error messages. `docs/gate_*_capability_note.md` records what each gate is and is
not allowed to do.

## Cache, Settings, and Debugging

Open **File -> Settings** to configure:

- **Disk image cache** directory and max size (default: `~/.cache/observation_workbench`, 2 GB). Directory changes take effect after a restart, and files already in the previous images subfolder are not moved or deleted. The same section has **Show cache usage...** and **Clear all caches now...** buttons.
- **In-memory image cache** limit (default: 256 MB)
- **Prefetch radius** - how many nearby observations to pre-load images for
- **UI scale** and **result list text scale** (change this if the text is too small or large on your screen)
- **Scroll speed** - multiplies in-app mouse-wheel scrolling, useful when WSL does not use the Windows wheel-lines setting
- Whether to include common names alongside scientific names

The **Help** menu has **Getting started...**, a **Keyboard shortcuts** reference, and
**View Readme**, which opens this file from inside the app. **Help -> Troubleshooting** can
show the log panel (`Ctrl+Shift+L`), switch verbose logging on and off, and open the log
folder.

## Architecture

- `main.py` and `start.sh` launch the app
- `observation_workbench/api/` handles iNat requests, auth, URL parsing, and JSON parsing
- `observation_workbench/services/` holds loading, image cache, prefetch, taxon summary, and identification workflow logic
- `observation_workbench/storage/` stores SQLite cache data and app settings
- `observation_workbench/reconciliation/` holds the Mushroom Observer client and the reconciliation gates (links, ITS, coordinates, photos, consolidation, deletion)
- `observation_workbench/dna_linking/` holds DNA-barcode discovery, the durable write state machine, and its own SQLite schema
- `observation_workbench/ui/` contains the Qt window, filter bar, result list, viewer, metadata panel, taxon summary, auth dialog, the Identify window, the reconciliation and DNA-linking windows, bulk agreement dialogs, settings, and log panel

## Taxon Summary Panel

The panel calls `/observations/species_counts` with the same filters as the main query. For username studies it uses `ident_user_login=<username>`. For observations URL mode it reuses the URL query parameters. Results are cached in SQLite for 1 hour.

## iNaturalist API Notes

- Rate limiting is handled with retries around 429 and 503 responses. API errors get printed to the console.
- Photo URLs are derived from the square URL by swapping the size token.
- Taxon filters include descendants on the iNat API.
