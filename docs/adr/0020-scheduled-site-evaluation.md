# ADR-0020: Scheduled evaluation at a site (the product measures itself; it never applies)

- **Status:** Proposed. On 2026-12-08 the maintainer decided four points, and only these
  are decided; each is quoted where it applies and marked *decided by the maintainer,
  2026-12-08*: (1) unreviewed generated questions are asked and scored for ranking only;
  (2) a result is only a candidate recommendation for a site key he applies by hand;
  (3) he reviews the sealed check set at his next visit; (4) the load defaults, each a
  site key: one call at a time, a 2-second pause, 600 model calls a night, a 4-hour window
  from 01:30, stop after three failed calls in a row. Everything else below, every
  decision's own text and the alternatives included, is as built in this change and awaits
  his decision, or is marked not built. Accepting it enables nothing: the evaluation is off
  by default and one operator key turns it on.
- **Context:** quality, effort and budget are decided on the site pod against the site's
  own models ([ADR-0019](0019-retire-colab-pipeline.md)). The site procedure in
  [docs/eval.md](../eval.md#at-a-site) needs an operator to change a key and redeploy the
  serving agent for every arm, and a person on site for every session. A site without
  such a person learns nothing between visits. Three numbers can only be measured there:
  how many usable questions its model writes from its manuals, how many answers differ
  between two identical runs, and how long a call takes.
- **Decision** (each item as built in this change and awaiting the maintainer's decision
  unless it says otherwise):
  1. **One scheduled batch pod** *(as built)*. With `SITE_EVAL_ENABLED` the chart renders
     one CronJob and one claim, both named `rag-site-eval`. The pod runs the agent image
     with the agent Deployment's environment (one shared template, so there is one env
     list) and no API token. Of that list's Secret references it keeps only an allow-list:
     the read-only Qdrant key and the gateway's three model keys, the ones its own agent
     process calls with. No integration credential (feedback, z/OS bridge, Pipe secret,
     trace export) reaches the pod, and a reference added to the shared list later is left
     out until it is named. Off renders nothing. The deploy starts no run.
  2. **A night is a Job** *(as built)*. Its key is the Job's name, read from the pod's own
     `job-name` label. A Job the CronJob created is named after its scheduled minute
     (`rag-site-eval-<minutes since the Unix epoch>`); any other name is a Job started by
     hand. The window is the scheduled one and the call ceiling covers every pod of the
     Job, so a replaced pod or a change of date restarts neither. An exclusive advisory
     lock on the ledger is held for the life of the process. A second process exits 3 at
     once and writes nothing, not even a terminal record. The Job ignores disruptions, so
     the night bounds its own pods: at its fifth start it ends `failed` / `interrupted`
     without a call.
  3. **State is derived from append-only files** *(as built)*. The ledger, each night's
     call and unit files and the generated-question parts on the claim are the only state.
     No status file, no lock file, and the night deletes nothing. A unit already on file is
     never asked again, a finished night run again changes nothing, and a night killed at
     any write is finished by the next run of the same Job.
  4. **Its own agent process** *(as built)*. The pod starts an
     agent process on its loopback interface with the serving environment and asks it.
     It never sends a request to the serving agent and no request field is added for it.
     Feedback, metrics, trace export, z/OS reads and tool research are off in
     that process: one function sets each switch off and removes every other variable of
     its family (a tool list, an endpoint, a key), and the expected start-up list is read
     from that same environment, so a site with any of them on still runs its nights.
     Research mode stays as served (it adds model calls only to a request that asks for
     it). The process's own start-up list must equal the expected list; a configuration
     that does not load ends the night `failed` / `config_mismatch` with its record.
     An arm's candidate run is a process started with the serving environment plus exactly
     the arm's operator keys (the arm replaces a site value of the same key); its start-up
     list must be the serving list with exactly those keys changed, or the comparison
     closes void (`config_mismatch`). The keys an arm may set are one allow-list
     (`src/mainframe_rag/eval/site_arms.py`), one entry per key, shared by the night and
     validate; no integration (tool research, z/OS reads, feedback) is on it, so neither
     the pod's environment allow-list nor any NetworkPolicy changes for an arm. A
     research-mode arm asks over `/v1/chat` with research mode in the request, the only
     route that runs it. Each run is charged at what its own process can send.
  5. **Read-only** *(as built)*. It reads the published corpus and calls the model
     endpoints. It writes only to its own claim. It changes no key, collection, alias or
     deployment.
  6. **It recommends; a person applies** *(as built)*. Decided by the maintainer,
     2026-12-08: a result is only a candidate recommendation for a site key he applies by
     hand. As built: a recommendation is a line on the page naming the operator keys and
     values and the evidence beside them, labelled ranking evidence only; no code path
     applies one, and the night writes no operator file, ConfigMap, Secret or values file
     and calls no cluster API.
  7. **Gold** *(as built)*. Questions are generated in the gap by the reasoning model from
     stored passages, through the functions of
     [docs/eval.md](../eval.md#71-generated-gold-candidates) section 7.1, in small parts
     until the row count is reached. One batch serves one comparison and is not read for
     another. The row count of a comparison is fixed before its first answer. A comparison
     is too small (`gold_too_small`, void) only when the passages answered reach 12 per
     planned row with too few usable rows, or the sample order is spent. A failed call is
     never evidence about the corpus: a passage whose call failed is not answered, does
     not count, and once the order is spent is asked again, up to three times in all
     (one that failed every time is set aside, so a passage the model can never answer
     cannot keep a comparison open for ever). At 12 per row a 200-row comparison
     completes at a usable-question rate of 0.10 (2,400 passages, 240 expected rows).
  8. **What unreviewed generated questions support**. Decided by the maintainer,
     2026-12-08: unreviewed generated questions are asked and scored for ranking only, and
     a result is only a candidate recommendation for a site key he applies by hand. As
     built: they are asked through the night's own agent process and scored by whether the
     answer cites the passage the question was written from, with structural guards, to
     compare runs on the same rows; never a pass rate, a release default, or a comparison
     between models or sites. It supports no claim about questions that should be
     declined. Every golden reader's refusal of unreviewed generated rows is unchanged.
  9. **A comparison** *(as built)*. One batch of rows under one identity: release, corpus
     build, reasoning model id, serving settings away from default, row count. A changed
     identity closes the open comparison void. In this change a comparison is the serving
     configuration against itself (runs `base-1` and `base-2`), which measures how many
     answers differ between two identical runs and the smallest difference a comparison of
     that size could find. A comparison's sample order is seeded by its number, which
     counts comparisons only. With arms (`SITE_EVAL_ARMS`) each comparison is one arm,
     run `base-1`, `candidate`, `base-2` on the same rows; an arm the rows do not show
     closes void (`arm_not_shown`), one the site cannot run is skipped
     (`arm_not_applicable`), one whose candidate answered nothing on three nights closes
     void (`arm_not_runnable`), and an arm is not run twice under one identity. Unset or
     `none` runs no arm, as the release before arms did; `default` runs the release list.
     *Proposed, pending the maintainer* (built with the design study's values, each in one
     place): the evidence a recommendation needs (`VERDICT_*` and `GUARDS` in
     `eval/site_night.py`: the paired interval of `eval.statistics` clear of zero against
     both baseline runs, an exact one-sided sign test at or below 0.05, at least 10 rows
     that differ, no guard worse against either run, the arm shown in the rows; false
     recommendations per arm with no true gain, simulated at 200 rows: 0.50%, upper bound
     0.85%, when each run flips rows independently, and about 2 to 3% (2.2% here, 2.6% pooled
     over 6,000 trials in review; about 12 to 15% for at least one of the six release-list
     arms) when the arm only reshuffles which rows cite and the two baselines agree; the
     number of differing rows varies between comparisons, and with exactly 20 the rate is far
     lower), and the
     release list run when the key is `default` (`DEFAULT_ARMS` in `eval/site_arms.py`:
     depth 32; expansion off at depth 32; selection off; three chunks per manual; both
     efforts low; both efforts xhigh).
  10. **Confirmed needs a named reviewer** *(not built)*. Decided by the maintainer,
      2026-12-08: he reviews the sealed check set at his next visit. Proposed: a sealed
      check set of 20 to 30 rows, generated once and reviewed through the existing
      spot-check commands, would confirm an arm that already won on a fresh batch; every
      read would be a recorded use, and after the registered number of uses the set would
      be spent. Without a reviewed set no recommendation is labelled *confirmed*. The
      night writes no sealed set, and no rehearsal or comparison row can enter one.
  11. **Load**. Decided by the maintainer, 2026-12-08, each a site key: one call at a time
      (`SITE_EVAL_CONCURRENCY=1`), a 2-second pause (`SITE_EVAL_PAUSE_S`), 600 model
      calls a night (`SITE_EVAL_MAX_CALLS`), a 4-hour window (`SITE_EVAL_WINDOW_MINUTES`)
      from 01:30 (`SITE_EVAL_START`, on the cluster clock), stop after three failed calls
      in a row (`SITE_EVAL_STOP_AFTER_FAILURES=3`). Each limit holds at whatever value its
      key is set to. As built, and awaiting his decision, the rest of this item:
      - *One gate.* Every generator call and every answer of every step (the rehearsal,
        question generation, answers) passes one gate before it starts. It refuses a call when the failed calls
        in a row have reached the key, when the window has ended (no call starts at or
        after its end), or when the call's upper-bound cost would pass the ceiling. With
        `f` failed calls in a row, at most key − `f` calls are in flight, so the count
        never passes the key at any concurrency; at concurrency 1 it is the plain count in
        a row. Calls admitted together may finish in any order: a batch with a success
        leaves its failures as the count in a row, a batch that failed entirely adds to it.
      - *Charged before it starts.* The admitted calls are charged in the night's call file
        before any of them starts, and settled when they end. A killed pod can lose the
        result of a charged call, never make an uncharged one, so the calls of a night,
        over every pod of it, never pass the key when prompts fit (see *What a call is* for
        trimmed prompts). A charge without a settlement counts as
        that many failed calls in a row: an unsettled batch of w answers adds w, so a kill
        during a batch that reaches the stop (any batch or agent start at a stop of 1) ends that night as
        `endpoint_pressure`. A kill loses at most one part of generation
        (10 passages at their upper bound, 20 calls at the defaults) or one batch of
        answers (concurrency × the calls one answer can make, 4 at the defaults) or one
        agent start (1 call).
      - *What a call is.* A generator call is one completion. An answer is one request to
        the night's own agent process, charged at the model calls it can make when its
        prompt fits (selection when on, one prompt count when the agent can count through
        a completion, the streamed answer and its one recovery request: 4 at the defaults,
        5 with `LLM_STREAM`); the pause follows the answer, not each request inside it.
        The agent counts through a completion under `LLM_TOKEN_COUNT_SOURCE`
        `completion_usage`, and under `auto` once `/tokenize` is found not served; the
        night cannot know which beforehand, so under `auto` it charges the count even
        where the gateway serves `/tokenize` (one call per answer and one per agent start
        more than that gateway receives as completions). Under `auto` each agent process
        start is charged one call (its start-up count), through the same gate and with no
        pause after it; a start that returns leaves the failed calls in a row as they were
        (it is no evidence that the endpoint recovered). A `/tokenize` request, the
        start-up probe included, is not a completion and is not charged. A prompt the agent must trim adds one uncounted 1-token count
        request per trim round, up to the agent's own round limit (4 + 2 per packed
        excerpt): the ceiling is exact in model requests when prompts fit, and not
        otherwise.
        The model calls inside an answer (selection, the agent's prompt counts, the answer
        and its recovery) are the agent's: its process, start-up included, is killed
        (SIGKILL to its process group) at the window's end, so none of them starts after
        it; an answer cut there is not asked (no unit, not a failed call, its charge
        stays) and a later night asks it. A failed answer counts one toward the stop
        however many of its calls failed.
        The agent's embedding and rerank requests, its start-up checks other than the
        prompt count, the model listing and the store reads are not completions and are not
        counted; the listing and the store are read only when the window is open, and an
        agent process starts only when the gate would admit its start and its first answer.
      - *No call is sent twice by a transport.* The reasoning-model clients (the
        generator's and the agent's) have no transport retries; the agent's embedding,
        rerank and store clients retry only a connection that was never made
        (`HTTP_CONNECT_RETRIES`), so no request is sent twice. A failed call is never
        made again by the night: a failed answer is a unit on file, and a passage whose
        call failed is a new call, gated, only after the sample order is spent.
      - *A generator call in flight at the window's end* may finish; answers in flight are
        cut there. A generated question is read within `ANSWER_TIMEOUT_S` per frame, with
        no total the night enforces; with `LLM_STREAM` its one recovery request can start
        after the end (one request at most: generation is one call at a time). The Job's
        deadline is the window plus 20 minutes; a call still in flight then is killed with
        the pod:
        its charge is on file, the night has no terminal record, and the next night records
        it `interrupted`.
      - *Bounds.* `SITE_EVAL_CONCURRENCY` is 1..4 and applies to answers only; four is
        the cap because the night shares the model and its gateway key with the serving
        users. Question generation stays one call at a time at every value: its sample
        order, de-duplication and stop at the wanted rows are sequential. A value above
        the night's own agent's `REQUEST_MAX_CONCURRENT` (when that is set) is refused by
        validate and does not load: the agent would refuse the extra answers.
        `SITE_EVAL_STOP_AFTER_FAILURES` is 1..10: above 10 a model that fails every call
        would be asked ten times, each a full timeout and a pause, first. The ceiling's
        smallest accepted value is 102, the rehearsal's upper bound with streaming,
        selection and prompt counts through completions on (20 passages × 4, 4 answers × 5,
        2 agent starts × 1), computed by the night's code, so that every accepted ceiling
        can make progress.
      - *Nights.* At the defaults (`LLM_STREAM` off, selection on) a 200-row comparison
        takes 4 nights after the rehearsal at a usable-question rate of 0.5, 6 at 0.25 and
        9 at 0.10, while a call takes less than about 22 seconds; with `LLM_STREAM` on, 6,
        9 and 16. Above that the window ends the night first.
      Keys and ranges: [docs/deploy.md](../deploy.md#scheduled-site-evaluation).
  12. **Records** *(as built)*. Every night ends with one terminal record (ran, failed,
      skipped or idle, with a reason from a closed list). `idle` is a night with nothing
      to do that makes no model call (it reads the model listing and the store once to
      decide; its plan is finished, or it waits under decision 15) and exits 0; it is never
      counted as failed. A model listing that was read and does not name the reasoning
      model is its own reason, `model_not_listed`, apart from `model_unreachable`. The
      receipt and the page count ran, failed, skipped and idle nights apart, one line each.
      Unit rows, call files, ledger, page and receipt are built from an allow-list of
      numbers, identifiers, digests and closed words. Question text exists only in the
      generated-question files on the claim (mode 0600). No answer, excerpt or prompt text
      is stored anywhere. The page goes to the pod's log and the receipt to its termination
      message; a read-only status command shows both. Nothing is copied out of the gap by
      the product.
  13. **The first run under a release is a rehearsal** *(as built)*. It performs every step
      of a night at the smallest size: up to 20 passages drawn from a sample order seeded
      by the night's own name, 2 kept, each asked in both runs through the gate. Until one
      has passed, every run is a rehearsal, and a Job started by hand (the rehearse command
      creates one) only ever rehearses, so the check can be made and repeated while the
      operator is present and can never spend a night. A failed rehearsal is followed by
      one over other passages the next night. Its asking ends only at the stop key (or the
      window or the ceiling); it passes when every answer it asked was answered. A
      rehearsal that kept no row from passages it answered is too small; one whose
      generator calls failed is the model's fault (`endpoint_pressure`), not evidence
      about the corpus. After two rehearsals in a row under a release are too small, nights
      wait `idle` (its own count, `phase` rehearsal) and after six of them the next
      night rehearses again: the same idle-then-try-again state as decision 15. The
      rehearsal's outcome cannot choose a comparison's rows: its sample orders are seeded
      in a range no comparison number reaches, its rows are comparison 0, which no
      comparison reads, and a failed rehearsal writes no comparison record, so the next
      comparison's number (its seed) does not move. Simulated over 120 generated corpora
      per usable-question rate, every corpus with a usable passage opens its first
      comparison ([docs/eval.md](../eval.md#scheduled-evaluation-at-a-site)).
  14. **Usage record** *(not built)*. A per-night snapshot of the serving agents'
      `/metrics` is a later concern.
  15. **Waiting is left without a person** *(as built)*. After two comparisons in a row
      under one identity end too small, nights wait `idle` / `idle_gold_too_small` and
      make no model call. After six such nights, the next night opens one probe
      comparison. While it has kept no row it may make 20 passages' worth of calls (40 at
      the defaults, 80 with `LLM_STREAM`) over every night and pod of it: if 20 answered
      passages keep no usable row it closes too small; if its calls are used up first it
      closes void (`call_ceiling`, a failed call being no evidence) and the wait starts
      over either way; once it keeps a row it runs on as an ordinary comparison. A model
      fault never starts the wait: failed calls do not count toward a comparison being too
      small (decision 7).
- **Consequences:**
  - A second reader of the corpus exists while a night runs. Data disposal refuses while
    the CronJob exists or an evaluation pod has not ended
    ([docs/deploy.md](../deploy.md#scheduled-site-evaluation)).
  - The evaluation shares the platform's model endpoints with users, within decision 11.
    Without a separate gateway key it uses the agent's; asking the platform for one is the
    maintainer's call (not requested).
  - A value the evaluation may recommend must be an operator key. A setting without a key
    can be measured only after it has one.
  - Tool-directed research is not evaluated by this pod: a scheduled run has no
    signed-in user and would share the sources' quotas
    ([ADR-0017](0017-tool-directed-research.md)). The pod is a batch pod, not part of
    that stage (as built, awaiting the maintainer's decision).
  - Generated questions on the claim are not feedback content: none is taken from a
    user, a chat or the feedback store ([ADR-0005](0005-answer-feedback-data-boundary.md)).
  - Turning the key off removes the CronJob and keeps the claim; nothing runs again until
    the next scheduled start after it is turned on.
  - Verification: the scheduled-evaluation row of
    [live-stack](../live-stack.md#verification-minimums).
- **Alternatives considered** (as built; awaiting the maintainer's decision): request
  overrides on the serving agent (rejected: a field per arm on the public routes, and
  evaluation traffic in admission, metrics and feedback); a second Deployment per arm
  (rejected: objects and rollouts that need an operator); applying a winning value
  automatically (rejected: a measured key leaves the configuration the release was
  evaluated with, and that is a person's decision); storing results in the corpus, on an
  agent route or in the site repository (rejected: a writer credential, a serving surface,
  or a push token); a night keyed by calendar date (rejected: a replaced pod or a run
  crossing midnight would get a second window and a second ceiling); a rehearsal flag
  (rejected: a flag could start a full night by hand); a rehearsal over the same passages
  every night (rejected: a sample with no usable passage would fail for ever).
