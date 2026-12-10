# Blend: combine your interests and run a task through them

Date: 2026-12-10 · Status: draft for approval

## Why

The app splits the owner's activity into 147 automatic topics. 91 of those topics hold 3 posts or fewer, so their names look random. Ikat, for example, sits in a topic named after Andhra Pradesh and election tags. The app also turns every topic into a list of research tasks.

The owner wants to see their own thinking working together instead. They want to:

- take two or more interests (two design styles, Ikat and NFT art, spirituality and their movie);
- treat them as one blend;
- give an agent a task;
- get an answer built from their own references for each part.

The graph nodes stay as the visual way to find and pick interests. The project is due for submission soon, so it has to be simple and demo well.

## Goals

1. **Topics & goals gets a visual preview.** Every topic card shows a small node thumbnail: its top tags and a few posts.
2. **Chat opens on the selected topic.** From a topic card, "Open in chat" opens Chat with that topic as its context. Chat has two views of the same conversation:
   - **Visual:** a node graph of what was retrieved, showing ingredients, your posts and sources, and which ones the answer used.
   - **Thread:** the existing chat-style conversation.
3. **Blend.** Any tag node in any graph, plus a name search, can be dropped into a **Blend tray** of two or more ingredients. Then the owner:
   - types a task;
   - gets an answer in four parts: what ingredient A brings, what B brings (and so on), where they meet, and the result for the task;
   - sees, on each part, which of their own posts it leaned on.

   Blends can be saved and reused, using the existing saved lenses.
4. **Reference switch with preview.** Per blend there is a switch: "let the agent read these N posts".
   - **Off (the default):** only tag names, public research, directions and the task are sent. This is today's rule.
   - **On:** a preview shows exactly which post titles and captions will be sent before anything goes. The owner confirms once per send.

   The preview is also a node view: ingredient → its posts → "sent".

## Non-goals

- No new research tasks are created by a blend. Research stays on the topic's "Research and sources" page.
- No image generation and no mood board.
- No reclustering or merging of topics.

## Anti-goals

The work is a failure, even if it technically works, if:

- a post's caption is sent without the switch being on and the owner having seen the preview;
- the answer blurs the ingredients together so the owner can't tell which of their references shaped which part;
- picking ingredients needs more than search or click plus one button.

## Constraints

- Build on what exists:
  - `chat.py`: `resolve`, `retrieve`, `ask`, lenses and `TopicDirection`;
  - the `topic_graph` API and its SVG drawing;
  - the egress tripwire and audit.
- **The tripwire stays on for all sends except the one the owner approved.** When the switch is on, the approved captions are exempted only for that one request, by passing the exact approved strings as allowed. Every other private marker (other posts, handles, ids) still blocks. The audit log records that captions were sent with consent, and how many.
- Gemini, with the existing fallback chain. The owner's own key header keeps working.
- A single-file frontend (`static/index.html`), with no build step.

## Approaches considered

- **A. Blend tray on the graph (picked).** Ingredients are tags picked from graphs or search. Retrieval runs per ingredient and the answer is structured per ingredient. This reuses the chat retrieval, fits the deadline, and keeps the graph as the picker.
- **B. Merge topics into a new topic.** Simpler, but it keeps the topic-and-research-tasks model the owner finds repetitive.
- **C. Generated mood board image.** Flashy, but it needs an image model and the owner's images to leave the machine, and it risks the deadline.

## Decided by the owner

- Approach A.
- The reference switch, with a preview, shown as nodes.
- Topic cards get a visual preview.
- Chat opens from a topic with a Visual/Thread toggle.

## Design (the builder's calls are marked)

**Ingredients.** An ingredient is a tag (Cue), or a whole topic. A blend is a list of ingredients and maps onto the existing lens model: `ContextSet` with `cues` and `clusters`.

**Retrieval** (builder's call: extend `chat.retrieve`). Retrieval runs per ingredient:

- the top posts carrying that tag, or in that topic, matched to the task;
- the posts that carry two or more ingredients ("where they meet");
- the public research of the ingredients' topics.

**Answer format** (builder's call). Gemini structured output: `parts[]`, each with `{ingredient, brings, refs[]}`, plus `meet`, `result` and `cites`. The `refs` are local post aliases (R1…), which resolve to posts on screen even when captions were not sent. When captions were not sent, the model is shown "R1: tags only" for each post.

**Visual view** (builder's call: an SVG force-free layered layout, matching the existing topic graph).

- Columns: ingredients → posts → answer parts.
- Lines are drawn for the refs the answer used; posts in two or more ingredients sit in the middle.
- Clicking a post opens its permalink. Clicking a tag adds it to the tray.

**Topic preview.** A ~160×90 SVG per topic card, drawn from the `topic_graph` data (top 5 tags, up to 8 posts). Previews are lazy-loaded as cards scroll into view.

**Endpoints** (builder's call):

- `POST /api/chat/{lens}/preview` returns exactly what would be sent;
- `POST /api/chat/{lens}` gains `share_refs: true` plus the preview's hash, so the server only sends what was previewed.

## Settled after the builder check (builder's calls, for the owner to check)

1. **What the caption exemption covers.** It covers only the approved posts' own title, caption and permalink. The preview is built on the server, and the hash is taken over the cleaned text.
   - Inside the preview text, handles and id-like strings are masked: `@name` becomes `@…`.
   - A post whose text contains another post's private text is left out of the preview, with a line saying so.
   - What the preview shows is exactly what is sent. Every other marker still blocks.
2. **One conversation path, not a separate mode.** Every lens answers with post refs (R1…), so a one-topic chat also gets the Visual view and the switch.
   - A lens with two or more ingredients answers in the parts / meet / result shape.
   - A lens with one ingredient answers in plain prose plus refs.
   - Both kinds of answer are stored as `ChatTurn`s in the same thread, so Visual and Thread show the same conversation.
3. **Which N posts the switch means.** N is the top posts retrieved for the current task: up to 4 per ingredient plus the posts where the ingredients meet, at most 12.
   - "Preview" recomputes them for the text as it is now. Editing the text after previewing asks for a new preview.
   - The switch's on/off state is saved with the lens. The confirmation is per send.
4. **Demo profiles.** The preview and confirmation show there too. The demo is where a judge sees the consent flow.

## Left to the builder

Styling, how many posts are shown per ingredient, empty states, test structure, and README wording.
