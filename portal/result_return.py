import re
from dataclasses import replace
from time import monotonic

from drapo.device import PACKAGE
from drapo.registration import recognize
from drapo.skills import SkillReader
from drapo.vision import Reader
from drapo.vision_agent import SPLIT_RESULTS_GOAL
from .jev_menu import menu_image, read_menu
from .menu_session import MENU_MAX_AGE, NavigationIncomplete, Observation, device_action
from .menus import SESSION_CONFLICT, UNSAFE, normalize, protected_game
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


def _safe_screen(image, point):
    if image.shape != (1200, 540, 3) or rectangles(image) or _blocked(image):
        return False
    indicators = SkillReader().battle_indicators(image)
    reader = Reader()
    if battle_hud(indicators) or reader.read(image) is not None or reader.detail.get("marker", 1) >= .58:
        return False
    view = image.copy()
    view[:96] = view[1176:] = 0
    rows = recognize(view)
    text = "".join(row["text"] for row in rows)
    if (not any(c.isalnum() for c in text) or protected_game(rows) or SESSION_CONFLICT.search(text)
            or UNSAFE.search(text) or _PROMPT.search(text)
            or any(row["text"].upper() in ("OK", "YES", "NO") for row in rows)):
        return False
    if not point:
        return (not _RETRY.search(text) and "次へ" not in text and not reward_panel(image)
                and not seen(image, "results") and not seen(image, "clear")
                and menu_header(read_stats(image), indicators))
    if reward_panel(image) or any(seen(image, key) for key in (*_MENUS, "results", "clear")):
        return False
    left = point[0] < 500
    for row in rows:
        if _RETRY.search(row["text"]) and (row["x"] < 270 if left else row["x"] + row["w"] > 270):
            return False
        if "次へ" in row["text"] and (row["x"] + row["w"] > 270 if left else row["x"] < 270):
            return False
    return True


def safe_split_result(image, point):
    try:
        return (isinstance(point, tuple) and len(point) == 2 and all(0 < x < 1000 for x in point)
                and point[0] != 500 and _safe_screen(image, point))
    except Exception:
        return False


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
    answer = read_menu(pair[-1].image, goal="Classify a usable navigation menu only. Stop for battle, "
                       "results, dialogs, retry, payment, departure or private information. Never act.",
                       options=options, screen_log=log)
    return answer.choice in options


def return_results(phone, rental, args, stop):
    runner, log, memory = rental.runner, args.screen_log, rental.runner.memory
    runner.return_state = "checking"
    sequence = phone.sequence

    def require(ok, state):
        if not ok:
            runner.return_state = state
            raise NavigationIncomplete

    def check(seconds, frame=None):
        runner.return_state = "session"
        require(not stop.is_set() and not runner.finish.is_set() and phone.sequence == sequence
                and runner.return_allowed(seconds) is True and monotonic() + seconds < phone.deadline, "session")
        if frame:
            require(frame.seq == sequence and 0 <= monotonic() - frame.captured <= MENU_MAX_AGE, "changed")

    def capture():
        nonlocal sequence
        check(0)
        runner.return_state = "foreground"
        at = monotonic()
        frame = phone.observe()
        require(frame.package == PACKAGE and keyboard_hidden(phone), "foreground")
        require(type(frame.seq) is int and frame.seq == sequence + 1 == phone.sequence, "changed")
        sequence = frame.seq
        image = normalize(frame.image)
        runner.return_state = "identity"
        require(args.identity.owns(image) is True, "identity")
        return replace(frame, image=image, captured=at)

    def pair(returning=False):
        frames, anchor = [], None
        for _ in range(2):
            if frames:
                require(not stop.wait(.75), "session")
            frame = capture()
            runner.return_state = "target"
            match = split_next(memory, frame.image)
            if not frames:
                require(not (returning and match), "unverified")
                anchor = match
            else:
                require(0 < frame.captured - frames[0].captured <= MENU_MAX_AGE and
                        (not match and not anchor or match and anchor and match[0] is anchor[0]
                         and match[1] == anchor[1]), "changed")
            runner.return_state = "unsafe"
            require(safe_split_result(frame.image, anchor[1]) if anchor else _safe_screen(frame.image, None), "unsafe")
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
        frames, anchor = pair()
        before = None
        if anchor:
            first, last = frames
            require(same_menu(first.image[120:1176], last.image[120:1176]), "changed")
            screen = menu_image(last.image)
            before = menu_vector(screen)
            check(20, last)
            runner.return_state = "model"
            observation = Observation(screen, last.seq, last.captured, last.captured)
            decision = recover((observation,), goal=SPLIT_RESULTS_GOAL, phase="results", last_action=None,
                               hint="", screen_log=log, timeout=MENU_MAX_AGE)
            require(decision.choice == "tap", "model")
            runner.return_state = "target"
            point = split_tap_point(memory, anchor, first.image, last.image, decision)
            require(point == anchor[1], "target")
            action = device_action(replace(decision, points=point).gesture())
            check(20, last)

            def commit():
                runner.return_state = "foreground"
                image = normalize(phone.image())
                require(args.identity.owns(image) is True, "identity")
                require(safe_split_result(image, point), "unsafe")
                require(split_tap_point(memory, anchor, first.image, image, decision) == point, "changed")
                require(game_visible(phone), "foreground")
                check(20, last)
                runner.return_state = "claim"
                require(runner.claim_return() is True, "claim")
                check(20, last)
                runner.return_state = "ack"

            runner.return_state = "ack"
            reply = phone.act(action, frame=last, before_input=commit)
            sequence += 1
            require(rental.result_claimed is True and isinstance(reply, dict) and type(reply.get("seq")) is int
                    and reply["seq"] == sequence == phone.sequence, "ack")
            require(not stop.wait(1.3), "session")
            frames, _ = pair(returning=True)
        runner.return_state = "unverified"
        require(_usable_menu(memory, frames, log, before), "unverified")
        require(game_visible(phone), "foreground")
        check(0, frames[-1])
        runner.return_state = "returned" if anchor else "already_menu"
        return 1
    except Exception:
        raise NavigationIncomplete("未能核實原機結算返回，沒有重送。") from None
    finally:
        phone.screen_log = saved
