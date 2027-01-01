from collections import deque
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
import json
from math import isfinite
from subprocess import SubprocessError
from uuid import UUID
from weakref import ref

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from drapo.provider_errors import details
from drapo.trial import SAMPLED_PAIRS, SCAN_COST_KEYS
from .models import Job, ScreenIncident, Tenant

IMAGE_TTL = timedelta(days=7)
MAX_IMAGES = 32
MAX_IMAGE_BYTES = 512 * 1024
MAX_DECISIONS = 50
MAX_REUSE = 128
JEV_KEYS = ("jev_calls", "jev_unpriced", "jev_nano_usd")
JEV_MODEL = "typesafe/jev-1.16"
NEUTRAL_CAPTIONS = ("clear", "defeat", "unknown", "no_play", "no_candidate", "gap_before_review", "gap_after_review")
CAPTION_CLOSE_KEYS = ("caption_close_board_same", "caption_close_board_changed", "caption_close_board_unknown",
                      "caption_close_pending", "caption_close_assist", "caption_board_checked", "caption_board_ready")
CAPTION_HAND_KEYS = ("caption_hand_changed", "caption_hand_locked", "caption_hand_late",
                     "caption_hand_ready", "caption_hand_blocked")
GAP_OBSERVATION_KEYS = ("gap_had_candidate", "gap_same_pair", "gap_fresh_peer")
PRE_GAP_KEYS = ("pre_gap_pair", "pre_gap_ticket")
NEUTRAL_PAIRS = ("clear", "defeat", "unknown", "conflict", "blocked", "hud", "words", "direction", "unpaired")
NEUTRAL_RESOURCES = ("token", "position", "anchor", "aligned")
NEUTRAL_RESOURCE_BLOCKS = ("resource_numbers", "resource_symbol", "resource_mixed")
NEUTRAL_PAIR_BLOCKS = ("conflict", "hard", "masked", "other", "missing", "numbers", "joined", "symbol", "mixed",
                       *NEUTRAL_RESOURCE_BLOCKS)
NEUTRAL_SAFETY = ("safe", "hud_unreadable", "blocked", "fields", "sensitive", "symbol_only", "unreadable")
NEUTRAL_REJECTIONS = ("conflict", "words", "observation", "gap", "blocked", "fields", "sensitive", "symbol_only", "unreadable",
                      "direction", "error", "runner")
NEUTRAL_LOCAL_REJECTIONS = ("private", "transaction", "defeat", "prompt", "unknown", "fields", "unreadable",
                            "observation", "direction", "hud", "words", "error")
NEUTRAL_PRIVATE_KINDS = ("digits", "symbol", "other")
SCAN_KEYS = ("public_hits", "new_tiers", "cache_moves", "empty_cache_moves", "title_reports", "tier_reports",
             "reported_rows", "tier_conflicts", "checked_titles", "checked_tiers", "listed_pending")
DEFER_KEYS = ("black_waits", "black_expiries", "entry_waits", "entry_hands", "entry_resumed", "entry_expiries",
              "entry_extended", "entry_extended_hands", "entry_extended_resumed", "entry_extended_expiries",
              "deal_reset", "deal_sent", "deal_verified",
              "transition_deferred", "transition_settled", "transition_expired",
              "nav_strokes_deferred", "nav_mixed_strokes_deferred",
              "nav_next_gap", "nav_next_guard", "nav_next_menu", "nav_next_point", "nav_next_rechecked",
              "nav_next_identity", "nav_next_hud", "nav_next_changed", "nav_return_deferred", "nav_return_expired",
              "hud_waits", "hud_hands", "hud_resumed", "hud_expiries", "same_hand_blocked",
              "load_rotations", "load_recorded_ms", "load_resume_ms", "first_verified_ms", "last_verified_ms",
              "neutral_review_ms", "return_confirmed_ms",
              "live_prepares", "live_check_ms", "live_auth_ms", "live_frames", "live_frame_ms", "live_hand_expired",
              "nav_weak_marker_no_hand", "nav_strong_marker_no_hand", "nav_window_rejected", "nav_live_tap_rejected", "nav_menu_confirmed",
              "nav_menu_wait_window", "nav_menu_wait_motion", "nav_menu_motion_confirmed", "nav_menu_wait_identity", "nav_menu_wait_header",
              "nav_menu_reject", "nav_menu_reject_changed", "nav_menu_reject_expired", "nav_menu_reject_target",
              "nav_discard_board_done", "nav_discard_board_pending",
              "nav_discard_marker_done", "nav_discard_marker_pending",
              "nav_discard_reconnect_done", "nav_discard_reconnect_pending")
REPLAY_KEYS = ("graph_predictions", "graph_hits", "adaptive_hits", "result_replays", "transfer_replays", "transfer_success",
               "same_event_replays", "same_event_success", "loss_menu_learned", "loss_menu_replayed",
               "win_menu_learned", "win_menu_replayed", "neutral_next_sent", "neutral_next_returned",
               "neutral_tap_learned", "neutral_tap_replayed",
               "tier_no_source", "tier_mismatch",
               "tier_stale", "tier_sent", "tier_reject_precondition", "tier_reject_deadline", "tier_reject_role",
               "tier_reject_badges", "tier_reject_focus", "tier_reject_body", "tier_reject_auth", "tier_reject_error",
               "tier_stable_list", "tier_stable_preview", "tier_table_match", *DEFER_KEYS)
NAV_MISS_KEYS = (
    "nav_miss_no_memory", "nav_miss_visual_mismatch", "nav_miss_target_missing", "nav_miss_ambiguous",
    "nav_miss_stale_frame", "nav_miss_no_progress", "nav_miss_wait_expired",
    "nav_miss_similar_page", "nav_miss_unchanged", "nav_miss_loop", "nav_miss_repeat_pending",
)
PHASES = frozenset(("event_run", "selection", "loadout", "home", "everyone", "areas", "stage", "confirm", "battle", "results", "loss_return", "return",
                    "menu", "sync", "events", "event_list", "collab", "difficulty", "return_home",
                    "transfer", "login", "download", "unknown", "category", "cards", "deck", "sp"))
MODELS = frozenset(("google/gemini-4-neon", JEV_MODEL, "agent", "local"))
ACTIONS = frozenset(("record_event", "tap", "swipe", "screenshot", "finish", "victory", "defeat", "wait", "resume", "notice", "download", "transfer", "stop", "unknown", "rescan",
                     "home", "cards", "deck", "sp", "scroll", "special", "event_list", "collab",
                     "difficulty", "category", "entrance", "back", "dungeon", "everyone", "area",
                     "stage", "depart", "confirm", "results", "teammates", "returned", "observe",
                     "done", "ack"))
