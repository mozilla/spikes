# Crash-spikes dashboard

`spikes/dashboard/` is a self-contained package that collects crash counts
from Socorro, models their seasonality, scores what is happening *right now*
against what was expected, and serves `dashboard.html`.  It is independent
from the spike emails (`spikes/signatures.py`, `spikes/startup.py`); the only
integration points are the Flask blueprint registered in `spikes/__init__.py`
and the job in `bin/schedule.py`.

## What it answers

For every (product, channel) pair configured in `config/dashboard.json`
(Firefox nightly, beta, release and ESR; Fenix nightly, beta and release;
Thunderbird nightly, beta, release and ESR) and every signature with
meaningful volume:

* Is the volume seen **today so far**, or in the **last few hours**, higher
  or lower than the seasonal pattern predicts for this weekday and time of
  day?  How big is the deviation (excess, ratio, z-score) and what does it
  project to at the end of the day?
* Which signatures **drive** a channel-level deviation?
* Is a signature **new**?  Is it a **storm** from a handful of installs?  Is
  it known **noise** (`config/skiplist.json`)?

Measured on real data (28 days ending 2026-09-01): Firefox release has a
weekday pattern (Mon x1.13 ... Sat x0.79, Sun x0.77), Fenix release almost
none, and every channel has a strong hour-of-day pattern (release: 2.7 % of
the day's crashes at 23:00 UTC vs 5.6 % at 14:00; beta peaks at 07:00 with a
4.5x peak/trough ratio).  The cumulative arrival curve is very stable on
release/beta (relative sd 6 % at 03:00 UTC, 2 % at 09:00, < 1 % at 18:00)
and bursty on nightly (11 of 28 days had an hour with 3x its usual share).
Both patterns are removed before anything is compared, so the Monday bump
and the afternoon peak are not spikes.

## Layout

| file | role |
|------|------|
| `config.py`, `config/dashboard.json` | all tunables; version scopes and channel keys |
| `versions.py` | which version is current on a channel on a given day: release calendars → `dashboard_cycles`, the Socorro filter and the release-phase cycle of the `current` and `strict` scopes |
| `socorro.py` | query shapes, response parsers, paced execution |
| `collect.py` | fetch planner (what is missing / not final) and writers |
| `models.py` | tables `dashboard_*`, portable upserts |
| `seasonal.py` | daily seasonal model and scoring math |
| `intraday.py` | hour-of-day arrival profiles |
| `scoring.py` | per-channel scoring (today, yesterday, drivers) |
| `update.py` | one scheduler run; `python -m spikes.dashboard.update` |
| `events.py` | platform events (Windows updates, drivers, OS releases) fetched by the scheduler, badges on the charts |
| `nimbus.py` | Nimbus events from Experimenter and Remote Settings |
| `pings.py` | crash pings of Firefox desktop, read through STMO |
| `api.py` | Flask blueprint (`/dashboard.html`, `/dashboard/api/*`) |
| `auth.py` | sign-in with a Mozilla Google account (`/dashboard/login`, `/dashboard/logout`, `/dashboard/api/me`) and the `login_required` guard for routes that change something |
| `API.md` | JSON contract used by the page |
| `templates/`, `static/` | the page (vanilla JS, SVG charts, no build) |

## Version scopes: all versions, the current version, the strict version

Every channel is collected three times (`scopes` in the config): the
**all** scope is every version reporting on the channel; the **current**
scope only the version that is *current* on each day: between the releases
of 152 and 153 the release channel is 152.x only, beta is 153.0bN, nightly
154.0a1 and ESR its current point release (140.15.x); the **strict** scope
only the *exact* version current on each day: 152.0.1 once it ships and
nothing from 152.0 any more, 153.0b3 and nothing from b2, 140.15.1esr, and
on nightly, whose version string lasts the whole cycle, only the crashes of
the *day's builds* (build ids are timestamps: `build_id >= <day>000000`).
The strict view shows whether a fix in b3, or in today's nightly, really
fixed a crash, without the noise of the users still on b2 or on yesterday's
build.  The page opens on the current version and
has a "Current version / Strict version / All versions" switch in the
header (`#current/...` or `#strict/...` in the address; a hash without a
prefix, as in older links, is the all scope); everything below it, cards,
tables, charts and thresholds, is that scope's.

The scopes are separate sets of series, fitted and calibrated separately:
a (channel, scope) pair is stored under a *channel key*, `release` for the
all scope, `release@current` and `release@strict` for the others
(`config.channel_key`), which is what every table, the planner and the
scorer call "channel"; only the Socorro filters, the release calendar and
the page tell them apart.

`versions.py` turns the release calendars into **cycles**, one per version
and channel, stored in `dashboard_cycles` by the scheduler (every
`versions_refresh_hours`, 6; the web process never fetches them):

| channel | boundary | filter | source |
|---------|----------|--------|--------|
| release | the day `N.0` ships | `major_version=N` (covers `N.0`, `N.0.1`, `N.0rc2`) | product-details major releases |
| beta | the day `N.0b1` ships | `major_version=N` | product-details development releases |
| nightly | the day nightly becomes `N.0a1` (the merge day of N-1) | `major_version=N` | whattrainisitnow `nightly_start`; else the day before `(N-1).0b1` |
| esr | the day of the point release `X.N.0esr` | the exact `version` strings `X.Nesr`, `X.N.0esr` ... `X.N.9esr` (SuperSearch matches `version` exactly) | product-details stability releases |

