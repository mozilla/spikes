# Dashboard JSON API contract

All endpoints are `GET`, return `application/json`, and are mounted under
`/dashboard/api/`.  Timestamps are ISO-8601 UTC strings ending with `Z`;
days are `YYYY-MM-DD` (UTC).  Numbers may be `null` when not computable.

Every response carries a `data_version` string (also its `ETag`) that only
changes when a scheduler run has produced new scores; a request with a
matching `If-None-Match` gets `304 Not Modified`, and the page skips its
re-render when the version it holds is unchanged.  Responses are gzipped
when the client accepts it.

Severities (ordered worst first): `major`, `spike`, `watch`, `drop`, `ok`.
`new`, `trend`, `storm` and `noise` are orthogonal boolean badges on a
row; `new` and `trend` flag it (it is listed) even at severity `ok`.

## Shared objects

### Score

```jsonc
{
  "day": "2026-09-02",
  "as_of": "2026-09-02T13:42:10Z",   // when the counts were fetched
  "partial": true,                    // day still in progress
  "elapsed_fraction": 0.57,           // F(as_of): share of the day's crashes usually in by now
  "observed": 8410,                   // crashes so far (partial) or for the day
  "expected": 8200.5,                 // expected so far (== expected_day when not partial)
  "expected_day": 21000.0,            // expected full day
  "excess": 210,                      // observed - expected (rounded)
  "ratio": 1.03,                      // observed / expected (null when expected == 0)
  "z": 1.2,                           // score, null if not scorable
  "confidence": 0,                    // 0..3 = number of thresholds (3/5/8 in |z|) passed
  "projected": 22100.0,               // observed / F(as_of); null when elapsed_fraction < 0.25
  "projected_lo": 21500.0, "projected_hi": 22800.0,
  "recent": {                         // last few hours; null only without hourly data
    "hours": 3, "observed": 1200, "expected": 1100.0, "z": 0.9,   // z null when the
    "excess": 100, "ratio": 1.09                                  // window is too small to score
  },
  "recent_reason": null,              // why z is null, e.g. "quiet: 3 observed, 2.4 expected (12h)"
  "installs": 5200,                   // distinct installs so far, null if unknown
  "expected_installs": 5100.0,        // expected installs so far (null without history);
                                      // assumes the day's usual installs/crashes ratio, which
                                      // understates distinct installs early in the day
  "z_installs": 0.4,                  // score of the install count; an upward severity
                                      // requires it to deviate too (one machine is one machine)
  "installs_ratio": 1.6,              // observed / installs
  "storm": false,                     // very few installs or >= 20 crashes per install:
                                      // a badge, never an alert (severity stays ok)
  "severity": "ok",                   // today's live state; the per-day floors (min crashes /
                                      // installs) are checked on the last 24 hours
  "is_new": false,                    // not seen above the cut in the previous 14 days
  "noise": false,                     // matches config/skiplist.json (never alerts)
  "since": null,                      // first time today the severity was >= watch
  "peak": null,                       // {"severity": "spike", "z": 7.1, "excess": 770, "at": "..."} while today
  "level": 20400.0,                   // de-seasonalised daily level
  "dispersion": 1.7,                  // robust scale of the residuals at expected_day
  "level_change_28": 1.05,            // level now / level 4 weeks ago, null if unknown
  "trend_z": 1.3,                     // z of the last two weeks vs. what the two weeks ending
                                      // four weeks earlier predict for them (null when that
                                      // window is unknown or its rate was under the crash floor)
  "trend": false,                     // trend_z >= the channel's learned trend bar and the
                                      // volume floors pass: a slow rise the daily z has
                                      // absorbed (level_change_28 says how much)
  "drivers": [                        // channel totals only: what explains the excess
    {"signature": "...", "excess": 700, "share": 0.89, "severity": "major",
     "noise": false, "installs": 4, "storm": true}
  ],
  "storm_share": 0.9,                 // totals only: share of the excess from storms
  "storm_driven": true                // totals only: >= 50 % from storms -> severity ok
}
```

### Row (a signature in a channel)

A `Score` plus:

