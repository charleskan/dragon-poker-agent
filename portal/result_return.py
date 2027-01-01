import re
from contextlib import suppress
from dataclasses import replace
from time import monotonic

from drapo.device import PACKAGE
from drapo.registration import clean, recognize
from drapo.skills import SkillReader
from drapo.trial import RETURN_STATES
from drapo.vision import Reader
from drapo.vision_agent import SPLIT_RESULTS_GOAL
from .jev_menu import menu_image, read_menu
from .menu_session import MENU_MAX_AGE, NavigationIncomplete, Observation, device_action
from .menus import normalize, result_content_risk
from .settlement import RETURN_MENU, split_next, split_tap_point
from .transfer_screen import rectangles
from .visual_memory import menu_vector, similar
from .vmos_hud import battle_hud, menu_header, read_stats
from .vmos_observer import same_menu
from .vmos_panels import reward_panel, seen
from .vmos_unknown import game_visible, keyboard_hidden, recover
from .vmos_visit import _RETURN, _blocked


_PROMPT = re.compile(
    r"有償|購入|[¥￥$]|復活|回復する|使用する|交換する|よろし|同意|承認|入力|ログイン|"
    r"出発する|部屋作成|メンバー募集中|キャンセル|いいえ|決定|ダウンロード|エラー|はい")
_RETRY = re.compile(r"再挑戦|再戦|リトライ|もう一度|もう一回|retry", re.I)
_MENUS = ("home", "everyone", "areas", "stage")


def _result_view(image):
    view = image.copy()
    view[:96] = view[1176:] = 0
    return view


def _side_rejection(rows, point):
    left = point[0] < 500
    for row in rows:
        if _RETRY.search(row["text"]) and (row["x"] < 270 if left else row["x"] + row["w"] > 270):
            return "side_cross" if row["x"] < 270 < row["x"] + row["w"] else "retry_side"
        if "次へ" in row["text"] and (row["x"] + row["w"] > 270 if left else row["x"] < 270):
            return "side_cross" if row["x"] < 270 < row["x"] + row["w"] else "next_side"


def _symbol_review(rows, point):
    from .diagnostic_image import _observed_slot, _resource_shape
    from .vmos_panels import BOXES, _CONTACT, _calendar_bounds

    labels = [clean(row["text"]) for row in rows]
    text = "".join(labels)
    count = text.count("@")
    contact = _CONTACT.search(text) or re.search(r"mail|tel|contact|アドレス|電話|\d{1,4}-\d{2,4}-\d{3,4}", text, re.I)
    report = dict(split_mark="multiple" if count > 1 else "uncertain", split_region="unknown",
                  split_slot="unknown", split_isolation="contact" if contact else "unknown", split_extra="other")
    if _PROMPT.search(text) or any(label.upper() in ("OK", "YES", "NO") for label in labels):
        report["split_extra"] = "prompt"
    elif point:
        with suppress(KeyError, TypeError, ValueError):
            report["split_extra"] = "retry_conflict" if _side_rejection(rows, point) else "none"
    if count != 1:
        return report
    label, row = next((s, r) for s, r in zip(labels, rows) if "@" in s)
    if label == "@":
        report["split_mark"] = "standalone"
    box = _calendar_bounds(row, "_row_raw")
    word = _calendar_bounds(row, "_at_raw")
    if not (box and word and box[0] <= word[0] < word[2] <= box[2]
            and 96 <= box[1] <= word[1] < word[3] <= box[3] <= 1176):
        return report
    if label != "@":
        prefix = (label.startswith("@") and row.get("single_word") is False
                  and row.get("words_complete") is True and row.get("coin_mark_box"))
        report["split_mark"] = "prefix" if prefix else "merged"
    shape = _resource_shape(label, row) == "coin_icon"
    slot = _observed_slot(label, row) == "coin_icon"
    report["split_slot"] = "icon" if slot else "shape" if shape else "none"
    _, top, _, height = BOXES["results"][1]
    controls = word[1] < min(1176, top + 2*height) and word[3] > top - height
    report["split_region"] = "controls" if controls else "resource" if shape else "body"
    if contact:
        return report
    if not slot and re.search(r"[\w.+%-]@|@[\w.+%-]", label):
        report["split_isolation"] = "adjacent"
        return report
    missing = row.get("words_complete") is not True or report["split_mark"] == "merged"
    x, y, right, bottom = box
    for other in rows:
        if other is row:
            continue
        bounds = _calendar_bounds(other, "_row_raw") or _calendar_bounds(other, "_extent_raw")
        if not bounds:
            missing = True
            continue
        x2, y2, r2, b2 = bounds
        h = max(bottom-y, b2-y2)
        if max(y2-bottom, y-b2) < h and max(x2-right, x-r2) < 2*h:
            report["split_isolation"] = "adjacent"
            return report
    if not missing:
        report["split_isolation"] = "separate"
    return report


