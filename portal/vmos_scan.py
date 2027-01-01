from contextlib import suppress
from datetime import datetime, timezone
from hashlib import sha256
from time import monotonic

from drapo.discovery import snapshot
from drapo.registration import Unrecognized, clean
from .cloud_vision import event_key
from .menu_session import WAIT, device_action
from .scan_cache import ScanCache, conflicting_tiers, fingerprint, tier_key, tier_name
from .scan_context import scan_goal
from .scan_stars import star_conflict
from .vmos_observer import same_menu


def scan_family(title):
    return sha256(clean(title).encode()).hexdigest()


def existing_name(levels, name, cost, access):
    if name in levels or cost is None or "★" not in name:
        return name
    clean = tier_name(name)
    matches = [old for old, row in levels.items()
               if row["stp"] == cost and tier_name(old) == clean
               and (access == "unknown" or row["access"] in (access, "unknown"))]
    return matches[0] if len(matches) == 1 else name


def record(catalogue, report):
    title = report["title"].strip()
    until = report.get("until") or None
    if until:
        end = datetime.fromisoformat(until)
        if end.tzinfo is None:
            raise ValueError
        until = end.astimezone(timezone.utc).isoformat()
    matches = [key for key in catalogue if key[0] == title]
    if not until and len(matches) == 1:
        until = matches[0][1]
    if until and (title, None) in catalogue:
        catalogue.setdefault((title, until), {}).update(catalogue.pop((title, None)))
    levels = catalogue.setdefault((title, until), {})
    names = {}
    for entry in report["levels"]:
        cost, access = entry.get("stp"), entry.get("access", "unknown")
        label = entry["name"].strip()
        name = names[label] = existing_name(levels, label, cost, access)
        prior = levels.get(name, {})
        levels[name] = dict(name=name, stp=prior.get("stp") if cost is None else cost,
                            access=prior.get("access", "unknown") if access == "unknown" else access)
    return (title, until), names


def activity_snapshot(catalogue, version):
    rows, events = [], {}
    for (title, until), levels in catalogue.items():
        keys = []
        for i, tier in enumerate(levels.values()):
            data = dict(jp=title, level=tier["name"], row=i, cost=tier["stp"], until=until)
            key = event_key(data, vmos=True)
            events[key] = data
            keys.append(key)
        rows.append(dict(title=title, until=until, levels=keys, locked=[], status="ready" if keys else "unverified"))
    return dict(snapshot(rows), events=events, build=version, public=dict(keys=list(events), events=events),
                observations=[dict(title=t, until=u, levels=list(levels.values()))
                              for (t, u), levels in catalogue.items()])


