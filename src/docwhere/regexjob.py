"""Regular expressions matched in a process of their own (see search.match_apart).

Python's re takes no time limit, and a pattern that repeats a repeat, such as (a+)+$, can run
for hours on one section. Run here, the search waits only so long and then ends the process.

Reads one JSON object from stdin: "patterns" (normalized already), "seconds", and either "db"
and "ids" (sections of the index) or "texts". For each one a pattern matches it writes a line
[key, [[count, first strings matched], per pattern], whether a pattern matches the heading],
and last ["end", "all"], or ["end", "deadline"] when the time ran out between two.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from collections.abc import Iterator
from pathlib import Path

SHOWN = 5  # distinct strings sent per pattern: as many as a hit keeps (search.MAX_SHOWN_MATCHES)


def _items(job: dict) -> Iterator[tuple[int, str, str]]:
    if "texts" in job:
        for n, text in enumerate(job["texts"]):
            yield n, text, ""
        return
    con = sqlite3.connect(Path(job["db"]).as_uri() + "?mode=ro", uri=True)
    try:
        ids = job["ids"]
        for i in range(0, len(ids), 900):
            batch = ids[i : i + 900]
            for key, title, crumb, body in con.execute(
                f"SELECT id, title, crumb, body FROM chunks WHERE id IN ({','.join('?' * len(batch))})", batch
            ):
                yield key, f"{title}\n{crumb}\n{body}", title
    finally:
        con.close()


def _found(pattern: re.Pattern, text: str) -> list:
    count, shown = 0, []
    for m in pattern.finditer(text):
        count += 1
        if m.group(0) and m.group(0) not in shown and len(shown) < SHOWN:
            shown.append(m.group(0))
    return [count, shown]


def main() -> None:
    job = json.loads(sys.stdin.buffer.read())
    patterns = [re.compile(p, re.IGNORECASE) for p in job["patterns"]]
    deadline = time.monotonic() + job["seconds"]
    out = sys.stdout
    for key, text, title in _items(job):
        if time.monotonic() >= deadline:  # a budget of 0 is spent at once, whatever the clock's tick
            out.write(json.dumps(["end", "deadline"]) + "\n")
            return
        found = [_found(p, text) for p in patterns]
        if any(count for count, _ in found):
            # written as found: what came before a section the search gave up on is kept
            out.write(json.dumps([key, found, any(p.search(title) for p in patterns)]) + "\n")
            out.flush()
    out.write(json.dumps(["end", "all"]) + "\n")


if __name__ == "__main__":
    main()