def _screen_rejection(image, point, *, diagnostic=None):
    if image.shape != (1200, 540, 3):
        return "frame"
    if rectangles(image):
        return "fields"
    if _blocked(image):
        return "panel"
    indicators = SkillReader().battle_indicators(image)
    reader = Reader()
    if battle_hud(indicators) or reader.read(image) is not None:
        return "battle"
    if reader.detail.get("marker", 1) >= .58:
        return "marker"
    try:
        view = _result_view(image)
        rows = recognize(view, mark_words=True, calendar_bounds=True) if type(diagnostic) is dict else recognize(view)
    except Exception:
        return "ocr"
    text = "".join(row["text"] for row in rows)
    if not any(c.isalnum() for c in text):
        return "ocr"
    reason = result_content_risk(rows)
    if reason is not None:
        if type(diagnostic) is dict and reason in ("symbol", "symbol_joined"):
            with suppress(Exception):
                diagnostic.update(_symbol_review(rows, point))
        return reason
    if _PROMPT.search(text) or any(row["text"].upper() in ("OK", "YES", "NO") for row in rows):
        return "prompt"
    if not point:
        if _RETRY.search(text) or "次へ" in text:
            return "no_split_match"
        if reward_panel(image) or seen(image, "results") or seen(image, "clear"):
            return "results"
        return None if menu_header(read_stats(image), indicators) else "menu_header"
    if reward_panel(image) or any(seen(image, key) for key in (*_MENUS, "results", "clear")):
        return "results"
    return _side_rejection(rows, point)


def _split_rejection(image, point, *, diagnostic=None):
    try:
        if not (isinstance(point, tuple) and len(point) == 2 and all(0 < x < 1000 for x in point) and point[0] != 500):
            return "target"
        if type(diagnostic) is dict:
            return _screen_rejection(image, point, diagnostic=diagnostic)
        return _screen_rejection(image, point)
    except Exception:
        return "error"


def safe_split_result(image, point):
    return _split_rejection(image, point) is None


def _usable_menu(memory, pair, log, before=None):
    vectors = [menu_vector(menu_image(frame.image)) for frame in pair]
    if (not similar(*vectors, whole=True)
            or before is not None and any(similar(before, v, whole=True) for v in vectors)):
        return False
    if any(all(seen(f.image, key) for f in pair) for key in _MENUS):
        return True
    known = [set(memory._context(RETURN_MENU, v, page=True)[2]) for v in vectors]
    if any(k[2:] == ("finish", "menu") and k not in memory.borrowed for k in known[0] & known[1]):
        return True
    options = {key: (label, None) for key, (label, _) in _RETURN.items()}
    answer = read_menu(_result_view(pair[-1].image), goal="Classify a usable navigation menu only. Stop for battle, "
                       "results, dialogs, retry, payment, departure or private information. Never act.",
                       options=options, screen_log=log)
    return answer.choice in options


