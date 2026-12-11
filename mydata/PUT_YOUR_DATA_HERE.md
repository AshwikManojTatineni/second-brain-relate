# Put your data here

Drop your files in this folder, then run one command from the repository folder:

```
uv run second-brain start
```

It imports everything here, builds your taste graph and opens the app at http://127.0.0.1:8765.
Run it again whenever you add files: rows already imported are skipped.

Everything in this folder except this note is ignored by git, so your data is never committed.
Your graph is written to `data/me/` (also ignored). Delete that folder to start over.

## What you can drop here

| What | How to get it |
|---|---|
| **Instagram export, as the .zip or the unzipped folder** | Instagram → Accounts Center → Your information and permissions → Download your information. Choose HTML or JSON and include *Saved* and *Likes*. Only the saved-posts, liked-posts and collections files are read; messages and account data are never opened. |
| **CSV** (`.csv`) | One row per post you saved or liked. Comma, semicolon or tab separated. |
| **JSON** (`.json`) | A list of rows, or an object holding one (`{"saves": [...]}`). |
| **JSON Lines** (`.jsonl`) | One row per line. |

Subfolders are fine. Zips are unpacked into `data/me/unpacked/`, not here.

## Columns it understands (any you have; names are not case-sensitive)

| Meaning | Column names it accepts |
|---|---|
| Link to the post | `url`, `link`, `permalink`, `href`, `post_url` |
| Title | `title`, `name`, `headline` |
| Caption or notes | `caption`, `description`, `text`, `notes` |
| Tags | `tags`, `hashtags`, `topics`, `keywords`, `categories` (split on `|`, `;` or `,`; `#` is optional) |
| When | `date`, `timestamp`, `saved_at`, `created_at` (ISO dates, `2026-03-01`, `01/03/2026`, Unix time) |
| Saved or liked | `action`, `type` (`save`, `like`, `share`; default is `save`) |
| Your collection | `collection`, `folder`, `board` |

The smallest useful file:

```csv
url,title,tags,date
https://www.instagram.com/p/abc123/,Pochampally ikat sari,ikat|handloom|weaving,2026-03-01
https://www.instagram.com/p/def456/,Generative weave in p5.js,generative art|p5js|ikat,2026-03-04
```

No tags? Hashtags in the caption or title are used. A row with no tags at all waits in the review queue
instead of shaping your interests. Interests need a few posts sharing tags over more than one day.

To try it first, copy `fixtures/samples/simple-saves.csv` in here.

Use another profile name or folder with `uv run second-brain --profile alex start --folder D:\exports\alex`.
