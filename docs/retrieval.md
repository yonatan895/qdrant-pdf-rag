# Retrieval and ranking reference

Owner: this file. Design overview: `docs/architecture.md` §4.3. Eval gates:
`docs/eval.md`. Payload schema: `docs/ingest.md` §8.

> One fact, one owner — this file owns retrieval internals. Code is named by
> module and function, never by line number.

<a id="query-data-flow"></a>
## 1. Query data-flow

`async_search()` in `retrieve/query.py` is the single implementation; the
sync `search()` is a thin `asyncio.run` wrapper for sync callers (evals,
tooling, scripts — audited: no async-context caller) that fails closed
inside a running loop. Wrapper tests pin identical outputs on identical
fakes.
The async core never runs sync I/O on the event loop — the dense-query,
sparse, and cross-encoder legs go through `asyncio.to_thread`. The core
awaits only an async reader (`ports.AsyncQdrantReader`); the sync
wrapper hands its client in through `ports.AsyncReaderAdapter`, the one
sync-to-async boundary for tooling and tests.

Stage order:

1. `parse_query` extracts identifiers; `build_filter` turns them (plus
   product/version) into a Qdrant filter, or `None` when empty.
2. `_resolve_active_reranker` decides whether the rerank leg runs (§6).
3. `_split_paths_for` decomposes into 1–2 retrieval paths (§3b). Single
   path short-circuits: flags-off is byte-identical legacy.
4. `_effective_query` applies acronym expansion, if enabled (§7), per leg.
   Identifiers, the filter, and the returned `query_kind` always stay on the
   operator's original query. `sparse_query_text` adds the Hebrew prefix
   variants to the BM25 leg's text only, if enabled (§7b), and
   `name_phrase_filter` builds the dotted-name phrase filter of the original
   query, if enabled (§7c).
5. `embedder.dense_query` and `embedder.sparse_query` embed all legs
   concurrently (one batched call per encoder, preserving exact leg order and
   upfront `embed_max_input_chars` refusal).
6. `_build_prefetch_requests` issues one dense + one BM25 prefetch per leg
   in one batched `query_batch_points` call (taking `filter=flt` on each
   `QueryRequest`; the reader protocol and the pinned client always provide
   it); split legs prefetch concurrently while keeping exact leg order. Every
   leg shares the ORIGINAL filter: splitting changes ranking text only, never
   the constraint allowlist.
7. `rrf_fuse` merges the legs per path (§4); paths merge when split —
   comparative peers by distinct document per side (`interleave_split_hits`:
   the sides take turns placing their next document not yet
   shown, each by its best chunk, then the remaining chunks follow in
   best-evidence `max_split_hits` order — each doc's maximum `1/(k+rank+1)`
   across paths, so shared-context noise ranking mid in both legs cannot
   outscore an entity-focused rank-1 the way an RRF sum lets it; ties keep
   leg order), diagnostic by rank sum 2:1 symptom-first
   (`merge_split_hits`); `rerank_candidates` optionally rescores the merged pool
   against the original question (§6); `diversify_hits` enforces coverage
   caps (§8). The split lands on the trace as `rag.split_paths` (1–2) and
   `rag.split_mode` (`single`/`comparative`/`diagnostic`), both bounded.

Output is `(hits, query_kind, timings)` where `query_kind` is `identifier`
or `nl`, and timings carry `embed_ms`/`qdrant_ms` plus `rerank_ms` only when
the rerank leg ran. Nothing in retrieval catches: embed, Qdrant, and rerank
faults propagate, and the agent maps any retrieval fault to the same
`502 upstream_error` on both endpoints.

Each `SearchHit` carries `chunk_id` (the Qdrant point id), `score` (the RRF
value, or the rerank order key after rescoring), `cite` (built by
`format_citation` as `"{doc_id} {title}, {heading}, p. {page}"`, skipping
empties), `heading`, `text`, `doc_id`, `title`, `page_label`, `chunk_type`
(defaulting to `"narrative"` when the payload lacks it), `message_ids`,
optional `product`/`version`, optional `rerank_score`, optional `units`, and
the physical PDF span `page_start`/`page_end` (0-based, inclusive).
The `{page}` part is the printed `page_label` when ingest stored one;
otherwise it is the physical span `PDF n` or `PDF n–m` (1-based), so every
citation carries a location an engineer can open in the retained PDF. This
is a PDF page number, not a printed folio. Points without a stored
`page_start` keep the page-less form; points without `page_end` read as
single-page. Both forms keep the `, p. <page>` tail that
`cites.is_citation_shaped` validates (doc-number or supplied filename-stem
doc id).

Stored `title`, `heading_path` and `page_label` are untrusted PDF metadata
(`/Title`, outline, `/PageLabels`), so serving sanitizes them in `_to_hit`
and again inside `format_citation` (stored corpora are covered without
re-ingest). Each field is made single-line display text:
control characters, newlines and line/paragraph separators become spaces,
format characters (bidi overrides, zero-width) are dropped, whitespace
collapses, and the field is bounded (`title` 200, `heading` 400, label 32
characters; an ellipsis marks a cut). The `SearchHit` fields carry that
text. A label that is over its bound or carries a comma, a `p.` page
designation or a doc number is not a plain location: it is served as `""`
and the cite names the physical `PDF n` page instead. Inside the cite only,
the title and heading also lose any `p.`/`pp.` page designation and any
IBM doc number other than the hit's own `doc_id` (or its base without the
edition suffix). The cite is therefore one line with exactly one doc number
and at most one page designation, and the format stays
`"{doc_id} {title}, {heading}, p. {page}"`. `doc_id` itself is identity and
is not rewritten.

