"""Word procedure documents into one unified Markdown form, outside ingest.

extract (.docx -> lines.json) -> propose (lines -> roles.txt) -> render (lines + roles ->
NAME.md + NAME.report.json) -> check (the word check). Standard library only; local files
only. The roles file is the only input that carries judgement. Procedure and format:
docs/install_and_ops.md, "Adding documents to the corpus".
"""
