import re
from datetime import datetime, timedelta, timezone
from time import monotonic

from drapo.registration import Unrecognized, recognize
from .menus import SESSION_CONFLICT, UNSAFE, UnsafeMenu, protected_game
from .tier_prefix import prefix_length, prefix_target
from .tier_rule import tier_readable, tier_review
from .transfer_screen import rectangles
from .vmos_route import MENU_MAX_AGE
from .vmos_unknown import game_visible
from .vmos_visit import VmosVisit, _blocked


_PROMPT = re.compile(
    r"有償|購入|[¥￥$]|復活|再挑戦|再戦|回復する|使用する|交換する|よろし|同意|承認|入力|"
    r"ログイン|出発する|部屋作成|メンバー募集中|キャンセル|いいえ|決定|ダウンロード|エラー|はい")


def _empty_review(log):
    sealed, pair = log._neutral_caption, log._pair_sealed
    if (type(sealed) is not tuple or len(sealed) != 3 or type(sealed[2]) is not bool
            or type(sealed[0]) is not str or log.review_outcome is not True
            or log._return_pending or log._opposed or log._saw_clear or log._clear_hit or log.tier_veto
            or log._pair_returned or log.independent_clear or log._local_review
            or any(value is not None for value in (
                log._caption, log._caption_epoch, log._pair_review, log._pair_play, log._pair_peer, log._pair_last,
                log.pair_decision, log.pair_source, log.paired_block, log.paired_resource, log.gap_block))
            or log.paired_caption not in (None, "unpaired") or log.gap_pair not in (None, "unpaired")
            or pair is not None and (type(pair) is not tuple or len(pair) != 3 or pair[2] is not None)):
        return False
    return ((sealed[0] == "no_play" and sealed[1] is None and log._caption_open is False)
            or (sealed[0] == "no_candidate" and type(sealed[1]) is bool and log._caption_open is True))


def _eligible(phone, rental, args, guard):
    from .jobs import verified_plays

    runner, tenant, lease = rental.runner, rental.t, rental.lease
    log, route, data = args.screen_log, args.visual_route, runner.current
    confirmed = runner.router.counts.get("nav_menu_confirmed")
    return (getattr(runner, "tier_revisit_enabled", False) is True and runner.tier_preflight is True
            and runner.action == "run" and runner.tenant is tenant
            and runner._worker_session == (runner.job_id, runner.execution, lease["order"], tenant.device)
            and not rental.just_restored and lease.get("verified") is True and lease.get("assigned") == tenant.device
            and not runner.vmos_transfer and not runner.upgrade and runner.allow_codex is False
            and not runner.round_offset and runner.leg_count == args.runs == 1 and args.quest_entry.event
            and args.router is runner.router and runner.router.agent is None
            and type(confirmed) is int and confirmed > 0 and type(runner.router.counts.get("agentInputs", 0)) is int
            and guard.stop is runner.stop and not guard.is_set() and not runner.finish.is_set()
            and phone.live_guard is None and phone.screen_log is log and route.screen_log is log
            and route.identity is args.identity and args.identity.raw == bytes(tenant.signature)
            and route.memory is runner.memory and route.quest is args.quest_entry is runner.memory.quest
            and runner._verified_return(log) and data.get("phase") == "returned"
            and data.get("id") == args.quest == args.quest_entry.key and data["done"] == data["count"] == 1
            and data.get("victories", 0) == 0 and data.get("outcome_unknown") is True
            and "outcome_source" not in data and verified_plays(data))


def _safe(image):
    if rectangles(image) or _blocked(image):
        return False
    view = image.copy()
    view[:96] = view[1176:] = 0
    rows = recognize(view)
    text = "".join(row["text"] for row in rows)
    return bool(any(c.isalnum() for c in text) and not protected_game(rows) and not SESSION_CONFLICT.search(text)
                and not UNSAFE.search(text) and not _PROMPT.search(text)
                and not any(row["text"].upper() in ("OK", "YES", "NO") for row in rows))