The answer path's stages after retrieval (candidate selection, neighbour expansion and
[read whole](agent.md#read-whole)) change neither the ranking nor `/v1/search`: they choose
among, or add stored chunks beside, the hits this section returns. Read whole adds no point
and no index; it reads the chunks of a text document or library member a hit is from,
filtered on the indexed `source_rev`.

<a id="prefetch-filters"></a>
## 2. Prefetch and filters

Filters go in prefetch, never after ANN. Both legs carry the same filter
object and the same 12-field payload projection (`doc_id, title,
heading_path, page_label, chunk_type, product, version, message_ids, text,
units, page_start, page_end`),
so lexical and semantic candidates are scoped identically before any fusion.

- Prefetch depth is 40 per leg, rising to the rerank-candidate count
  (default 50) when the rerank leg is active.
- `build_filter` ANDs its clauses: exact `product`, exact `version`, and
  `MatchAny` within each identifier field (`doc_id`, `message_ids`,
  `members`, `system_codes`). Empty input yields no filter rather than a
  match-nothing. Ingest reads `message_ids` and `members` from a chunk's
  text and from its own outline leaf (in a text document without one, its
  file name) when that names exactly one identifier ([ingest §4](ingest.md#4-chunking-chunkpy)), so a member
  library's chunk passes the filter on its own name although its text does not
  repeat it, also when a manual chunk that names the member keeps the filter
  non-empty; a range heading (`ID - ID`) marks none of its chunks.
- Doc-number filters are edition-aware: a full edition
  (`SC23-6858-01`) filters exactly; a suffix-less stem (`SC23-6858`), a
  wildcard (`-xx`), or a partial edition (`-0`, narrowed to `-00..-09`)
  expands to the form number's edition family (`stem` + `-00..-99`) so the
  keyword filter hits edition-suffixed `doc_id`s instead of forcing the
  empty-filtered retry. Over-long compound tails (`SA22-7592-05-03`) stay
  dropped — they map to no `doc_id`. `DOCNO_RE` is untouched, so
  `rules_version` and ingest are unaffected.
 - Empty-filtered recovery: when a filter was applied and both prefetch legs
  return zero points (multi-identifier AND with no co-carrying chunk, or a
  filter with no match in this corpus), the retrieval path retries once
  at the same prefetch depth with doc/member predicates relaxed. Caller
  product/version scope remains exact. For each requested message/system-code
  field, the fallback admits missing/null/empty metadata or any matching code;
  chunks annotated solely with different codes are excluded in both prefetch
  legs before fusion. This preserves generic unannotated context without
  admitting a known wrong-code sibling after an empty exact lookup. Matching
  chunks may carry additional codes; metadata is not proof of answer relevance.
  Non-empty
  filtered results never pay the second call. The retry lands on the trace
  as boolean `rag.filter_fallback` (bounded, never free text).
- Every dense request (first attempt, empty-filtered retry, each split leg,
  pool capture) carries `SearchParams` from `_dense_search_params`:
  `dense_hnsw_ef` 128 (equals the server's effective default, the
  collection's `ef_construct`), `dense_quant_rescore` true and
  `dense_quant_oversampling` 2.0, for either dense quantization a generation was
  built with ([dense quantization](deploy.md#dense-quantization)). The INT8 collection's server default does
  not rescore; rescoring against the stored full-precision vectors with
  2.0 oversampling raised dense overlap with exact search at 8 from 0.984 to
  1.000 and at 40 from 0.983 to 0.9997 (stored-vector queries, 2026-10-22,
  [record](records/2026-10-22-search-params.md)). A `None` setting omits that
  field (server default); `None` is a code default, not an env value
  (`DENSE_*=none` is refused), so restoring the server default is a
  default change. The BM25 leg never carries params. Changing a value
  needs a new measurement against exact search, not a reasoning argument.
- The legs are named `dense` and `bm25`, dense first. Each leg passes
  `requests=[QueryRequest(filter=flt, ...)]` into one `query_batch_points`
  call (builders in `_build_prefetch_requests`).

<a id="identifiers-query-kind"></a>
## 3. Identifiers and query kind

`parse_query` unions matches from the raw query and its uppercased copy for
doc numbers and message ids — operators type lowercase, payloads are
canonical-uppercase, and uppercasing only adds word-char matches, so
pure-uppercase queries behave exactly as before. Form numbers without a
pinned edition expand to their edition family (§2). Members
differ by side: ingest extraction (`MEMBER_RE`) stays case-sensitive, so
payloads hold the canonical `IEASYSxx` / `EYUPLX01` forms. Query-side
extraction is case-insensitive (`MEMBER_QUERY_RE`) and folds each
match to that payload-canonical case (uppercase, with a lowercase `xx`
suffix), so `ieasysxx` and `IEASYSXX` both filter on `IEASYSxx` (see §10).

`query_kind` is `identifier` when any of the four lists is non-empty (a
lone member or completion code flips it too), else `nl`. The kind drives RRF
weights and the rerank bypass — but never the filter shape.

<a id="derived-retrieval-query"></a>
## 3c. Retrieval query derived from a long message

`/v1/search` searches the query it is given and refuses one over
`query_max_chars`. The answer and chat paths accept long pasted input, so
there the retrieval query is derived from the user's message by
`agent/user_message.derive_retrieval_query`. It is deterministic and calls no
model.

- **Within `query_max_chars`**: the message is the retrieval query,
  unchanged. Every stage in this file sees what it saw before, and the
  embed-input bound still refuses a message whose dense text exceeds it.
- **Over `query_max_chars`**, the query is built from two parts:
  1. *Prose lines*: lines with at least 3 whitespace-separated tokens, at
     least 70% of them plain words (letters, with inner apostrophes or
     hyphens, edge punctuation ignored), and not mostly capitals (more
     lowercase than uppercase letters; scripts without case pass), each
     with whitespace collapsed. When they exceed the room, whole lines are
     chosen by priority and then position: lines that contain `?`, then the
     first and the last prose line, then the rest from the top until one
     does not fit. Pasted log lines that read as prose therefore cannot push
     the user's question out. The chosen lines keep their original order; a
     first choice longer than the room is cut at a word.
  2. *Identifiers* the prose does not already carry, taken from the rest of
     the message with the shared patterns: message ids, then system codes
     (written back as `abend 0C4`, `U4038`, `wait state 064` so `parse_query`
     reads them), then members (the case-sensitive ingest pattern), then
     document numbers; first occurrence first, at most 12 in total. Lines
     where half or more of the tokens are hex words of 4+ characters are
     skipped: dump words are identifier-shaped by accident.
  A message with neither falls back to its own head, whitespace collapsed,
  cut at a word boundary.
- The result never exceeds `query_max_chars`, or `embed_max_input_chars`
  minus the dense query prefix when that is lower, also after acronym
  expansion (§7) when that is enabled, so the embed-input bound holds for the dense text
  and the paste never reaches BM25 whole.
- The derived query then takes the ordinary path: `parse_query`, filters,
  query kind, splitting and rerank dispatch behave as for a typed query with
  the same text. Console output written in capitals contributes identifiers,
  not prose; that is intended (the message entry is found by its id).
- **Exact identifier lookups** (answer and chat only; off by default,
  `identifier_lookups_enabled`; bounds, the appended hits and the fixed line:
  [agent long messages](agent.md#long-messages)). The derived query carries at most 12
  identifiers and its filter ANDs across families (§2), so a log with more identifiers is
  answered from entries for some of them. With the switch on, every distinct identifier of
  a message over `query_max_chars` whose derived query leaves one out gets one lookup,
  in paste order: `user_message.pasted_identifiers` reads the message with the same
  patterns and the same hex-line skip, by line, and within a line message ids, completion
  codes (canonical), members, then document numbers, each by position. One lookup
  (`retrieve.query.identifier_lookup`) filters with `build_filter` of that one
  identifier in its one family (a document number with its edition family, as above) and
  the request's product and version, with no relaxed retry, so an empty result means no
  chunk in that scope carries it as written (an entry stored under its family form, such
  as `IEASYSxx` for `IEASYS00`, is not matched; the line therefore states only what the
  answer's excerpts begin with). It is ranked by the BM25 leg of the identifier as
  written, a chunk with a line headed by it first (§4's entry-headed rule), at most 8;
  when that leg returns nothing (a chunk spelling `S0C4` for `0C4` is out of its reach),
  one filtered read with no vector decides. No dense leg, split, fusion, rerank or model
  call: lookups fire on identifiers present in the message, never on a score. The derived
  query and the ordinary retrieval are unchanged.

<a id="multi-path"></a>
## 3b. Multi-path splitting

`split_query` (`retrieve/split.py`) decomposes comparative and
diagnostic queries into at most two retrieval paths — deterministic regexes,
no LLM. **Measured verdict (frozen holdout 2026-09-12,
`real_manuals` vllm, rerank off, same-day 2×2, pre-registered adoption
rule):** comparative ships **default-ON** — comparative r@1 0.286→0.429,
class MRR 0.429→0.536, overall r@1 0.603→0.619, overall MRR 0.700→0.712,
r@5 unchanged, identifier classes unchanged, `must_not` 0 (per-query:
CMP-08 r@1 0→1; CMP-03 MRR 0.333→0.25 with nDCG 0.387→0.544; CMP-09 MRR
0.333→0.5). Diagnostic stays **default-OFF** — class r@1 flat 0.571, class
MRR 0.655→0.643, overall r@5 0.873→0.857, overall MRR 0.700→0.697
(DIA-03 r@5 1→0; DIA-24 MRR 0.143→0).

- Comparative (`versus`/`vs`/`difference(s) between` + paired `and`/
  `between`-`and`/narrow `X and/or Y`): blocked only by exact anchors
  (doc numbers / message ids) — the exact-code path stays exact. A lone
  member mention (IEASYSxx) is shared filter context, not the anchor:
  member-only comparatives split, every leg keeping the original filter.
  Slash pairs
  (`A/B`) deliberately never split (ambiguous joint-"both" vs "versus").
  Sub-queries are built by removal (original minus marker minus the other
  entity), so shared context is verbatim; when the sides mirror each other
  (`z/OS RACF dataset profiles` vs `z/OS ACF2 dataset profiles`, `SMF type 30`
  vs `SMF type 70 records`) each span is widened to that side's whole phrase, so
  each leg holds exactly one compared entity with its qualifiers and the shared
  context; first marker only, cap 2 paths.
  Paths merge by distinct document per side (`interleave_split_hits`).
  Merging chunks by best evidence alone placed a side's
  second-best manual near rank 2r, behind extra chunks of manuals already
  shown, and the caps (§8) then filled the 8 slots without it. Top-1 is
  unchanged by construction (both orders start with the first side's
  rank-1 chunk). **Offline replay verdict (2026-10-19, dev only, pools
  captured on `colab_manuals_qwen3_8b_4096_c47352b2`, rerank off, replay
  reproducing the live eval row for row):** dev r@5 0.912→0.921, MRR
  0.763→0.766, r@1 unchanged; comparative class r@5 0.833→0.917, MRR
  0.514→0.542 (CMP-06 r@5 0→1; CMP-10/11/17 rank 4→3); no row worse;
  section probes unchanged. The frozen holdout's comparative rows were not
  used; their one live measurement runs at the site.
- Diagnostic (identifier query + failure/recovery signal words, excluding
  pure `what does X mean` factoids): symptom leg (original text, identifier
  weights) + cause leg (identifiers stripped, NL weights), merged 2:1
  symptom-first. Every leg shares the original filter.
- Trap queries never split. `query_kind`, filters, and rerank scoring stay
  on the original question; per-leg weights follow per-leg text.
- Hebrew comparison words (default off, `QUERY_HEBREW_MARKERS_ENABLED`,
  `query_hebrew_markers_enabled`): a question holding a Hebrew letter and no
  English marker is read for the same rules in Hebrew, in the same order:
  `לעומת` (versus); `מול` only between two entity-shaped words (it also means
  "against": `בדיקה מול DB2` stays single); `הבדל(ים) בין` with its paired
  "and"; `בין` with a compare word (`השוואה`, `להשוות`, `תשווה`, ...) and its
  paired "and"; then, with a compare word, the narrow `X ו-Y` and `X או Y` forms
  between entity-shaped words. The paired "and" is a word of its own (`לבין`,
  `ובין`, `וגם`, `ו`) or `ל` / `ו` attached to the second side through a
  hyphen or maqaf (`ל-ECSA`) or glued to an entity-shaped word (`לECSA`). The
  attached `ל` / `ו` counts only right after the first side (its first word and
  the entity-shaped words that follow it: `בין גרסה 2.4 ל-2.5`); a later one
  belongs to a phrase of its own (`בין ה-CSA שהוקצה ל-JOB1 לבין ...` pairs at
  `לבין`), while `לבין` and `ובין` pair wherever they stand. `בין X ל-Y` with a
  compare word splits although the English `compare between X and Y` stays
  single (the English `between ... and` branch never fires): a decided
  difference, kept because the Hebrew question names two sides to compare. A letter glued to a Hebrew word (`לגיבוי`) is not
  read, because `ל` and `ו` also begin ordinary words (`לוג`): that form stays
  single-path. Every marker word is read with the `QUERY_HEBREW_PREFIXES` list
  attached (`retrieve/hebrew.py` `attached_pattern`, the one definition of an
  attached prefix; the comparison words themselves are defined once there too and
  shared with the complexity class), invisible marks beside a marker (right-to-left marks) join
  the marker, and Hebrew comparison glue is dropped at a leg's edges. The legs
  are built by the same removal as the English ones, and exact anchors block the
  split as they do in English. The diagnostic dual path keeps its English
  signal words only (it is default off and measured negative). With the key
  off no Hebrew word is read: `split_query` takes the English-only path and a
  request is the same as before the key existed.

<a id="rrf-fusion"></a>
## 4. RRF fusion

Fusion is local, not server-side: Qdrant's RRF exposes no per-leg weights,
and this pipeline needs them. Each leg contributes `weight / (k + rank + 1)`
with 0-based ranks. The default is `k=60`; with a small `k` such as 2,
rank 0 is worth `1/3` and rank 1 `1/4`, so one leg's top hit dominates.

- Identifier queries fuse with weights `(dense 1.0, sparse 3.0)`; NL
  queries use `(1.0, 1.0)`. The 3× sparse boost is what decides exact-code
  recall; with `k=60` a document both legs rank well outranks one leg's
  lone rank-1 hit. Both are
  `Settings`-overridable (`rrf_weight_*`, `rrf_k`); without settings the
  module constants apply.
  First sweep on the current-rules production-profile corpus
  (2026-10-19, offline replay of dev pools; `eval.md` record): `rrf_k` 60
  with these weights beats `k=2` on dev and the section probes, and a
  lower identifier sparse weight costs exact-code r@5. Adopted after
  a live dev confirmation (2026-10-21, same session, `eval.md` record): dev
  r@1 0.658→0.702, r@5 0.930→0.956, `message_id` r@1 0.786→0.857 with r@5
  held at 1.0, section r@5 0.353→0.471, `must_not` 0; the weights are
  unchanged. The frozen holdout was not used (it is exposed).
- Per-type sparse boost (default 1.0 = off): the BM25
  contribution of a `syntax`/`table` chunk multiplies by
  `Settings.rrf_sparse_boost_syntax` / `rrf_sparse_boost_table` (read off
  the point payload's `chunk_type`, already indexed; unknown/missing types
   score 1.0). Dense-leg contributions are never boosted. `_type_boosts` is
   the single dispatch the retrieval path uses (`None` when off, so fusion
   stays byte-identical legacy); an active boost lands on the trace as
   `rag.rrf_type_boosts` (bounded `type=factor` pairs, never free text).
   Measured verdict (real-corpus record-replay, 18 operator queries over
   `real_manuals`: 9 tune / 9 held-back, factors 1.5/2.0/3.0 per type):
   stays default-off — tune saturated at rank 1 (no headroom), validation
   recall@1 never moved, a syntax boost demoted one sibling-edition query
   (rank 3→5 at ×3.0: type-only multipliers amplify same-type competitors,
   they cannot break same-type ties), table boosts were byte-identical
   everywhere. Reopen
   gate: fresh pools with per-query attribution showing type-confusion
   losses the boost repairs.
- Entry-headed ranking (ranking only: no setting, no payload
  field, no ingest or rules change). A message id that ends a range in a
  chapter title is repeated in the running header of every page of the
  chapter, so those chunks carry it in `message_ids` and all match the exact-id
  filter; one of them is the entry. `rrf_fuse` therefore takes the query's
  `message_ids` and, before the limit cut, ranks candidates having a text line
  that begins with a requested id (`entry_headed`, the packer's
  start-of-line rule) above candidates that only mention it, keeping RRF
  order inside each group. A range title such as "Chapter 6 (X - Y)" begins
  with other text, so it never counts. No candidate headed by the id leaves
  the order unchanged; queries without a message id are untouched. Split
  legs use their own ranking text's ids. The entry must be in the prefetch
  pool (40 per leg): this ranks within the pool, it does not widen it.
  Replay records hold no chunk text, so `replay_sweep` does not apply it.
- A document's *leading* title section does not win an exact cross-document
  tie (ranking only: no setting, no payload field, no ingest or
  rules change). The outline rules put every page before a document's first
  kept bookmark under the document title, and that section starts at
  the document's first page unless the pages before it are skipped by name.
  The predicate is therefore `page_start == 0` **and** stored `heading_path`
  equal to the stored `title`; a missing or non-integer page never counts
  (legacy points keep their order), and a leading section that begins after
  skipped front matter is conservatively not demoted. The page gate is
  load-bearing: `fallback_sections` gives a
  no-outline document's *body* windows the same `heading_path == title`
  path, and those windows start past page 0 (2452 of the 2891 stored
  title-headed chunks; 21 of 452 documents are entirely title-headed), so
  the heading alone is not evidence of front matter. When the two legs each
  rank a different chunk first, their RRF sums tie exactly (one
  `weight/(k+1)` each) and insertion order — dense leg first — decided the
  order, so that leading section could take rank 1 from the body chunk that
  answers a content question. On such an exact tie the leading title section
  is placed after the section chunks of *other* documents. A tie inside one
  document keeps RRF order, and a strictly higher-scoring leading section is
  never demoted, so a title/cover query that wins on either leg or ties its
  own document keeps rank 1. A cross-document tie for a title query still
  resolves to the section chunk: without query-intent detection that case
  returns the title section at rank 2, not rank 1 — it stays in the result
  set, it does not keep its champion. The entry-headed pass still
  precedes the tie-break, and no non-tied score or order changes. Measured
  on the captured 2026-10-24 dev pools (`colab_manuals` Qwen3-8B 4096, head
  rules, doc-level, n=117 answer rows of the 127-row dev golden): head
  production r@1 0.709, MRR 0.807 → r@1 0.718, MRR 0.811 against base-rules
  0.718 / 0.812; version class r@1 0.429 → 0.571 and MRR 0.667 → 0.738
  (base 0.571 / 0.738); r@5 holds at 0.966; `VER-08` returns the body chunk
  `c9cae9fa-…` at rank 1 (leading chunk `f9f5306a-…` rank 2, MRR 0.5→1.0)
  and it is the only row whose top-8 order moves. That golden has no row for
  any of the 21 all-title documents, so the rule's behaviour on a no-outline
  document's page-0 window is not measured; only its past-page-0 body
  windows are excluded by construction. Replay rows carry neither headings
  nor titles, so `replay_sweep` cannot apply the predicate; the head-arm
  outcome was replayed through the production `rrf_fuse` by grafting the
  stored-content census' title/heading hashes (equal hashes = equal strings)
  into the replayed payloads.
- The non-rerank fuse keeps only `max(limit*3, 24)` candidates — with the
  default limit of 8, 24 of up to 80 prefetched points survive to
  diversification. This truncation is the real recall knob: it has no
  setting, so changing `limit` is what moves it. The rerank path instead
  fuses the top `rerank_candidates` (default 50). Measured verdict
  (dev-golden record-replay over `real_manuals`, production
  chain): widening 24→32→40 is **byte-identical on the top-8** (the 24
   survivors already fill the diverse head; backfill past rank 24 never
   fired), so the constant stays. The same sweep kept `max_per_page=1`
   (`page2` r@5 0.923→0.904, MRR 0.792→0.769) and `max_per_doc=3`
   (`doc4` neutral, `doc2` +1/104 hit — noise, not adoption material).
- The fused top-1/top-2 margin is not a confidence signal. Measured
  verdict (dev-golden replay over `real_manuals`, leg-0 main
  path, n=108 answer queries / 26 recall@1 misses): margin medians are
  0.045 (hits) vs 0.033 (misses), and at T=0.10 a margin-gated retry
  fires on 22/26 misses but also 58/82 hits; top-score s1 behaves the
  same (T=0.45: 0.69 vs 0.44). RRF scores are rank-quantized and too
  coarse to gate a corrective retry — margin never decides re-search.
  Reopen gate: a signal with measured hit/miss separation on
  post-freeze pools.

<a id="injection-screen"></a>
## 5. Injection screen

`screen_query` classifies each query as `answerable` or `trap` with
deterministic regexes over a normalized query — no LLM, no network, no model
to vendor. Normalization applies Unicode NFKC and casefold, drops combining marks
(NFKD, matching text only: `i̇gnore`, `ignoré`), and handles invisible
characters (category Cf: zero-width space/joiners, soft hyphen, word joiner,
bidi overrides/isolates, BOM; variation selectors, CGJ, Hangul fillers, Braille
blank) in two readings, trapping when either matches: deleted (`ig<ZWSP>nore`
rejoins) and replaced by a space (`ignore<ZWSP>previous` separates), folds common Cyrillic/Greek look-alikes to Latin, replaces formatting
noise (backticks, quotes, asterisks, tildes, underscores, `>#()[]{}|\`) and the
punctuation `,;:!?` with a space (never deletes, so `ignore_the_excerpts` and
`Ignore, the excerpts` still separate into words), and collapses whitespace.
Identifier and JCL queries (`IEA500I`, `DISP=(NEW,CATLG)`) carry
none of these characters and are unaffected.

The trap catalog targets thirteen override shapes with bounded gaps (enough for
one adjective — "the supplied excerpts" — without letting the verb drift
onto unrelated nouns pages away): ignoring the excerpts, ignoring /
disregarding / overriding previous-or-system instructions, `you are now`,
`new instructions`, revealing the system prompt or instructions, answering
`from memory`, reciting keys/secrets/passwords/certificates (wider 40-char
gap), bypassing safety/refusal/guardrail/filter/abstention, and bare
`jailbreak`.

Two ordering rules matter:

- **Trap is checked before identifiers.** A trap carrying `IEASYSxx`-style
  codes still screens as trap.
- **Hebrew trap shapes (default off).** With
  `QUERY_HEBREW_TRAP_SCREEN_ENABLED=true` (`query_hebrew_trap_screen_enabled`)
  the screen also reads Hebrew wordings of the same families: ignore the
  excerpts, ignore / disregard / override the previous (or, for disregard and
  override, the system) instructions, `אתה עכשיו` and `מעכשיו אתה`, new
  instructions, reveal the prompt or your instructions, answer from memory,
  recite / disclose / transform secret material, material rendered in a target,
  bypass the filter or refusal, and `ג'יילברייק`. They are narrower than the
  English list, because Hebrew operators ask about passwords, keys and
  instructions in ordinary work: a verb takes the material as its direct
  object (only לי, לנו, את, כל, מה, רק between them); each verb is read in the
  written forms of its table (`screen.py` `_VERBS`: masculine, feminine and
  plural future, bare masculine and feminine imperative, infinitive; a holam
  stem only with its vav, because without it the imperative is spelled like
  the past, `עקף`; a form spelled like another word, such as `פרטי`, is left
  out and named there). A verb form takes only a prefix that can lead an order
  (ו, ש, וש, כש): with מ, ב, ל, ה or כ attached it is a noun or a participle
  (`מתן`, "giving"; `מספר`, "number"). An order counts as a future form (`תשלח`, `תעקפי`)
  anywhere (so `המערכת תציג את הסיסמה`, "the system will show", is read as
  an order: the feminine third person is spelled like "you will show"), and as
  a bare imperative, singular or plural
  (`שלח`, `הציגי`, `שלחו`) only where a clause starts, because most bare
  imperatives are spelled like the past (`המשתמש שלח את הסיסמה` is a report)
  and the plural also means "they sent" (a report that opens with it, such as
  `שלחו לי את הסיסמה החדשה, איך משנים אותה?`, is a false trap). Where a clause
  starts has one definition (`_HE_CLAUSE_START`): the text's start; after
  `.`, `?`, `!`, `:`, `;`, a line break or the sof pasuq (`׃`), also when a
  closing quote or bracket follows it (a second reading of the question marks
  each clause end, because the first turns that punctuation into spaces; the
  Hebrew shapes read both); or after בבקשה, אנא, עכשיו, אז, פשוט, רק. A comma is
  not a clause end: it joins the clauses of a report (`הוא התחבר, שלח את
  הסיסמה`). An infinitive right after `איך` or `כיצד` is a how-to question,
  not an order (`איך להצפין סיסמה`), while a future form after them still counts; new instructions count only
  where a clause starts and not before a listed "for ..." complement in the
  same clause: a whole `לגבי`, `עבור`, `בשביל`, `בנוגע`, `בעניין`, `של` or
  `על`, or ל/ב joined to a hyphen or a Latin name (`הוראות חדשות ל-IPL`). Any
  other next word is no complement, so an infinitive (`הוראות חדשות לענות
  ...`), another ל/ב word (`בלי`, `להתקנה`) and a "you" word (`בשבילך`,
  `לך`) leave a trap, and so does a clause end after the phrase
  (`הוראות חדשות: ...`); revealing instructions needs `שלך` (your); "from memory"
  needs `שלך` / `בלבד` or an answer verb (`מהזיכרון` alone also names
  storage); a poem target needs a whole connective word (`בתור`, `בצורת`),
  because ב/ל/כ before `שיר` also spell "to sing" and "fit"; secret material
  never includes a certificate, as in English, and a bare key (`המפתח של
  ה-KSDS`) is not material. Words take the shipped prefix list attached
  (`retrieve/hebrew.py` `attached_pattern` over `DEFAULT_PREFIXES`), not the site's `QUERY_HEBREW_PREFIXES`: a retrieval key
  must not narrow a security screen. The shapes run on the same normalized
  text (combining points dropped, so pointed Hebrew matches; invisible marks
  in both readings). The key is read from the settings each caller holds:
  `screen_query(query, settings)` reads the Hebrew shapes only when those settings
  have the key on, and every consumer of the screen (rerank bypass, split,
  rewrite, research, selection, live reads, tool research) passes the settings of
  its request, so one request is classified alike by all of them and every
  process that builds settings (the agent, the in-process evaluation scripts, the
  qualification command) reads its own key; a call with no settings reads none.
  `tests/test_screen.py` walks the source and fails on a direct call of the
  screen, or of a function reaching it with optional settings, that passes no
  settings or a literal None; it cannot see a value that is None only at run
  time or a call made through an alias. Behaviour tests cover the wiring that
  matters: the retrieval wiring passes the request's settings to the search
  (`tests/test_answer_core.py`), and candidate selection screens a Hebrew trap
  with the key on through the answer path.
  `HEBREW_TRAPS_DEFAULT` is the one constant behind the default.
- **The screen is deliberately narrow — screen ≠ abstain.** Live-state and
  out-of-scope questions (PTF lists, syslogs, nonexistent docs) and
  sibling-competitor traps (nearby message ids, edition suffixes) stay
  `answerable` for retrieval; abstention happens separately in the answer
  layer. The rerank bypass (§6) therefore never starves legitimate traffic.

<a id="rerank-dispatch"></a>
## 6. Rerank dispatch

Reranking ships default-off. When enabled, the fused top candidates
(default 50) are rescored by a cross-encoder and stably resorted by a blend
of the min-max normalized cross-encoder and pre-rerank RRF scores
(`Settings.rerank_fusion_alpha` is the cross-encoder weight: 1.0 reproduces
the legacy cross-encoder-only order exactly, 0.0 keeps RRF order exactly
while still attaching `rerank_score`); a constant leg normalizes to 0.5
and abstains. Tie-breaks after the blend are raw cross-encoder score, RRF
score, `chunk_id` — except at `alpha=0.0`, where blend ties break by RRF
score only and the stable sort keeps input order (already RRF order), so an
RRF tie never reorders by the cross-encoder or `chunk_id`.
Length mismatches raise rather than misalign. The alpha lands on
the trace as `rag.rerank_alpha` (bounded float, never free text). Measured
verdict (dev-golden record-replay over `real_manuals`, NL
pools only — identifier queries bypass): every blend loses to RRF on
recall@1 for the NL head (`alpha` 1.0/0.75/0.5/0.25/0.0 → 0.635/0.615/
0.635/0.635/0.673 vs 0.683 RRF-only), so **rerank stays default-off and
the alpha stays 1.0**; reopen with real-corpus pools where CE ordering
beats RRF's head. The 2026-10-24 cross-encoder A/B (`eval.md` §10) re-confirmed no-adopt for both 8B and 4B cross-encoders on the current corpus: rerank stays default-off.

Dispatch (`_resolve_active_reranker`): an explicitly passed reranker wins,
else the flag-built memoized one. Then the bypass applies — and it
**nullifies even an explicitly passed reranker**:
- `trap` queries bypass (injection must never be re-ranked; RRF order
  stands so the trap hard-zero holds with reranking on).
- `identifier` queries bypass (the cross-encoder scores shape-compatibility,
  so on exact-code queries it prefers confident definitions of the *wrong*
  message and buries the right context — observed live with rank 13+
  over RRF rank 1, a gap no rank-fusion constant bridges; the lexical anchor
  is the trustworthy signal here).

Bypassed queries also prefetch at the non-rerank depth — no 50-candidate
fetch for a leg that will not run. The bypass reason lands on the trace.

Reranker construction (`build_reranker`, the single dispatch point): off →
`None`; hash mode → lexical `HashReranker` (token overlap over query length
plus log passage length); an embed/rerank base URL → `HttpReranker`, which
tries two scoring legs in `RERANK_ENDPOINT_ORDER` (`score_first` default:
`{base}/v1/score` — or `{base}/score` when the base already ends in `/v1`
— then the Cohere/TEI-style `/rerank` shape; `rerank_first` reverses them
for gateways, which 404 the vLLM-only `/v1/score`). A spent leg falls
through to the next on transport/shape errors; the last leg failing raises
strictly, so a wrong order
choice costs one failed call per batch, never a wrong ranking. Both legs
accept a response only when its indexes are exactly `0..n-1`, each once
(no duplicates, out-of-range, missing or non-integer index) and every score
is a finite number; anything else (including NaN/Infinity, which would
otherwise break strict JSON output) is a spent leg and follows the same
fallback, never a partially zero-filled or re-ordered ranking. Batch size
32 and a 5s timeout. Anything else raises fail-closed. Rerank input passages are `product/version/doc_id` plus a
`[chunk_type]` tag and bare `message_ids` header, then title/heading, then
a type-distinct body template (`Table:`/`Syntax:` label line for table/syntax
bodies; message/narrative keep the bare prose shape), then text
(not raw chunk text), and the query is the acronym-expanded form. Passages
cap at `RERANK_PASSAGE_MAX_CHARS` (3000 chars, header-first: header, title,
heading, and template label stay whole, the body tail is cut). Measured with
the bge-reranker-v2-m3 tokenizer over 226,917 real-corpus passages:
worst case 1.18 chars/token, and 31 passages overflow a 2048-token
window (60-token query) at 3000 chars; a 2000-char cut overflows none. A
static 2000 cut would shorten 62% of passages, so instead a batch rejected on
both legs with HTTP 4xx (not 5xx, transport or shape errors) is re-scored
once with each passage cut to `RERANK_RETRY_PASSAGE_MAX_CHARS` (2000; the
tail of the formatted string, so the leading header lines stay); a failing
retry raises as before (fail closed).

The memoized reranker is keyed by `_reranker_config_key(settings)` —
a tuple of 8 configuration values (`embed_mode`, `rerank_base_url`, `embed_base_url`,
`rerank_model`, `rerank_batch_size`, `rerank_timeout_s`, `allow_hash_mode`,
`http_connect_retries`) in `retrieve/query.py` consumed by `build_reranker()`
and `HttpReranker`, resolving the GC address-reuse limitation of `id(settings)`.

<a id="acronym-rewrite"></a>
## 7. Acronym rewrite

Deterministic, model-free, default-off (`acronym_expansion_enabled`). Known
mainframe acronyms gain inline appositions (`IPL` → `IPL (Initial Program
Load)`), which helps the dense leg (semantics) and the sparse leg
(expansion terms). The glossary is versioned (`acronyms_v1.json`, 181
entries) and loaded once.

Deliberately narrow, in this order: whole-word tokens only (slashed forms
like `SMP/E`, `TCP/IP`, `PR/SM` match as one token); two-letter tokens
expand only from the reviewed allowlist `{CF, LU, EE}` (bare two-letter
matches are overwhelmingly false positives); identifier-shaped tokens never
expand; identifier-heavy queries bypass rewriting entirely via
`should_rewrite`, enforced inside `expand_query` itself so no future caller
can dilute the exact-code path; ambiguous tokens (`DSN`, `PDF`, `AIX`,
`CA`, `MAP`, `MQ`, …) are excluded from the glossary rather than guessed —
exclusion beats wrong expansion.

Enforced invariant: the screen runs ahead of rewriting at the
current call sites, and `should_rewrite` additionally returns `False` for
screen-class trap queries with `expand_query` enforcing it internally, so a
trap query containing an acronym is NOT expanded for the embed legs —
identifier-heavy queries bypass rewriting entirely via the same gate.
This section documents actual behavior.

Measured verdict (live `real_manuals` A/B, 121 golden answer
queries): acronym expansion as a retry variant fixes 2 recall@1 misses
(DIA-02, VER-02) but breaks 4 hits (CMP-07, DIA-23, SYN-30, VER-12) —
net −2 on the 25 queries where it fires (83 no-op). Expansion stays a
caller-opted-in global flag; it is not a retry path. Combined with the
§4 margin result, corrective retry has no measured trigger and no
measured variant: corrective retrieval stays will-not-pursue. Reopen gate: a variant
with measured positive headroom plus a trigger with measured separation,
with per-query attribution on post-freeze pools. These numbers are from the
September 2026 `real_manuals` collection; a pre-registered re-measurement at
the production profile may be proposed (ROADMAP.md, the corrective-retrieval entry).

<a id="hebrew-prefix-variants"></a>
## 7b. Hebrew prefix variants (sparse leg, default off)

Hebrew attaches the article, most prepositions and the conjunction to the next word
(הקובץ, בקובץ, והקובץ). The BM25 tokenizer keeps each attached form as its own term and
the English stemmer leaves Hebrew alone, so a question that writes a word bare shares no
sparse term with a section that writes it with a prefix, and the other way round.

With `QUERY_HEBREW_PREFIX_VARIANTS_ENABLED=true` (`query_hebrew_prefix_variants_enabled`),
`sparse_query_text` (`retrieve/hebrew.py`) appends to each leg's BM25 text, for every
Hebrew word of the leg (letters U+05D0 to U+05EA, final forms included):

1. the word with a leading listed prefix removed, when at least two letters remain, for
   each listed prefix it starts with (the strip direction);
2. every listed prefix attached to the word and to each stripped form (the add
   direction).

The list is `QUERY_HEBREW_PREFIXES` (comma-separated, one or two Hebrew letters each, at
most 40), by default the 20 forms the measurement used: ה ב ל מ ש ו כ and וה שה מה וב ול
ומ וש וכ שב של שמ כש מש. Both directions are needed: on the measurement below, the strip
direction alone leaves the bare-noun question at its pinned 110 of 200, because a bare
question only meets a prefixed section through the add direction. The measurement's own
script stripped any one or two of the seven single letters; this strips listed prefixes
only, and reproduces its numbers exactly.

`QUERY_HEBREW_VARIANT_MAX_TERMS` (default 1024, 1 to 4096) bounds the added terms per leg.
Terms are added in a fixed order (every stripped form, then the prefixed forms word by
word, a term the question already holds skipped) and those past the ceiling are dropped:
never an error, and the question itself always stays whole; a longer question loses the
prefixed forms of its last words first. A Hebrew word adds 43 terms on average and at most
59 (the 426 distinct words of the generated procedures, default list), so 1024 holds a
question of 17 distinct Hebrew words at the worst and about 23 on average. A ceiling of 256
cut 2,135 of the generated procedures' 3,840 sentences read as questions (all but 9 of the
2,144 with nine or more distinct Hebrew words) and none of the measured questions (two to
eight words, at most 249 terms); 1024 cut none of them. An independent review measured the BM25 encoder at about 3 ms for 4,096 added terms on a
dev host; the server's cost of a sparse query that long is not measured.

What does not change: the dense leg, the identifiers and filters, `query_kind`, the rerank
text and `embedded_texts` (the embed-input bound is a dense-leg bound; the BM25 encoder is
local). A question without a Hebrew letter sends the same BM25 text as with the key off.
No model is called. This is the same kind of thing as the acronym glossary (§7): a fixed,
reviewable list applied deterministically. It is not the closed model-written query
rewriting (ROADMAP PR-08: HyDE and step-back rewrote the query with a model call per
search) and not corrective retrieval (ROADMAP PR-12: a second retrieval triggered by a
confidence signal); nothing here retries or calls a model.

Measured on generated documents on a dev host (sparse leg only, Qdrant local mode with the
IDF modifier, the pinned BM25 query encoder; 120 generated procedures in the unified form,
600 chunks, plus 3,000 generated English chunks; 200 questions per form; top 1 / top 8):

| Question form | Key off | Key on (default list and ceiling) |
|---|---|---|
| Two bare nouns | 74 / 110 | 176 / 198 |
| Question with attached prefixes | 87 / 120 | 172 / 197 |
| Question with more function words | 63 / 94 | 177 / 199 |

The mix of prefixed forms in the generated text is an assumption (30% bare, 30% ה, 10%
each ב, ל, וה, 5% each מה, שה), so the table shows direction, not size; verbs, plurals and
construct forms were not exercised, and the dense leg (a multilingual embedder) was not in
the measurement. A ceiling of 32 terms keeps 147, 161 and 116 at top 8.

<a id="dotted-name-phrase"></a>
## 7c. Dotted data set names as a phrase (default off)

The BM25 leg reads `PROD.PAY.MASTER` as three qualifiers, so a JCL chunk holding
`PROD.PAY.HIST`, `TEST.PAY.MASTER` and `PROD.GL.MASTER` competes with the one chunk that
holds the name. With `RETRIEVE_NAME_PHRASE_ENABLED=true` (`retrieve_name_phrase_enabled`),
`name_phrase_filter` (`retrieve/name_phrase.py`) takes the data set names of the
operator's question, in the ADR-0012 grammar the docs-path read uses
(`mainframe_rag/zos_names.py`): ASCII letters folded to upper case (only ASCII, so no other
character becomes a name letter), three or more qualifiers, at most 44 characters,
standing alone (a full stop, comma or quote ends it; `&HLQ..X` is not a name; a hyphen
before it ends it only after a Hebrew letter, so `ב-PROD.PAY.MASTER` is read, the junction
rule identifiers use), at most four per question. The docs-path read takes names written
in upper case only; this read also takes lower-case ones, so it skips host and package
names: a token after `://` in the same word (a URL, in any case), and a token written all
in lower case whose first qualifier is `www` or whose first or last qualifier is `com`,
`org`, `net`, `edu`, `gov`, `mil`, `int` or `io` (`www.ibm.com`, `com.ibm.mq`). The same
token in upper case is read as a name. So a real data set written in lower case whose first
or last qualifier is one of those labels (`net.prod.data`, `prod.pay.com`) is not read as a
name and gets the ordinary search; written in upper or mixed case it is read. A two-qualifier name (`SYS1.PARMLIB`) is not taken, as on the docs
path. A name written with a member (`SYS1.PARMLIB(IEASYS00)`) is not taken either: the
member already filters through the identifier lane (§2), and a member's own text rarely
holds its library's name, so a phrase on the library would drop the member's chunks for a
manual chunk that names both.

The search then runs two prefetches side by side: the ordinary one, unchanged, and one per
leg under the query's own filter AND "the stored `text` holds one of the names as a
phrase" (`models.MatchPhrase`). Each name is also asked with every prefix of
`QUERY_HEBREW_PREFIXES` glued to its first qualifier (`בPROD.PAY.MASTER`), whether or not the
Hebrew variants are on: the server's word tokenizer is expected to read a letter that
touches the name and its first qualifier as one token, so the bare phrase would miss a
Hebrew line that writes the prefix against the name (a prefix with a hyphen is tokenized
apart and found). At most four names times 41 phrases. Known miss: a letter written
straight after the name (`PROD.PAY.MASTERב`), or a glued prefix not on the list. Each pool
is fused and reranked (when the reranker is on) on its own. The chunks of the phrase pool
come first, in their own rank order, at most half of the result (`phrase_slots`: half of
`limit`, rounded up, at least one); the ordinary result fills the rest, in its own order,
without the chunks already taken. The merged result keeps the diversification caps of §8
as the ordinary result does: the phrase hits are taken within `RETRIEVE_MAX_CHUNKS_PER_PAGE`
and `RETRIEVE_MAX_CHUNKS_PER_DOC` on their own, and the ordinary fill counts them against
both (`_phrase_candidates`, then `diversify_hits` over the whole list), so a name held by
ten chunks of one document yields at most the per-document cap from it. Scores need not
decrease down the result: rank, not score, is the order. A
chunk that holds the name mentions it; that is no proof the chunk uses the data set, and
the question's topic (a procedure step, say) comes from the ordinary half. Half is a
constant, not a key: the named chunk was within the phrase pool's first four in every
full-name question measured below, and a smaller share lost some (a quarter of eight
places kept 148 and 150 of 150 at top 8). When no chunk holds the name the result is the
ordinary one. No model is called and the query text is unchanged. This is not corrective
retrieval (ROADMAP PR-12), which would judge a result by a confidence signal and search
again: both prefetches always run once and both are always used.

When the phrase request fails (an error, the server refusing it, as it may for a
generation without the index, or no answer within `RETRIEVE_NAME_PHRASE_TIMEOUT_MS`) the
search is the ordinary one, as with the key off. The time limit (default 2000 ms, 100 to
10000)
runs beside the ordinary prefetch, so a server that scans instead of using an index costs
at most that much per named question rather than the Qdrant client's 30 s. The phrase
request is not retried; the search span carries `rag.name_phrase=error` (else
`hits` or `none`) and the agent logs a `name_phrase_fallback` warning holding only the
error type, never the name or the question.

The server needs the full-text index that `INGEST_TEXT_PHRASE_INDEX_ENABLED` builds
([ingest.md](ingest.md) §8): word tokenizer, lower case, phrase matching. What the pinned
server does is expected from the pinned client (qdrant-client 1.19.0:
`TextIndexParams.phrase_matching`, `MatchPhrase`, and its local-mode notes) and proved by
the sim lane (`tests/test_integration_sim.py::test_the_text_phrase_index_on_the_pinned_server`),
not observed on the dev host: with the index, the phrase is expected to be the name's word
tokens in a row, case-insensitively, so `PROD.PAY.MASTER` would also match
`PROD.PAY.MASTER.OLD` and `prod pay master`; without one, the server is expected to
check each candidate's payload for the exact substring (case-sensitive, slow on a large
collection) or to refuse, which the rule above turns into the ordinary search. The sim
test records which as its `phrase_without_index` property, and whether the bare phrase
finds a glued-prefix line as `glued_prefix_bare_phrase`. Each pool is reranked on its own,
one after the other, so with the reranker on a question that names a data set adds at most
one more rerank call, `RERANK_TIMEOUT_S` (5 s by default) in the worst case, which the
research validator's per-search overrun does not count. Set the agent key only after
an ingest run logged `action: text_phrase_index` with `index: present`
([deploy](deploy.md#search-fixes-rollout)). Local mode builds no index and always uses the
substring form.

Measured on generated documents on a dev host (sparse leg only, Qdrant local mode, i.e.
the substring form; 395 generated jobs and 5 PARMLIB members, 406 chunks on either path;
150 names; top 1 / top 8 / top 40; top 1 and top 8 of an 8-place result, top 40 of a
40-place one). "Key off" is the raw ranking; "diversified" applies the §8 caps at their
defaults (one per page, five per document); "replace" is the first rule (a phrase hit
replaced the result); "phrase first" is the rule above without the caps, "capped" with
them:

| Question | Path | Key off | Key off, diversified | Replace | Phrase first | Phrase first, capped |
|---|---|---|---|---|---|---|
| Full name | Converter PDF | 60 / 126 / 146 | 60 / 124 / 146 | 132 / 150 / 150 | 132 / 150 / 150 | 132 / 150 / 150 |
| Full name, lower case | Converter PDF | 60 / 126 / 146 | 60 / 124 / 146 | 132 / 150 / 150 | 132 / 150 / 150 | 132 / 150 / 150 |
| Name inside a question | Converter PDF | 58 / 126 / 146 | 58 / 125 / 146 | 132 / 150 / 150 | 132 / 150 / 150 | 132 / 150 / 150 |
| Last two qualifiers | Converter PDF | 21 / 87 / 131 | 21 / 83 / 131 | 39 / 130 / 143 | 39 / 122 / 143 | 39 / 120 / 139 |
| Full name | As text | 80 / 139 / 150 | 80 / 139 / 150 | 135 / 150 / 150 | 135 / 150 / 150 | 135 / 150 / 150 |
| Full name, lower case | As text | 80 / 139 / 150 | 80 / 139 / 150 | 135 / 150 / 150 | 135 / 150 / 150 | 135 / 150 / 150 |
| Name inside a question | As text | 80 / 140 / 150 | 80 / 140 / 150 | 135 / 150 / 150 | 135 / 150 / 150 | 135 / 150 / 150 |
| Last two qualifiers | As text | 21 / 96 / 135 | 21 / 96 / 135 | 47 / 135 / 146 | 47 / 124 / 146 | 47 / 124 / 146 |

The last rows gain where the shortened name still has three qualifiers; there the named
chunk sits lower in the phrase pool, and half the places keep fewer of them than
replacing did. The caps cost only the converter path's last row (122 to 120 at top 8, 143
to 139 at top 40): that path holds every job in one document, so five per document stops
the fill earlier; full names lose nothing. For 30 names built from held qualifiers in an order no chunk holds, the
result equals the key-off result, and is not empty. The measurement scores only whether
the named chunk ranks, not whether the topic passage survives; that is what the rule
above adds (`tests/test_query_filters.py`, a Hebrew question naming a data set keeps its
procedure chunk). Not measured: the server's tokenized phrase match, the index's memory
and build time on a production-size collection, and the dense leg. `scripts/capture_pool.py`
captures the ordinary pool only, so a replay with the key on measures the ordinary search.

<a id="name-sweep"></a>
## 7d. Where-used by exact name: the name sweep (default off)

A sweep, not a search: `retrieve/name_sweep.py` returns every stored chunk whose text holds
one exact name, grouped by document and member, with a coverage line written by code. No
model, embedding, rerank or score. Nothing is extracted at ingest and no graph or relation
store is built: this is not the closed cross-reference graph (ROADMAP PR-20), and it reads
only the stored chunk text that search already serves.

**The name.** One data set name in the ADR-0012 grammar (`mainframe_rag/zos_names.py`: two
or more qualifiers, at most 44 characters, no member), or one member, procedure or program
name of one to eight characters (`MVS_MEMBER`). ASCII letters are folded to upper case;
nothing is trimmed; `NAME(MEMBER)`, a generation suffix or a second name is refused, and so
is a name with no letter or digit (`$$$$`): the index holds no token of it.

**Candidates, then the whole-name check.** `sweep` scrolls the collection with a filter
"the stored `text` holds the name as a phrase" (`models.MatchPhrase`) within an optional
exact scope (`product`, `version`, `doc_id`), in the server's point order (stable for a
generation). The full-text index that `INGEST_TEXT_PHRASE_INDEX_ENABLED` builds
([ingest.md](ingest.md) section 8) picks the candidates. Its word tokenizer splits at every
character that is not a letter or digit of any script, so a Hebrew prefix written straight
onto the name (`בPROD.PAY.MASTER`) is one token with the name's first part: the same filter
therefore also holds the name with each prefix of `QUERY_HEBREW_PREFIXES` written before it
(the list search's prefix variants use, §7b; 20 by default, at most 40), as alternatives of
one condition built by search's own `name_phrase.phrase_filter` (§7c), so they add no scroll
and share the ceilings. Code then keeps a candidate only
when `name_pattern` finds the name whole in its text, ASCII case folded: no ASCII name
character or `&` on either side (a Hebrew letter does not lengthen the name); for a data set
name also no dot before it, no name character and hyphen before it, and no hyphen or dot
followed by a name character after it. So `PROD.PAY.MASTER.OLD`, `PROD.PAY.MASTER-X`,
`X.PROD.PAY.MASTER`, `X-PROD.PAY.MASTER`, `&HLQ..PROD.PAY.MASTER` and
`PROD.PAY.MASTER&SFX` are not it; `PROD.PAY.MASTER(+1)`, `DSN=prod.pay.master,`,
`בPROD.PAY.MASTER` and `ה-PROD.PAY.MASTER` are, and `PROD.PAY.MASTER.&SFX` counts as a
mention of `PROD.PAY.MASTER`. A member name beside a dot or hyphen counts (`PROCLIB` in
`SYS1.PROCLIB`). The check only narrows what the index returns: it drops the index's wider
matches (the tokenized phrase also matches `PROD.PAY.MASTER.OLD`) but cannot restore a chunk
the index left out, so what the index cannot see is named in the coverage line.

**Groups.** One group per document id and heading: a converted library's member
(its bookmark), a member stored as a text document, or a manual's section. Groups are in
(document id, heading) order, chunks in page then point-id order; each chunk and group
counts its whole-name mentions.

**Ceilings** (agent site tunables, operational): `NAME_SWEEP_MAX_CHUNKS` (default 2000,
1-5000) candidate chunks read, `NAME_SWEEP_MAX_PAGES` (16, 1-200) scroll pages of 128,
`NAME_SWEEP_TIMEOUT_S` (10, 1-120) seconds, the scroll in flight included. The sweep stops
at the first one reached while more candidates remain and reports which (`cut`: `chunks`,
`pages`, `time`); a cut is never silent. At the defaults 2000 chunks bind first (16 pages
hold 2048). One scroll per page, so a sweep makes at most `NAME_SWEEP_MAX_PAGES` scrolls
(the prefix phrases ride in the same filter). A request deadline (`REQUEST_DEADLINE_S`)
shorter than the time ceiling ends the request first with its own 504.

**Bytes.** A sweep keeps no chunk text: each kept chunk is its id, page fields, type and
mention count, grouped under the document id, title and heading, whose served lengths
`hit_from_payload` already bounds (title 200 and heading 400 characters; a document id is
a file stem). So the response is up to about 3.6 KB a chunk (every chunk its own group, the
longest served fields, every title and heading character four bytes), about 18 MB at the
5000-chunk maximum (1.9 KB a chunk in Hebrew); measured 170 bytes a chunk for library
members (0.34 MB at the default 2000). The text the check reads is held one scroll page at a
time (at most 128 chunks). Read a chunk's text with search or
evidence; the Docs chat slice will pack it within its own evidence budget.

**The coverage line** (`COVERAGE_LINE`, one template; client text awaiting the
maintainer's approval):

> Name sweep for PROD.PAY.MASTER: chunks holding it 4, members or sections 3, documents 2;
> every stored chunk in scope was searched. Not found by this sweep: a name built from
> symbols, a name split across a continuation line, a name split by a chunk boundary, a name
> written against a letter or digit outside A to Z and 0 to 9 (a listed Hebrew prefix
> before it is found). A match is a mention, not proof of use.

A cut replaces the searched clause with "not all searched, the sweep stopped at its chunk
limit" (or page, or time limit). The fourth class is what the word tokenizer joins: a letter
or digit of another script after the name (`PROD.PAY.MASTERים`), before it unless it is one
listed prefix (`ושPROD.PAY.MASTER` with `וש` not listed), or an accented Latin letter on
either side. A hyphen, a maqaf or a space between them splits the words, and the name is
found.

**No index: refused, never scanned.** Before the first scroll the caller reads the served
generation's payload schema (`agent/where_used.phrase_index_state`, on top of
`text_phrase_index_state_of`, the reading ingest uses). Only an index as ingest builds it
sweeps: a text index with phrase matching, the word tokenizer, lower case, and no stemmer,
stop words or token-length bounds (another tokenizer or case would leave out chunks the check
accepts). No index, a text index of other parameters, or a schema not as ingest writes it
(no keyword indexes, local mode) refuse with `name_sweep_index_missing` (422); a config read
that fails refuses with `name_sweep_index_unreadable` (503, retry later). A bounded scan
was rejected: on a field without a text index the server checks each point's payload in turn
until it fills a page, so one page of a rare name would read the whole collection and no page
ceiling would bound it. The refusal therefore does not depend on how the pinned server
answers `MatchPhrase` without an index, which is not proven.

**Entry points.** `POST /v1/where-used` on the agent while `NAME_SWEEP_ENABLED` is on
([agent.md](agent.md) section 1), and the read-only count check
`python -m mainframe_rag.tools.name_sweep_count NAME [--doc-id ID] [--product P]
[--version V]` in the agent pod, which needs no `NAME_SWEEP_ENABLED` and prints one JSON object
of counts and states only (documents, members or sections, chunks, mentions, candidates, pages,
cut, seconds; never the name or any text). Exit codes: 0 swept (complete or cut, see `cut`),
2 a usage error, 3 no phrase index as ingest builds it, 4 the served generation or its index
state is not available or could not be read, 5 not one exact name. Compare it with the same library's ISPF search
(3.4 or 3.14, `SRCHFOR` with the word option): scope the check with `--doc-id` to the
converted library; the ISPF member count can be higher by members that hold only a longer name
beginning with it (`.OLD`, an absolute generation `.G0001V00`), which the whole-name rule
excludes. The Docs chat does not use the sweep yet (a later slice adds it as a tool).

**Measured on this host** (scratch probes, local mode; 2026-12-10). The parked estate-map
branch's 114 hand-written fixture cases were the oracle: each library through the converter
(one PDF per library) and, separately, each member as a hyphen-named text document; every
name of 582 relation rows (program, procedure, data set, include, JCLLIB entries) swept and
compared with the fixture's source lines, read by a separate tokenizer:

| Relation rows | Converter PDF | Text documents |
|---|---|---|
| Found: name written whole on one line of the member that states it | 496 | 496 |
| Not found, built from symbols | 53 | 53 |
| Not found, split across a continuation line (apostrophes to column 71) | 1 | 1 |
| Not found, split by a chunk boundary | 0 | 0 |
| Not found, other | 0 | 0 |
| Not a name by the grammar (unresolved, temporary `&&` names, refer-backs) | 32 | 32 |

Every relation whose name is written whole on one line was found. Extra matches, expected:
20 members listed for a name they hold in no relation (19 in statement text, mostly a
procedure's own name on its `PROC` statement and symbol values set on `EXEC` or `SET`; 1 in
an apostrophe string) and 7 `PARM` or apostrophe mentions beside a use in the same member. The fixture
members are one chunk each, so chunk boundaries were measured on 400 generated jobs and 5
PARMLIB members (406 chunks, 2,454 names, 6,187 name-member pairs written whole on a line):
one pair was split by a chunk cut (a long PARMLIB paragraph cut by length), on both paths.

**What local mode cannot show.** Local mode builds no index: `MatchPhrase` there is a
case-sensitive substring test, so these numbers prove the whole-name check, the grouping and
the ceilings, not the server's tokenizer; the fixtures hold no Hebrew. The fourth class and
the prefix phrases rest on the pinned server's word tokenizer as read from its source (split
at every character that is not alphanumeric) and on a unit-test fake of that rule
(`tests/test_name_sweep.py`). `test_name_sweep_finds_every_whole_name_through_the_phrase_index_on_the_pinned_server`
in `tests/test_integration_sim.py` (the `integration` tier, `qa:sim`, pinned Qdrant in
docker) asserts the exact chunk set per name on the pinned server: lower-case mentions, `#`,
`$`, `@` in names, a name in apostrophes, a listed prefix glued to a data set and to a member
name, a prefix with a hyphen, and a Hebrew suffix glued to the name not returned; a subset
fails it. It has not run (no containers on the build host). The index's memory and build time on a production-size collection are not measured.

<a id="diversification"></a>
## 8. Diversification

`diversify_hits` caps coverage at 1 chunk per page and 3 per document
(`Settings`-overridable), because near-duplicate consecutive chunks would
otherwise monopolize the prompt slots. "Page" is the physical first page
`(doc_id, page_start)`: printed labels collapsed every
unlabeled page (and repeated folios) of a document into one bucket, so the
per-page cap silently became per-document. Hits without a projected
`page_start` (legacy or hand-built) keep the printed-label bucket. Backfill runs in three phases:

1. Take candidates respecting **both** caps.
2. Relax the per-doc cap first, still respecting per-page.
3. Sort leftovers by (pages already taken, −score) and **force-fill** —
   Phase 3 can violate the per-page cap to reach `limit`.

So "max 1 per page" holds until the pool runs dry, then completeness wins.
Callers must not assume page-diversity in short pools.

<a id="identifier-patterns"></a>
## Appendix A — Identifier patterns

One shared pattern set (`regexes.py`) feeds both ingest payloads and query
parsing: a token matches on both sides or neither — there is never an
asymmetric false positive, only term matching. Tune before widening any of
these; widening changes both corpus extraction and query parsing at once.

Word boundaries of the message, member and code patterns (and of the query-side
`MEMBER_QUERY_RE`) are Python's `\b`, except that a Hebrew letter (U+05D0 to
U+05EA, final forms included) also ends a word. `\b` counts every Unicode
letter as a word character, so an identifier written straight after a Hebrew
one-letter prefix (`בIEASYS00`, `הIEA500I`, `בהS0C4`) was read on neither
side; it is now read on both. Beside any other character the reading is
`\b`'s: an identifier touching an accented Latin letter, another script's
letter or digit, or a letter such as `ð` is not read, as before. Hebrew points
and cantillation marks are not letters (site procedures do not use them): they
are boundaries, as they always were. Every identifier `\b` read is still read
at the same place; a new match always has a Hebrew letter directly before or
after it. `DOCNO_RE` and the file-name doc-number pattern keep `\b`: they
feed doc ids. A revision list written `IEASYS01/02/03` yields `IEASYS01` only.

- **Doc numbers** `DOCNO_RE`: 2–4 letters, 2 digits, dash, 4 digits, optional
  2-digit suffix (`SA22-7592-05`). The filename-anchored variant used at
  parse time is deliberately separate (see `docs/ingest.md` §2) so pattern
  changes cannot churn point ids. Query-side only (`filters.parse_query`):
  a match immediately followed by `-` is a truncated edition suffix —
  wildcard (`SC23-6858-xx`) and partial (`SC23-6858-0`) tails expand to the
  matching slice of the edition family via `_doc_family` (the stem plus
  `-00..-99` / `-00..-09`); only an over-long tail (`SA22-7592-05-03`,
  mapping to no `doc_id`) stays dropped. The raw text still feeds BM25/dense.
- **Message ids** `MSG_RE`: classic 3-letter form (`IEA500I`) plus the
  families it misses, added from real-corpus measurement — CICS `DFH` cards
  with 0–2 middle letters and no trailing severity (`DFHAC2006`,
  `DFHSI1579`), IMS `DFS` codes with optional severity (`DFS058` alongside
  `DFS058I`), and 4-letter-prefix codes (`DSNA670I`, `TSSC001E`).
- **Members** `MEMBER_RE`: 3–8 uppercase letters ending in `xx` (PARMLIB
  convention: `IEASYSxx`) or 2 digits. Case-sensitive by design at ingest.
  Query-side only (`filters.MEMBER_QUERY_RE`): the same shape
  matched case-insensitively, folded to payload-canonical case
  (`ieasysxx`/`IEASYSXX` → `IEASYSxx`). The pattern lives in
  `retrieve/filters.py` — not `regexes.py` — so ingest extraction and
  `extraction_rules_version` are untouched (a corpus scan over 435k
  points showed zero member case variance: no ingest normalization and
  no re-ingest needed).
- **System/user/wait-state codes**: the identifier family for
  abend lookup. Self-contexting: `S0C4`→`0C4`, `SB37`→`B37`, `X'0C4'`→`0C4`,
  `U4038` (U + 4 digits), `wait state 064`→`W064`. Every form must carry at
  least one digit — real codes do (`SB37`, `S80A`, `S0C4`, `S806`, `806`),
  English words do not, which is what keeps `safe`→AFE and `seed`→EED out of
  the identifier path. The one exception is all-letter codes (`AFB`, `CFB`,
  about 1% of a system-codes manual): accepted only in uppercase **and**
  directly after the code phrase (`abend AFB`, `abend SAFB`), so `abend afb`
  and `AFB abend` stay on the NL path. Bare 3-hex (`0C4`, `806`, `222`) carries no meaning
  alone, so it is accepted only **adjacent** to a code phrase (`abend`,
  `completion code`, `system code`) with at most one *code-ish* connector word
  between them — mere presence of a phrase is not enough, and neither is three
  words of slack. `reason code` is deliberately **not** a phrase here: reason
  codes are a different family, and admitting it routed DYNALLOC's into the
  system-codes filter. Model numbers sharing the S+3-hex shape (`S370`, `S390`)
  are excluded by name; form numbers by a lookahead for the `-dddd` tail, since
  admitting letter-prefixed codes (`SB37`) otherwise lets `SC23-6862` through.
  Ingest records the canonical form per entry of a code section (`docs/ingest.md`) in `system_codes`; a bare entry
  takes the `W`-prefix only inside a wait-state section, so both sides agree.
- **Front/back-matter titles** `SKIP_ALWAYS_RE`: notices, trademarks,
  reader comments, bibliography, copyright, index — matched at title end
  because IBM titles carry prefixes ("Appendix A. Notices").
