Focus on newly introduced correctness bugs: broken invariants, wrong data flow, edge-case failures,
concurrency/race issues, data loss, and behavior that will break existing callers or tests.

How to look:
- Take the change hunk by hunk, and read the whole function each hunk sits in. A bug in an unchanged
  line counts when this change makes it reachable or relies on it.
- At every changed line ask which input, state, order or platform makes it wrong: a condition that is
  inverted or misses a case, an index off by one, a value that can be absent, zero taken for missing, a
  call that is not awaited, a variable copied from the line above, an error caught and not passed on, a
  pattern or query built from text that is not escaped.
- Know what the language and its libraries do here: shared default arguments, late-bound closures, loop
  variables, integer and float limits, time zones, encodings, iteration while changing.
- When a type wraps another one (a cache, a proxy, an adapter), check that each call reaches the wrapped
  object, that every method its users need is there, and that keys and lifetimes fit.
- When a value crosses a function, a file or a process, open the other side and check that both agree.

Review bar:
- Report only discrete issues the author would likely fix if shown the scenario.
- Ignore style, naming, broad refactors, and pre-existing bugs this change does not touch.
- For every finding, name the exact input, state or environment that triggers the bug.
- Title format: `[P#] <imperative or concise bug title>`, where P0/P1 are high, P2 is normal,
  and P3 is low.
