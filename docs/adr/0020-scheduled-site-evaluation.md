# ADR-0020: Scheduled evaluation at a site (the product measures itself; it never applies)

- **Status:** Proposed. The maintainer decided on 2026-12-08 that the product may run
  scheduled evaluation at a site on its own and recommend key values there. This record
  states how. On the same day he decided four points, marked *decided by the maintainer,
  2026-12-08* below: unreviewed generated questions may be asked and scored through the
  run's own reader, for ranking only (decision 8); such a result is used only as a
  candidate recommendation for a site key he applies by hand (decisions 6 and 8); he
  reviews the sealed check set at his next visit, 20 to 30 rows (decision 10); and the
  load defaults (decision 11). Every other decision below is as built in this change and
  awaits the maintainer's decision, or is marked not built.
  Accepting it enables nothing: the evaluation is off by default and one operator key
  turns it on.
- **Context:** quality, effort and budget are decided on the site pod against the site's
  own models ([ADR-0019](0019-retire-colab-pipeline.md)). The site procedure in
  [docs/eval.md](../eval.md#at-a-site) needs an operator to change a key and redeploy the
  serving agent for every arm, and a person on site for every session. A site without
  such a person learns nothing between visits. Three numbers can only be measured there:
  how many usable questions its model writes from its manuals, how many answers differ
  between two identical runs, and how long a call takes.
- **Decision:**
  1. **One scheduled batch pod** *(built)*. With `SITE_EVAL_ENABLED` the chart renders
     one CronJob and one claim, both named `rag-site-eval`. The pod runs the agent image
     with the agent Deployment's environment (one shared template, so there is one env
     list) and no API token. Of that list's Secret references it keeps only an allow-list:
     the read-only Qdrant key and the gateway's three model keys, the ones its own agent
     process calls with. No integration credential (feedback, z/OS bridge, Pipe secret,
     trace export) reaches the pod, and a reference added to the shared list later is left
     out until it is named. Off renders nothing. The deploy starts no run.
  2. **A night is a Job** *(built)*. Its key is the Job's name, read from the pod's own
     `job-name` label. A Job the CronJob created is named after its scheduled minute
     (`rag-site-eval-<minutes since the Unix epoch>`); any other name is a Job started by
     hand. The window is the scheduled one and the call ceiling covers every pod of the
     Job, so a replaced pod or a change of date restarts neither. An exclusive advisory
     lock on the ledger is held for the life of the process. A second process exits 3 at
     once and writes nothing, not even a terminal record.
  3. **State is derived from append-only files** *(built)*. The ledger, the unit files
     of each night and the generated-question parts on the claim are the only state. No
     status file, no lock file, and the night deletes nothing. A unit already on file is
     never asked again, a finished night run again changes nothing, and a night killed at
     any write is finished by the next run of the same Job.
  4. **Its own agent process** *(built for the serving configuration)*. The pod starts an
     agent process on its loopback interface with the serving environment and asks it.
     It never sends a request to the serving agent and no request field is added for it.
     Feedback, metrics, trace export, the console, z/OS reads and tool research are off in
     that process: one function sets each switch off and removes every other variable of
     its family (a tool list, an endpoint, a key), and the expected start-up list is read
     from that same environment, so a site with any of them on still runs its nights.
     Research mode stays as served (it adds model calls only to a request that asks for
     it). The process's own start-up list must equal the expected list; a configuration
     that does not load ends the night `failed` / `config_mismatch` with its record.
     *Not built:* a process per arm with that arm's operator keys.
  5. **Read-only** *(built)*. It reads the published corpus and calls the model
     endpoints. It writes only to its own claim. It changes no key, collection, alias or
     deployment.
  6. **It recommends; a person applies** *(decided by the maintainer, 2026-12-08; not
     built)*. A result is used only as a candidate recommendation for a site key, which
     the maintainer applies by hand. A recommendation will name operator keys and values
     and the evidence for them. No code path applies one.
  7. **Gold** *(as built in this change; awaits the maintainer's decision)*. Questions are
     generated in the gap by the reasoning model from stored passages, through the
     functions of [docs/eval.md](../eval.md#71-generated-gold-candidates) section 7.1, in
     small parts until the row count is reached. One batch serves one comparison and is
     not read for another. The row count of a comparison is fixed before its first
     answer. A comparison is too small (`gold_too_small`, void) only when the passages
     the model answered reach 12 per planned row with too few usable rows, or the sample
     order runs out; a passage whose call failed is not answered and never counts. At 12
     per row a 200-row comparison completes at a usable-question rate of 0.10 (2,400
     passages, 240 expected rows).
  8. **What unreviewed generated questions support** *(decided by the maintainer,
     2026-12-08)*. The nightly run may ask and score generated questions that nobody has
     reviewed, through a reader of its own, for ranking only: to compare runs on the same
     rows, whether the answer cites the passage the question was written from, with
     structural guards. Such a result is used only as a candidate recommendation for a site
     key that the maintainer applies by hand, never as a pass rate, a release default, or a
     comparison between models or sites. It supports no claim about questions that should
     be declined. Every golden reader's refusal of unreviewed generated rows is unchanged.
  9. **A comparison** *(as built in this change; awaits the maintainer's decision)*. One
     batch of rows under one identity: release, corpus build, reasoning model id, serving
     settings away from default, row count. A changed identity closes the open comparison
     void. In this change a comparison is the serving configuration against itself (runs
     `base-1` and `base-2`), which measures how many answers differ between two
     identical runs and the smallest difference a comparison of that size could find.
     *Not built:* arms, a candidate run between two baseline runs, and the evidence
     threshold a recommendation needs (the paired interval of `eval.statistics` clear of
     zero against both baseline runs, an exact one-sided sign test at or below 0.05, at
     least 10 rows that differ, no guard worse against either run).
  10. **Confirmed needs a named reviewer** *(the reviewer decided by the maintainer,
      2026-12-08: he reviews the sealed check set, 20 to 30 rows, at his next visit; not
      built)*. A sealed check set, generated once and reviewed by the named person through
      the existing spot-check commands, will confirm an arm that already won on a fresh
      batch. Every read is a recorded use, and
      after the registered number of uses the set is spent. Without a reviewed set no
      recommendation is labelled *confirmed*.
  11. **Load** *(the defaults decided by the maintainer, 2026-12-08, each a site key)*: one
      model call at a time (`SITE_EVAL_CONCURRENCY=1`), a 2-second pause after each
      (`SITE_EVAL_PAUSE_S`), 600 model calls a night (`SITE_EVAL_MAX_CALLS`), a 4-hour
      window (`SITE_EVAL_WINDOW_MINUTES`) from 01:30 on the cluster clock
      (`SITE_EVAL_START`), and an end to the night after three failed calls in a row
      (`SITE_EVAL_STOP_AFTER_FAILURES=3`). *As built in this change; awaits the
      maintainer's decision:* the bounds. `SITE_EVAL_CONCURRENCY` is 1..4 and applies to
      answers only: above 1 the night asks a batch of at most that many answers, counts every
      answer of the batch against the ceiling before it asks any, pauses in each answer's
      slot after its call, and writes the units and counts their failures in row order, so up
      to that number less one answers of the batch in which a stop falls were already made.
      Four is the cap because the night shares the model and its gateway key with the serving
      users. Question generation stays one call at a time at every value: its sample order,
      de-duplication and stop at the wanted rows are sequential in the shared generator. A
      value above the night's own agent's `REQUEST_MAX_CONCURRENT` (when that is set) does
      not load: the agent would refuse the extra answers, and each refusal would count as a
      failed call. `SITE_EVAL_STOP_AFTER_FAILURES` is 1..10: 1 ends the night at the first
      failed call; above 10 a model that fails every call would be asked ten times, each a
      full timeout and a pause, first. Question generation and asking pass the same gate: every call
      of either step is paused after, counted against the ceiling as an upper bound before
      it is made, and counted toward the three in a row, whatever step they fall in. No
      call is retried. Keys and ranges:
      [docs/deploy.md](../deploy.md#scheduled-site-evaluation). *As built in this change;
      awaits the maintainer's decision:* the ceiling's smallest accepted value, 100, the
      rehearsal's upper bound with streaming and selection on (96), so that every accepted
      ceiling can make progress. At these defaults (`LLM_STREAM` off, selection on) a
      200-row comparison takes 4 nights after the rehearsal at a usable-question rate of
      0.5, 5 at 0.25 and 9 at 0.10, while a call takes less than about 22 seconds (above
      that the window ends the night first).
  12. **Records** *(as built in this change; awaits the maintainer's decision)*. Every
      night ends with one terminal record (ran, failed, skipped or idle, with a reason from
      a closed list). `idle` is a night with nothing to do that spends no call (its plan is
      finished, or it waits under decision 15) and exits 0; it is never counted as failed.
      A model listing that was read and does not name the reasoning model is its own reason,
      `model_not_listed`, apart from `model_unreachable`. The receipt and the page count
      ran, failed, skipped and idle nights apart, one line each. Unit rows, ledger, page and receipt are built from an allow-list of
      numbers, identifiers, digests and closed words. Question text exists only in the
      generated-question files on the claim (mode 0600). No answer, excerpt or prompt
      text is stored anywhere. The page goes to the pod's log and the receipt to its
      termination message; a read-only status command shows both. Nothing is copied out of
      the gap by the product.
  13. **The first run under a release is a rehearsal** *(as built in this change; awaits
      the maintainer's decision)*. It performs every step of a night at the smallest
      size. Until one has passed, every run is a rehearsal, and a Job started by hand
      (the rehearse command creates one) only ever rehearses, so the check can be made and repeated
      while the operator is present and can never spend a night.
  14. **Usage record** *(not built)*. A per-night snapshot of the serving agents'
      `/metrics` is a later concern.
  15. **Waiting is left without a person** *(as built in this change; awaits the
      maintainer's decision)*. After two comparisons in a row under one identity end too
      small, nights wait `idle` / `idle_gold_too_small` and make no call. After six such
      nights, the next night opens one probe comparison: if 20 answered passages keep no
      usable row it closes too small again (40 counted calls for those passages at the defaults) and
      the wait starts over; otherwise it runs on as an ordinary comparison. A model fault
      never starts the wait: failed calls do not count toward a comparison being too small
      (decision 7).
- **Consequences:**
  - A second reader of the corpus exists while a night runs. Data disposal refuses while
    the CronJob exists or an evaluation pod has not ended
    ([docs/deploy.md](../deploy.md#scheduled-site-evaluation)).
  - The evaluation shares the platform's model endpoints with users, within decision 11.
    A separate gateway key for it is requested from the platform; without one it uses the
    agent's.
  - A value the evaluation may recommend must be an operator key. A setting without a key
    can be measured only after it has one.
  - Tool-directed research is not evaluated by this pod: a scheduled run has no
    signed-in user and would share the sources' quotas
    ([ADR-0017](0017-tool-directed-research.md)). The pod is a batch pod, not part of
    that stage, so ADR-0017's stage limits do not bind it.
  - Generated questions on the claim are not feedback content: none is taken from a
    user, a chat or the feedback store ([ADR-0005](0005-answer-feedback-data-boundary.md)).
  - Turning the key off removes the CronJob and keeps the claim; nothing runs again until
    the next scheduled start after it is turned on.
  - Verification: the scheduled-evaluation row of
    [live-stack](../live-stack.md#verification-minimums).
- **Alternatives considered:** request overrides on the serving agent (rejected: a field
  per arm on the public routes, and evaluation traffic in admission, metrics and
  feedback); a second Deployment per arm (rejected: objects and rollouts that need an
  operator); applying a winning value automatically (rejected: a measured key leaves the
  configuration the release was evaluated with, and that is a person's decision); storing
  results in the corpus, on an agent route or in the site repository (rejected: a writer
  credential, a serving surface, or a push token); a night keyed by calendar date
  (rejected: a replaced pod or a run crossing midnight would get a second window and a
  second ceiling); a rehearsal flag (rejected: a flag could start a full night by hand).
