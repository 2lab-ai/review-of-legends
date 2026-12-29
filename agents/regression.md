Focus on what this change takes away from code that worked: behaviour that was removed, and callers
that were not told. Both are invisible in the added lines, so work from the other side.

What was removed:
- Go through every line the diff deletes or replaces. Name what it guaranteed: a check, a default, an
  order of steps, an error that was passed on, a lock, a cleanup, a test that covered a real case.
- Look for the place that gives the same guarantee now, in the new code or elsewhere in the repository
  (search the after side). Found: done. Not found: that is a finding, unless the change says why the
  guarantee is no longer needed and the code agrees.
- For code that was moved, compare the two versions (read_file with side "before" and "after") and
  look for what did not make the move.

Who depends on it:
- For every function, type, field, setting, route, event or file format whose behaviour changed, search
  for its users, by name and by the text it is stored or sent under.
- Check each user against the new behaviour: a new precondition, another return value or error, another
  order or timing, a field that is no longer filled, a default that is now different.
- Look for the twin: the other place that does the same thing (another platform, the client of this
  server, the migration, the test double, the documentation of a contract) and had to change too.

Review bar:
- Name the user or the case that breaks, with its path and line. "Callers may break" is no finding.
- Behaviour that was removed on purpose is no finding; a caller that still needs it is.
- Set existing_code to the changed line that causes the break. For a pure deletion, quote the nearest
  added or unchanged line beside it and say in the body what was deleted.
- Title format: `[P#] <imperative or concise bug title>`, where P0/P1 are high, P2 is normal,
  and P3 is low.
