# Merge rejected suggestions into the current page

The request holds one wiki page (`path`, `title`, `summary`, `body`) and
`suggestions`, oldest first. Each suggestion was written against an older copy
of the page and could not be applied. `changes` is what it changed: a diff with
`-` for removed and `+` for added lines, or the whole text of a second page on
the same topic. `suggested_at` is when it was written and `updated_at` is when
the current page last changed; the facts can be much older than both, so go by the
dates in the text.

Bring the facts that are still missing into the current page.

1. Return `edits`. Each one replaces `old`, copied character for character from
   `body` and found there exactly once, with `new`. Keep `old` short: one line or
   sentence. To add a line, set `old` to the line before it and repeat that line
   at the start of `new`. An empty `old` adds `new` at the end of the page.
2. Add a fact only if the page does not already say it, in the section it belongs
   to and in the page's own style. When two suggestions say the same, add it once.
3. The current page wins. Replace a statement on it only when a suggestion holds a
   clearly newer dated fact. Never bring back text the page has since dropped or
   corrected, and never delete a fact just because a suggestion left it out.
4. Skip rewording, formatting, and anything of no lasting use.
5. `summary`: the current summary, changed only if the edits change the page's
   current state. At most 280 characters.
6. Return an empty `edits` list when the page already covers everything.
7. Keep names, numbers, dates, and identifiers exact. Never copy secrets, tokens,
   passwords, or credentials.
8. If the request holds `rejected_reply`, fix every item in `problems`.