class _Revisit(VmosVisit):
    uncertain = False
    steps = 0

    def check(self):
        super().check()
        if (self.runner.finish.is_set() or self.runner._worker_session != self.owner
                or monotonic() >= self.phone.deadline):
            raise Unrecognized("回查已停止。")

    def authorize(self):
        stage = self.runner.tier_revisit_stage
        self.runner.tier_revisit_stage = "auth"
        self.check()
        self.rental.update()
        until = self.args.quest_entry.until
        if (self.runner.tier_revisit_allowed(self.reserve) is not True or not game_visible(self.phone)
                or monotonic() + self.reserve >= self.phone.deadline
                or until is not None and datetime.now(timezone.utc) + timedelta(seconds=self.reserve) >= until):
            raise Unrecognized("未能核對回查授權、前景或時限。")
        self.check()
        self.runner.tier_revisit_stage = stage

    def check_frame(self, frame, max_age=8, until=None):
        self.authorize()
        super().check_frame(frame, max_age, until)

    def _act(self, frame, action, max_age, until=None):
        try:
            super()._act(frame, action, max_age, until)
        except UnsafeMenu:
            self.uncertain = True
            raise
        except Exception:
            self.uncertain = self.phone.sequence != frame.seq
            raise
        self.steps += 1

    def pair_at(self, prefix, index):
        frames = []
        target = None
        for _ in range(2):
            if frames:
                self.pause(.15)
            self.runner.tier_revisit_stage = "frame"
            frame = self.capture()
            self.runner.tier_revisit_stage = "safe"
            if self.identity.owns(frame.image) is not True or not _safe(frame.image):
                raise UnsafeMenu("未能核對回查角色與選單。")
            if index is not None:
                self.runner.tier_revisit_stage = "match"
                point = prefix_target(prefix, index, frame.image)
                if point is None or frames and target != point:
                    raise Unrecognized("未能核對同一活動入口。")
                target = point
            self.runner.tier_revisit_stage = "frame"
            super().check_frame(frame, MENU_MAX_AGE, self.args.quest_entry.until)
            frames.append(frame)
        if not 0 < frames[1].captured - frames[0].captured < MENU_MAX_AGE:
            raise Unrecognized("回查畫面已過期。")
        return frames, target


def revisit_tier(phone, rental, args, guard):
    runner = rental.runner
    if hasattr(runner, "tier_revisit"):
        return
    runner.tier_revisit = dict(status="skipped", steps=0)
    visit = None
    deadline, log = phone.deadline, phone.screen_log
    try:
        runner.tier_revisit_stage = "scope"
        if not _eligible(phone, rental, args, guard):
            return
        runner.tier_revisit_stage = "review"
        if not _empty_review(log):
            return
        runner.tier_revisit_stage = "sample"
        sample = log.tier_sample()
        if not sample:
            return
        before, point, prefix, returned = sample
        runner.tier_revisit_stage = "path"
        count = prefix_length(prefix)
        if count not in (2, 3):
            return
        runner.tier_revisit_stage = "return"
        if (returned is not log._latest or args.identity.owns(returned) is not True
                or args.identity.owns(before) is not True or prefix_target(prefix, 0, returned) is None
                or not 0 < prefix.seq < phone.sequence):
            return
        runner.tier_revisit_stage = "time"
        phone.deadline = min(deadline, args.vmos_until, guard.begin + guard.seconds)
        worker_until = getattr(runner, "worker_until", None)
        if worker_until is not None:
            phone.deadline = min(phone.deadline, worker_until - 25)
        if phone.deadline - monotonic() < MENU_MAX_AGE * (count + 1):
            return
        runner.tier_revisit_stage = "read"
        if tier_readable(before, point) is not True:
            runner.tier_revisit["status"] = "unreadable"
            return
        phone.screen_log = None
        visit = _Revisit(args.identity, runner.update)
        visit.runner, visit.rental, visit.owner = runner, rental, runner._worker_session
        visit.phone, visit.args, visit.cancel = phone, args, runner.stop
        visit.guard, visit.sequence = guard, phone.sequence
        visit.reserve = MENU_MAX_AGE * (count + 1)
        visit.authorize()
        for index in range(count):
            frames, target = visit.pair_at(prefix, index)
            visit.reserve -= MENU_MAX_AGE
            age_limit = MENU_MAX_AGE - (frames[1].captured - frames[0].captured)
            runner.tier_revisit_stage = "tap"
            visit.tap(frames[1], target, max_age=age_limit, until=args.quest_entry.until)
        (first, second), _ = visit.pair_at(prefix, None)
        runner.tier_revisit_stage = "layout"
        layout, status = tier_review(before, point, first.image, second.image, revisit=True)
        if layout is not True or type(status) is not str or status not in ("advanced", "unchanged", "conflict", "unreadable"):
            raise Unrecognized("無法核對原難度表。")
        visit.reserve = 0
        runner.tier_revisit_stage = "finish"
        visit.check_frame(second, MENU_MAX_AGE - (second.captured - first.captured), args.quest_entry.until)
        if log._latest is not returned or phone.sequence != second.seq or args.identity.owns(second.image) is not True:
            raise Unrecognized("回查期間畫面已變更。")
        runner._tier_revisit_verified = visit.owner
        runner.tier_revisit = dict(status=status, steps=visit.steps)
        if status == "unreadable":
            runner.tier_revisit_stage = "layout"
    except Exception:
        if visit and (visit.steps or visit.uncertain):
            runner.tier_revisit = dict(status="uncertain", steps=visit.steps)
            runner.pool_conflict = True
            raise UnsafeMenu("回查後未確認原難度表，已停止操作。") from None
    finally:
        phone.deadline, phone.screen_log = deadline, log
