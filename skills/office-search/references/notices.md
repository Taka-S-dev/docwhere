# What a search could not see (office-search)

Read this when a notice's meaning is unclear, or the user asks whether everything was
searched. Each entry of the search JSON's `notices` is `kind`, `say` (a sentence for the
answer), and sometimes `ask` (a question to ask once per conversation), `then` (the command
that does what `ask` offers) and `first` (say it before the answer, not after). The fields
below stay in the JSON beside it, for the details.

| kind | when | fields |
|---|---|---|
| `excluded_root` (first) | the folder searched is itself inside an exclusion: nothing in it was searched | `excluded_roots` |
| `reading_incomplete` | files are still being read in the background | `reading` |
| `changed_kept` | files changed since they were read were searched as last read (`--keep-changed`) | `changed`, a hit's `changed_since_read` |
| `unreachable` | indexed folders not reachable now (a drive or share not connected): not searched at all | `unreachable` |
| `unlisted` | folders that could not be listed just now: what was read of them is searched, new files are not | `unlisted` |
| `unreadable` | files that could not be read at all (scanned PDFs, passwords, broken or too large files, given up after 3 minutes) | `unreadable`, `unreadable_count` |
| `partly_unreadable` | nothing found, and some files have pages no search reaches (scanned pages) | `partly_unreadable` |
| `excludes` | exclusion patterns left folders or files out of this search | `excludes` (`left_out` per pattern) |
| `disk_low` | the drive holding the index is nearly full: new and changed files are not read | `disk_low` (`free_gb`) |
| `once` | `--once`: when the folders leave the index, and which were already kept | `once` |
| `pictures_unread` | nothing found, and the files hold pictures whose words are not read | `pictures_unread` |

## Files not read yet

`reading` is always there; never take a missing field for a finished read. `complete` is true
once every file was read, null with `--no-update` (not checked). While it is false: `read` of
`files` were searched, `remaining` are not yet, `remaining_types` tells which kinds and
`about_seconds_left` how long reading should take. Legacy .doc/.ppt are converted through
Office, about a second each, unless read without Office.

The `then` command is the same search with `--wait-all`, which waits until every file is read
(stderr gets a progress line every 10 seconds). `docwhere status` shows the reader's progress,
`docwhere index --stop` stops it (what it read is kept; the next search continues).

## Files changed since they were read

A document edited since docwhere read it often still says the same thing on the question
asked, so the user is asked before waiting for it to be read again. `changed` has `count`,
`kept` and the first `files`; a hit from such a file has `changed_since_read: true`, and the
notice names it. The `then` command is the same search without `--keep-changed`; after a yes,
leave that option off for the rest of the conversation. After a no, keep passing it and do not
ask again. A new conversation asks again.

## Exclusions

`excludes` lists the patterns that applied to the searched folders, each with `left_out`, the
folders and files it kept out of this search (`null` with `--no-update`). The notice asks only
when nothing was found; its `then` removes the patterns for good and searches again, so say
that in the question if the user may want them back (see `references/exclude.md`).
