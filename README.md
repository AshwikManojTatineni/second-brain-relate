# Second Brain with Relate

A local-first research assistant. It turns Instagram activity delivered by Muse into a private taste graph stored in [Relate](https://relatedb.ai/), an embedded openCypher graph database. Recurring cues across independent likes and saves form persistent interest clusters. Nobody types a topic. The strongest cluster proposes a goal and picks the next unanswered question. The app researches that question on the public web with Gemini, verifies the citations, writes the cited claims back into the graph, and skips the work on the next run.

```mermaid
flowchart TD
    A["Muse inbox (JSONL / JSON / CSV) or demo fixture"] --> B["One Activity node per like/save, linked to Topics and Cues"]
    B --> C["REPEATED_CUE_IN links -> InterestClusters"]
    C --> D["Goal card (Watch/Learn/Do) -> Questions -> ranked gaps (taste head)"]
    D --> E["Egress broker: preview, approval, tripwire"]
    E --> F["Gemini: Google Search grounding -> fetch public passages -> structured synthesis"]
    F --> G["Deterministic verifier -> Claims -SUPPORTED_BY-> Sources, brief revision"]
    G --> H["A/B Feedback in Relate -> taste head retrain"]
    H --> D
```

## Judge quick start (live Gemini path)

You need [uv](https://docs.astral.sh/uv/) and your own Gemini API key from https://aistudio.google.com/apikey.

```bash
uv sync --locked
cp .env.example .env
# Enter your own GEMINI_API_KEY in .env
uv run second-brain demo --live
```

The same steps in PowerShell:

```powershell
uv sync --locked
```
```powershell
Copy-Item .env.example .env
```
```powershell
notepad .env   # set GEMINI_API_KEY=<your key>
```
```powershell
uv run second-brain demo --live
```

`demo --live` resets the two fictional demo stores (`data/demo-nav/demo-nav.rl`, `data/demo-grip/demo-grip.rl`) and imports the Muse-format fixtures. It then shows the discovered clusters with the graph paths behind them, plus each profile's goal and first question. Next it shows the outbound preview and runs a real Google Search grounding request and a separate structured synthesis request for `demo-nav`. Add `--both` to run research for both profiles. The demo verifies the citations and persists the cited claims in Relate, then shows that the answered question is skipped next time. It prints the provider, model and token usage with credentials redacted.

If the key is missing or invalid, the quota is exhausted, or the request fails, the command prints an actionable error and exits with code 3. It never falls back to replay. A failed live run is stored as `status:'failed', successful:false`.

Keyless, explicitly labeled replay (recorded synthetic fixtures, no network):

```bash
uv run second-brain demo --replay
```

`.env` is read from the repository root at start-up. Variables already set in the environment win over it. `.env` and every other `*.env` file are git-ignored. Only the placeholder `.env.example` is tracked:

```dotenv
RESEARCH_PROVIDER=gemini
GEMINI_MODEL=gemini-3.8-flash
GEMINI_API_KEY=
```

## Ground-truth demo checklist

| Step | What you should see | Where it comes from |
|---|---|---|
| Muse-format import | `demo-nav: imported 12 accepted / 1 duplicate / 2 rejected / 1 to review` | `fixtures/demo/demo-nav.jsonl` holds a duplicate, an unsupported schema version, a disallowed action, an untitled capture, an unsave and a share carrying recipients that the importer drops |
| Two interests, shared broad tag | `demo-nav` -> **visual place recognition** (technique). `demo-grip` -> **fin ray effect + translucent flexible fingers** (combination). Both histories are tagged `robotics`, which never anchors a cluster | `REPEATED_CUE_IN` paths printed under each cluster |
| Isolated signals stay out | The single soft-gripper like in `demo-nav` and the backflip post (only `robotics`) are not cluster members | coherence check plus the broad-tag rule |
| Different first questions | nav: "How do practitioners implement visual place recognition…" (Do tier). grip: "What are the defining traits and common names for designs combining fin ray effect and translucent flexible fingers…" (Learn tier) | `goals.question_templates` |
| Outbound preview | Only the generic question, the provider and the allowed sources | `egress.OutboundRequest.preview()` |
| Live research | `run … [LIVE] provider=gemini model=gemini-3.8-flash`, verified claims with source URL, locator and verbatim excerpt, `persisted in Relate: N cited claim(s)` | `pipeline.run_research` |
| Memory on rerun | `answered question is skipped`, and the next question is a different one | `FIND_RESEARCH_GAPS` skips answered, fresh questions |
| Replay only | The second nav run returns two verified claims that disagree, so the question becomes `disputed` (still a gap) and the brief keeps both claims | `fixtures/replay/sources.json` |

Inspect the persisted results yourself:

```bash
uv run second-brain --profile demo-nav query "MATCH (q:Question)-[:ANSWERED_BY]->(c:Claim)-[e:SUPPORTED_BY]->(s:Source) RETURN q.text, c.status, c.text, s.url, e.excerpt"
uv run second-brain --profile demo-nav trace latest
uv run second-brain --profile demo-nav brief
uv run second-brain --profile demo-nav serve      # http://127.0.0.1:8765
```

The `relate` CLI can also open a store directly once the app has exited, because Relate allows one writer per store: `relate query "MATCH (c:InterestCluster) RETURN c.label, c.score" --database data/demo-nav/demo-nav.rl`.

## Bring your own Muse data (JSON / CSV / JSONL)

Everything is rebuilt from Relate, so you can replace the demo with your own exports:

```bash
uv run second-brain --profile me import my-muse-export.jsonl   # or .json / .csv
uv run second-brain --profile me clusters
uv run second-brain --profile me goals
uv run second-brain --profile me confirm <goal-id>             # optionally --tier Do --title "..."
uv run second-brain --profile me research --live --approve      # private profiles need approval or an allowlist
uv run second-brain --profile me rebuild                        # recompute links/clusters from stored activity
```

Demo profiles (`demo-*`) refuse files from outside `fixtures/`. Private data needs a profile name without the `demo-` prefix. Each profile gets its own store at `data/<profile>/<profile>.rl`, with models, inbox and egress audit beside it.

**Version-1 event contract** (one object per JSONL line, a JSON list or `{"events": [...]}`, or one CSV row with `|`-separated lists):

```json
{"schema_version":1,"platform":"instagram","origin":"muse_export","event_id":"demo-event-001","content_ref":"demo-post-018","action":"save","occurred_at":"2026-12-01T15:00:00Z","title":"Visual place recognition setup tutorial","topic_hints":["visual place recognition"],"content_kind":"tutorial"}
```

- Actions: `save unsave like unlike share revisit capture`. Optional fields: `caption` (kept locally only and treated as untrusted), `permalink` (tracking parameters stripped), `user_tags`, `cues`, `creator_description`, `visual_descriptors` (labeled as fixture data), `media_available`. Every other field is dropped, including recipients, DMs, handles, cookies and account metadata.
- A missing timestamp stays unknown. It cannot count toward recurrence or set link direction. An unsave or unlike with known times ends the earlier action and leaves a `Transition` node. Ambiguous chronology goes to the review queue. A row with no usable topic also goes to review and cannot influence research.
- Deduplication uses `event_id` scoped to profile and origin. Without one, it uses a deterministic key. The same save arriving from two sources counts once.
- Accounts Center `liked_posts.json` / `saved_posts.json` exports are parsed experimentally. Handles are dropped, so those rows wait in review until topics are added.
- Samples: `fixtures/samples/muse-sample.csv`, `fixtures/samples/muse-sample.json`.

**File inbox watcher.** Write `name.jsonl.tmp`, then rename it, so each drop is atomic. Processed files move to `processed/` or `rejected/`:

```bash
uv run second-brain --profile me watch            # default inbox: data/me/inbox
```

**Optional HTTP ingress.** `POST /v1/activities/batch` accepts the same contract. It is disabled until `INGEST_TOKEN` is set. It needs `Authorization: Bearer <token>`, binds to loopback, caps a batch at 1 MB and deduplicates retries. The profile comes from server configuration and is never read from the batch. File mode remains the working path until a real Muse custom-connector delivery has been verified with your account.

**Muse request to adapt:**

> For Instagram activity you can access and verify, return a JSONL file matching the supplied version-1 schema. Include only saves, likes, shares or revisits you can explicitly identify. Use null for missing optional values, and report inaccessible categories separately. Include the post's public title or short topic hints if available. Omit messages, recipients, account handles, credentials and tracking parameters. Mark records without a verified action as `capture` only when I explicitly select the content for capture. If an authenticated destination is already configured and I authorize delivery, send this same batch there. Otherwise present the file for manual import.

## Your real Instagram data (Meta "Download your information", HTML)

Point `import` at the unzipped export folder. Only three files are read: `saved/saved_posts.html` (saves), `likes/liked_posts.html` (likes) and `saved/saved_collections.html` (your collection names become user tags, the strongest cue). The parser never opens messages, contacts, logins, devices, ads or search history, and it drops owner handles. Hashtags become topic hints, with engagement-bait tags (`#viral`, `#fyp`, ...) removed. Export times carry no zone and are read as UTC.

```bash
uv run second-brain --profile me import path/to/instagram-export   # folder, its instagram/ folder, or one of the .html files
uv run second-brain --profile me clusters
uv run second-brain --profile me push-neo4j --to .env --allow-private   # mirror into a self-hosted Neo4j or AuraDB
```

`relate push` reads `NEO4J_URI`, `NEO4J_USERNAME`, `NEO4J_PASSWORD` and `NEO4J_DATABASE` from the env file. Use `neo4j://127.0.0.1:7687` for a local server, or the `neo4j+s://` URI of an AuraDB instance. Keep the export folder outside git (`mydata/` is ignored).

**Observed on one real export:** 3,048 events (1,142 saves, 1,906 likes). 0 were rejected, 1,021 went to review (mostly likes with no caption), and import plus clustering took 54 s. The result was 21,642 repeat links, 147 interest clusters and 80 goal proposals. `push-neo4j` sent 87,321 rows to a local Neo4j 5 server in about 4 minutes.

## You decide: your own goals, dismissing suggestions, archiving interests

Suggested goals are optional. Every interest has a goal with a **tier**:

- **Watch:** keep an eye on it. Answers go stale after 7 days.
- **Learn:** understand it. Answers go stale after 90 days.
- **Do:** build or practise it. Answers go stale after 30 days.

```bash
# your own goal; it links your existing posts that carry these topics as evidence
uv run second-brain --profile me goal add --topics "astrophotography, telescope" --tier Do     --title "Start astrophotography" --question "Which beginner telescope works with a phone?"
uv run second-brain --profile me goal ask <goal-or-interest> "another question of mine"
uv run second-brain --profile me goal dismiss <goal-id>      # or: goal dismiss --all
uv run second-brain --profile me interests                   # [you] = yours, [found] = discovered
uv run second-brain --profile me archive "<interest label or id>" --reason "outdated"
uv run second-brain --profile me interests --archived
uv run second-brain --profile me restore "<interest label or id>"
```

Set `GOAL_SUGGESTIONS=off` in `.env` to stop suggestions entirely. A dismissed suggestion is not offered again. Archiving is recorded as an `ArchivedInterest` with its cues. A rebuild keeps the interest archived, and if clustering later forms a new cluster on the same cues (Jaccard >= 0.5), that cluster is archived too. Archived interests produce no goals and no research. Interests you create are never reshaped or marked stale by clustering. The Muse connector exposes the same controls: `add_goal`, `ask_question`, `dismiss_suggestion`, `archive_interest`, `restore_interest` and `list_interests`.

**Observed on the same real export (scratch copy):** an owner goal on astrophotography linked 53 existing posts. Archiving the NFT interest (95 posts) held through a 44 s full rebuild. Dismissing the other 79 suggestions left 0 proposed after the rebuild. Restore brought the interest and its goal back.

## Muse connector (MCP): the loop back into Muse

`serve` exposes `POST /mcp`, an MCP server over streamable HTTP that returns JSON. Muse can add it as a custom connector. It is disabled until `INGEST_TOKEN` is set and requires `Authorization: Bearer <INGEST_TOKEN>`. The profile comes from `SECOND_BRAIN_PROFILE`, never from a call.

| Tool | Direction |
|---|---|
| `push_instagram_activity` | Muse sends verified saves and likes in the version-1 contract. They are linked and clustered immediately. |
| `get_taste_profile`, `get_goals`, `confirm_goal` | Muse reads the interests the graph discovered and confirms goals with you. |
| `next_research_questions`, `run_research` | Muse reads the ranked open questions and runs cited research. `approve=true` is accepted only after you say yes. |
| `get_briefs` | Muse reads the cited briefs. |
| `get_preference_pair`, `record_preference` | Muse asks you A-or-B, and the vote is stored as `Feedback` in Relate. With `TASTE_HEAD=bradley_terry_v1`, the head retrains on every vote: this is the self-learning step. |

```bash
uv run second-brain --profile me serve --port 8765     # loopback only
```

Muse runs on Meta's servers, so it needs a public HTTPS URL. Put an HTTPS tunnel or reverse proxy in front of the loopback port, and register `https://<your-host>/mcp` with the bearer token as the connector credential. Anything a tool returns is then visible to Muse. Whether this account's Muse accepts MCP custom connectors and bearer auth has **not** been verified (Meta's help page did not render for automated reading). File import remains the verified path.

## Graph model (Relate)

| Path | Decision |
|---|---|
| `Profile-[:HAS_SIGNAL]->Activity-[:ON_CONTENT]->Content` | Every like and save is its own node, with action, origin, date and active state |
| `Activity-[:HAS_TOPIC]->Topic`, `Activity-[:HAS_CUE {method, confidence, evidence_type}]->Cue` | What each signal is about. Cues seen on only one piece of content stay `tentative` |
| `(earlier)-[:REPEATED_CUE_IN {shared_cue_names, score, reason, chronology, feature_version}]->(later)` | Which specific cues recur across two different pieces of content, and in which time direction (`unknown` when undated or tied) |
| `Profile-[:HAS_INTEREST]->InterestCluster-[:HAS_MEMBER {role}]->Activity`, `-[:CENTERED_ON]->Topic`, `-[:REPRESENTED_BY]->Cue` | Persistent, stable-id clusters with score, revision, first and latest day |
| `Profile-[:HAS_GOAL]->GoalCard-[:FOR_CLUSTER]->InterestCluster-[:MOTIVATES]->Question` | Confirmed goal and the questions derived from it |
| `Question-[:ANSWERED_BY]->Claim-[:SUPPORTED_BY {locator, excerpt}]->Source` | Gap selection: answered, stale, disputed |
| `ResearchRun-[:INVESTIGATES]->Question`, `-[:CONSIDERED]->Activity`, `-[:UNDER_GOAL]->GoalCard`, `-[:PRODUCED]->Claim` | The decision trace, with cluster and goal revisions stored on the run |
| `Profile-[:GAVE]->Feedback-[:ABOUT]->Question/ResearchRun` | A/B votes, with feature snapshots that any head can replay |
| `Brief-[:REVISES]->Brief`, `Brief-[:CITES]->Claim` | Incremental cited briefs |

All Cypher is fixed and parameterized (`src/second_brain/queries.py`): `SORT_SAVES`, `FIND_SIGNAL_NEIGHBORS`, `GET_CLUSTER_CONTEXT`, `GET_GOAL_CONTEXT`, `FIND_RESEARCH_GAPS`, `GET_CLAIM_EVIDENCE`, `EXPLAIN_RUN`. Every label has a uniqueness constraint on `id`. A single worker thread owns each store's connection and serializes writes. Network calls run outside transactions, and results are reconciled against the current goal revision before one transaction commits them.

**Clustering rules.** Generic tags such as `robotics` and `AI` can retrieve neighbours but cannot create a link. You can extend that list with `EXTRA_GENERIC_TAGS=ceramics,...` and then run `rebuild`. A link needs at least one shared specific, non-format cue. Groups merge in edge-score order, and a merge is refused unless some cue covers at least 75% of members and every member carries a representative cue. That blocks weak A–B–C chaining. A cluster is research-ready with 3 distinct dated items across 2 known days (`MIN_CLUSTER_ITEMS`, `MIN_CLUSTER_DAYS`). After an unsave, deletion or retag, only the affected neighbourhood is recomputed. A cluster that loses support becomes `stale`, and its history is kept.

**Mirror to Neo4j / Aura** (optional). This uses `relate push`, and the `id` constraints serve as merge keys:

```bash
uv run second-brain --profile demo-nav push-neo4j --to neo4j.env --dry-run
```

Private profiles refuse to push unless you pass `--allow-private`.

## Replaceable taste head

`TASTE_HEAD=heuristic_v1|bradley_terry_v1` (default `heuristic_v1`). The contracts live in `src/second_brain/taste/base.py`: `FeatureExtractor`, `TasteHead.rank/compare/fit` and `GoalResolver`. A head gets versioned features only. It has no database handle, tool access or network client. Goal confirmation and tier changes stay in orchestration code.

- `heuristic_v1` is deterministic, with editable weights. Explicit feedback counts more than repeated saves, saves more than likes, and shares carry a moderate weight. Recency is time-decayed, and ties break by stable id.
- `bradley_terry_v1` is a regularized pairwise model with a shared base plus per-cluster offsets. A topic with fewer than 3 comparisons backs off to the base. With no comparisons the head backs off to the heuristic. `ab` asks about the closest-to-even pair.
- Artifacts are stored per profile in `data/<profile>/models/<head>/<feature_version>/`. Promotion is an atomic `current.json` swap, `previous.json` is retained, and `head rollback` restores it. An incompatible or missing artifact falls back to the heuristic, and the app reports it.

```bash
uv run second-brain --profile demo-nav ab
uv run second-brain --profile demo-nav vote <left-q> <right-q> --winner right
TASTE_HEAD=bradley_terry_v1 uv run second-brain --profile demo-nav head train
```

## Research, evidence and privacy

1. **Plan.** The rubric, budget, reason and goal revision are recorded on the `ResearchRun`.
2. **Egress.** A new payload is built from the public question alone. A tripwire checks the final search and synthesis requests for private markers: content refs, titles, captions, event ids, the test canary, graph ids and handles. A question that reveals private intent (`my`, `I saved`, …) stays local. Demo profiles are synthetic and pre-approved. Private profiles need `--approve` or `AUTO_RESEARCH_TOPICS`. Each decision is written to `data/<profile>/egress_audit.jsonl` with secrets redacted.
3. **Retrieve.** Gemini with Google Search grounding returns the source metadata. The app then fetches the public pages through a bounded path: public hosts only, 800 KB cap, 12 s timeout. It keeps the paragraphs that best match the question's cues and treats them as data.
4. **Extract and verify.** A second, tool-free Gemini call returns structured claims (source id, locator, verbatim evidence, limitations, a label of Observed, Derived, Inferred or Unknown, aspect and polarity). The deterministic verifier checks four things: the source id resolves, the excerpt matches, numbers and units agree, and the claim's wording is attributable to the excerpt. Inferred claims, or claims that fail the attribution check, stay `pending_review`. Unknown becomes an open question. `verify.SecondModelVerifier` is the hook for a frozen second-model reviewer.
5. **Commit.** Run, sources, claims and a brief revision are written together. Claim ids are content hashes, so a retry never duplicates them. Conflicting verified claims on one aspect mark the question `disputed`. If the goal changes mid-run, the results stay `pending_review` under the original revision.

These are application-level controls. The firewall, gateway and quarantine VM from the parent plan are not part of this build. Hosted calls go to the Gemini API under its [terms](https://ai.google.dev/gemini-api/terms). A Nemotron or other provider can implement `research.base.ResearchProvider` and register in `research.build_provider`.

## Commands

`init · import · watch · rebuild · saves · clusters · review · goals · confirm · gaps · research --live|--replay · brief · trace · ab · vote · head status|train|rollback · delete · query (read-only) · audit · serve · push-neo4j · demo --live|--replay`

Add `--json` for machine-readable output. The browser view (`serve`, loopback only) has five tabs: Inbox, Activity → cluster graph, Topics & goals, Research trace, and Cited brief & A/B. The Gemini key never reaches the browser.

## Tests and observed results

```bash
uv run pytest
```

Observed on Windows 11, Python 3.12, `relate-db==1.5.0`, `google-genai==3.8.0`: **68 passed**. The suite covers store reopen, idempotent replay, invalid rows, the field allow-list, CSV/JSON/JSONL input, cross-source deduplication, unsave transitions, undated chronology, the review queue, deletion, two demo profiles with different interests, an isolated like, broad-tag separation, the same post counted once, weak-chaining refusal, signal removal leading to stale, an unseen domain (ceramics CSV), goal revision, both taste heads under one contract, a head swap by configuration only, fallback, promotion and rollback, one vote changing the ranking, profile isolation, the verifier cases, disputed and stale gaps, Unknown leading to an open question, retry without duplicates, egress canary and approval, provider failure, missing and invalid keys, goal change mid-run, trace after restart, the web view and ingress, `.env` ignore rules, and fixture hygiene.

`uv run second-brain demo --replay` was run end to end and exited 0.

**Credential-dependent checks:** with a real key, `gemini-3.8-flash` answered plain generation calls. Every call with Google Search grounding returned HTTP 429 (quota exhausted) on 3.8, 3.7 and 3.5 Flash and on 3.1 Flash-Lite. Live research therefore stopped cleanly and recorded a failed run, with nothing marked successful. Grounded research needs a project with grounding quota (usually billing enabled). Before recording, run `uv run second-brain demo --live` with your key and record the result here. Gemini's error paths (missing key, rejected key, quota, model not found) are covered by tests with the SDK stubbed.

## Disclosures

- New project built during the contest period. No earlier Second Brain code was reused. The parent design doc (`Second Brain Build Plan.md`) is not in this repository.
- Built with significant AI assistance (Claude Code). Third-party tools: Relate (`relate-db`, Apache-2.0), Google Gemini API (`google-genai`), FastAPI, Uvicorn, httpx, pydantic, python-dotenv, pytest.
- All demo activity is fictional. Replay sources are synthetic CC0 passages at example.org URLs, labeled `SYNTHETIC REPLAY FIXTURE`. They are not quotes from real pages.