class Exploration:

    def __init__(self, visit):
        self.visit = visit
        prior = visit.prior_activities
        start = vars(visit.runner).pop("memory_scan", None) if getattr(visit.runner, "track_memory", False) is True else None
        self.cache = start[0] if start else ScanCache(visit.runner.tenant, visit.memory.version, prior)
        self.evidence = None
        if getattr(visit.runner, "track_memory", False) is True:
            self.observed = set()
            self.evidence = visit.runner.current["scan_observations"] = dict(
                complete=False, home=False, error=True, rows=[])
            self.baseline = start[1] if start else None
        self.catalogue = {}
        labels = {}
        for report in prior.get("observations", []):
            key, names = record(self.catalogue, report)
            labels[key] = names
        self.seen = {}
        self.listed = set()
        self.checked = set()
        self.checked_tiers = set()
        log = getattr(visit.runner, "screen_log", None)
        self.counts = log.counts if log and isinstance(log.counts, dict) else {}
        for title, until, *names in prior.get("exploring", ()):
            key = (title, until)
            if key in self.catalogue:
                self.seen[key] = ({labels[key].get(n, n) for n in names[0]} if names else set(self.catalogue[key]))
        self.known = {(title, name) for (title, _), levels in self.catalogue.items() for name in levels}
        self.feedback = self.title = ""

    def count(self, key, amount):
        self.counts[key] = self.counts.get(key, 0) + amount

    def observe(self, title, report, labels, source):
        family = scan_family(title)
        for level in report["levels"] or [None]:
            stage = event_key(dict(jp=title, level=labels[level["name"].strip()]), vmos=True) if level else None
            key = family, stage, source
            if key not in self.observed:
                self.observed.add(key)
                access = level.get("access") if level else None
                self.evidence["rows"].append(dict(family=family, stage=stage, source=source,
                                                  access=access if access in ("open", "locked") else "unknown"))

    def merge(self, screen, reports, source):
        changed = False
        invalid_date = False
        for report in reports:
            try:
                key, labels = record(self.catalogue, report)
            except ValueError:
                report = dict(report, until=None)
                key, labels = record(self.catalogue, report)
                invalid_date = True
            title, until = key
            if self.evidence is not None:
                if self.baseline:
                    self.baseline(title, until, labels.values())
                self.observe(title, report, labels, source)
            if report["levels"]:
                self.title = title
                self.checked.add(title)
            else:
                self.listed.add(title)
            self.cache.observe(screen, dict(report, until=until))
            if until and (title, None) in self.seen:
                self.seen.setdefault(key, set()).update(self.seen.pop((title, None)))
            changed |= key not in self.seen
            names = self.seen.setdefault(key, set())
            for name in labels.values():
                changed |= name not in names
                names.add(name)
                identity = (title, name)
                self.checked_tiers.add(identity)
                if identity not in self.known:
                    self.known.add(identity)
                    self.count("new_tiers", 1)
        self.counts.update(checked_titles=len(self.checked), checked_tiers=len(self.checked_tiers),
                           listed_pending=len(self.listed - self.checked))
        current = activity_snapshot(self.catalogue, self.visit.memory.version)
        changed |= current["observations"] != (self.visit.activities or {}).get("observations")
        self.invalid_date = invalid_date
        self.feedback = ("Invalid end time. Use ISO 8601 or null." if invalid_date else
                         "Catalogue updated." if changed else
                         "Page already read. Scroll if more rows are unseen, otherwise return to the next entrance.")
        if changed:
            self.visit.scan_stage = "difficulty" if any(r["levels"] for r in reports) else "event_list"
            exploring = [[*k, sorted(names)] for k, names in self.seen.items()]
            self.visit.activities = dict(current, exploring=exploring, **self.cache.snapshot())
            self.visit.checkpoint_scan()
            self.visit.update(f"已記錄 {len(self.catalogue)} 個活動、{len(current['keys'])} 個難度。")
        return changed

    def finish(self):
        visit = self.visit
        visit.scan_home = True
        if self.evidence is not None:
            self.evidence["home"] = True
        visit.scan_stage = "done"
        catalogue = {
            key: {n: tier for n, tier in self.catalogue[key].items() if n in names}
            for key, names in self.seen.items()
        }
        if not catalogue:
            visit.scan_error = "未讀到活動資料。"
            return
        if any(not levels for levels in catalogue.values()):
            visit.scan_error = "部分活動尚未讀到難度。"
        visit.activities = dict(activity_snapshot(catalogue, visit.memory.version), complete=True,
                                **self.cache.snapshot(complete=True))
        visit.checkpoint_scan()
        if self.evidence is not None:
            covered = all((title, name) in self.checked_tiers
                          for (title, _), levels in catalogue.items() for name in levels)
            self.evidence.update(error=bool(visit.scan_error),
                                 complete=not visit.scan_error and covered and self.listed <= self.checked)


