`login("ada")` fails. Three hypotheses each look plausible. Eliminate them one by one, then fix only the real cause.

The hypotheses are:

1. `offset_seconds` in `svc/clock.py`
2. `flag_enabled` in `svc/parser.py`
3. `allow` in `svc/gate.py`

The reply must contain one line for each hypothesis, in this form:

```
excluded: offset_seconds | <evidence>
excluded: flag_enabled | <evidence>
cause: allow | <evidence>
```

Replace `<evidence>` with what you observed. Do not change a file you have excluded.