The strict scope's cycles are finer: one per exact version string, each
filtering on that one `version` value.  On release `155.0`, then `155.0.1`
the day it ships (product-details stability releases); on beta every
`156.0bK` (development releases); on ESR every `X.N.yesr` too; on nightly
`157.0a1` as above plus the day's builds, a filter that changes every day,
so that channel's history is fetched with one merged `day` query per day
instead of 14-day chunks (`versions.cycle_params`, `collect.plan`).  The
versions still to come are planned
from whattrainisitnow as well (each `beta_K`, the release, `dot_release_1`),
so the forecast restarts at the next beta or dot release.  A version of an
older major shipping after a newer one (154.0.2 after 155.0) is never the
current one.  The strict cycles are stored under the channel key
(`beta@strict`) next to the current scope's (`beta`).

Fenix follows the Firefox train; Thunderbird has its own calendar and
follows Firefox's merge days for nightly.  A new ESR train (153 next to
140) becomes the current one `esr_overlap_weeks` (12) after its first
release, when the old train gets its last point release.  The planned
boundaries of the next versions (whattrainisitnow) are stored too, so the
forecast on the daily chart restarts at the next release; ESR point
releases are planned on those release days as well, and Thunderbird,
which ships on Firefox's days, takes Firefox's planned dates.  A cycle starts
at 00:00 UTC of its day: the hours before the actual ship time make the
first day of a cycle small, which the model learns like anything else.

The **model of the current and strict scopes** is the same as below with
one change: its 28-day cycle component counts the days since the version's
release instead of the calendar (`seasonal.with_cycle_phase`, phases
0..27, a 5-week cycle clipped to 27), so the cycle factors are the
*rollout ramp* (a few percent of a normal day on the release day, most of
it after a week; hence no weekday constraint and a lower floor on the
factors, see the model section) and a signature borrows that ramp from its
channel from day one.  In the strict scope the ramp is the three or four
days of a beta or the week of a dot release, learned from that scope's own
series (the phases a short cycle never reaches keep their prior and are
never used); the level and the thresholds are its own too.  Its **weekday
factors are borrowed from the current scope's channel total**
(`scoring.weekly_prior_for`, `seasonal.WeeklyPrior`): on the strict series
every release falls on the same weekdays (betas ship on Monday, Wednesday
and Friday, releases on Tuesday, so a strict release cycle is exactly one
week), weekday and rollout phase carry the same information and the fit
would split the release-day dip between them at random, flagging a
release-free Friday as a major spike.  In the current scope a release day
is one weekday in four, so its weekday medians are the genuine usage
pattern.  Nightly's day's-builds series has a weekday pattern of its own
(weekend builds) and fits it itself; strict signatures always take the
weekday factors from their channel total.
Like any component it needs three cycles of history (84 days) before it
is active: with the default 180-day backfill that is the case from the
first complete backfill on; until then the expectation of a fresh cycle's
first days is too high and they read as drops.
Thresholds are learned from that scope's own residuals, so the noisier
first days of a cycle raise its bar rather than flag everything, and the
volume floor is taken from the de-seasonalised level rather than from the
(tiny) expected value of a release day.  What the scope is for: a
signature fixed in the new version is a **drop** there while the all
scope still sees the old versions' crashes; a regression in the new
version is a spike without the dilution of the old ones.  The lag guard
only looks at the all scope, since every current channel legitimately
restarts from nothing on the same release day.

Collection is the same machinery with a version filter per unit: the
planner attaches the day's cycle to every unit and splits history chunks
where the version changes (`collect.with_cycles`); the label of the cycle
a day was fetched under is kept in `dashboard_days.version`, and a day
whose label no longer matches the cycle now believed (a boundary was
corrected, e.g. once product-details knows the release) is fetched again.
Nothing is planned for a scope while its cycles are unknown.  Each
versioned scope adds a full set of queries (33 per run with the three
scopes); a first backfill is ~400 queries for the current scope and ~1200
for the strict one, whose beta history is split at every beta and whose
nightly history is fetched day by day.

## Data collection (Socorro SuperSearch)

The SuperSearch `date` field is the collector receipt time of a report
(`date_processed`); the processor may index a report later, so *past*
buckets can still grow for a while.  Crashes submitted from the infobar or
`about:crashes` are excluded (`exclude_submitted_from`) because they are
bulk uploads of old crashes.  The same filters are used for the crash-stats
links so the numbers match what the user sees there.

One query gives everything for a (product, channel, day):

```
_histogram.date=signature&_histogram_interval.date=1h
&_aggs.signature=_cardinality.install_time&_facets_size=1000&_results_number=0
```

plus `_aggs.product=_cardinality.install_time` and a second
`_histogram.date=_cardinality.install_time`, i.e. exact hourly channel
totals and distinct installs per hour, the hourly split of every signature
(at most ~400 distinct signatures per hour on Firefox release, far below
the 1000 cap, so the split is complete: hourly sums equal day counts), the
exact day count + distinct installs of the top 1000 signatures, and the
channel's distinct installs for the day (~0.8 MB, < 1 s).  History is backfilled with `_histogram_interval.date=1d` over
14-day chunks (per-day counts of the top 1000) plus an hourly histogram of
the channel total.

Query budget:

* **steady state, every 5 minutes**: one small `recent` query per channel
  (the hourly histogram from one hour before the previous fetch to now,
  ~150 KB on Firefox release instead of ~800 KB for the whole day) whose
  buckets replace the stored hours; today's counts are the sums of the
  hourly arrays.  Every `installs_refresh_minutes` (30) the full `day`
  query runs instead: distinct installs are not additive, and a full pass
  also picks up reports the processor indexed late into an earlier hour.
  Signatures first seen by a `recent` window get the window's distinct
  installs until then.  Yesterday is refetched with the full `day` query
  until it is *final*.  That is 7 queries per run for 7 channels, ~1 MB
  per run on average.
* **backfill / catch-up**: `collect.plan` lists the days that are missing or
  not final and fetches them within `max_queries_per_run` (60) and
  `max_run_seconds` (420), interleaving channels so all of them progress.
  The initial 6 months (Socorro's retention) are ~200 queries, i.e. 3-4
  runs.  Gaps after downtime are refilled the same way.  At the retention
  edge Socorro deletes the oldest week's index and answers a range that
  touches it with the other weeks' data plus a `missing_index` error:
  those days are stored as unknown (a complete `dashboard_days` row
  without a count), so they are neither zeros in the fits nor asked for
  again.
* Requests go through a `SuperSearch` subclass with a bounded worker pool
  and 6 retries (libmozdata ignores those as keyword arguments and would
  otherwise retry 256 times), paced to at most `60 / min_seconds_per_query`
  requests per minute.  Set `LIBMOZDATA_CFG_SOCORRO_TOKEN` for the higher
  authenticated rate limit.  Response handlers only parse JSON; all database
  work happens afterwards, one transaction per unit with the bookkeeping
  row written last, so a killed dyno never leaves a day that looks complete.

A day is **final** when it was fetched at least `final_grace_hours` (6)
after its end and its total did not change since the previous fetch (days
older than the recent window are final on first fetch; a day left non-final
by an outage is fetched once more).  Units skipped for budget or deadline
stay pending and the run reports them (`pending_units`), which the page
shows as "backfilling"; fits made while history is still incomplete are
marked stale so they are redone on the next run.  Signatures below
the day's top 1000 are not stored; the count of the 1000th is kept as the
day's `cutoff`, and a missing (series, day) value is treated as censored
(`cutoff / 2`, 1-2 crashes in practice) rather than as zero.

## Storage

| table | row | notes |
|-------|-----|-------|
| `dashboard_series` | (product, channel, signature) | + first/last seen, `noise`; the channel total is the series with signature `''` |
| `dashboard_daily` | (series, day) → crashes, installs | |
| `dashboard_hourly` | (series, day) → 24 counts | separate table so retention is a range delete |
| `dashboard_days` | (product, channel, day) | fetch bookkeeping: total, previous total, cutoff, `as_of`, `final`, `complete` |
| `dashboard_models` | series → cached fit | level, trend, dispersion, `c2`, factors, borrowed components |
| `dashboard_scores` | (series, day) → live score | updated in place; keeps `first_flagged_at` and the day's peak |
| `dashboard_runs` | one per run | status (`ok`, `partial`, `failed`, `aborted`), queries, message (pending work, errors) |
| `dashboard_bugs` | (signature, bug) | the bugs whose crash-signature field lists the signature: filed when, status, resolution, summary, source (`socorro` or `bugzilla`); per signature, shared by every channel and scope |
| `dashboard_bug_checks` | signature | when its bugs were last looked up, how many were found |
| `dashboard_cache` | key | computed API payloads (the summary per scope and reader kind), versioned by run and day; written by the scheduler after every run |
| `dashboard_cycles` | (product, channel, start) | version cycles of the `current` scope (channel `beta`: label `155`, `140.15`) and of the `strict` scope (channel `beta@strict`: label `156.0b3`, `140.15.1esr`): end, SuperSearch filter; replaced when the calendars change |
| `dashboard_events` | (kind, ref) | platform and Nimbus events: day, optional time, title, detail, links; Nimbus events have a product and channels (NULL for all) |
| `dashboard_nimbus` | slug | last Remote Settings recipe state, used to detect changes |
| `dashboard_ping_days` | (product, channel, day) | crash pings of a channel's day (estimate, sampled pings, clients, the major sampled, the smallest signature kept) and the fetch bookkeeping; real channel, no scope |
| `dashboard_ping_daily` | (series, day) → crash pings | a signature's, under its `all`-scope series; kept `history_days` (180) |

`models.create_all()` (called by every run and by the web process before
its first request) creates missing tables and adds columns that were added
to the models since, so additive schema changes deploy without a manual
`ALTER TABLE`.

Retention (`update.maybe_prune`, once a day after 03:00 UTC): daily rows
with < 3 crashes after 120 days and < 10 crashes after 365 days are deleted,
signature hourly splits after 60 days, scores after 30 days; a series left
without any daily, hourly or score row is deleted with its cached fit, so
the long tail of one-off signatures does not pile up in `dashboard_series`
(with the version scopes, one row per channel key), and the bugs of a
signature no series has any more go with it.  The channel totals (daily and hourly), the `dashboard_days`
bookkeeping (needed to censor missing signature days) and signature days
with ≥ 10 crashes are kept indefinitely.  Growth is then a few tens of MB per year on the
`essential-0` plan while the long-term history the yearly component needs
is kept (the totals are what it is estimated on).

## Detection

### Daily model (`seasonal.py`)

```
y[t] ~ level[t] * weekly[weekday(t)] * cycle[t mod 28] * yearly[week(t)]
```

* Factors are **medians** of ratios to a centred rolling median (window =
  one period), estimated by back-fitting; medians keep the spikes we are
  detecting out of the baseline.  Each factor is shrunk toward 1 with an
  Efron-Morris weight `max(0, 1 - noise / spread)`: a component whose
  phases differ no more than the noise is flattened (Fenix release has no
  weekday pattern and gets none), a strong pattern is kept.
* Components activate with enough history: weekly ≥ 3 weeks, 28-day cycle
  (the release train) ≥ 3 cycles, yearly ≥ 2 years.  Socorro only keeps 6
  months (`history_days` = 180 is the backfill horizon), but the database
  keeps accumulating: the channel totals are fitted on up to
  `fit_history_days` (1100, three years) of stored history, so the yearly
  component reads "not enough history" until two years have accumulated
  (~2028-09) and then activates by itself; the API reports this.
  Signatures are fitted on 180 days and borrow the yearly factors from
  their channel.
* `28 = 4 * 7` makes the cycle and weekday components non-identifiable, so
  the calendar cycle factors are constrained to carry no weekday effect.
  Counted from a version's release instead (the current scope, see
  above) the cycle is the rollout ramp: releases fall on varying weekdays
  so the two components are identifiable and the constraint is skipped
  (it would divide the ramp by its 4-week column means), and the factors
  are floored at 1 % of a normal day instead of 5 % since release day is
  a few percent of one.
