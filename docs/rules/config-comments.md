## Comments in configuration and code

A comment says why the thing is the way it is now: the reason for a value, a constraint, what to know before changing it.

- **No change history** ("changed from A to B on <date>", "used to be…"). History belongs in commit messages and PR descriptions, decisions in ADRs, work in issues; a comment may cite their numbers.
- **When you change a value, rewrite the comment beside it** so it gives the new value's reason; don't append a history line below.
- **A history comment you touch** is folded into one "why" sentence; there is no separate cleanup PR.
