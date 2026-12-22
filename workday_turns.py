"""Take turns reading Workday employers, a little per run, and remember what was read.

Workday's data centers (wd1, wd3, wd5...) answer 429 to most requests from GitHub's servers since
December 2026. Measured 2026-12-21: in a full run about 94% are refused on wd1 and wd5 and 88% on
wd3, with no Retry-After; waiting 6 or 10 seconds between requests instead of 3 did not help, while
wd12 and wd108 refused none. Reading every employer in full on every run is therefore impossible, so the work is cut into small steps:

  core    the two searches that find senior roles (or the whole list, for a small employer)
  detail  one posting's page: location, pay, description; repeated now and then to see it is still open
  deep    the other searches, or the complete list where the data center is not refusing requests

One lane per data center sends one request at a time and always takes the step that has waited
longest, core first. A refused request is tried again at a steady pace until the run's time is up.
Finished steps are saved in data/workday.json, so the next run continues where this one stopped,
and employers not reached this time keep the listings found earlier.

Standard library only. No network or clock of its own (see Lane), so a day can be simulated.
"""
import urllib.error

HOUR, DAY = 3600, 86400
CORE = ("director", "vice president")
SMALL = 40            # an employer with this many postings or fewer is simply read in full (2 pages)
CORE_DUE = 18 * HOUR  # read again after this long, if the refusals leave room for it
REFRESH = 2 * HOUR    # where requests are not refused, read again on every run
DEEP_DUE = 20 * HOUR
LATE = 3 * DAY        # report an employer whose last full turn is older than this
RECHECK = 3 * DAY     # look at a listed posting again to see whether it is still open
KEEP = 7 * DAY        # stop listing a posting nobody could confirm for this long
FORGET = 30 * DAY
MAX_FULL = 1500       # larger employers are searched, not read in full


class OutOfTime(Exception):
    pass


class Lane:
    """Sends requests to one data center, one at a time, at least `gap` seconds apart.

    send(url, data) -> parsed JSON, or raises. `clock` needs time() and sleep()."""

    def __init__(self, send, clock, deadline, gap=0.5, gap_max=3.0):
        self.send, self.clock, self.deadline = send, clock, deadline
        self.gap, self.gap_max, self.next = gap, max(gap, gap_max), 0.0
        self.ok = self.refused = self.row = 0

    @property
    def throttled(self):
        return self.refused >= 3 and self.refused > 0.1 * (self.ok + self.refused)

    def get(self, url, data=None):
        failures = 0
        while True:
            now = self.clock.time()
            at = max(now, self.next)
            if at >= self.deadline:
                raise OutOfTime()
            self.clock.sleep(at - now)
            self.next = self.clock.time() + self.gap
            try:
                res = self.send(url, data)
                self.ok += 1
                self.row = 0
                return res
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    self._refused(e)
                    continue
                if e.code < 500 or failures >= 2:
                    raise
            except Exception:  # timeouts, bad JSON
                if failures >= 2:
                    raise
            failures += 1

    def _refused(self, e):
        self.refused += 1
        self.row += 1
        self.gap = min(self.gap * 1.5, self.gap_max)
        ra = (e.headers or {}).get("Retry-After") or ""
        # Long pauses do not raise the share of accepted requests, but if nothing at all gets
        # through, ease off. Retry-After is always respected.
        pause = int(ra) if ra.isdigit() else 60 if self.row % 20 == 0 else self.gap
        self.next = max(self.next, self.clock.time() + pause)


