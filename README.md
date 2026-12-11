# Second Brain with Relate

A local-first research assistant. It turns Instagram activity delivered by Muse into a private taste graph stored in [Relate](https://relatedb.ai/), an embedded openCypher graph database. Recurring cues across independent likes and saves form persistent interest clusters. Nobody types a topic. The strongest cluster proposes a goal and picks the next unanswered question. The app researches that question on the public web with Gemini, verifies the citations, writes the cited claims back into the graph, and skips the work on the next run.

```mermaid
flowchart TD
    A["Muse inbox (JSONL / JSON / CSV) or demo fixture"] --> B["One Activity node per like/save, linked to Topics and Cues"]
    B --> C["REPEATED_CUE_IN links -> InterestClusters"]
    C --> K["k-means InterestGroups + SIMILAR_TO (traversable interest map)"]
    C --> D["Kept goal = approach guide -> Questions -> ranked gaps (taste head + owner priority)"]
    D --> E["Egress broker: preview, approval, tripwire"]
    E --> F["Gemini: Google Search grounding -> fetch public passages -> structured synthesis"]
    F --> G["Deterministic verifier -> Claims -SUPPORTED_BY-> Sources, brief revision"]
    G --> H["A/B Feedback in Relate -> taste head retrain"]
    H --> D
```

## What it does

You save and like hundreds of posts and rarely go back to them. Second Brain reads that activity and works on it for you:

- **Finds your interests.** Posts that share tags are linked in a local Relate graph. Interests ("ikat + handloom", "generative art") come out on their own, and every one shows the posts behind it.
- **Proposes goals and tasks.** Each interest suggests what you could learn or make. Nothing is researched until you keep it.
- **Researches for you.** Kept tasks are researched on the public web with Gemini. A finding only counts as verified if it quotes its source word for word.
- **Curates your taste.** Each topic finds openly licensed pictures in the style you save most (Openverse, Wikimedia Commons).
- **Blends interests in chat.** Mix two or more interests and give them a task; the answer shows what each brings, where they meet, and the result.
- **Auto-research.** Give a blend a standing task and the app keeps working on it every few hours while you are away.

**Private by default.** Your posts stay on your computer in one `.rl` file. Only tag names, task text and your messages go out, and every outbound request is checked and logged in `egress_audit.jsonl`. Post text leaves only if you preview it and agree.

## How it uses Relate

**Mode: single file.** Each profile is one embedded Relate store at `data/<profile>/<profile>.rl`, opened in-process through the `relate` Python package (`src/second_brain/store.py`). There is no database server and no credentials. The file survives restarts, so imports, interests, kept goals, verified claims, chat turns and auto-research schedules carry over between runs. Answered questions are skipped next time.

**Why a single file:** a second brain has to remember across runs and stay on the owner's computer. One file per profile keeps profiles apart and is easy to back up, move or delete. It can still be mirrored to Neo4j or AuraDB with `push-neo4j` (`relate push`).

**The store in this repo:** `data/demo-studio/demo-studio.rl` holds the synthetic demo-studio profile used in the video and screenshots (fictional posts, no personal data). Open it without building anything:

```powershell
uv run second-brain --profile demo-studio query "MATCH (c:InterestCluster) RETURN c.label, c.size ORDER BY c.size DESC LIMIT 5"
```
```powershell
uv run second-brain --profile demo-studio serve
```

To rebuild it from the fixtures instead, run `uv run python fixtures/demo/build_demo_studio.py`. Your own profiles (for example `data/me/me.rl` from `second-brain start`) stay out of git.

**What the graph holds:** `Activity` nodes (one per like or save) link to `Content`, `Topic` and `Cue` nodes. Shared cues form `InterestCluster`s, grouped by k-means into `InterestGroup`s with `SIMILAR_TO` links. Kept goals become `GoalCard` and `Question` nodes, and research writes `Claim -SUPPORTED_BY-> Source` with its `ResearchRun`. `ChatTurn`, `ContextSet`, `Inspiration`, `Feedback` and `AutoTask` nodes record chat, curation, A/B votes and standing tasks. Every read in the app is openCypher against this file.

## Set it up

You need [uv](https://docs.astral.sh/uv/) (it installs Python 3.12 for you) and, for live research and chat, a free Gemini API key from https://aistudio.google.com/apikey.

1. **Get the code and install.**
   ```powershell
   git clone https://github.com/AshwikManojTatineni/second-brain-relate.git
   ```
   ```powershell
   cd second-brain-relate; uv sync --locked
   ```
2. **Add your key.** Copy the template and put your key after `GEMINI_API_KEY=`. `.env` is git-ignored; never commit it.
   ```powershell
   Copy-Item .env.example .env; notepad .env
   ```
3. **Try it without your data** (fictional demo profile, no key needed to browse):
   ```powershell
   uv run python fixtures/demo/build_demo_studio.py
   ```
   ```powershell
   uv run second-brain --profile demo-studio serve --port 8770
   ```
   Open http://127.0.0.1:8770.
4. **Use your own data: drop it in `mydata/` and run one command.**
   Put any of these in the `mydata/` folder (subfolders are fine):
   - your Instagram export, as the downloaded **.zip** or the unzipped folder (Instagram → *Accounts Center → Your information and permissions → Download your information*, HTML or JSON, with *Saved* and *Likes*);
   - **CSV, JSON or JSONL** files with one row per saved or liked post. Everyday column names work: `url`, `title`, `tags`, `date`, `caption`, `action`, `collection`.

   ```powershell
   uv run second-brain start
   ```
   It imports everything in `mydata/`, builds the graph and interests, and opens http://127.0.0.1:8765. Run it again after adding files: rows already imported are skipped. To try it without your own data, first copy the sample in:
   ```powershell
   Copy-Item fixtures\samples\simple-saves.csv mydata\
   ```
   Then go to **Topics & goals**, keep the goals you want, and press **Research** on a topic or open **Chat**.

   Everything in `mydata/` except its instructions file ([`mydata/PUT_YOUR_DATA_HERE.md`](mydata/PUT_YOUR_DATA_HERE.md), which lists every accepted column) is git-ignored, so your data is never committed. Inside an Instagram export only the saved-posts, liked-posts and collections files are read; messages and account data are never opened. Other options: `--profile <name>` for a separate graph, `--folder <path>` to read another folder, `--no-serve` to import only.

Your graph and pictures live in `data/<profile>/` (git-ignored). Delete that folder to remove everything.

**Optional settings in `.env`:** `GEMINI_MODEL` (model name), `INGEST_TOKEN` (turns on the Muse connector at `/mcp` and the batch endpoint; use a long random value), `AUTO_RESEARCH=off` (stops the background scheduler), `SECOND_BRAIN_DATA` (where profiles are stored).

**Muse connector (optional).** To let Muse read your taste profile, set `INGEST_TOKEN`, run `serve`, and expose only that port through a tunnel (for example `cloudflared tunnel --url http://127.0.0.1:8765`). Through a tunnel only `/mcp` and `/v1/activities/batch` answer, and both need the token; every page returns 403. Add the tunnel URL + `/mcp` as a custom connector in Muse with the token as the bearer key. Close the tunnel when you are done.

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
| Approach-guide questions | nav: "How is visual place recognition done in practice…". grip: "How is fin ray effect with translucent flexible fingers done in practice…". Each kept goal also gets "What similar approaches … exist" and "Who has already done …" | `goals.question_templates` |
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

## A richer demo: demo-studio (synthetic, offline)

`demo-studio` is a fictional creator with six overlapping interests (short film, ikat weaving, generative art,
temple architecture, street food, lo-fi music): 238 posts and 350 saves and likes over 15 months. Titles and
captions are templated, links are `example.org` placeholders, and no real account or post is used.

```powershell
uv run python fixtures/demo/build_demo_studio.py
uv run second-brain --profile demo-studio serve --port 8770
```

The build discovers the six topics on its own (5,475 repeat links), confirms their goals, and runs the recorded
replay research for ikat, generative art and temple architecture. The other three are left for live research.
Try the chat with **ikat + generative art**: five posts sit where the two meet. The recording plan for the
2-minute video is in [docs/demo-video-script.md](docs/demo-video-script.md).

## Bring your own Muse data (JSON / CSV / JSONL)

Everything is rebuilt from Relate, so you can replace the demo with your own exports:

```bash
uv run second-brain --profile me import my-muse-export.jsonl   # or .json / .csv
uv run second-brain --profile me clusters
uv run second-brain --profile me goals
uv run second-brain --profile me goal keep <goal-id> --priority 70   # or: goal decline <goal-id>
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

## You decide: keep or decline, with a priority

Suggested goals are optional. For each topic you have two choices: **Keep** it as a goal or **Decline** it. Nothing is researched until you keep it. A kept goal becomes an **approach guide** for that specific topic, with three cited research questions:

- **How it's done:** what defines this approach, and the techniques, tools and steps it uses.
- **Who has done it:** creators, projects and works that already did this or something close, and how each differs.
- **Similar approaches:** related ways to get there, compared on results, effort and limitations.

Each goal has a **priority** from 0 to 100, where 50 is neutral. Its questions move by up to ±4 score points, added after the taste head, so a learned model cannot override what you said matters. The rank reason shows `owner_priority:+N`.

```bash
uv run second-brain --profile me goal keep <goal-id or topic> --priority 80
uv run second-brain --profile me goal priority <goal-id> 30
uv run second-brain --profile me goal decline <goal-id>       # also stops a kept goal; or: goal decline --all
# your own goal; it links your existing posts that carry these topics as evidence
uv run second-brain --profile me goal add --topics "astrophotography, telescope" --title "Start astrophotography" --question "Which beginner telescope works with a phone?"
uv run second-brain --profile me goal ask <goal-or-interest> "another question of mine"
uv run second-brain --profile me interests                   # [you] = yours, [found] = discovered
uv run second-brain --profile me archive "<interest label or id>" --reason "outdated"
uv run second-brain --profile me restore "<interest label or id>"
```

The **Topics & goals** tab in `serve` has the same controls. It explains the approach guide. Suggestions have a priority slider with **Keep** and **Decline**. Kept goals have a live priority slider, **Decline** and an **Add question** box. Topics without a goal get **Keep as goal**. Every topic has **Archive topic**. The tab also has an **Add your own goal** form, **Decline all suggestions** and an **Archived topics** list with **Restore**. Goals that were kept under the old Watch/Learn/Do tiers retire their old open questions and get the approach-guide questions instead. Answered questions and your own questions are kept.

**The proof behind each topic.** Click a topic's name in **Topics & goals** to open its evidence graph inline, with no extra tab:

- **What it shows:**
  - The topic sits at the centre.
  - The cues that define it form the inner ring, and the other cues shared by at least 2 of its posts are on that ring too.
  - Every post you liked or saved in it forms the outer ring.
  - A line from a post to a cue means the post has that cue. The green curves are the `REPEATED_CUE_IN` links that formed the topic.
- **Summary:** a line above the graph gives the number of posts, the days and date range, the most shared cues, the number of repeat links and the map group.
- **Inspecting:** click any dot to inspect it.
- **Lists:**
  - Cues with their post counts.
  - Posts with date, like/save, title, link and cues.
  - Nearby topics from the interest map.
- **Removing:**
  - **Remove** takes a post that does not belong out of the topic. Tick several to remove them together.
  - **×** on a cue takes it out of the topic's defining cues. Posts that were in the topic only because of that cue leave with it. The last defining cue can't be removed; archive the topic instead.
  - Each removal is stored as a `TopicStrip`, re-applied after every rebuild (matched by cluster id or cue overlap) and can be undone.

```bash
uv run second-brain --profile me topic "<topic label or id>"              # the proof as text
uv run second-brain --profile me topic "<topic>" --post <content-id>       # or --cue giveaway
uv run second-brain --profile me topic "<topic>" --undo <strip-id>
```

The Muse connector has the same pair: `get_topic_evidence` and `strip_from_topic`. On the real export, the graph for the largest topic (199 core posts, 11,009 repeat links) loads in 0.22 s. It draws the latest 300 posts and the strongest 400 links.

Set `GOAL_SUGGESTIONS=off` in `.env` to stop suggestions entirely. A dismissed suggestion is not offered again. Archiving is recorded as an `ArchivedInterest` with its cues. A rebuild keeps the interest archived, and if clustering later forms a new cluster on the same cues (Jaccard >= 0.5), that cluster is archived too. Archived interests produce no goals and no research. Interests you create are never reshaped or marked stale by clustering. The Muse connector exposes the same controls: `confirm_goal` (keep), `dismiss_suggestion` (decline), `set_goal_priority`, `add_goal`, `ask_question`, `archive_interest`, `restore_interest`, `list_interests` and `get_interest_map`.

**Observed on the same real export (scratch copy):** an owner goal on astrophotography linked 53 existing posts. Archiving the NFT interest (95 posts) held through a 44 s full rebuild. Dismissing the other 79 suggestions left 0 proposed after the rebuild. Restore brought the interest and its goal back.

## Curated for your taste, and auto-research while you're away

**Curated for your taste.** Each topic page finds openly licensed pictures in the style you save most. The search
words are the topic's own tags, weighted by your saves (2) and likes (1). The strongest tag is paired with the next
ones ("ikat pochampally", "ikat weaving"). Only those words leave the computer, after the same checks research uses;
the page shows them before you press the button. Sources need no key: Openverse and Wikimedia Commons. Every picture
keeps its license and credit, and its thumbnail is saved locally (`data/<profile>/inspiration/`). In Relate:
`(InterestCluster)-[:INSPIRED_BY {score, matched}]->(Inspiration)-[:MATCHES]->(Cue)`. Code: `inspire.py`.

**Auto-research.** In chat, give a blend a standing task ("keep finding artwork ideas for a textile exhibition"),
how often (15 min to 12 h) and a daily cap. While the app runs, each run researches the blend's kept tasks that
have no verified answer, refreshes its curated pictures, and answers the task in the chat from a new angle (it
cycles through the blend's strongest tags). Runs never share post text. A failing step is recorded and the others
still run; **Pause** stops it. The schedule lives in Relate as `(ContextSet)-[:AUTO]->(AutoTask)`, so it survives a
restart. Set `AUTO_RESEARCH=off` to disable the scheduler. Code: `autopilot.py`.

## Interest map: k-means over your interests, traversable in Neo4j

`second-brain map --rebuild` groups every current interest with k-means, and the same rebuild runs after each import. Each interest becomes a TF-IDF vector over its specific cues, with spam tags such as `fyp` and `viral` removed. The vector is smoothed with the cues those cues co-occur with across all your activity, so two interests about one subject group together even when their hashtags differ. The method is spherical (cosine) k-means with k-means++ seeding and a fixed seed. k is chosen by the best mean silhouette in 2–24 unless you pass `--k`. The result is plain graph data:

```
(:Profile)-[:HAS_GROUP]->(:InterestGroup {label, top_cues, size, k, silhouette})
(:InterestGroup)-[:GROUPS {similarity}]->(:InterestCluster {kmeans_group, embedding})
(:InterestCluster)-[:SIMILAR_TO {score, shared}]->(:InterestCluster)      # top-3 neighbours, score >= 0.15
```

You can traverse it from a group to an interest, then to an activity and its content. You can also walk from interest to interest through `SIMILAR_TO`, find bridges between groups and find shortest paths. `neo4j/interest_map.cypher` has those queries for Neo4j or AuraDB after `push-neo4j`. It also has an optional `gds.kmeans` / `gds.knn` block that runs on the stored 64-d `embedding` where the GDS plugin is installed. The local server (Neo4j 2026.10 Enterprise) has no GDS, and AuraDB Free has none either. That is why k-means runs in the app and is written as data, so traversal works on any Neo4j. The interest map at the top of the **Activity → cluster graph** tab draws the groups. Click an interest to see its nearest interests and walk from one to the next. Kept goals are outlined.

**Observed on the real export:** 147 interests formed 23 groups (silhouette 0.054) with 114 `SIMILAR_TO` links, and a rebuild took 12 s. Examples: cricket (msdhoni, ipl2025, rcb), Telugu cinema (ntr, alluarjun, balayya), coding with Claude (claudecode, llm, github), AI tools (chatgpt, midjourney), and engineering at NYU (stem, nyutandonmade). The push to local Neo4j sent 87,707 rows in 248 s. A two-hop `SIMILAR_TO` walk from cosmos + astronomy reached physics memes, facts and philosophy. Silhouette is low because hashtag data is sparse and noisy. Groups are a map to explore, not hard categories.

## Results: a guide for each kept topic

The **Results** tab lists every topic you kept, with how many of its kept tasks are answered. Open one (`#/results/<id>`) to see its guide:

- **Staircase.** A Hairline isometric line figure (the kernel is served unchanged from `static/hairline-kernel.js`). Each block is one step of the guide, climbing from the first thing to do (front) to the last (back). Dotted blocks are kept tasks still waiting for research. Point at a block to lift it, and click to pin it. Its detail and the quote it rests on appear beside it.
- **The guide.** Ordered steps, who has done it, and similar approaches. Gemini writes it from the verified findings only, with no new search. Every item must cite a stored finding by id, and an item that cites none is dropped. Without a key, the findings are arranged directly.
- **Findings by task, sources, and how each answer was found.** Every finding quotes its source, and the research runs are listed with their models.
- **Research waiting tasks.** This button shows the exact questions that will be sent, then researches them one by one in the background and rebuilds the guide. The page updates as each answer lands, about two minutes each.

- **Conversation** (the default view): the topic's research told as a chat. For each kept task, the thread shows:
  - what the agent searched for and which sources it found;
  - for each source, the passages it read and what it took from them, with the quote, its label (Observed, Derived or Inferred), whether the quote was verified, and its limits;
  - what it dropped, and why.

  Each research run saves the passages it read (`ReadPassage`), its rejected readings, and the sources it found, so this stays reviewable later. Mark a source **Off-topic** to leave it out of the guide and never read it again for this topic.
- **Ask** answers from that topic's saved findings and passages only, with each cited passage expandable. When the sources don't cover a question, the answer says so and offers to add a research task.
- **Set as direction** saves your steer for the topic (`TopicDirection`). The next searches include it, and the guide follows it. Directions show as chips you can drop, and the thread keeps their history.

This replaces the old Research trace and Cited brief & A/B tabs.

### Chat: blend your interests

Each topic card in **Topics & goals** has a small node picture of its top tags and posts, and an **Open in chat →** link.

The **Chat** tab works on a **blend**. You put any interests into the tray: a tag found by name ("ikat", "spirituality"), a tag picked from a topic, or a whole topic. Saved blends can be ticked together to combine them. Then you give the blend a task, for example "an idea for a short film" or "an artwork concept".

**How the answer is built** (`chat.retrieve_blend`, `chat.ask`):

- For each ingredient, the agent takes your best-matching posts, up to 4 each.
- It adds the posts that carry two or more ingredients. That is where your interests already meet.
- These posts are aliased R1… (12 at most).
- The answer comes in parts: what each ingredient brings, which R posts it rests on, where they meet, and the result for the task.
- A one-ingredient chat answers in plain prose with the same post refs.
- Findings and passages from the topics' research are cited as C… and P….

**The two views:**

- **Visual** is a mind map of the blend, drawn like a topic's network graph and built on your computer from your own activity (`chat.mind_map`, `GET /api/chat/{lens}/map`; nothing is sent):
  - the blend sits in the centre, and each interest is a branch (for "Everything", your six largest topics);
  - around each branch: the tags that recur with it (blue), your saved (orange) and liked (grey) posts, and the verified research findings of its topics (green), each finding shown once;
  - posts in more than one interest sit on a small ring of their own near the centre (purple), between their branches: that is where your interests already meet;
  - after an answer, the posts it rests on are ringed in red, each branch shows what it brought, and the result is shown under the map;
  - clicking a node opens its details (post caption and link, finding and source, dates and counts) and an "Ask about it" shortcut.
- **Thread** is the conversation.

**Directions by chat.** A steer such as "focus on…" or "avoid…" is saved as a direction for that blend, and later answers follow it.

**What leaves your computer.** By default, only tag names, public research, your directions and your message are sent. Turning on **Let the agent read my posts for this blend** changes the button to **Preview what will be sent**, which works like this:

1. The preview lists each post under its interest, plus the exact text that would go out. Handles and ids are masked. A post whose text holds another post's private text is left out, and the preview says why.
2. Only **Send with these posts** sends it.
3. The server recomputes the preview and refuses the send (409) if the message changed after the preview.
4. The egress tripwire exempts only those posts' own text, for that one request. Every other private marker still blocks.
5. The audit log records how many posts were shared.

**Your own key.** Your own Gemini key can be pasted in the tray. It stays in the browser and is used per request only.

**When Gemini is busy.** Chat gives up quickly (`CHAT_RETRIES = 2` per model) and says Gemini is busy, instead of retrying for minutes like research does.
