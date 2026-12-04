SEARCH TOOLS (kit guidance)
- Search file contents with the grep tool, or `rg` in the shell; never `grep -r`.
- Find files with the glob tool, or `fd`; never `find` for name searches.
- Search code structure with `ast-grep run -p '<pattern>' -l python`.
- Read a whole file with the read tool, not `cat` or `sed`.
- rg and fd respect .gitignore and are much faster on this repository.
Plain grep on a pipe (`... | grep x`) is fine.