OUTCOMES = frozenset(("proposed", "executed", "stopped", "waiting", "rejected", "failed",
                      "acknowledged", "verified", "learned"))
REASONS = frozenset(("", "risk", "protected", "timeout", "low_confidence", "unavailable", "invalid",
                     "tool_count", "tool_args", "tool_forbidden",
                     "stale", "duplicate", "cancelled", "no_action", "blocked", "unknown", "limit",
                     "menu_unverified", "menu_changed", "model_disagreement", "unconfirmed_input",
                     "incomplete_tiers", "no_recognized_action", "home_unverified", "stp_unverified",
                     "stp_unavailable", "cost_changed", "clear_unverified", "quest_closed", "defeat",
                     "session_conflict", "login_unavailable", "unknown_screen", "recovery_unverified",
                     "stream_error", "setup_error", "worker_error", "profile_unverified",
                     "ocr_unavailable", "keyboard", "keyboard_unavailable", "not_ready", "model_timeout",
                     "no_progress", "late", "missing_target",
                     "invalid_target", "low_probability", "low_validity", "low_box_confidence",
                     "ambiguous", "mismatch", "memory_hit", "memory_miss", "memory_conflict"))


def _enum(value, allowed, default):
    return value if type(value) is str and value in allowed else default


def _strong_hud(image):
    from drapo.skills import SkillReader
    from drapo.stream_menu import ScreenObserver

    return ScreenObserver.strong_hud(SkillReader().battle_indicators, image)


def _resource_anchor(image):
    import cv2 as cv
    import numpy as np
    from .vmos_panels import feature

    if not isinstance(image, np.ndarray) or image.shape != (1200, 540, 3) or image.dtype != np.uint8:
        return
    coin = image[1042:1065, 9:28]
    gold = cv.inRange(cv.cvtColor(coin, cv.COLOR_BGR2HSV), (12, 65, 95), (38, 255, 255))
    _, _, stats, _ = cv.connectedComponentsWithStats(gold)
    if not any(w >= coin.shape[1] // 2 and h >= coin.shape[0] // 2 and .1 < area / gold.size < .65
               for _, _, w, h, area in stats[1:]):
        return
    exp = image[1062:1085, 150:201]
    bag = image[1042:1065, 409:445]
    if (np.mean(cv.subtract(exp[:, :, 1], exp[:, :, 2]) > 40) < .05
            or np.mean(cv.subtract(bag[:, :, 2], bag[:, :, 1]) > 40) < .05):
        return
    features = tuple(map(feature, (coin, exp, image[1049:1062, 150:386], bag)))
    if all(v[3] >= 12 and int(v[4], 16) for v in features):
        return features


def _resource_aligned(anchor, first, second):
    from .vmos_panels import same

    if not anchor:
        return False
    a, b = _resource_anchor(first), _resource_anchor(second)
    return bool(a and b and all(map(same, anchor, a)) and all(map(same, anchor, b)) and all(map(same, a, b)))


def normalize_phase(phase):
    return _enum(phase, PHASES, "unknown")


def sanitize_decision(record):
    if type(record) is not dict:
        return {}
    confidence = record.get("confidence")
    elapsed = record.get("elapsed_ms")
    timestamp = record.get("timestamp")
    when = ""
    if type(timestamp) is str and len(timestamp) <= 35:
        try:
            moment = datetime.fromisoformat(timestamp)
            if moment.tzinfo:
                when = moment.astimezone(UTC).isoformat()
        except (ValueError, OverflowError):
            pass
    entry = dict(model=_enum(record.get("model"), MODELS, "agent"),
                 action=_enum(record.get("action"), ACTIONS, "unknown"),
                 outcome=_enum(record.get("outcome"), OUTCOMES, "failed"),
                 reason=_enum(record.get("reason", ""), REASONS, "invalid"),
                 confidence=round(confidence, 4) if type(confidence) in (float, int) and 0 <= confidence <= 1 else None,
                 elapsed_ms=elapsed if type(elapsed) is int and 0 <= elapsed <= 600_000 else 0,
                 timestamp=when, called=record.get("called") is True)
    if record.get("memory_miss") in ("no_memory", "visual_mismatch", "target_missing", "ambiguous", "no_progress",
                                     "similar_page", "unchanged", "loop", "repeat_pending"):
        entry["memory_miss"] = record["memory_miss"]
    if entry.get("memory_miss") == "target_missing" and record.get("target_gate") in ("similarity", "weighted", "strokes", "mixed"):
        entry["target_gate"] = record["target_gate"]
    if record.get("template_source") in ("none", "model", "inferred"):
        entry["template_source"] = record["template_source"]
    for name in ("target_box_supplied", "win_box_supplied", "review_motion"):
        if type(record.get(name)) is bool:
            entry[name] = record[name]
    if entry["outcome"] == "failed":
        entry.update(details(record.get("http_status"), record.get("provider_code"), record.get("provider_message")))
    ids, ages = record.get("frame_ids"), record.get("frame_ages_ms")
    if (type(ids) in (list, tuple) and type(ages) in (list, tuple) and 1 <= len(ids) == len(ages) <= 5
            and all(type(i) is int and 0 <= i < 2**53 for i in ids)
            and all(type(ms) is int and 0 <= ms <= 600_000 for ms in ages)):
        entry.update(frame_ids=list(ids), frame_ages_ms=list(ages))
    for name in ("duplicates", "span_ms", "input_tokens"):
        value = record.get(name)
        if type(value) is int and 0 <= value < 2**31:
            entry[name] = value
    cost = record.get("cost")
    if type(cost) in (float, int) and 0 <= cost < float("inf"):
        entry["cost"] = cost
    return entry


def recent_decisions(records, limit=MAX_DECISIONS):
    if type(records) is not list:
        return []
    return [item for record in records[-limit:] if (item := sanitize_decision(record))]


def purge_expired():
    return ScreenIncident.objects.filter(
        screenshot__isnull=False, created__lte=timezone.now() - IMAGE_TTL).update(screenshot=None)


def _game_preview(image):
    if image is None:
        return None, None
    import cv2 as cv
    import numpy as np

    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8
            or image.shape not in ((1200, 540, 3), (1600, 720, 3), (2400, 1080, 3))):
        return None, None
    from .diagnostic_image import sensitive

    preview = cv.resize(image, (540, 1200), interpolation=cv.INTER_AREA)
    if sensitive(preview):
        return None, None
    return preview, cv.resize(preview, (27, 60), interpolation=cv.INTER_AREA)


