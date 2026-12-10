# ADR-0001: Baseline decisions adopted from architecture.md

- **Status:** accepted. Status note 2026-12-10: "Splunk stays system of record
  (context in, not crawl)" is amended for one caller by
  [ADR-0017](0017-tool-directed-research.md) (C4): the default-off
  tool-research Splunk search reads fixed SMF templates through the template
  gateway of [ADR-0015](0015-splunk-gateway-over-splunk-mcp.md) at question
  time. Its rows serve one answer and are never cached, indexed or stored, so
  Splunk stays the system of record and nothing is crawled.
  `docs/architecture.md` is updated in the same change.
- **Context:** First implementation; architecture.md §4 locks these.
- **Decision:** Qdrant OSS (vendored Helm, `*-unprivileged` image) on RWO block
  storage; PyMuPDF parser; `.pdx`/`.idx` ignored; FastEmbed BM25 for sparse;
  RRF fusion (local, weighted) until an eval set exists; reasoning model only
  for `/v1/answer`; corpus never leaves the enterprise; Splunk stays system of
  record (context in, not crawl).
- **Consequences:** superseding any of these requires a new ADR and an update
  to architecture.md in the same PR.