```jsonc
{
  "signature": "libc.so.6 | cuEGLApiInit",
  "product": "Firefox", "channel": "nightly",   // present in cross-channel lists
  "series_id": 12,
  "socorro_url": "https://crash-stats.mozilla.org/search/?...",
  "bugs": [                                       // bugs whose crash signature is this one,
    {"id": 2069191, "created": "2026-09-04T02:09:30Z",   // newest first (bugs.py)
     "status": "NEW", "resolution": null, "summary": "Crash in [@ ...]",
     "source": "socorro",                         // or "bugzilla" (found by a search)
     "restricted": false,                         // true: Bugzilla hides the bug (id only,
     "after": true}                               //   listed for signed-in users only)
  ],                                              // after: filed for the spike (from the day
                                                  //   before it started, or since a recent
                                                  //   signature appeared); false: before it;
                                                  //   null: not flagged / filing time unknown
  "first_seen": "2026-09-01",
  "flagged_days": 2,                              // consecutive previous days with peak >= watch
  "yesterday": {"observed": 120, "expected": 98.0, "z": 1.1, "severity": "ok",
                "final": true},                   // or null
  "spark": {"dates": ["2026-08-06", "..."], "observed": [1, 2, 3], "expected": [1.1, 2.0, 2.9]},  // 28 days
  "flag": {                                       // what the row is shown as, or null:
    "severity": "major", "is_new": false,         // today's live state, or the worst state a
    "trend": false,                               // previous day reached, kept for
    "day": "2026-09-01",                          // `flag_window_hours` after the last run
    "since": "2026-09-01T09:12:00Z",              // that flagged it (so nothing vanishes at
    "at": "2026-09-01T23:57:00Z",                 // 00:00 UTC); the numbers are that day's
    "observed": 430, "expected": 98.0,
    "z": 12.0, "excess": 332,
    "peak": null                                  // {"severity", "z", "excess", "at"} when the
  },                                              // day stepped down from a higher severity
  "pings": Ping                                   // crash pings on the channel's latest processed
}                                                 // day, null on channels without crash pings
```

`Ping` is one day (or week) of a signature's or a channel's crash pings
(`pings.py`), for the major version the ingest sampled that day:

```jsonc
{"day": "2026-09-01",                 // rows and `pings.recent` only
 "crashes": 1234.5,                   // estimated crash pings; null when the signature was not among
 "below": null,                       // the day's largest ones: fewer than `below` then
 "sampled": 412,                      // pings processed (all of them when `exact`)
 "clients": 310,                      // distinct clients among them
 "exact": false,                      // true: every ping was processed (nightly, beta), not estimated
 "major": 150}                        // the version the ingest sampled
```