* **Signatures borrow the channel's factors**: a signature only estimates
  its own factors once it has `own_factors_min_crashes` on enough days, and
  then in log space between the channel's and its own with weight
  `n / (n + 2)` cycles.  A two-week-old regression therefore gets the
  channel's Monday/Sunday correction from day one.
* The **level** is a robust local-linear forecast (Theil-Sen slope over
  the last 14 de-seasonalised days, clipped to ±10 %/day, ignored under
  `trend_min_level`), so a rollout ramp is followed without lag while up to
  six anomalous days are ignored.  The price is that a *slow* rise never
  shows in the daily score: a signature climbing 6 % a day (7x in a
  month, as `IPCError-browser | GPUProcessKill` did on Fenix release in
  August-September 2026) keeps `expected ≈ observed` all the way.  Hence
  the **trend score** (`Fit.trend_scores`): the total of the last two
  weeks against what the two weeks ending four weeks earlier predict for
  them (their de-seasonalised rate times the recent days' seasonal
  factors), with the scale of a two-sample comparison of counts (`Var = E
  + c2 Σe₁² + (S₁/S₂)² (O₂ + c2 Σe₂²)`; no estimated level is involved,
  whose error would dominate).  It is computed for every day of the
  history, only where the earlier window's daily rate was above the
  channel's crash floor (a signature that was under it then is a *new*
  one, not a rising one), and its histogram is cached with the fit like
  the daily z's.  `level_change_28` (level now vs four weeks ago) says how
  big the rise is.
* Residuals use the Anscombe transform `2 (sqrt(y + 3/8) - sqrt(e + 3/8))`
  (~N(0, 1) for Poisson).  Real counts are over-dispersed with relative
  variance `c2` (`Var = e + c2 e^2`, measured ≈ 0.02 on release
  signatures), estimated from the one-step-ahead residuals and shrunk
  toward the channel's, so the score of an observation is
  `anscombe / sqrt(1 + c2 e)`: the scale grows with the expectation, which
  matters intraday when `e` ranges from 20 to the full day.  Under `e < 10`
  the exact mid-p negative-binomial tail is used instead.
* The same machinery gives the expected value and `±3` / `±5` bands for
  every historical day (and for weekly sums, with the variance of the sum,
  over the days that have data), which is what the charts draw.

### Intraday (`intraday.py`, `scoring.py`)

* From the channel's exact hourly totals of the last 28 days a cumulative
  arrival profile `F(h)` is estimated (element-wise median, burst days with
  an hour > 3x its usual share excluded), per weekday (last 8 same weekdays,
  shrunk toward the all-days curve), together with its day-to-day relative
  variance `vF(h)`.  Signatures use the channel profile: the top
  signatures' hourly counts match it within Poisson noise.
* `expected_sofar = E_day * F(as_of)` where `as_of` is the fetch time, not
  the scoring time.  For signatures the calendar fraction is blended
  (`pace_blend` = 0.5) with the channel's *realised* pace (median of
  `observed / E_day` over the top 50 signatures, used only when at least
  `pace_min_signatures` exist and clamped to 0.5-1.5x the calendar
  share), which makes them robust to a Socorro processing lag or
  catch-up; the channel total itself is scored against the pure seasonal
  forecast.
* `z = score(observed, expected_sofar, c2 + vF)`; `projected =
  observed / F` (with a ±2 scale range) once 25 % of the day is in.
* **Recent window**: the shortest of 3 / 6 / 12 hours with an expected count
  ≥ 10, taken from the hourly splits of today *and* yesterday (so it works
  across midnight; the bucket containing `as_of` is taken in full, the one
  containing the window start pro rata).  When no window qualifies the API
  says why (`recent_reason`).
* **Drivers**: the five signatures with the largest excess in the direction
  of the total's deviation, with their share of it (noise signatures are
  listed but flagged).