class Employer:
    """One employer's saved state plus the steps that read it."""

    def __init__(self, w, state, queries, relevant, senior, describe):
        self.w, self.s = w, state
        self.steps = state.setdefault("steps", {})   # step -> time it last finished
        self.posts = state.setdefault("posts", {})   # externalPath -> what is known about it
        self.queries, self.relevant, self.senior, self.describe = queries, relevant, senior, describe
        self.base = f"https://{w['host']}/wday/cxs/{w['tenant']}/{w['site']}"
        self.error, self.skip = None, set()
        self.ids = set()

    def wanted(self, p):
        return p.get("seed") or self.relevant(self.w, p.get("title"))

    # -- which steps exist
    def core(self):
        t = self.s.get("total")
        return ["all"] if t is not None and t <= SMALL else [f"q:{q}" for q in CORE]

    def deep(self, throttled):
        if self.core() == ["all"]:
            return []
        if not throttled and (self.s.get("total") or 0) <= MAX_FULL:
            return ["all"]
        return ["newest"] + [f"q:{q}" for q in self.queries if q not in CORE]

    def last_turn(self):
        """When the older of the core steps was last finished (0 = never had a full turn)."""
        return max(self.steps.get("all", 0), min(self.steps.get(f"q:{q}", 0) for q in CORE))

    # -- doing them
    def page(self, lane, q, off):
        return lane.get(f"{self.base}/jobs", {"appliedFacets": {}, "limit": 20, "offset": off, "searchText": q})

    def take(self, postings, now):
        paths = set()
        for x in postings or []:
            path = x.get("externalPath")
            if not path:
                continue
            paths.add(path)
            rid = (x.get("bulletFields") or [None])[0]
            if rid:
                self.ids.add(rid)
            if not self.senior(x.get("title")) and path not in self.posts:
                continue
            p = self.posts.setdefault(path, {})
            p.update(title=x.get("title"), loc=x.get("locationsText") or "", seen=int(now))
            p.setdefault("id", rid)
            if p.pop("gone", None):
                p.pop("checked", None)
        return paths

    def run(self, step, lane):
        now = lane.clock.time()
        if step.startswith("d:"):
            return self.detail(step[2:], lane)
        if step == "all":
            if not self.read_all(lane):
                return
        elif step == "newest":
            j = self.page(lane, "", 0)
            self.s["total"] = j.get("total") or 0
            self.take(j.get("jobPostings"), now)
        else:
            q = step[2:]
            j = self.page(lane, q, 0)
            self.take(j.get("jobPostings"), now)
            for off in range(20, min(j.get("total") or 0, 300), 20):
                if lane.throttled:
                    break       # the best matches come first; the rest is not worth the refusals
                self.take(self.page(lane, q, off).get("jobPostings"), now)
        self.steps[step] = int(now)

    def read_all(self, lane):
        """Read the complete list. False if it is too large, or the data center started refusing requests."""
        now = lane.clock.time()
        j = self.page(lane, "", 0)
        total = self.s["total"] = j.get("total") or 0
        if total > MAX_FULL:
            self.take(j.get("jobPostings"), now)
            self.steps["newest"] = int(now)
            return False
        paths = self.take(j.get("jobPostings"), now)
        for off in range(20, total, 20):
            if lane.throttled and total > SMALL:
                return False
            paths |= self.take(self.page(lane, "", off).get("jobPostings"), now)
        if len(paths) >= total * 0.95:
            for path, p in self.posts.items():
                if path not in paths and not p.get("gone"):
                    p.pop("checked", None)      # missing from the full list: look at its page
        return True

    def detail(self, path, lane):
        p = self.posts[path]
        try:
            info = (lane.get(self.base + path) or {}).get("jobPostingInfo") or {}
        except urllib.error.HTTPError as e:
            blocked = e.code == 403 and "json" not in ((e.headers or {}).get("Content-Type") or "")
            if e.code in (403, 404, 410) and not blocked:
                p.update(gone=int(lane.clock.time()), checked=int(lane.clock.time()))
                p.pop("cand", None)
                return
            raise
        if not info:
            raise ValueError("posting page has no jobPostingInfo")
        p.pop("seed", None)
        p.pop("cand", None)
        p.pop("near", None)
        p.update(self.describe(self.w, path, p, info))
        p["checked"] = int(lane.clock.time())

    # -- what is next
    def due(self, now, throttled):
        """Yield (rank, age key, step); lower sorts first."""
        for i, k in enumerate(self.core()):
            at = self.steps.get(k, 0)
            if now - at > CORE_DUE:
                yield 0, (at, i), k
            elif not throttled and now - at > REFRESH:
                yield 3, (0, at), k
        for path, p in self.posts.items():
            if p.get("gone") or not self.wanted(p):
                continue
            at = p.get("checked", 0)
            if not at:
                yield 1, (0 if p.get("seed") or p.get("cand") else 1, -p.get("seen", 0)), "d:" + path
            elif p.get("cand") and now - at > RECHECK:
                yield 2, (0, at), "d:" + path
        for k in self.deep(throttled):
            at = self.steps.get(k, 0)
            if now - at > (DEEP_DUE if throttled else REFRESH):
                yield 3, (1, at), k

    def tidy(self, now):
        for path, p in list(self.posts.items()):
            last = max(p.get("seen", 0), p.get("checked", 0))
            if not p.get("seed") and now - last > FORGET:
                del self.posts[path]

    def candidates(self, now):
        for p in self.posts.values():
            last = max(p.get("seen", 0), p.get("checked", 0))
            if p.get("cand") and not p.get("gone") and self.wanted(p) and now - last <= KEEP:
                yield p["cand"], last

    def statuses(self, now):
        """{requisition id: open/closed/unknown}; one open page is enough to be open."""
        out = {}
        for p in self.posts.values():
            if not p.get("id"):
                continue
            last = max(p.get("seen", 0), p.get("checked", 0))
            st = "closed" if p.get("gone") else "open" if last and now - last <= KEEP else "unknown"
            order = ("closed", "unknown", "open")
            out[p["id"]] = max(out.get(p["id"], "closed"), st, key=order.index)
        return out


def run_lane(lane, employers):
    """Do due steps, longest-waiting first, until nothing is due or the time is up."""
    turn = 0
    while True:
        now = lane.clock.time()
        steps = [(r, k, n, step) for n, e in enumerate(employers) for r, k, step in e.due(now, lane.throttled)
                 if step not in e.skip]
        if not steps:
            return
        # every third step is a new posting's page, so neither kind keeps the other waiting for a day
        first = [s for s in steps if s[0] == (1 if turn % 3 == 2 else 0)]
        _, _, n, step = min(first or steps)
        turn += 1
        e = employers[n]
        before = e.steps.get(step)
        try:
            e.run(step, lane)
        except OutOfTime:
            return
        except Exception as x:  # noqa
            e.skip.add(step)
            if not step.startswith("d:"):
                e.error = f"{type(x).__name__}: {x}"
        else:
            if not step.startswith("d:") and e.steps.get(step) == before:
                e.skip.add(step)    # gave up on a complete list: not again this run