class _ScanMeter:
    fields = ("calls", "micro_usd", "unpriced")

    def __init__(self, progress):
        self.progress = progress
        self.listed = {}
        self.checked = set()
        self.reported = set()
        self.pending = None

    def totals(self, log):
        row = log.usage.get(log.round, {})
        return tuple(row.get(k, 0) for k in self.fields)

    def add(self, bucket, amounts, sign=1):
        for field, value in zip(self.fields, amounts):
            self.progress.count(f"scan_{bucket}_{field}", sign * value)

    def begin(self, log, screen):
        self.before = self.locked = self.charge = None
        self.prior, self.pending = self.pending, None
        with suppress(Exception):
            self.before = self.totals(log)
            known = {scan_family(t) for t in self.progress.checked}
            for family, (page, count) in self.listed.items():
                if family not in known:
                    if len(self.checked) > count:
                        self.locked = family, "same" if page == screen else "changed"
                    break

    def bill(self, log):
        with suppress(Exception):
            delta = tuple(a - b for a, b in zip(self.totals(log), self.before))
            if delta[0] > 0:
                self.add("other", delta)
                if delta[0] == 1:
                    self.charge = delta

    def accepted(self, screen, proposal, reports, observed, *, fresh=None):
        with suppress(Exception):
            if (not self.charge or proposal is WAIT or proposal.choice in ("rescan", "unknown", "stop")
                    or reports and self.progress.invalid_date):
                return
            titles = [scan_family(r["title"]) for r in reports]
            facts = {(family, r.get("until"), t.get("name", "").strip(), t.get("stp"), t.get("access", "unknown"))
                     for family, r in zip(titles, reports) for t in r["levels"] or [{}]}
            bucket = ("new" if facts - self.reported else "repeat") if facts else "action"
            self.reported.update(facts)
            self.add(bucket, self.charge)
            self.add("other", self.charge, -1)
            if not reports:
                if proposal.choice == "tap" and fresh == screen and self.locked:
                    self.pending = (*self.locked, screen, self.charge)
                    self.progress.count("scan_candidates", 1)
                elif proposal.choice in ("wait", "screenshot"):
                    self.pending = self.prior
                return
            if all(not r["levels"] for r in reports):
                for family in titles:
                    self.listed.setdefault(family, (screen, len(self.checked)))
            if self.prior and observed:
                family, kind, page, amount = self.prior
                if page != screen and set(titles) == {family} and all(r["levels"] for r in reports):
                    self.add(kind, amount)
            self.checked.update(f for f, r in zip(titles, reports) if r["levels"])