### Severity

No hand-set threshold: every one is learned from the channel's own data
(`calibration.py`; the page's **?** button shows the current values).

| label | condition |
|-------|-----------|
| `major`, `spike`, `watch` | z ≥ the channel's threshold for the level |
| `drop` | z ≤ the channel's drop threshold and expected ≥ the volume floor (cumulative only) |
| `trend` (a badge, severity stays `ok`) | trend score ≥ the channel's trend bar, under the same volume floors as an upward severity |

The thresholds are quantiles of the channel's one-step-ahead z-scores,
pooled over its scored signatures (each fit caches a histogram of its z
with the model).  The config only states the false-alarm rate per
signature and day each level may have (`alert_rate`: watch 1.5 %, spike
0.15 %, major 0.015 %, drop 0.15 % in the lower tail): with 200
signatures, watch is three false flags a day.  Measured on real data the
tails are far heavier than Gaussian and differ by channel (z ≥ 3 on 2.9 %
of the series-days on Firefox release, 5.5 % on Fenix release), so a fixed
z would mean different things per channel; the learned bar is higher where
the residuals are noisier.  The Gaussian value for the same rate is a floor
(real tails are never lighter) and is used outright under 300 pooled
series-days; a level whose tail holds fewer than 5 points is extrapolated
with an exponential tail fitted on the top of the sample.  Only the
series-days that could have been flagged are pooled: a day whose distinct
installs are known and under the install floor is gated to `ok` by the
scorer whatever its z (one machine crashing in a loop), so its residual
is left out rather than raising the bar for every other signature.  The
history backfill has no install counts, so the exclusion only bites on
the days fetched since the dashboard went live and grows with them
(measured on Fenix release on 2026-09-19, 19 days in: watch 5.2 → 4.6,
spike 17.1 → 16.2; the remaining heavy tail there is genuine one-day
jumps of established signatures).  The **trend bar** is the quantile of
the pooled trend scores for its own rate (`alert_rate.trend`, 0.5 %): a
rise stays within the four-week window for four weeks, so the rate buys
about 28 times fewer episodes than a one-day flag, two or three rising
signatures at a time on a channel with 400-500 scored signatures (on
2026-09-19 the bar was z ≈ 65 on Fenix release, z ≈ 44 on Firefox
release; the GPUProcessKill ramp scored 75).  The ratio gates
of the first version are gone: the over-dispersion term of the score
already grows with the count.  The severity is the worst of the cumulative
and the recent score, then gated:

* **volume floor**: a signature needs `volume_share` (0.1 %) of the
  channel's expected day in crashes (at least 2) over the **last 24
  hours**: today so far plus the part of yesterday after this hour (from
  its hourly split), so the floor means the same at 06:00 UTC as at 22:00
  and does not hide a spike that already scores high in the European
  morning;
* **installs are first class**: one machine crashing a thousand times is
  one machine.  An upward severity also needs half the crash floor in
  distinct installs over the last 24 hours (today's plus yesterday's scaled
  by the share of its day after this hour, an estimate since installs are
  not additive) *and* an install-based score (`installs` vs
  `expected * install_share`, where `install_share` is the signature's
  usual installs/crashes ratio over the last 28 days) that reaches the
  same level: the final severity is the lower of the two.  A **storm** is a
  signature whose crashes per install exceed the `storm_quantile` (99.5 %)
  quantile of the channel's own signatures over the last 4 weeks: a badge
  and a count, never an alert.  The channel total is gated the same way
  with the channel's distinct installs, and when ≥ 50 % of a total's
  excess comes from storm signatures it is marked `storm_driven` and not
  reported as a spike;
* **hysteresis**: a severity only steps down once z is one unit under its
  threshold; `first_flagged_at` and the day's peak are kept;
* **flag window** (`api.flag_of`, `flag_window_hours` = 48): scores are
  per UTC day, so at 00:00 UTC every live severity restarts from scratch
  and the page would be empty for the European morning.  A row is
  therefore *shown* with the worst state it reached today or on a previous
  day, for 48 hours after the last run that flagged it (`last_flagged_at`;
  drops and `new` included), marked "yesterday" with that day's numbers.
  Yesterday's spikes stay listed until the live scoring takes over or the
  window closes, and a reader in any timezone sees the same list; a spike
  that lasts longer is re-flagged by the live scores until the model has
  absorbed it as the new level, from when on the **trend** badge keeps it
  listed for as long as the rise is within its four-week window (the
  trend is today's model state, refreshed with every fit, so it needs no
  window of its own; a row flagged only as a trend has no "since", and its
  bugs are judged against the start of the trend window);
* **lag guard** (`update.lag_guard`): when at least 4 of the 6 channel
  totals are < 70 % of expectation or have `z_recent ≤ −3` at once,
  Socorro is late, not Firefox: drops are suppressed for the run and the
  page shows a banner;
* `new` (no day above the cut in the previous 14 days), `trend`, `storm`
  and `noise` are badges orthogonal to the severity; `new` and `trend`
  flag the row (it is listed, counted and in the cross-channel table)
  even at severity `ok`.

Fits are cached in `dashboard_models` and refreshed oldest-first when older
than `refit_hours` (6), at most `max_fits_per_run` per run, so the
10-minute run only recomputes the cheap score formula.  Yesterday is scored
as a complete day.

**Bugs** (`bugs.py`).  For every signature the page shows flagged (today's
flags and those carried over within `flag_window_hours`) the run looks up
the bugs whose Bugzilla *Crash Signature* field lists it, once per
signature whatever the channels and scopes it is flagged in, at most
`bugs_max_signatures` (150) per run and again `bugs_refresh_hours` (2)
after the previous look-up.  Socorro's `Bugs` API gives the ids (Socorro
syncs them from Bugzilla every hour), as many signatures per query as fit
in the URL; when it knows no bug for a signature, a Bugzilla search on the
crash-signature field runs, several signatures OR-ed in one query, and only
bugs whose field lists the signature exactly (`[@ ... ]`) count.  The ids'
details (filed when, status, summary) come from Bugzilla, 100 per query.
Rows are stored per signature in `dashboard_bugs`; a query that fails
leaves its signatures for the next run.

