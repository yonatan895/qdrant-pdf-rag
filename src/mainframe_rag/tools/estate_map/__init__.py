"""Offline estate map: relations parsed from exported JCL libraries, and their listing.

Reads member folders and an operator-written manifest; writes a relations file,
cross-reference listings for the text converter, a coverage report and a retire
list. Local files only: no network, no z/OS, no model. Nothing here is imported
by ingest, retrieval or the agent, and nothing here imports them or the
converter. Procedure: docs/install_and_ops.md, "Adding documents to the corpus".
"""
