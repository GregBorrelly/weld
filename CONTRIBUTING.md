# Contributing

Weld is built mostly by itself: items in [BACKLOG.md](BACKLOG.md) are planned, built, judged and merged by
`weld start`. People are welcome too.

**The most useful thing you can send is a run that went wrong.** Open an issue with the run's report
(`weld report RUN-ID`) and what you expected. A judge that passed something broken, or failed something good, is
worth more than a feature request.

To change the code:

```bash
git clone https://github.com/GregBorrelly/weld && cd weld
python3 -m unittest discover -s tests -q     # Python 3.11+, git; nothing to install
python3 -m weld demo                         # a whole run on a throwaway project, no tokens spent
```

- Standard library only. A pull request that adds a dependency needs a very good reason.
- A change comes with a test that fails without it. Tests that only check a string exists in the source are not
  tests of behaviour.
- `weld/prompts/evaluator.md` is the judge's instructions. A change to it must come with `weld exam` results from
  before and after.
- Known rough edge: a handful of older tests about "today's" totals fail in the minutes after local midnight.