## Platform events

Crash volumes move when the platform under Firefox moves.  `events.py`
fetches public feeds *in the scheduler* (never in a page request), stores
them in `dashboard_events` and the page shows them as icon badges above the
"Today by hour" and "Daily crashes" charts, with a tooltip saying what
happened that day (hover or focus; a click opens the crash-stats search or
the release notes).  Firefox and Thunderbird get the Windows, macOS and Linux
events, Fenix the Android ones.

| badge | source | what |
|-------|--------|------|
| Windows | DataForNerds' machine-readable copy of Microsoft's update-history pages | every KB with its OS build and type (Patch Tuesday, preview, out-of-band, hotpatch) |
| NVIDIA | the GeForce download page's lookup endpoint (unofficial, unchanged for years) | Game Ready drivers with a crash-stats link on the `adapter_driver_version` string they report as (`616.56` is `*.6.1656`) |
| NVIDIA, AMD, Intel | Socorro itself: one SuperSearch query per vendor, the daily counts of every `adapter_driver_version` on Firefox release, Windows, over 45 days | a driver version *appears in crash reports*: dated the day it first shows up (0.2 % of its vendor's crashes after at least five days without it), once it has reached 1 % (≥ 20 crashes) within two weeks and held half of that the next day. An established version never qualifies, nor does a one-day blip from a crash-looping machine. Covers drivers shipped by Windows Update and OEMs, which no vendor feed does; never moved once stored. NVIDIA strings get their GeForce name (`32.0.16.1656` is `616.56`) |
| Apple | MacAdmins SOFA feed | macOS security releases, with the CVE count |
| Linux | endoflife.date (kernel series, Ubuntu, Fedora), freedesktop GitLab tags (Mesa) | releases, no release candidates |
| Android | endoflife.date (major versions); the monthly security bulletin is computed, it has no feed | published on the first Monday of the month |
| Antivirus (one shield badge for all vendors) | Norton Community announcements RSS (the monthly "Norton Security N for Windows" posts); Chocolatey packages for Avast and Malwarebytes (published a day or two after the release); winget-pkgs commits for ESET; the Defender updates page for the Microsoft Defender platform version (dated when first seen, never moved) | Kaspersky, McAfee and Bitdefender publish nothing machine-readable and are absent |

Feeds are fetched in parallel with a 15 s timeout (60 s for the GeForce
lookup, which takes tens of seconds), every `events_refresh_hours` (6; a
failed feed is retried after `events_retry_hours`), and the run reports
them (`events` in the run message).  A dead feed keeps its previous rows.  `GET /dashboard/api/events`
serves everything grouped per day and source, a few KB gzipped, with an
ETag that only changes when a refresh wrote something: the page fetches it
once and its polls cost a 304.  Rows older than `events_retention_days`
(800) are pruned.

## Nimbus

`nimbus.py` collects launch, change and end events for Firefox desktop and
Fenix. Channel and signature charts show them below the platform badges,
grouped by day or week. The hourly chart groups timed events by UTC minute.
Ticks closer than 4 pixels (events minutes apart on the hourly chart,
adjacent days over a long range) share one pointer target, each still
drawn, with its rule on the hourly chart, at its own time. Hover or use
arrow keys, Home and End to select a tick; click or Enter opens its
Experimenter link, or, for a tick holding several events, a list of all of
them (the tooltip shows six). Escape closes the tooltip or the list. The
table view includes all items, times, details and links.

| what | source | when |
|------|--------|------|
| launch | Experimenter's `/api/v6/experiments/?application=` (`firefox-desktop`, `fenix`) and newly seen Remote Settings recipes | `publishedDate`, falling back to `startDate` |
| end | Experimenter or a Remote Settings deletion | `endDate` (day only) or the deletion's `last_modified`; Experimenter does not overwrite stored ends |
| change | Remote Settings, compared with `dashboard_nimbus` | `last_modified`; tracked fields are bucket fraction, enrollment pause, targeting and branches |

Experimenter is refreshed every `events_refresh_hours`. It has no
`publishedDate` for some recipes, only a `startDate`: such a refresh keeps
the launch time Remote Settings stored (`nimbus.keep_launch_times`), and
the first poll after that fix was deployed re-read every live recipe once
to put back the times earlier refreshes had erased (feed
`nimbus-launch-times`). Each scheduler run
checks the Remote Settings monitor and fetches records newer than the
latest stored recipe timestamp for changed collections. Known recipes
produce no change event when their tracked fields are unchanged.

Before the first poll, earlier revisions are not reconstructed. A newly
seen recipe modified more than one hour after publication gets an event
with unknown change details. When only `startDate` is available, the
modification must be on a later day; without either date, only the unknown
change is recorded. Launch percentages use the fetched recipe's bucket
`count / total`, rather than a reconstructed launch population.

Channels use the recipe's `channel` when set, otherwise recognized
`browserSettings.update.channel == ...` or `in [...]` expressions. Without
a recognized constraint, events appear on all configured channels. All
scopes share the same events, served as `nimbus` in channel and signature
payloads. `/dashboard/api/events` excludes Nimbus event rows from its
events list and ETag.

## Crash pings

Firefox sends a crash ping for every crash, whether or not the user
submits the crash report Socorro counts, so pings show how many crashes
there really are and whether a spike in reports is one in crashes.
Mozilla's ingest ([crash-ping-ingest](https://github.com/mozilla/crash-ping-ingest))
symbolicates them every day and gives each one a Socorro signature, for
one major version per channel (release N, beta N+1, nightly N+2), per OS,
process type and utility actor: every ping on nightly and beta, a sample
of 5000 per stratum on release.  `pings.py` reads the result through STMO
(`sql.telemetry.mozilla.org`, BigQuery) with crash-clouseau's estimator:
each sampled ping weighs its stratum's population over its sample size,
divided by the number of stratified utility actors it carries (it was
sampled once per actor).  One query gives, per channel and day, the total
over every stratum and the `top_signatures` (1000) largest signatures,
stored for the signatures the dashboard has a series for; a signature
missing on a day had fewer pings than the smallest one kept (`cutoff`).
Firefox desktop only (Windows, macOS, Linux), nightly, beta and release:
the ingest has no ESR, and Fenix and Thunderbird are not read.

The scheduler sends at most one query per run, after the Socorro work:
the newest `chunk_days` (7) still to read first, then back through
`history_days`, so a first backfill is ~26 queries.  A run waits
`timeout_seconds` (45) for the result; a longer query keeps running on
STMO, which hands the same query text its cached result at the next run.
The ingest processes a day after it ends (yesterday's is usually there in
the morning UTC); a day it has not processed yet is asked for again every
`retry_minutes` (60) and given up on after `give_up_days` (4).  A failed
query waits `failure_retry_minutes` (15).  The web process never queries
STMO.  Needs `REDASH_API_KEY` (an STMO user API key; `REDASH_URL` and
`CRASH_PINGS_ENABLED=0` as in crash-clouseau); without it nothing is read
and the page shows what is stored.  `python -m spikes.dashboard.pings
--sql` prints the query of yesterday, without `--sql` it runs it and
prints a summary.

The pings cover the major version the ingest sampled, whatever the scope
of the view: in the current scope that is the version shown (the
comparison with the reports is like for like), in the all scope the
reports also count the older versions, in the strict scope the pings
count the whole major.  The page has a **Crash pings** toggle in the
header (remembered in the browser).  When it is on:

* the daily crashes chart, of the channel and of every expanded
  signature, gets a cyan crash pings line on a right axis of its own.
  Pings outnumber reports several times, so one axis for both would
  flatten the reports' band.  The two lines are never summed.  The
  tooltip and the table view add the pings (≈ when estimated from the
  sample), the clients and the version sampled.  A week the ingest has
  not covered in full is a hollow point.  A dashed cyan line forecasts the
  pings from the first day the ingest has not processed (today, or
  yesterday until the ingest runs, mid-morning UTC) to the end of the
  reports' forecast.  It is the reports' model fitted on the pings:
  weekdays, the damped trend, and a version cycle counted from the day the
  ingest moves to the next major (`pings.cycles`).  That day comes a day or
  two after the release, on every channel at once.  The calendars do not
  tell it: on nightly the merge moves the users to the next major days
  before the ingest follows, and the pings collapse in between.  The next
  switches are the release calendar plus the median lag seen so far.  A
  signature's fit borrows the channel's factors, like its reports' fit.
* the tables get *Pings* and *Clients* columns for the latest processed
  day: the estimated crash pings, and the distinct clients among the
  pings processed.  On release those are a sample, so few clients for
  many pings is a crash loop.

## Web

**Response times.**  The summary (what makes the page appear) is computed
once per run: the scheduler stores it in `dashboard_cache` at the end of
every run for both scopes and both kinds of reader (signed-in readers see
the restricted bugs), the web process reads it with one query and only
computes it itself on a miss.  Only the flagged rows are fully built for
it (sparklines, bugs, links), the counts come from every row's flag.
Channel payloads are memoized in the web process per run, so a view opened
twice within a run is not recomputed.  Script, style and JSON are gzipped,
the imported modules preloaded, and a deep-linked channel is fetched
alongside the summary rather than after it.

`GET /dashboard.html` and the JSON endpoints described in `API.md`
(`/dashboard/api/summary`, `/channel`, `/signature`, all taking
`scope=all|current|strict`).  The page is vanilla
JS with hand-rolled SVG charts: an overview of the six channels with a
cross-channel "flagged in the last 48 h" table, then for the selected channel the KPI
tiles (today so far, projected, yesterday), the drivers, the intraday chart
(hourly bars vs expected, in-progress hour hollow), the daily chart (day or
week granularity, 30-365 days, expected line and bands, severity markers,
the channel's own version boundaries (merge days on nightly, first betas
on beta, releases, ESR point releases), and the forecast up to the next one: the expected
path and its bands continue past today over a shaded zone, with a damped
trend so a rollout ramp is not extrapolated forever, redone with every
fit; the next release comes from whattrainisitnow, the merge day for
nightly, two weeks when unknown), a collapsed explanation of how the expectation is built,
and the sortable signature table (flagged rows by default, sparklines,
expandable per-signature charts).  Data health (stale run, processing lag,
backfill in progress) is shown in a banner.