def _similar(left, right):
    if left is None or right is None:
        return left is right
    import cv2 as cv

    delta = cv.absdiff(left, right)
    return delta.mean() <= 9 and (delta.max(axis=2) > 32).mean() <= .08


def _jpeg(preview):
    if preview is None:
        return None
    import cv2 as cv

    for quality in (88, 74):
        ok, encoded = cv.imencode(".jpg", preview, [cv.IMWRITE_JPEG_QUALITY, quality])
        if ok and encoded.size <= MAX_IMAGE_BYTES:
            return encoded.tobytes()
    return None


class ScreenLog:
    trace_selection = False
    review_outcome = False
    tier_prefix = None
    tier_veto = False

    def __init__(self, job_id, execution):
        try:
            self.job_id = UUID(str(job_id))
        except ValueError:
            self.job_id = None
        self.execution = execution
        self.counts = {}
        self.usage = {}
        self._sent_frames = set()
        self.review_motion = None
        self._battle_at = None
        self._clear_next = None
        self._clear_gap = False
        self._clear_hit = False
        self._saw_clear = False
        self._caption = None
        self._caption_epoch = None
        self._play_epoch = None
        self._caption_open = False
        self._neutral_caption = None
        self.late_caption = None
        self._reward_tail = deque(maxlen=5)
        self._reward_seq = self.reward_window = None
        self.clear_result_pair()
        self.clear_reward()
        self._gap_ticket = None
        self._selection_seq = None
        self._opposed = set()
        self._reset_pair()
        self._local_review = True
        self._return_pending = False
        self.round = "0"
        self.baseline = {}
        self.failed = False
        self.phase = "unknown"
        self._latest = None
        self._recent = deque(maxlen=8)
        self._pending_selections = ()
        self.reuse_trace = deque(maxlen=MAX_REUSE)
        self.reuse_truncated = False
        self.known()

    def record_reuse(self, memory, key, kind, action):
        if (self.round == "0" or action not in ("tap", "swipe", "back", "finish")
                or kind not in ("model_verified", "replay_verified") or type(key) is not tuple):
            return
        tenant = memory.tenant.pk
        if not isinstance(tenant, UUID) or not memory.version:
            return
        if len(key) == 2 and key[0] in ("entry", "related", "sibling"):
            original = memory.entries.get(("entry" if key[0] == "related" else key[0], key[1]))
            if kind != "replay_verified" or not original:
                return
            row = original[2]
            if row.tenant_id != tenant or row.game_version != memory.version:
                return
            key = (row.scope, row.cue, row.action, row.successor)
        elif key not in memory.confirmed or key in memory.borrowed:
            return
        if len(key) != 4 or key[2] != action or not all(type(v) is str and v for v in key):
            return
        payload = json.dumps([str(tenant), memory.version, key], separators=(",", ":"), ensure_ascii=True)
        token = sha256(payload.encode("ascii")).hexdigest()[:32]
        if len(self.reuse_trace) == self.reuse_trace.maxlen:
            self.reuse_truncated = True
        self.reuse_trace.append(dict(round=int(self.round), key=token, kind=kind, action=action))
        return token

    def snapshot(self):
        row = self.usage.setdefault(self.round, {})
        scan = SCAN_COST_KEYS if self.round == "0" and any(k in self.counts for k in SCAN_COST_KEYS) else ()
        for key in ("memory", "replayed", "replay_success", "local_waits", "wait_success",
                    *SCAN_KEYS, *scan, "nav_replays", *REPLAY_KEYS, *NAV_MISS_KEYS):
            row[key] = self.counts.get(key, 0) - self.baseline.get(key, 0)
        empty = dict.fromkeys(JEV_KEYS, 0)
        return {k: empty | v for k, v in self.usage.items()}

    def start_round(self, number):
        self.snapshot()
        self.late_caption = None
        self._reward_seq = self.reward_window = None
        self.clear_result_pair()
        self.clear_reward()
        self.tier_prefix = None
        self.tier_veto = False
        self._gap_ticket = None
        self._selection_seq = None
        self._opposed.clear()
        self._reset_pair()
        self._battle_at = None
        self.round = str(number)
        self.baseline = self.counts.copy()

    def battle_tick(self, at, *, local=True):
        previous = self._battle_at
        self._battle_at = at
        if at is None or previous is None:
            return
        ms = round(1000 * at) - round(1000 * previous)
        row = self.usage.setdefault(self.round, {})
        row["battle_ms"] = row.get("battle_ms", 0) + ms
        row["local_observe_ms"] = row.get("local_observe_ms", 0) + (ms if local else 0)

    def _observing(self):
        return self.round == "1" and (self.trace_selection is True or self.review_outcome is True)

    def start_caption_stats(self):
        if self.round == "1" and self.trace_selection is True:
            row = self.usage.get("1", {})
            for key in CAPTION_CLOSE_KEYS:
                row.pop(key, None)
            if self._caption_open and self._neutral_caption is None:
                return row

    def invalidate_pair(self):
        self.independent_clear = False
        self.pair_decision = self.pair_source = self._pair_last = None
        self._pair_returned = False

    def _reset_pair(self):
        self.invalidate_pair()
        self._pair_fresh = False
        self._pair_play = self._pair_best = self._pair_peer = self._pair_review = self._pair_sealed = None
        self._pair_anchor = self.paired_resource = None
        self.paired_caption = None
        self.paired_block = None
        self.gap_pair = self.gap_block = None

    def gap_ticket(self, seq, connection):
        self._gap_ticket = None
        if (type(seq) is int and seq > 0 and type(connection) is int and connection == 0
                and self.round == "1" and self.trace_selection is True and self.review_outcome is True
                and self.failed is False and self._caption_open and self._clear_gap is False
                and self._neutral_caption is None and self._pair_review is None
                and self._pair_play is not None and self._pair_play[:2] == (seq, connection)):
            self._gap_ticket = seq
        return self._gap_ticket

    def resume_gap(self, ticket, connection):
        issued, self._gap_ticket = self._gap_ticket, None
        if (type(ticket) is int and ticket == issued and type(connection) is int and connection == 1
                and self.round == "1" and self.trace_selection is True and self.review_outcome is True
                and self.failed is False and self._caption_open and self._clear_gap is True
                and self._neutral_caption is None and self._caption is None and self._pair_play is None
                and self.usage.get("1", {}).get("clear_gaps") == 1):
            self._pair_play = ticket, connection, 0, 0.

    def discard_gap(self):
        if self._clear_gap is True:
            self._drop_pre_gap()
            self._gap_ticket = None
            self._reset_pair()

    def _drop_pre_gap(self):
        row = self.usage.get(self.round, {})
        for key in PRE_GAP_KEYS:
            row.pop(key, None)

    def _observe_pre_gap(self, epoch, frame_number, seq, connection):
        row = self.usage.get("1", {})
        if (self.round != "1" or self.trace_selection is not True or self.review_outcome is not True
                or self.failed or self._clear_next is None or row.get("clear_gaps") or not self._caption_open
                or self._neutral_caption is not None or type(connection) is not int or connection != 0):
            return
        pair = 4
        if (type(seq) is int and seq > 0 and type(epoch) is int and self._play_epoch == epoch
                and self._pair_play is not None and self._pair_play[:2] == (seq, connection)
                and self._pair_last is not None and type(frame_number) is int and frame_number >= self._pair_last[0]):
            if self._caption is None and self._caption_epoch is None:
                pair = 0
            elif self._caption is not None and self._caption_epoch == epoch and self._caption[4] is False:
                pair = 1 if self._pair_peer is None else 2 + int(self._pair_fresh)
        row.update(pre_gap_pair=pair, pre_gap_ticket=int(self._gap_ticket is not None))

    def _pair_sample(self, prior, bands, image, epoch, frame_number, at):
        last = self._pair_best
        adjacent = last is not None and last[0] == epoch and last[1] < frame_number and last[2] < at
        if self._caption is not prior:
            self._pair_best = epoch, frame_number, at
            self._pair_peer = prior[1:3] if adjacent and prior[2].shape == self._caption[2].shape else None
            self._pair_fresh = self._pair_peer is not None and at - last[2] <= 1
        else:
            self._pair_best = None
            if adjacent and self._pair_peer is None:
                for band in bands:
                    if band.shape == prior[2].shape:
                        self._pair_peer = image.copy(), band
                        self._pair_fresh = at - last[2] <= 1
                        break

    def caption_at_review(self, epoch):
        self._pair_review = None
        if not self._observing():
            return
        if not self._caption_open:
            return "no_play", None
        play_gap = self._play_epoch != epoch if self._play_epoch is not None and epoch is not None else None
        if self._caption_epoch is None:
            snapshot = "no_candidate", play_gap
        elif self._caption is None or self._caption_epoch != epoch:
            snapshot = "gap_before_review", play_gap
        else:
            snapshot = self._caption, play_gap
        if self._pair_play is not None and type(play_gap) is bool:
            self._pair_review = snapshot, self._pair_peer if type(snapshot[0]) is tuple else None, self._pair_fresh
            if snapshot[0] == "gap_before_review":
                held = (self._caption is not None and self._caption[4] is False
                        and type(epoch) is int and self._play_epoch <= self._caption_epoch < epoch)
                self._pair_review += (held, held and self._pair_peer is not None and self._pair_last is not None)
        return snapshot

    def seal_caption(self, snapshot, gap, *, seq=None, connection=None):
        if self._observing() and self._neutral_caption is None and snapshot is not None:
            self._neutral_caption = (*snapshot, gap)
            self._caption = None
            candidate, play_gap = snapshot
            self._local_review = (self._local_review and self.trace_selection is True and self.review_outcome is True
                                  and self.failed is False and self._caption_open and type(play_gap) is bool
                                  and self._clear_gap is False and type(candidate) is tuple and candidate[4] is False)
            if (self._pair_review is not None and self._pair_review[0] is snapshot
                    and type(seq) is int and type(connection) is int and self._pair_play[:2] == (seq-1, connection)
                    and self._caption_open and self.failed is False
                    and (self._clear_gap is False or (self._clear_gap is True and connection == 1
                         and play_gap is True and type(candidate) is tuple and candidate[4] is True))
                    and self.trace_selection is True and self.review_outcome is True):
                self._pair_sealed = seq, connection, self._pair_review[1]
                if candidate == "gap_before_review":
                    held, paired = self._pair_review[3:]
                    paired = paired and self._pair_last is not None
                    flags = int(held), int(paired), int(paired and self._pair_review[2])
                    self.usage.setdefault("1", {}).update(zip(GAP_OBSERVATION_KEYS, flags))
                if not self._pair_review[2]:
                    self.invalidate_pair()
            self._pair_play = self._pair_best = self._pair_peer = self._pair_review = None
            return self._local_review

    def note_pair_return(self, first_seq, connection):
        self.independent_clear = False
        self._pair_returned = False
        if (type(first_seq) is int and type(connection) is int
                and self._pair_sealed is not None and self._pair_sealed[:2] == (first_seq, connection)
                and self.failed is False and self.review_outcome is True and self._observing()):
            if self._clear_gap:
                self.gap_pair = "unpaired"
            else:
                self._pair_returned = self._pair_last is not None
                self.paired_caption = "unpaired"
                self.paired_block = None

    def note_return_reconnect(self):
        self.invalidate_pair()
        if self._neutral_caption is not None and self._local_review and not self._return_pending and self.failed is False:
            self._return_pending = True
        else:
            self._local_review = False

    def clear_result_pair(self):
        self._result_previous = self._result_best = self._result_sealed = self.result_sample = None

    def _sample_result(self, image, stamp, candidates, hud):
        from drapo.stream_menu import ScreenObserver

        bands = {band.shape: (score, band) for score, band in candidates}
        strong = ScreenObserver.strong_hud(hud, image) if bands else None
        self.result_sample = frozenset(bands), strong
        frame = image.copy() if bands else None
        if self._result_previous is not None:
            prior, source, previous, old, hud_before = self._result_previous
            if (source() is image or prior[:2] != stamp[:2] or prior[2] > stamp[2]
                    or prior[3] >= stamp[3] or prior[4] >= stamp[4]):
                self._result_best = None
            elif prior[2] == stamp[2] and stamp[4] - prior[4] <= 1 and old and bands:
                for shape, (score, band) in bands.items():
                    if shape not in old:
                        continue
                    other, region = old[shape]
                    rank = hud_before and strong, min(score, other)
                    if self._result_best is None or rank >= self._result_best[0]:
                        self._result_best = rank, stamp, (previous, region, frame, band)
        self._result_previous = stamp, ref(image), frame, bands, strong

    def take_result_pair(self, seq):
        from .vmos_panels import paired_caption

        sealed, self._result_sealed = self._result_sealed, None
        if not sealed or type(seq) is not int or seq != sealed[0] or self.failed:
            return
        if sealed[1] is None:
            return "none"
        try:
            result = paired_caption(*sealed[1])
            if result in ("clear", "defeat"):
                opposite = "clear" if result == "defeat" else "defeat"
                if (result in self._opposed or result == "defeat" and self._saw_clear
                        or self.usage.get("1", {}).get("neutral_caption_" + opposite)):
                    return "conflict"
            return _enum(result, SAMPLED_PAIRS, "error")
        except Exception:
            return "error"

    def clear_reward(self):
        self._reward_tail.clear()
        self._reward_last = self._reward_anchor = self.reward_bands = None

    def _sample_reward(self, image, at, epoch, number, connection, *, review=False):
        import cv2 as cv
        from .vmos_panels import caption_bands, reward_panel

        if self._reward_anchor is False:
            return
        panel = reward_panel(image)
        if self._reward_anchor is not None:
            if not panel or self._reward_anchor[0] != connection:
                self.clear_reward()
                self._reward_anchor = False
            return
        if review and not panel:
            return
        if self._reward_last is not None:
            link, segment, prior, when = self._reward_last
            if (link, segment) != (connection, epoch) or number <= prior or not 0 < at - when <= 1:
                self.clear_reward()
        if panel:
            self._reward_anchor = connection, epoch, number, at
            return
        self.reward_bands = tuple(caption_bands(cv.cvtColor(image, cv.COLOR_BGR2GRAY)))
        self._reward_tail.append(self.reward_bands)
        self._reward_last = connection, epoch, number, at

    def review_reward(self, seq, connection, epoch, review):
        if seq == self._reward_seq:
            self._sample_reward(review.image, review.at, epoch, review.seq, connection, review=True)

    def seal_reward(self, seq, connection, epoch, review):
        anchor = self._reward_anchor
        valid = (self._reward_seq == seq - 1 and anchor and anchor[:2] == (connection, epoch)
                 and anchor[2] <= review.seq and anchor[3] <= review.at)
        self.reward_window = seq, tuple(self._reward_tail) if valid else None
        best = self._result_best
        self.clear_result_pair()
        if self._reward_seq == seq - 1:
            pair = None
            if best is not None:
                _, stamp, frames = best
                if (stamp[:2] == (seq - 1, connection) and type(epoch) is int and stamp[2] <= epoch
                        and stamp[3] <= review.seq and stamp[4] <= review.at):
                    pair = frames
            self._result_sealed = seq, pair
        self._reward_seq = None
        self.clear_reward()

    def observe_clear(self, at, image=None, *, played=False, epoch=None, frame_number=None, seq=None, connection=None,
                      hud=None):
        tracked = (self.trace_selection is True and self.review_outcome is True and self.round == "1"
                   and type(at) in (int, float)
                   and all(type(n) is int and n >= 0 for n in (epoch, frame_number, seq, connection)))
        self.reward_bands = None
        self.result_sample = None
        if played or at is None or image is None or not tracked or seq != self._reward_seq:
            self.clear_result_pair()
            self.clear_reward()
            self.reward_window = None
            if played or at is not None and seq != self._reward_seq:
                self._reward_seq = seq if played and tracked and isfinite(at) else None
        if at is not None or self._clear_gap:
            self._gap_ticket = None
        if self._clear_gap and (at is None or image is None or played):
            self._drop_pre_gap()
        elif at is None and image is None and not played:
            self._observe_pre_gap(epoch, frame_number, seq, connection)
        if at is None or image is None or played or self._neutral_caption is not None:
            self._reset_pair()
        elif self._pair_play is not None and (
                not tracked or self._pair_play[:2] != (seq, connection)
                or frame_number <= self._pair_play[2] or at <= self._pair_play[3]):
            self._reset_pair()
        elif self._pair_last is not None:
            if frame_number <= self._pair_last[0] or not isfinite(at) or at <= self._pair_last[1]:
                self.invalidate_pair()
            else:
                self._pair_last = frame_number, at
        if self._neutral_caption is not None:
            self.review_outcome = False
            if self._local_review and self._return_pending and at is None and image is None and not played:
                self.usage.setdefault("1", {})["neutral_return_reconnect"] = 1
            else:
                self._local_review = False
            self._return_pending = False
        if not self._observing():
            return
        if image is None and at is not None and not played:
            self._caption = None
            self._caption_epoch = None
            self._caption_open = False
            return
        row = self.usage.setdefault(self.round, {}) if self.trace_selection is True else {}
        if played or at is None:
            self._caption = None
            if played:
                if tracked:
                    self._pair_play = seq, connection, frame_number, at
                    if self._selection_seq is not None and self._selection_seq < seq and isfinite(at):
                        self._pair_last = frame_number, at
                    with suppress(Exception):
                        self._pair_anchor = _resource_anchor(self._latest)
                self._play_epoch = epoch
                self._caption_epoch = None
                self._caption_open = True
            if self._clear_hit:
                key = "clear_before_play" if played else "clear_before_gap"
                row[key] = row.get(key, 0) + 1
            if at is None and self._clear_next is not None and not self._clear_gap:
                row["clear_gaps"] = row.get("clear_gaps", 0) + 1
            self._clear_gap = at is None and self._clear_next is not None
            self._clear_next = 0. if self._clear_gap else at
            self._clear_hit = False
            return
        if self._clear_next is None or at < self._clear_next:
            return
        self._clear_next = at + .5
        if tracked and self._reward_seq == seq and self._neutral_caption is None and not self.failed:
            try:
                if image.shape != (1200, 540, 3) or not isfinite(at):
                    raise ValueError
                self._sample_reward(image, at, epoch, frame_number, connection)
            except Exception:
                self.clear_reward()
                self._reward_anchor = False
        try:
            from .vmos_panels import caption_candidate, seen
            if image.shape != (1200, 540, 3):
                raise ValueError
            hit = seen(image, "clear")
            candidates = None
            if self._caption_open and self._neutral_caption is None:
                prior = self._caption
                bands = []
                candidates = tuple(caption_candidate(image, bands=self.reward_bands))
                for score, band in candidates:
                    if self._caption is None or self._caption_epoch != epoch or score > self._caption[0]:
                        self._caption = (score, image.copy(), band, timezone.now(), self._clear_gap)
                        self._caption_epoch = epoch
                    bands.append(band)
                if self._pair_play is not None:
                    try:
                        self._pair_sample(prior, bands, image, epoch, frame_number, at)
                    except Exception:
                        self._reset_pair()
        except Exception:
            self.invalidate_pair()
            self.review_outcome = False
            row["clear_errors"] = row.get("clear_errors", 0) + 1
            self.clear_result_pair()
            return
        if (tracked and self._reward_seq == seq and self._neutral_caption is None and not self.failed
                and hud is not None and isfinite(at)):
            try:
                if candidates is None:
                    candidates = tuple(caption_candidate(image, bands=self.reward_bands))
                self._sample_result(image, (seq, connection, epoch, frame_number, at), candidates, hud)
            except Exception:
                self.clear_result_pair()
        if hit:
            self._saw_clear = True
        late = (tracked and not self._caption_open and self._neutral_caption is None
                and not self.failed and not self._opposed and self.pair_decision is None)
        if self._clear_gap:
            row["clear_gap_samples"] = row.get("clear_gap_samples", 0) + 1
            row["clear_gap_hits"] = row.get("clear_gap_hits", 0) + int(hit)
            return late
        row["clear_samples"] = row.get("clear_samples", 0) + 1
        if hit:
            row["clear_hits"] = row.get("clear_hits", 0) + 1
            if not self._clear_hit:
                row["clear_segments_hit"] = row.get("clear_segments_hit", 0) + 1
                self._clear_hit = True
        return late

    def remember(self, image, phase=None):
        self._latest = image
        if image is not None:
            self.failed = False
        else:
            self.clear_result_pair()
            self.clear_reward()
            self._reset_pair()
            self._caption = None
            self._recent.clear()
        if phase:
            self.phase = phase

    def known(self):
        self._incident = self._phase = self._signature = None

    def _authorized(self):
        if not settings.CLOUD or not self.job_id or type(self.execution) is not str or not self.execution:
            return False
        jobs = Job.objects.filter(pk=self.job_id, execution=self.execution, active=True,
                                  result="running", action__in=("run", "link", "sync", "events")).exclude(stop="stop")
        tenant = Tenant.objects.select_for_update().filter(
            pk__in=jobs.values("tenant_id"), provider="vmos", enabled=True).only("provider", "handover").first()
        return bool(tenant and not tenant.removing and jobs.select_for_update().filter(tenant=tenant).exists())

    def record_selections(self, steps):
        if not steps or self.round != "1" or self.trace_selection is not True or self._pending_selections:
            return
        last, counts = {}, {}
        for i, (tags, _, _, _) in enumerate(steps):
            for tag in tags:
                if tag in ("$difficulty", "row_context"):
                    last[tag] = i
                    counts[tag] = counts.get(tag, 0) + 1
        pending = []
        for i in sorted(set(last.values())):
            tags, receipt, image, captured = steps[i]
            rows = [dict(receipt, round=1, target=k, count=counts[k]) for k in tags if last.get(k) == i]
            pending.append((rows, image.copy(), captured))
        self._pending_selections = pending
        if counts.get("$difficulty") == 1:
            seq = steps[last["$difficulty"]][1].get("seq")
            if type(seq) is int and seq > 0:
                self._selection_seq = seq

    def tier_sample(self):
        if (self.trace_selection is not True or self.round != "1" or self._latest is None
                or self._selection_seq is None or "clear" in self._opposed):
            return
        picks = [(row, image) for rows, image, _ in self._pending_selections
                 for row in rows if row["target"] == "$difficulty"]
        if len(picks) != 1:
            return
        row, image = picks[0]
        if not all(type(row.get(k)) is int for k in ("frame", "seq", "x", "y", "count")):
            return
        x, y = row["x"], row["y"]
        prefix = self.tier_prefix
        if (row["count"] == 1 and row["seq"] == self._selection_seq and row["frame"] > 0
                and 0 <= x < 540 and 0 <= y < 1200
                and (prefix is None or (prefix.seq, prefix.x, prefix.y) == (row["seq"], x, y))):
            return image, (x, y), prefix, self._latest

    def flush_selections(self):
        self.independent_clear = False
        selected = False
        if self._pair_returned:
            with suppress(Exception):
                selected = self.tier_sample() is not None
        self.tier_prefix = None
        from .diagnostic_image import image_safety
        from .vmos_panels import caption_hud, caption_match, caption_views, unopposed_caption

        sealed, self._neutral_caption = self._neutral_caption, None
        caption, self._caption = self._caption, None
        pair, self._pair_sealed = self._pair_sealed, None
        anchor, self._pair_anchor = self._pair_anchor, None
        self._pair_play = self._pair_best = self._pair_peer = self._pair_review = None
        self.pair_decision = self.pair_source = None
        with suppress(Exception):
            self._flush_selections()
        if not self._observing():
            return
        if sealed is None:
            if self.trace_selection is True and caption and not self.failed and image_safety(caption[1], caption=True) == "safe":
                self._store_caption(caption)
            return
        candidate, play_gap, gap = sealed
        caption = None if isinstance(candidate, str) else candidate
        status = candidate if caption is None else "unknown"
        matched = False
        safety = "blocked"
        private_kind = None
        resumed = (self.gap_pair == "unpaired" and self._clear_gap is True and self.failed is False
                   and self.trace_selection is True and self.review_outcome is True and self._caption_open)
        pair_risk = {} if (resumed or self.paired_caption == "unpaired") and pair and pair[2] else None
        if caption is not None:
            rejection = {}
            safety = image_safety(caption[1], caption=True, rejection=rejection,
                                  **({"pair_risk": pair_risk} if pair_risk is not None else {}))
            local = (self._local_review and not self._return_pending and self.failed is False and self._caption_open
                     and (self.review_outcome is True or self.usage.get("1", {}).get("neutral_return_reconnect") == 1))
            local_safe = rejection.get("local_safe") is True and rejection.get("local_reason") is None and (
                safety in ("safe", "hud_unreadable") or safety == "blocked" and rejection.get("reason") == "sensitive")
            if safety in ("safe", "hud_unreadable") or self.trace_selection is True:
                if local and local_safe:
                    try:
                        status, matched = caption_match(*caption_views(caption[2], strict=True, exact=True))
                    except (OSError, ValueError, SubprocessError):
                        status, matched = "unknown", False
                else:
                    status, matched = caption_match(*caption_views(caption[2], exact=True))
                if matched and rejection.get("local_reason") == "private":
                    private_kind = _enum(rejection.get("private_kind"), NEUTRAL_PRIVATE_KINDS, "other")
                if status == "defeat":
                    matched = not self._saw_clear and "defeat" not in self._opposed
                elif status == "clear":
                    matched = matched and self.trace_selection is True
        trace = self.trace_selection is True and status in ("clear", "defeat")
        if self.trace_selection is True:
            row = self.usage.setdefault("1", {})
            row.update({"neutral_caption_" + status: 1, "neutral_review_gap": int(gap)})
            if trace:
                row["neutral_reject_error"] = 1
                if caption is not None:
                    label = rejection.get("reason", safety) if safety == "blocked" else safety
                    if label in NEUTRAL_SAFETY:
                        row["neutral_safety_" + label] = 1
            if play_gap is not None:
                row["neutral_play_gap"] = int(play_gap)
            if caption is not None:
                if safety == "safe":
                    with suppress(Exception):
                        self._store_caption(caption)
                else:
                    row["neutral_caption_sensitive"] = 1
        if not matched:
            reason = "conflict" if status == "defeat" else "words"
        elif self.review_outcome is not True or self.failed is not False or not self._caption_open:
            reason = "observation"
        elif (not (play_gap is False or (play_gap is True and status == "clear" and self.trace_selection is True))
              or self._clear_gap is not False or caption is None or caption[4] is not False):
            reason = "gap"
        elif safety not in ("safe", "hud_unreadable"):
            reason = rejection.get("reason", "blocked")
        else:
            reason = None if unopposed_caption(caption[1], caption[2], status) is True else "direction"
        if trace:
            row.pop("neutral_reject_error")
            qualify = reason is None and status == "clear" and play_gap is False
            strong = None
            if reason:
                row["neutral_reject_" + reason] = 1
            elif qualify:
                with suppress(Exception):
                    strong = caption_hud(caption[1], safety)
                    if strong is True:
                        row["neutral_clear_qualified"] = 1
            if private_kind:
                row["neutral_private_" + private_kind] = 1
                with suppress(Exception):
                    if not (qualify and safety == "hud_unreadable"):
                        strong = _strong_hud(caption[1])
                    if type(strong) is bool:
                        row["neutral_private_hud"] = int(strong)
            if status == "clear":
                issue = "error"
                with suppress(Exception):
                    if not local_safe:
                        issue = _enum(rejection.get("local_reason"), NEUTRAL_LOCAL_REJECTIONS, "unknown")
                    elif not matched:
                        issue = "words"
                    elif not local:
                        issue = "observation"
                    elif reason and (reason == "direction" or unopposed_caption(caption[1], caption[2], status) is not True):
                        issue = "direction"
                    else:
                        if not (qualify and safety == "hud_unreadable"):
                            strong = _strong_hud(caption[1])
                        if type(strong) is bool:
                            issue = None if strong else "hud"
                row["neutral_local_reject_" + issue if issue else "neutral_clear_local"] = 1
        if pair_risk is not None and caption is not None and (local or resumed):
            prior = rejection.get("local_reason")
            if safety not in ("safe", "hud_unreadable") or prior in ("fields", "unreadable", "transaction", "prompt"):
                pair_risk["blocked"] = True
            pair_risk.update(saw_clear=self._saw_clear or status == "clear",
                             saw_defeat=status == "defeat" or prior == "defeat")
            label, block = "unknown", None
            with suppress(Exception):
                from .vmos_panels import paired_caption
                blocked = {}
                outcome = paired_caption(*caption[1:3], *pair[2], first_risk=pair_risk, rejection=blocked)
                label = _enum(outcome, NEUTRAL_PAIRS, "unknown")
                if label == "blocked":
                    block = _enum(blocked.get("block"), NEUTRAL_PAIR_BLOCKS, "other")
            if resumed:
                self.gap_pair, self.gap_block = label, block
            else:
                self.paired_caption, self.paired_block = label, block
                if (status == "defeat" and reason is None and (label in ("clear", "conflict", "direction")
                        or block == "conflict" or pair_risk.get("loss") is False)):
                    reason = "conflict"
                    if trace:
                        row["neutral_reject_conflict"] = 1
                decision, source = label, "paired_caption"
                permitted = safety in ("safe", "hud_unreadable") and reason in (None, "gap")
                sensitive = safety == "blocked" and rejection.get("reason") == "sensitive" and reason in ("sensitive", "gap")
                aligned = None
                if label == "blocked" and block in NEUTRAL_RESOURCE_BLOCKS:
                    check = _enum(blocked.get("resource_check"), ("matched", "token", "position"), None)
                    if check == "matched":
                        aligned = False
                        with suppress(Exception):
                            aligned = _resource_aligned(anchor, caption[1], pair[2][0])
                        self.paired_resource = "aligned" if aligned else "anchor"
                        if aligned and prior not in ("fields", "unreadable", "transaction", "prompt"):
                            decision = _enum(blocked.get("hud_status"), ("clear", "defeat"), None)
                            source = "paired_hud"
                            permitted = permitted or sensitive
                    else:
                        self.paired_resource = check
                if (self._pair_returned and self.review_outcome is True and self._clear_gap is False
                        and matched and status not in self._opposed):
                    if permitted and status == decision and decision in ("clear", "defeat"):
                        self.pair_decision, self.pair_source = decision, source
                    elif (selected and status == "clear" and label == "blocked" and (permitted or sensitive)
                          and block in ("numbers", "symbol", "mixed", *NEUTRAL_RESOURCE_BLOCKS)
                          and prior not in ("fields", "unreadable", "transaction", "prompt", "defeat")
                          and blocked.get("independent_clear") is True):
                        with suppress(Exception):
                            if aligned is None:
                                aligned = _resource_aligned(anchor, caption[1], pair[2][0])
                            self.independent_clear = aligned is True
        self.tier_veto = (status == "defeat" or reason in ("conflict", "direction")
                          or caption is not None and rejection.get("local_reason") in (
                              "defeat", "transaction", "fields", "prompt")
                          or any(v in ("defeat", "direction", "conflict", "hard")
                                 for v in (self.paired_caption, self.paired_block, self.gap_pair, self.gap_block)))
        if reason is None and not (status == "defeat" and self.paired_caption == "blocked"):
            return status

    def _flush_selections(self):
        pending, self._pending_selections = self._pending_selections, ()
        if self.round != "1" or self.trace_selection is not True:
            return
        for rows, image, captured in pending:
            data = _jpeg(_game_preview(image)[0])
            with transaction.atomic():
                if not self._authorized():
                    return
                images = ScreenIncident.objects.filter(job_id=self.job_id, screenshot__isnull=False)
                if data and images.count() >= MAX_IMAGES:
                    data = None
                ScreenIncident.objects.create(job_id=self.job_id, phase="selection", created=captured,
                                              screenshot=data, decisions=rows)

    def _store_caption(self, caption):
        _, _, band, captured, gap = caption
        data = _jpeg(band)
        with transaction.atomic():
            if not data or not self._authorized() or not Job.objects.filter(
                    pk=self.job_id, action="run", options__testRun=True, stop="").exists():
                return
            rows = ScreenIncident.objects.filter(job_id=self.job_id)
            if rows.filter(phase="caption").exists() or rows.filter(screenshot__isnull=False).count() >= MAX_IMAGES - 1:
                return
            rows.create(job_id=self.job_id, phase="caption", created=captured, screenshot=data, decisions=[{"gap": gap}])

    def unknown(self, phase, image=None, *, final=False):
        normalized = normalize_phase(phase)
        try:
            preview, signature = _game_preview(image)
            same = self._incident and self._phase == normalized and _similar(self._signature, signature)
            if same and (not final or preview is None):
                return
            data = _jpeg(preview)
        except Exception:
            same, signature, data = False, None, None
        with transaction.atomic():
            if not self._authorized():
                self.known()
                return
            if same and data:
                ScreenIncident.objects.filter(pk=self._incident, job_id=self.job_id).update(screenshot=data)
                self._signature = signature
                return
            history = list(self._recent)
            row = ScreenIncident.objects.create(job_id=self.job_id, phase=normalized, screenshot=data,
                                                decisions=history, attempts=sum(d["called"] for d in history))
            if data:
                older = ScreenIncident.objects.filter(job_id=self.job_id, screenshot__isnull=False).order_by("-id")
                ScreenIncident.objects.filter(pk__in=older.values("pk")[MAX_IMAGES:]).update(screenshot=None)
        self._recent.clear()
        self._incident, self._phase, self._signature = row.pk, normalized, signature

    def failure(self, phase, reason, image=None, *, elapsed_ms=0):
        self.clear_result_pair()
        self.clear_reward()
        self._reward_seq = self.reward_window = None
        self.invalidate_pair()
        self.failed = True
        self._local_review = False
        try:
            if phase in ("off", "shutdown", None):
                phase = self.phase
            self.unknown(phase, self._latest if image is None else image, final=True)
            self.decision(model="local", action="stop", outcome="failed", reason=reason,
                          elapsed_ms=elapsed_ms, called=False)
        except Exception:
            self.known()

    def verified_batch(self):
        incident = self._incident
        if not incident:
            return None, None
        entries = []
        return partial(self.decision, _verified=entries), lambda: self._append(incident, entries)

    def decision(self, *, model, action, outcome, reason="", confidence=None, elapsed_ms=0, called=True,
                 frame_ids=None, frame_ages_ms=None, duplicates=None, span_ms=None, input_tokens=None, cost=None, phase=None,
                 http_status=None, provider_code=None, provider_message=None, memory_miss=None, target_gate=None,
                 target_box_supplied=None, win_box_supplied=None, template_source=None, _verified=None):
        if self.round == "1":
            if action == "defeat":
                self._opposed.add("clear")
                self.independent_clear = False
            if action == "victory" or win_box_supplied is True:
                self._opposed.add("defeat")
            if self.pair_decision in self._opposed:
                self.invalidate_pair()
        entry = sanitize_decision(dict(model=model, action=action, outcome=outcome, reason=reason,
                                       confidence=confidence, elapsed_ms=elapsed_ms, called=called,
                                       frame_ids=frame_ids, frame_ages_ms=frame_ages_ms, duplicates=duplicates,
                                       span_ms=span_ms, input_tokens=input_tokens, cost=cost,
                                       http_status=http_status, provider_code=provider_code, provider_message=provider_message,
                                       target_box_supplied=target_box_supplied, win_box_supplied=win_box_supplied,
                                       template_source=template_source,
                                       memory_miss=memory_miss, target_gate=target_gate, timestamp=timezone.now().isoformat()))
        if entry["called"] and entry["model"] == JEV_MODEL:
            row = self.usage.setdefault(self.round, {})
            row["jev_calls"] = row.get("jev_calls", 0) + 1
            nano = entry.get("cost", -1) * 1_000_000_000
            charge = round(nano) if 0 <= nano < 2**53 else None
            known = row.get("jev_nano_usd", 0)
            if charge is None or (charge == 0 and nano != 0) or known + charge >= 2**53:
                row["jev_unpriced"] = row.get("jev_unpriced", 0) + 1
            else:
                row["jev_nano_usd"] = known + charge
        if entry["called"] and entry["model"] == "google/gemini-4-neon":
            settlement = phase in ("results", "loss_return")
            kind = "wait" if action == "wait" else "outcome" if settlement else "navigation"
            row = self.usage.setdefault(self.round, {})
            if (settlement or phase == "event_run") and type(self.review_motion) is bool:
                entry["review_motion"] = self.review_motion
            cost_key = kind + "_micro_usd"
            if "cost" in entry:
                row[cost_key] = row.get(cost_key, 0) + round(entry["cost"] * 1_000_000)
            frames = entry.get("frame_ids", ())
            before = len(self._sent_frames)
            self._sent_frames.update(frames)
            repeated = len(frames) - (len(self._sent_frames) - before)
            for key, amount in (("calls", 1), (kind, 1), ("elapsed_ms", entry["elapsed_ms"]),
                                ("input_tokens", entry.get("input_tokens", 0)),
                                ("images_sent", len(frames) or 1), ("images_repeated", repeated),
                                ("unpriced", int("cost" not in entry)),
                                ("micro_usd", round(entry.get("cost", 0) * 1_000_000))):
                row[key] = row.get(key, 0) + amount
        if _verified is not None and not entry["called"] and entry["model"] == "local" and entry["outcome"] == "verified":
            _verified.append(entry)
            return
        if not self._incident:
            if "frame_ids" in entry or not entry["called"] and entry["reason"]:
                self._recent.append(entry)
            return
        self._append(self._incident, [entry])

    def _append(self, incident, entries):
        if not entries or self._incident != incident:
            return
        with transaction.atomic():
            if not self._authorized():
                self.known()
                return
            row = ScreenIncident.objects.select_for_update().defer("screenshot").get(
                pk=incident, job_id=self.job_id)
            row.decisions = (row.decisions + entries)[-MAX_DECISIONS:]
            row.attempts += sum(entry["called"] for entry in entries)
            row.save(update_fields=["decisions", "attempts", "updated"])