def return_results(phone, rental, args, stop):
    runner, log, memory = rental.runner, args.screen_log, rental.runner.memory
    runner.return_state = "checking"
    sequence = phone.sequence
    prefix = ""

    def mark(reason):
        state = prefix + reason
        runner.return_state = state if state in RETURN_STATES else "unsafe"

    def require(ok, state):
        if not ok:
            mark(state)
            raise NavigationIncomplete

    def check(seconds, frame=None, *, claimed=False):
        state = "claimed" if claimed else "session"
        mark(state)
        require(not stop.is_set() and not runner.finish.is_set() and phone.sequence == sequence
                and runner.return_allowed(seconds) is True and monotonic() + seconds < phone.deadline, state)
        if frame:
            require(frame.seq == sequence and 0 <= monotonic() - frame.captured <= MENU_MAX_AGE,
                    "claimed" if claimed else "stale")

    def capture():
        nonlocal sequence
        check(0)
        mark("foreground")
        at = monotonic()
        frame = phone.observe()
        require(frame.package == PACKAGE and keyboard_hidden(phone), "foreground")
        require(type(frame.seq) is int and frame.seq == sequence + 1 == phone.sequence, "sequence")
        sequence = frame.seq
        mark("frame")
        image = normalize(frame.image)
        mark("identity")
        require(args.identity.owns(image) is True, "identity")
        return replace(frame, image=image, captured=at)

    def pair():
        frames, anchor = [], None
        for _ in range(2):
            if frames:
                require(not stop.wait(.75), "session")
            frame = capture()
            mark("error")
            match = split_next(memory, frame.image)
            if not frames:
                require(not (prefix == "post_" and match), "unchanged")
                anchor = match
            else:
                require(0 < frame.captured - frames[0].captured <= MENU_MAX_AGE, "interval")
                require(not match and not anchor or match and anchor and match[0] is anchor[0]
                        and match[1] == anchor[1], "anchor")
            reason = _split_rejection(frame.image, anchor[1]) if anchor else _screen_rejection(frame.image, None)
            require(reason is None, reason)
            frames.append(frame)
        check(0, frame)
        return frames, anchor

    saved = phone.screen_log
    phone.screen_log = None
    try:
        require(runner.action == "sync" and type(runner.result_from) is str and runner.result_from
                and rental.lease.get("verified") is True
                and not rental.result_claimed and phone.live_guard is None and saved is log is runner.screen_log
                and log.job_id == runner.job_id and log.execution == runner.execution
                and memory.version and memory.signature and memory.signature == args.identity.raw, "session")
        check(60)
        prefix = "pre_"
        frames, anchor = pair()
        before = None
        if anchor:
            first, last = frames
            require(same_menu(first.image[96:1176], last.image[96:1176]), "motion")
            before = menu_vector(menu_image(last.image))
            check(20, last)
            mark("model")
            observation = Observation(_result_view(last.image), last.seq, last.captured, last.captured)
            decision = recover((observation,), goal=SPLIT_RESULTS_GOAL, phase="results", last_action=None,
                               hint="", screen_log=log, timeout=MENU_MAX_AGE)
            require(decision.choice == "tap", "model")
            mark("target")
            point = split_tap_point(memory, anchor, first.image, last.image, decision)
            require(point == anchor[1], "target")
            action = device_action(replace(decision, points=point).gesture())
            check(20, last)

            def commit():
                nonlocal prefix
                prefix = "locked_"
                mark("frame")
                image = normalize(phone.image())
                mark("identity")
                require(args.identity.owns(image) is True, "identity")
                reason = _split_rejection(image, point)
                require(reason is None, reason)
                mark("target")
                require(split_tap_point(memory, anchor, first.image, image, decision) == point, "target")
                mark("foreground")
                require(game_visible(phone), "foreground")
                check(20, last)
                prefix = ""
                runner.return_state = "claim"
                require(runner.claim_return() is True, "claim")
                check(20, last, claimed=True)
                runner.return_state = "ack"

            prefix = ""
            runner.return_state = "ack"
            reply = phone.act(action, frame=last, before_input=commit)
            sequence += 1
            require(rental.result_claimed is True and isinstance(reply, dict) and type(reply.get("seq")) is int
                    and reply["seq"] == sequence == phone.sequence, "ack")
            prefix = "post_"
            require(not stop.wait(1.3), "session")
            frames, _ = pair()
        mark("menu")
        require(_usable_menu(memory, frames, log, before), "menu")
        mark("foreground")
        require(game_visible(phone), "foreground")
        check(0, frames[-1])
        runner.return_state = "returned" if anchor else "already_menu"
        return 1
    except Exception:
        raise NavigationIncomplete("未能核實原機結算返回，沒有重送。") from None
    finally:
        phone.screen_log = saved