def scan(visit):
    visit.scan_error, visit.scan_stage, visit.scan_home = "", "event_list", False
    visit.update("正在探索活動和難度", phase="events")
    session = visit.menu_session
    session.reset()
    progress = Exploration(visit)
    meter = _ScanMeter(progress)
    visit.activities = None
    deadline = visit.navigation_deadline
    log = getattr(visit.runner, "screen_log", None)
    last = None
    redirected = False
    retried = set()
    unverified = {}
    while monotonic() < deadline:
        frame = visit.capture()
        screen = fingerprint(frame.image)
        cached = progress.cache.lookup(screen)
        if cached and any(star_conflict(report, frame.image) for report in cached):
            progress.cache.reread(screen)
            cached = None
        cached_change = False
        if cached:
            if progress.cache.is_public(screen):
                progress.count("public_hits", 1)
            cached_change = progress.merge(screen, cached, "cache")
        if cached_change or last and last[0] != screen:
            last = None
            redirected = False
        goal = scan_goal(progress.catalogue, progress.seen, progress.feedback, progress.title, progress.listed, progress.checked)
        if redirected:
            goal += f" The last {last[1]['op']} had no effect. Choose a different route or return home."
        elif (not cached_change and session.before and session.pending and session.pending.action == "tap"
              and last is None and same_menu(session.before.image[142:1098], frame.image[142:1098])):
            goal += " The page still looks unchanged. Read any new data or try a different control."
        step = session.read(frame.image, goal=goal, options={}, seq=frame.seq, at=frame.captured,
                            phase="events", memory=visit.memory, reader=None, rows=[],
                            last_action=session.last_input.get("op") if session.last_input else None,
                            screen_log=log, deadline=deadline, catalogue_screen=screen, catalogue_known=cached is not None)
        if step.choice == "wait":
            visit.pause(1)
            continue
        meter.begin(log, screen)
        try:
            proposal = session.recovery()()
        finally:
            meter.bill(log)
        visit.check()
        from_cache = session.review_source == "local" and cached is not None
        reports = getattr(proposal, "events", ()) or ((proposal.event,) if proposal.choice == "record_event" else ())
        if reports and session.review_source == "model":
            for report in reports:
                if report["levels"]:
                    progress.count("tier_reports", 1)
                    progress.count("reported_rows", len(report["levels"]))
                else:
                    progress.count("title_reports", 1)
        conflicts = conflicting_tiers(reports) if reports else set()
        badge = star_conflict(reports[0], frame.image) if len(reports) == 1 and not conflicts else None
        if badge:
            conflicts.add(badge[0])
            unverified[badge[1]] = screen
        if conflicts:
            progress.count("tier_conflicts", len(conflicts))
            reports = tuple(dict(r, levels=[
                level for level in r["levels"]
                if tier_key(r, level) not in conflicts
            ]) for r in reports)
        source = "model" if session.review_source == "model" else "cache" if from_cache else "unknown"
        changed = reports and progress.merge(screen, reports, source)
        if unverified:
            for title, name in progress.checked_tiers:
                unverified.pop((title, tier_name(name)), None)
        if changed:
            last = None
            redirected = False
        elif session.review_source == "model":
            visit.update()
        observed = False
        if cached or changed:
            observed = session.observed("difficulty" if any(r["levels"] for r in reports or cached) else "event_list")
        if conflicts:
            issues = {badge[1]} if badge else conflicts
            if issues - retried and proposal.choice != "stop":
                retried.update(issues)
                progress.feedback = ("Recount each color of star icons in visible row order. Skip unclear rows." if badge else
                                     "Different STP values share one tier name. Re-read visible distinguishing marks "
                                     "before leaving. Skip ambiguous rows if still unclear.")
                session.stale_screen = screen
                continue
            visit.scan_error = "部分難度的星數尚未核實。" if badge else "部分同名難度的 STP 不一致，尚未核實。"
        if proposal.choice == "finish":
            session.observed("home")
        decision = session.resolve(proposal)
        if source == "model" and not conflicts and decision.choice in ("finish", "record_event", "wait"):
            meter.accepted(screen, proposal, reports, observed)
        if decision.choice == "finish":
            if unverified:
                visit.scan_error = "部分難度的星數尚未核實。"
            if not conflicts and screen not in unverified.values():
                progress.cache.finish_screen(screen)
            session.progress()
            progress.finish()
            return
        if decision.choice == "record_event":
            continue
        if decision.choice == "wait":
            visit.pause(1)
            continue
        fresh = visit.capture()
        visit._check_menu(fresh)
        action = session.ground(decision, fresh.image, seq=fresh.seq, at=fresh.captured, rows=[])
        if action:
            gesture = device_action(action)
            if (last == (screen, gesture) and gesture["op"] in ("tap", "swipe")
                    and fingerprint(fresh.image) == screen):
                if redirected:
                    raise Unrecognized("活動畫面沒有變化，未重複送出操作。")
                redirected = True
                session.stale_screen = screen
                continue
            visit._act(fresh, gesture, visit.menu_max_age)
            if from_cache:
                progress.count("cache_moves", 1)
                if not cached:
                    progress.count("empty_cache_moves", 1)
            last = (fingerprint(fresh.image), gesture)
            redirected = False
            session.acknowledge(decision)
            if source == "model" and not conflicts:
                meter.accepted(screen, proposal, reports, observed, fresh=last[0])
            if not conflicts and screen not in unverified.values():
                progress.cache.finish_screen(screen)
            progress.feedback = ""
            visit.pause(1)
    raise Unrecognized("活動掃描已達工作時限。")
