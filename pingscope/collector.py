"""Measurement loop: every interval, resolve targets, run all probes in parallel, store results."""
import asyncio
import logging
import time
import zlib

from . import settings as settings_mod
from .alerts import Alerter
from .db import measure_every, on_hold, summary
from .mtr import MtrScheduler
from .probes import PROBES, PartialFailure, Result
from .resolver import Resolver

log = logging.getLogger("pingscope")


class Collector:
    def __init__(self, store):
        self.store = store
        self.resolver = Resolver(store)  # remembers the last good address of hostnames across restarts
        self.mtr = MtrScheduler(store)
        self.alerter = Alerter(store)
        self._mail_task = None
        self.series = {}      # target id -> [Series]
        self.latest = {}      # series key -> summary
        self.loss_1h = {}     # series key -> packet loss (%) over the last hour
        self.last_run = None
        self.last_duration = None
        self.warnings = []
        self._wake = asyncio.Event()
        self._purge = asyncio.Event()
        self._housekeeping = None
        self._pruned_hour = None

    def poke(self):
        """Run a round soon after a configuration change (new targets show up quickly)."""
        self._wake.set()
        self._purge.set()

    async def purger(self):
        """Remove the measurements of deleted targets in small steps, so measuring and the admin pages don't wait
        for it. A step takes about 0.1 s and is followed by a pause at least as long."""
        batch = 500
        while True:
            try:
                t0 = time.monotonic()
                busy = await asyncio.to_thread(self.store.purge_step, batch)
                took = time.monotonic() - t0
            except Exception:
                log.exception("Removing measurements of deleted targets failed")
                busy, took = False, 0
            if busy:
                batch = min(20000, batch * 2) if took < 0.05 else max(50, batch // 2) if took > 0.2 else batch
                await asyncio.sleep(max(0.05, took))
                continue
            self._purge.clear()
            try:
                await asyncio.wait_for(self._purge.wait(), 300)
            except asyncio.TimeoutError:
                pass

    async def run(self):
        await self.mtr.init()
        self.latest = await asyncio.to_thread(self.store.latest_all, int(time.time()) - 3600)
        self.loss_1h = await asyncio.to_thread(self.store.recent_loss, int(time.time()) - 3600)
        self._optimized = 0
        await self.plan_only()
        while True:
            interval = self.store.settings()["interval"]
            now = time.time()
            nxt = (int(now) // interval + 1) * interval
            try:
                await asyncio.wait_for(self._wake.wait(), nxt - now)
                self._wake.clear()
                await self.plan_only()  # config changed: refresh what the UI shows, measure at the boundary
                continue
            except asyncio.TimeoutError:
                pass
            try:
                await self.cycle(nxt)
            except Exception:
                log.exception("Measurement round failed")
            took = time.time() - nxt
            if took >= interval:
                log.warning("The round at %s took %.0f s, longer than the %d s interval, so %d round(s) after it were "
                            "skipped", time.strftime("%H:%M", time.localtime(nxt)), took, interval, int(took // interval))

    async def plan_only(self):
        s = self.store.settings()
        targets = await asyncio.to_thread(self.store.targets, True)
        series = await self.resolver.plan(targets, s["resolve_interval"])
        self._set_series(series)

    def _set_series(self, series):
        by = {}
        for x in series:
            by.setdefault(x.target_id, []).append(x)
        self.series = by

    async def cycle(self, ts):
        t0 = time.monotonic()
        s = self.store.settings()
        self.warnings = settings_mod.check(s)
        if await asyncio.to_thread(self.store.end_holds, ts):
            log.info("Pause or maintenance ended for some targets")
        targets = await asyncio.to_thread(self.store.targets, True)
        series = await self.resolver.plan(targets, s["resolve_interval"])
        self._set_series(series)
        self.warnings += too_long(series, s)
        groups = {g["id"]: g for g in await asyncio.to_thread(self.store.groups)}
        due = [x for x in series if is_due(x.target, groups, s, ts)  # targets measured every N rounds skip the rest
               and on_hold(x.target, ts) != "pause"]  # paused targets aren't measured (a gap in their graphs)
        results, errors = await measure_spread(due, s, ts)
        self.warnings += [f"The {p} probe could not run in the last round, so no data was recorded for it: {e}"
                          for p, e in errors.items()]
        rows = []
        for x in series:
            r = results.get(x.key)
            if r is None:  # probe failed locally: leave a gap instead of recording fake packet loss
                continue
            rows.append((x.key, r.sent, r.lost, r.rtts))
            self.latest[x.key] = summary(ts, r.sent, r.lost, r.rtts)
        await asyncio.to_thread(self.store.insert_samples, ts, rows)
        self.loss_1h = await asyncio.to_thread(self.store.recent_loss, ts - 3600)
        self.mtr.schedule(ts, series, results, s)
        try:
            events = await asyncio.to_thread(self.alerter.check, ts, series, results, s)
            if events:  # send in the background, the next round doesn't wait for the mail server
                self._mail_task = asyncio.create_task(self.alerter.notify(ts, events, s))
        except Exception:
            log.exception("Checking alerts failed")
        if self._housekeeping is None or self._housekeeping.done():  # still busy: it catches up next round
            self._housekeeping = asyncio.create_task(self.housekeeping(ts, s))
        self.last_run = ts
        self.last_duration = round(time.monotonic() - t0, 1)
        log.info("Round %s: %d series in %.1fs", time.strftime("%H:%M", time.localtime(ts)), len(rows), self.last_duration)

    async def housekeeping(self, ts, s):
        """Hourly summaries, removing expired data and database maintenance. In the background, so the next round
        never waits for it (on a slow disk it used to cost the first round of every hour)."""
        try:
            await asyncio.to_thread(self.store.rollup, ts, s["raw_retention_days"] * 86400)
            if ts // 3600 != self._pruned_hour:
                self._pruned_hour = ts // 3600
                await asyncio.to_thread(self.store.prune_mtr, ts - s["mtr_retention_days"] * 86400)
        except Exception:
            log.exception("Summarizing or removing old data failed")
        try:
            await self.maintenance(ts, s)
        except Exception:
            log.exception("Database maintenance failed")

    async def maintenance(self, ts, s):
        """Settings → Storage: PRAGMA optimize at start and every 6 hours; VACUUM at night (03:00–05:00) once a week or
        month, when at least 20% of the file is free space and there is enough disk space. Checked once per night."""
        if s.get("db_optimize", True) and ts - getattr(self, "_optimized", 0) >= 6 * 3600:
            self._optimized = ts
            await asyncio.to_thread(self.store.optimize)
        every = VACUUM_EVERY.get(s.get("db_vacuum", "off"))
        night = time.strftime("%Y-%m-%d", time.localtime(ts))
        if not every or not 3 <= time.localtime(ts).tm_hour < 5 or getattr(self, "_vacuum_night", None) == night:
            return
        self._vacuum_night = night
        if ts - (int(float(self.store.meta("last_vacuum") or 0))) < every - 6 * 3600:
            return
        info = await asyncio.to_thread(self.store.db_info)
        if not info["size"] or info["free"] / info["size"] < 0.2:
            log.info("Database: %.0f%% free space, not worth compacting yet", 100 * info["free"] / max(1, info["size"]))
            return
        if info["vacuum_problem"]:
            log.warning("Database not compacted: %s", info["vacuum_problem"])
            return
        log.info("Compacting the database (%.0f MB, %.0f MB free)…", info["size"] / 1e6, info["free"] / 1e6)
        before, after = await asyncio.to_thread(self.store.vacuum)
        log.info("Database compacted: %.0f MB → %.0f MB", before / 1e6, after / 1e6)



VACUUM_EVERY = {"weekly": 7 * 86400, "monthly": 30 * 86400}  # Settings → Storage → Compact automatically




def is_due(target, groups, s, ts):
    """Whether a target is measured in the round starting at ts. A target measured every N rounds gets its own fixed
    round within each N, so not all of them fall in the same round."""
    n = measure_every(target, groups)
    if n <= 1:
        return True
    return (ts // s["interval"] + zlib.crc32(f"pingscope-every-{target['id']}".encode())) % n == 0


def start_offset(series, s):
    """Seconds after the start of the round at which this series is measured.

    "start": at the beginning of the round. "random" (like SmokePing's offset = random): a fixed moment per target,
    spread over the part of the round that still leaves time to finish before the next round. Whole seconds, so
    targets with the same moment share one fping process.
    """
    t = series.target
    if (t.get("start_offset") or s["start_offset"]) != "random" or t["probe"] not in PROBES:
        return 0
    room = s["interval"] * 0.9 - PROBES[t["probe"]].duration(series, s) - 2
    if room < 1:
        return 0
    return int(zlib.crc32(f"pingscope-offset-{t['id']}".encode()) % 10000 / 10000 * room)


def too_long(series, s):
    """Warnings for targets whose own probe settings don't fit in the measurement interval. Not the target's own
    interval (measure every N rounds): the round it's measured in still waits for all of its probes."""
    out, seen = [], set()
    for x in series:
        p = PROBES.get(x.target["probe"])
        if p and x.target["id"] not in seen and p.duration(x, s) > s["interval"] * 0.9:
            seen.add(x.target["id"])
            out.append(f"{x.target['name']}: its probes can take up to {p.duration(x, s):.0f}s per round (probes × "
                       f"spacing, plus timeouts and attempts), more than fits in the {s['interval']}s interval. Every "
                       "round waits for the probes in it, also of a target measured every few rounds, so the next "
                       "round would be skipped. Lower its probes, spacing, timeout or attempts.")
    return out[:10]


async def measure_spread(series, s, ts):
    """Measure all series, each starting at its own offset after `ts` (the start of the round)."""
    by_offset = {}
    for x in series:
        by_offset.setdefault(start_offset(x, s), []).append(x)

    async def batch(offset, xs):
        delay = ts + offset - time.time()
        if delay > 0:
            await asyncio.sleep(delay)
        return await measure(xs, s)

    results, errors = {}, {}
    for res, err in await asyncio.gather(*[batch(o, xs) for o, xs in sorted(by_offset.items())]):
        results.update(res)
        for p, e in err.items():
            errors.setdefault(p, e)
    return results, errors


async def measure(series, s):
    """Returns (results, errors). Series of a probe type that failed to run are absent from results."""
    by_probe = {}
    for x in series:
        by_probe.setdefault(x.target["probe"], []).append(x)
    names = [p for p in by_probe if p in PROBES]
    outs = await asyncio.gather(*[PROBES[p].run(by_probe[p], s) for p in names], return_exceptions=True)
    results, errors = {}, {}
    for p, out in zip(names, outs):
        if isinstance(out, PartialFailure):
            log.error("Probe %s partly failed: %s", p, out)
            errors[p] = str(out)
            results.update(out.results)
            continue
        if isinstance(out, Exception):
            log.error("Probe %s failed: %s", p, out)
            errors[p] = str(out) or out.__class__.__name__
            continue
        results.update(out)
    for x in series:
        if x.key not in results and x.target["probe"] not in errors:
            cnt = PROBES[x.target["probe"]].count(x, s) if x.target["probe"] in PROBES else 1
            results[x.key] = Result(cnt, cnt, [])
    return results, errors
