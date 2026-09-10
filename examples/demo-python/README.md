# demo-python

A sample project for exercising TestGuard end to end.

```bash
testguard run examples/demo-python          # green: becomes the baseline
```

Then introduce a regression and run again:

```bash
sed -i '' 's/^BROKEN = False/BROKEN = True/' examples/demo-python/src/calculator.py
testguard run examples/demo-python          # reports test_subtract as a NEW failure
```

Or a performance regression, which a pass/fail count would miss entirely:

```bash
sed -i '' 's/^SLOW = False/SLOW = True/' examples/demo-python/src/calculator.py
testguard run examples/demo-python          # test_summarize flagged as slower
```

Reset with `git checkout examples/demo-python/src/calculator.py`.