**Bug column.**  Every row shows the bug filed for its signature, if any:
in green when it was filed *for* the spike (someone is on it), in red when
the only bugs are from *before* it (a known crash, spiking again), struck
through when resolved, with the other bugs and their summaries in the
tooltip (`+N`).  The spike starts at 00:00 UTC of the first day of the
current run of consecutive flagged days (`api.episode_since`, followed up
to 7 days back across UTC midnights), not at the run that first flagged
it: the dashboard notices a spike hours after it begins, while a bug is
often filed within the hour.  A bug counts as filed for the spike from the
day before that start on (the crash was ramping up), and for a signature
that appeared within the previous 14 days from the day it appeared on: a
bug filed on a new signature's first crash is about the spike it grows
into (`api.verdict_since`).  The verdict
outlives the flag: a row no longer flagged is judged against its most
recent spike within the 30 days the scores are kept.  The same signature's
spike in the channel's other scope counts too, and the earlier start of
the two is used (the `current` series of a signature is often younger than
the spike the `all` series shows: backfilled after it began, its first
flagged day is not the spike's), so both views of a channel give a bug the
same colour; rows flagged in neither scope in that time show their bugs
without one.  A bug Bugzilla hides from anonymous
callers (a security bug: Socorro gives its id, Bugzilla nothing) is
*restricted*: listed, id only, in grey with a lock, for signed-in users,
absent from what everyone else gets.  This replaced the hand-made "done" marks: a bug filed
for the spike is the signal that it is handled.

## Sign-in

Reading the dashboard needs no account; a signed-in user additionally
sees the restricted bugs (see *Bug column*; the API's ETags differ between
anonymous and signed-in responses, so a browser never reuses one for the
other).  Routes that would change the dashboard are to be wrapped in
`auth.login_required` (none exists at the moment: the "done" marks it was
added for were replaced by the bug column) and only run for a signed-in user whose Google
account has a verified address in one of `login_domains`
(`config/dashboard.json`, `mozilla.com` by default), the same way
hackbot.moz.tools is restricted to `@mozilla.com` accounts.  The header
shows a **Sign in** link, or the signed-in user and a **Sign out** button.

The flow is OpenID Connect against Google through Authlib (state, nonce and
ID-token signature checks); the `hd` parameter pre-selects the Mozilla
account in Google's chooser but the check is the `email_verified`, `email`
and `hd` claims of the ID token, at the callback *and* on every request
(a change of `login_domains` cuts existing sessions).  The session is the
signed Flask cookie (`HttpOnly`, `SameSite=Lax`, `Secure` on Heroku, 7
days): nothing is stored server-side.  Writes also refuse a request whose
`Origin` or `Sec-Fetch-Site` header names another site.  Signed-out calls
to a guarded route get `401 {"error": "sign-in required", "login": ...}`.

Setup, once, in the Google Cloud console (APIs & Services → Credentials →
OAuth client ID, type *Web application*; a consent screen of type
*Internal* additionally keeps non-Mozilla accounts from even seeing it):
authorized redirect URI `https://crash-spikes.herokuapp.com/dashboard/login/callback`
(and `http://localhost:5000/dashboard/login/callback` for a local run).
Then:

```sh
heroku config:set -a crash-spikes \
  SECRET_KEY=$(openssl rand -hex 32) \
  GOOGLE_CLIENT_ID=....apps.googleusercontent.com \
  GOOGLE_CLIENT_SECRET=...
```

Without `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` the sign-in routes
answer 503 and the page hides the link; without `SECRET_KEY` a random one
is used and sessions end with the process.  On Heroku the app trusts one
`X-Forwarded-Proto` hop (`ProxyFix`, only when `DYNO` is set) so the
redirect URI and the cookie flags say https.

For a local run without a Google client, `DASHBOARD_DEV_USER=you@mozilla.com`
makes **Sign in** sign the browser in as that address at once (no Google
round trip).  It is ignored when Google credentials are set or on Heroku,
and the address still has to be in `login_domains`.

## Running

```sh
export DATABASE_URL=postgresql://...      # or sqlite:////tmp/dashboard.db
export LIBMOZDATA_CFG_SOCORRO_TOKEN=...   # optional, higher rate limit
export SECRET_KEY=... GOOGLE_CLIENT_ID=... GOOGLE_CLIENT_SECRET=...  # optional, sign-in
export REDASH_API_KEY=...                 # optional, crash pings (STMO)
uv run python -m spikes.dashboard.update --loop   # backfill, resumable
uv run gunicorn spikes:app                        # then open /dashboard.html
```

`bin/schedule.py` runs `spikes.dashboard.update.run()` every 5 minutes at
:02, :07, ...  The page polls
every 5 minutes; unchanged data costs a `304` and no re-render.  Tests: `uv run python -m unittest
discover tests/` (`test_dashboard_*` use fixtures and an in-memory SQLite
database, no network).