Lists, counts and sort orders use `flag` (a row whose `flag.day` is not
`day` carries yesterday's spike into today); `severity` and `is_new` stay
today's own state.  A row whose only flag is its trend has `flag.severity`
`ok`, `flag.trend` true and no `since` (a trend is the state of today's
model, not an event); a severity flag outranks it, and the row's own
`trend` stays true either way.

`bugs[].after` compares the bug's filing time with the start of the row's
*episode*: 00:00 UTC of the first day of the run of consecutive flagged
days ending on `flag.day` (followed 7 days back), less a day of grace, or
the day the signature first appeared when that is within the previous 14
days (a bug filed on a new crash's first report is about the spike it
grows into).  A row flagged only as a trend is judged against the start
of the four-week trend window (or its last spike when that is earlier): a
bug filed during the rise is about it, one from before is a known crash
rising again.  A row without a flag
is judged against its most recent spike of the last 30 days; the same
signature's spike in the channel's other scope counts too, the earlier
start winning, so both views of a channel agree and the verdict outlives
the flag window.  The
page shows the newest bug filed after the spike (green) or else the newest
bug (red), the others in a tooltip.

### Series block (charts)

```jsonc
"daily": {
  "granularity": "day",               // or "week" (buckets start on Monday)
  "start": ["2026-06-04", "..."],     // bucket start day
  "observed": [1, 2],                 // null for unknown days
  "expected": [1.1, 2.0],
  "lo3": [], "hi3": [],               // band at +-3 dispersions (watch threshold)
  "lo5": [], "hi5": [],               // band at +-5 (spike threshold)
  "z": [],
  "partial": [false, true, false],    // bucket still in progress (today's)
  "future": [false, false, true],     // forecast buckets past today, up to the next release
                                      // (else two weeks): observed null, expected and bands
                                      // from the model with a damped trend, redone every fit
  "projected": [null, 22100.0, null], // for partial buckets only
  "severity": ["ok", "spike", "ok"],  // per bucket, from z (no ratio gate for history)
  "pings": {                          // crash pings per bucket (Ping fields as arrays), null on
    "crashes": [], "below": [], "sampled": [], "clients": [],   // channels without them; null
    "exact": [], "major": [],         // where the ingest has not processed the day (today, future);
    "days": []                        // a week sums its processed days (`days` of 7), clients null
  }
},
"hourly": {
  "hours": [0, 1, "...", 23],
  "today": [638, 670],                // per UTC hour, null for future hours
  "yesterday": [601, 640],
  "expected_today": [640.0, 655.0],   // expected_day * hourly share
  "expected_yesterday": [],
  "in_progress_hour": 13,             // null when the day is complete
  "profile_source": "channel"         // or "own"
},
"model": {
  "level": 20400.0, "dispersion": 1.7, "c2": 0.0185, "history_days": 180,
  "components": {"weekly": {"active": true, "cycles": 25.7, "min_cycles": 3},
                 "cycle": {"active": true, "cycles": 6.4, "min_cycles": 3},
                 "yearly": {"active": false, "cycles": 0.49, "min_cycles": 2}},
  "factors": {"weekly": [1.13, 1.09, 1.10, 1.08, 1.03, 0.79, 0.77],
              "cycle": [/* 28 values */]},
  "today_factors": {"weekly": 1.13, "cycle": 0.97},
  "cycle_day": 12,                    // day 1..28 of the 28-day cycle
  "cycle_from": "calendar",           // what it counts: "calendar", or "release" (current and strict
                                      // scopes: days since the version's release, the rollout ramp)
  "borrowed": ["weekly", "cycle"]     // components taken from the channel (signatures; a strict
                                      // channel total takes "weekly" from the current scope's)
}
```

## Endpoints

### Version scope

Every endpoint below takes `scope=all` (default), `scope=current` (only
the version current on each day) or `scope=strict` (only the exact version
current on each day: 155.0.1, 156.0b3; see the README): the scopes are
separate series, fits and thresholds.  Rows and channels say which scope
they belong to (`"scope"`), and a `current` or `strict` channel says which
version it shows today (`"version": "155"`, `"140.15"` for ESR; `"156.0b3"`,
`"140.15.1esr"` in the strict scope).  The summary lists `"scopes"`, the
scopes the server collects; the page hides its switch when there is one.

### `GET /dashboard/api/summary`

```jsonc
{
  "now": "2026-09-02T13:49:00Z",
  "as_of": "2026-09-02T13:42:10Z",    // most recent data across channels
  "last_run": {"started": "...", "finished": "...", "status": "ok",   // ok|partial|failed|aborted|running
               "queries": 12, "failures": 0, "message": null, "lag_suspected": false},
  "data_health": {"status": "ok",     // ok|stale_local|stale_upstream|backfilling
                  "since": null, "detail": "..."},
  "thresholds": {"Firefox/release": {"watch": {"z": 4.3}, "spike": {"z": 9.8},
                                     "major": {"z": 27.1}, "drop": {"z": -6.2},
                                     "trend": {"z": 44.3}}},  // per channel,
                                      // learned from its own data (see `calibration` below)
  "flag_window_hours": 48,            // how long a previous day's flag stays listed
  "channels": [
    {"product": "Firefox", "channel": "release", "scope": "all", "version": null,
     "day": "2026-09-02",               // version: "155" in the current scope, "155.0.1" in the strict one
     "as_of": "...", "history_days": 180,
     "total": Score, "yesterday": Score,           // yesterday may be null
     "counts": {"major": 1, "spike": 2, "watch": 5, "drop": 0, "new": 3, "trend": 2,
                "storm": 1, "scored": 312, "noise": 4},   // a noise row counts there only
     "thresholds": {"watch": {"z": 4.3}, "spike": {"z": 9.8}, "major": {"z": 27.1}, "drop": {"z": -6.2},
                    "trend": {"z": 44.3}},
     "calibration": {                             // how the thresholds were learned (calibration.py)
       "rules": {...},                            // == thresholds
       "method": {"watch": "empirical", "spike": "empirical", "major": "extrapolated", "drop": "empirical",
                  "trend": "empirical"},
       "gaussian": {"watch": 2.17, "spike": 2.97, "major": 3.62, "drop": -2.97, "trend": 2.58},  // the floors
       "rates": {"watch": 0.015, "spike": 0.0015, "major": 0.00015, "drop": 0.0015, "trend": 0.005},
       "sample": 34210, "series": 190,            // pooled series-days of one-step-ahead z (the days that
                                                  // could have been flagged: known installs under the
                                                  // install floor are left out), signatures
       "trend_sample": 16700,                     // pooled series-days of the trend score (the days whose
                                                  // earlier window was above the crash floor)
       "tail": {"watch": 0.028, "spike": 0.004, "major": 0.0003, "drop": 0.002, "trend": 0.005},  // share beyond each
       "min_crashes": 21, "min_installs": 10,     // volume floors: volume_share of the expected day
       "volume_share": 0.001,
       "storm_ratio": 7.4, "storm_quantile": 0.995  // crashes per install above which a storm
     }}
  ],
  "alerts": [Row],                    // union of flagged rows across channels (a severity,
                                      // new or trend), <= 50, sorted by severity rank then excess
  "releases": [{"date": "2026-08-19", "version": "146.0"}],  // Firefox major releases (sparklines)
  "pings_available": true             // crash pings are stored (the page shows its toggle)
}
```

### `GET /dashboard/api/channel?product=Firefox&channel=release&days=90&granularity=day`

```jsonc
{
  "product": "Firefox", "channel": "release", "day": "2026-09-02", "as_of": "...",
  "total": Score, "yesterday": Score,
  "daily": SeriesBlock.daily, "hourly": SeriesBlock.hourly, "model": SeriesBlock.model,
  "signatures": [Row],                // every scored row (flagged and not)
  "counts": {...},
  "thresholds": {...}, "calibration": {...},   // this channel's, as in the summary
  "releases": [...],                  // the channel's version boundaries: merge days ("157.0a1") on
                                      // nightly, first betas ("156.0b1") on beta, releases ("155.0"),
                                      // ESR point releases ("140.15 / 153.2 esr");
                                      // plus the upcoming one {"date", "version", "upcoming": true}
  "next_release": {"date": "2026-09-15", "version": "156.0", "upcoming": true},  // or null: the end of
                                      // the forecast (nightly: the merge day, "157 merge"); from
                                      // whattrainisitnow, Thunderbird follows Firefox's dates
  "nimbus": [Nimbus],                 // channel events since today - days
  "pings": Pings,                     // null on channels without crash pings
  "data_health": {...}
}
```

`Pings` puts the last processed days of crash pings next to the crash
reports of the same days (this scope's series):

```jsonc
{"day": "2026-09-01", "major": 150,   // the latest processed day (null: none yet)
 "recent": [Ping + {"reports": 85}]}  // up to 7 days, newest first
```

`days` in 7..730 (default 90); `granularity` `day` (default) or `week`.

`Nimbus` is one day of the channel's Nimbus launches, changes and ends,
oldest day first (Thunderbird has none):

```jsonc
{"day": "2026-10-27", "source": "nimbus", "label": "Nimbus",
 "items": [                           // day-only items first, then by time
   {"kind": "nimbus-launch",          // nimbus-launch, nimbus-change or nimbus-end
    "title": "Launched: Example rollout",
    "detail": "rollout · 100 % of eligible clients (now) · nightly · example-rollout",
    "url": "https://experimenter.services.mozilla.com/nimbus/example-rollout/summary",
    "at": "2026-10-27T17:16:04Z"}]}  // null when only the day is known
```

### `GET /dashboard/api/events?days=730`

Platform events of the last `days` days (1..800), grouped per day and
source, oldest first.  Read from the database (the scheduler fetches the
feeds); the `ETag` only changes when a refresh wrote something.

```jsonc
{
  "since": "2024-09-03",
  "events": [
    {"day": "2026-08-26", "source": "nvidia",          // windows | nvidia | amd | intel | antivirus | apple | linux | android
     "platform": "windows",                            // windows | mac | linux | android (which products show it)
     "label": "NVIDIA driver", "at": null,             // at: earliest known time of the day's items
     "items": [{"kind": "nvidia-driver", "title": "GeForce Game Ready Driver 616.56",
                "detail": "WHQL, adapter_driver_version *.6.1656 in crash reports",
                "url": "https://www.nvidia.com/en-us/drivers/details/278153/",
                "search": "https://crash-stats.mozilla.org/search/?...",   // may be null
                "at": null}]}
  ],
  "feeds": {"windows-updates": {"fetched_at": "...", "ok": true, "items": 212, "message": null}},
  "data_version": "events-612-2026-09-03T06:52:10Z-730"
}
```

### `GET /dashboard/api/signature?product=&channel=&signature=&days=90&granularity=day`

```jsonc
{"row": Row, "daily": {...}, "hourly": {...}, "model": {...}, "releases": [...],
 "nimbus": [Nimbus],                 // the channel's, as in the channel view
 "pings": Pings}                     // the signature's crash pings and reports
```

404 when the signature is unknown for that channel.

### `GET /dashboard/api/me`

Who the browser is signed in as (see `auth.py`); `Cache-Control: no-store`.
`enabled` is false when the server has no Google client credentials (the
page then hides the sign-in link); `user` is null when signed out.

```jsonc
{"enabled": true,
 "user": {"email": "someone@mozilla.com", "name": "Someone", "picture": "https://..."},
 "domains": ["mozilla.com"]}
```

Sign-in is `GET /dashboard/login?next=/dashboard.html%23Firefox/release`
(redirects to Google, then back to `next`, which must be a path on this
site); sign-out is `POST /dashboard/logout` with a `next` form field.

### Errors

`400 {"error": "..."}` for invalid parameters.  Routes that change the
dashboard answer `401 {"error": "sign-in required", "login": "/dashboard/login"}`
when signed out and `403` for a cross-site request.
