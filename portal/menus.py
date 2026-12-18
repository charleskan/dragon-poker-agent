"""Local allowlist for the Japanese game. All positions use a 540 x 1200 viewport.

An accepted proposal requires labels, context, geometry and the selected quest.
No generic OK, retry or shop action.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import re

import cv2 as cv
from drapo.discovery import candidate, detail_controls, detail_header, listing
from drapo.registration import DATE, Unrecognized, active_period, clean, title

# Strict checks for the dedicated login/transfer flow only.
UNSAFE = re.compile(
    r"購入|課金|お支払|チャージ|ガチャを|有償.*使|竜石.*(?:使|消費|回復)|コンティニュー|"
    r"パスワード|アカウント|引き継|引継|データ移行|認証|メール|ログインID|@|"
    r"google|apple.?id|password|sign.?in|buy.now|purchase|payment|checkout|https?://", re.I)
# During gameplay, a player name, mail icon, shop shortcut or currency
# balance is not a dialog. Keep explicit credential and spending prompts
# even if OCR scores them poorly. Short labels need normal menu confidence.
_GAME_PROMPT = re.compile(
    r"パス(?:ワード|キー)|機種変更|引き?継|データ(?:移行|連携)|ログイン(?:ID|する|して|画面)|ログアウト|ログイン中|ユーザー?ID|"
    r"メールアドレス|認証コード|アカウント(?:選択|削除|設定)|他の端末|別の端末|他のデバイス|同時ログイン|"
    r"竜石を?購入|購入(?:する|します|確認|手続)|支払|決済|ガチャを|有償(?:竜石)?を?使|"
    r"竜石(?:を|で)?(?:[0-9]+個?を?)?(?:使|消費|回復)|コンティニュー|"
    r"pass(?:word|key|code)|sign.?in|loginid|buy.?now|purchase|payment|checkout", re.I)
_GAME_CONTROL = re.compile(
    r"購入|課金|チャージ|ログイン|アカウント|認証|"
    r"リセット|削除|消去|退会|初期化|login|account|delete", re.I)


def protected_game(rows):
    """Veto account and payment UI without treating arbitrary OCR as a credential."""
    labels = [clean(row["text"]) for row in rows]
    return bool(_GAME_PROMPT.search("".join(labels)) or any(
        row.get("confidence", 1) >= .5 and _GAME_CONTROL.fullmatch(label)
        for row, label in zip(rows, labels)))


HOME = (0, 902, 540, 78)
NAV = (0, 1081, 300, 65)
MENU = (10, 739, 188, 71)
EQUIPMENT = (10, 833, 188, 76)
OK = (350, 628, 120, 68)


class UnsafeMenu(Unrecognized):
    """A protected screen, role mismatch or unacknowledged input must stop the visit."""


def normalize(image):
    if image.ndim != 3 or image.shape[2] != 3 or abs(image.shape[0] / image.shape[1] - 20 / 9) > .03:
        raise Unrecognized("遊戲畫面比例不符。")
    if image.shape[:2] == (1200, 540):
        return image
    return cv.resize(image, (540, 1200), interpolation=cv.INTER_AREA)


def patch(image, box):
    x, y, w, h = box
    if x < 0 or y < 96 or y + h > 1150 or x + w > 540 or h > 130:
        raise Unrecognized("選單標籤超出允許區域。")
    return image[y:y+h, x:x+w]


def label_box(row, pad=6):
    """Keep the visible label itself for rechecking after the model returns."""
    x, y = max(0, row["x"] - pad), max(96, row["y"] - pad)
    return (x, y, min(540, row["x"] + row["w"] + pad) - x,
            min(1150, row["y"] + row["h"] + pad) - y)


@dataclass(frozen=True)
class Menu:
    cue: str
    action: str
    target: tuple | None
    boxes: tuple
    expected: tuple
    context: str = ""
    owns: bool = True

    def crops(self, image):
        return tuple(patch(image, box).copy() for box in self.boxes)

    def tap(self, frame):
        if self.target is None or (frame.width, frame.height) != (1080, 2400):
            raise Unrecognized("這個畫面沒有可用的安全操作。")
        x, y = self.target
        return {"op": "tap", "x": round(x*2), "y": round(y*2)}


class Labels:
    def __init__(self, image, rows, *, transfer=False):
        self.image = image
        self.rows = rows
        blocked = any(UNSAFE.search(clean(r["text"])) for r in rows) if transfer else protected_game(rows)
        if blocked:
            raise UnsafeMenu("畫面可能涉及帳戶或付款，已停止辨認。")
        self.clear = [r for r in rows if r["confidence"] >= .5]
        self.ambiguous = False

    def find(self, pattern, box):
        x, y, w, h = box
        values = [(r["x"] + r["w"]//2, r["y"] + r["h"]//2)
                  for r in self.clear if re.fullmatch(pattern, r["text"], re.I)
                  and x <= r["x"] + r["w"]/2 < x+w and y <= r["y"] + r["h"]/2 < y+h]
        if len(values) == 1:
            return values[0]
        if values:
            self.ambiguous = True

    tier_offset = 0

    def fragments(self, quest):
        """Partial text may identify safe label areas even if the action is unknown."""
        if self.ambiguous:
            return ()
        normal = self.find(r".*(?:ダンジョン|ノーマル).*", (4, 902, 167, 78))
        special = self.find(r".*(?:スペシャル|スペダン|イベント).*", (175, 902, 193, 78))
        cards = self.find(r"カード", (174, 1081, 100, 65))
        if sum(bool(p) for p in (normal, special, cards)) >= 2 and not self.ambiguous:
            return HOME, NAV
        y = 264 + quest.row * 115 + (self.tier_offset if quest.event else 0)
        if (self.find(r".*(?:エリア|ダンジョン|クエスト).*", (251, 98, 289, 142)) and
                self.find(r"STP最大.*消費全3戦", (266, y+32, 270, 55)) and not self.ambiguous):
            return (266, 177, 268, 57), (266, y-8, 270, 90)
        return ()

    def home(self):
        normal = self.find(r"(?:ノーマル|通常)?ダンジョン|ノーマル", (4, 902, 167, 78))
        special = self.find(r"(?:スペシャル|スペダン|スペシャルダンジョン|イベント)", (175, 902, 193, 78))
        cards = self.find(r"カード", (174, 1081, 100, 65))
        return normal and special and cards and {"cards": cards, "dungeon": normal, "special": special}

    def login(self):
        if self.find(r"(?:デイリー)?ログインボーナス.?", (35, 112, 480, 130)):
            tap = self.find(r"tap!?screen!?", (288, 680, 234, 79))
            if tap:
                return Menu("daily_bonus", "dismiss", tap, ((36, 114, 465, 127), (290, 684, 226, 70)), ("home",))
        tap = self.find(r"tap!?screen!?", (64, 540, 420, 154))
        if tap and self.find(r"ドラゴンポーカー|dragonpoker", (18, 113, 504, 425)):
            return Menu("start", "start", tap, ((68, 557, 410, 128),), ("home", "daily_bonus"), owns=False)

    def inventory(self):
        if self.home():
            return "home"
        if (self.find("デッキ(?:編成|管理|編集)?|メインデッキ", MENU)
                and self.find("SP装備|SPスキル装備", EQUIPMENT)):
            return "cards"
        from .game import active_tab, deck_offset
        if active_tab(self.image) is not None and deck_offset(self.image) is not None:
            if self.find(r"(?:メイン)?デッキ.*|カード詳細|デッキ編集", (0, 98, 540, 220)):
                return "deck"
        if active_tab(self.image, True) is not None and self.find(r"SP(?:スキル)?装備.*", (0, 98, 540, 180)):
            return "sp"

    def event_page(self, cue, context):
        """Identify a read-only event page independently of its navigation controls."""
        if cue == "event_list":
            return bool(listing(self.clear, datetime.now(timezone.utc)))
        if cue == "collab" and context:
            return detail_header(self.clear, context) is not None
        if cue == "difficulty" and context:
            return any(96 <= r["y"] < 1080
                       and (name := title(r)) and name[0] == context for r in self.clear)
        return False

    def period_matches(self, quest, selected):
        """A tier can follow the acknowledged dated banner or show its own period."""
        periods = [r["text"] for r in self.clear if DATE.search(r["text"])]
        if not periods:
            return selected
        try:
            return len(periods) == 1 and active_period(periods[0], datetime.now(timezone.utc)) == quest.until
        except Unrecognized:
            return False

    def navigation(self, cue, action, context=""):
        footer = self.find(r"ホーム|HOME", (0, 1081, 95, 65))
        if cue == "home" and action in ("cards", "special", "observe"):
            buttons = self.home()
            if buttons:
                expected = {"cards": ("cards",), "special": ("event_list",), "observe": ()}
                return Menu(cue, action, buttons.get(action), (HOME, NAV), expected[action])
        elif cue == "cards" and action in ("deck", "sp") and self.inventory() == cue:
            button = (self.find("デッキ(?:編成|管理|編集)?|メインデッキ", MENU) if action == "deck"
                      else self.find("SP装備|SPスキル装備", EQUIPMENT))
            if button:
                return Menu(cue, action, button, (MENU, EQUIPMENT), (action,))
        elif cue in ("deck", "sp") and self.inventory() == cue and footer:
            boxes = ((0, 98, 540, 120), NAV)
            if action == "home":
                return Menu(cue, action, footer, boxes, ("home",))
            if cue == "deck" and action == "scroll":
                return Menu(cue, action, None, boxes, ("deck",), context)
        elif cue == "event_list" and footer and action == "home":
            items = listing(self.clear, datetime.now(timezone.utc))
            if items:
                box = (90, max(96, items[0]["y"] - 94), 362, 126)
                return Menu(cue, action, footer, (box, NAV), ("home",), context)
        elif action == "home" and footer and self.event_page(cue, context):
            box = (62, 132, 405, 122) if cue == "collab" else (262, 180, 271, 122)
            return Menu(cue, action, footer, (box, NAV), ("home",), context)
        raise Unrecognized("選單標題或指定位置信息不完整，沒有點擊。")

    def event(self, jp, until, context):
        items = listing(self.clear, datetime.now(timezone.utc))
        matches = [i for i in items if i["title"] == jp and i["until"] == until and candidate(items, i)]
        if len(matches) == 1:
            item = matches[0]
            left, top, right, bottom = item["bounds"]
            top = max(top, bottom-130)
            target = ((left + right)//2, (top + bottom)//2)
            return Menu("event_list", "collab", target, ((left, top, right-left, bottom-top),
                        (left, item["y"]-7, right-left, 38)), ("collab", "difficulty"), context)
        try:
            header, entrance = detail_controls(self.image, self.clear, jp)
        except Unrecognized:
            return None
        point = (entrance["x"] + entrance["w"]//2, entrance["y"] + entrance["h"]//2)
        return Menu("collab", "difficulty", point, (label_box(header),
                    (entrance["x"], point[1]-25, entrance["w"], 50)), ("difficulty",), context)

    def stage_headings(self, quest):
        return [r for r in self.clear if 106 <= r["y"] <= 1060 and
                (title(r) == (quest.jp, quest.difficulty) if quest.event else r["text"] == clean(quest.jp))]

    def stage(self, quest, on_cost_change=None, *, tier_reader=None):
        """Use the current title to locate its price. A scanned row is never a VMOS locator."""
        matches = self.stage_headings(quest)
        if len(matches) != 1:
            return None
        row = matches[0]
        if quest.event and tier_reader:
            price = tier_reader(self, row)
            if not price:
                return None
            observed = price["cost"]
            boxes = (label_box(price), price["digits"])
        else:
            if quest.event and abs(row["y"] - (264 + quest.row * 115 + self.tier_offset)) > 9:
                return None
            line = sorted((r for r in self.clear if r["x"] >= row["x"] - 12
                           and abs(r["y"] - row["y"] - 52) <= 8), key=lambda r: r["x"])
            match = re.fullmatch(r"STP最大([1-9][0-9]?)消費全3戦", "".join(r["text"] for r in line), re.I)
            if not match:
                return None
            observed = int(match[1])
            boxes = tuple(label_box(r) for r in line)
        if observed != quest.stp:
            if on_cost_change:
                on_cost_change(observed)
            return None
        return Menu(quest.steps[-2], "depart", (row["x"] + row["w"]//2, row["y"] + row["h"]//2),
                    (label_box(row, 10), *boxes), ("depart",), quest.key)

    def departure(self, quest):
        charges = [(r, int(cost)) for r in self.clear for cost in re.findall(r"STP最大([0-9]+)消費", r["text"], re.I)]
        if any(cost != quest.stp for _, cost in charges):
            return None
        cancel = self.find("キャンセル|戻る", (74, 628, 124, 68))
        deck = self.find("デッキ(?:確認|変更|選択)?", (209, 628, 127, 68))
        ok = self.find("OK", OK)
        titles = [r for r in self.clear if 138 <= r["y"] <= 166 and 75 < r["x"] < 270 and
                  (title(r) == (quest.jp, quest.difficulty) if quest.event else r["text"] == clean(quest.jp))]
        if ok and cancel and deck and len(titles) == 1:
            boxes = ((67, 127, 404, 61), (70, 626, 410, 70), *(label_box(r) for r, _ in charges))
            return Menu("depart", "confirm", ok, boxes, ("hand",), quest.key)

    def play(self, quest, runs, victory, *, on_cost_change=None):
        context = quest.key
        if runs.in_battle or runs.returning:
            nxt = self.find("次へ|つぎへ|NEXT", (40, 1066, 464, 75))
            if runs.returning and nxt and self.find("仲間.*|パーティ.*|一緒に.*|フレンド.*", (32, 98, 476, 78)):
                return Menu("teammates", "next", nxt, ((43, 98, 453, 79), (40, 1066, 464, 75)),
                            quest.steps[:-1], context, False)
            if runs.in_battle:
                if victory and nxt and self.find("リザルト|獲得.*|戦闘結果|クリア報酬|RESULT", (5, 99, 527, 141)):
                    return Menu("results", "next", nxt, ((10, 106, 520, 119), (40, 1066, 464, 75)),
                                ("teammates", *quest.steps[:-1]), context, False)
                return None
        if not runs.entered_menu:
            start = self.login()
            if start:
                return start
        if runs.permit:
            depart = self.departure(quest)
            if depart:
                return depart
        buttons = self.home()
        if buttons:
            return Menu("home", quest.steps[0], buttons[quest.steps[0]], (HOME, NAV), (quest.steps[1],), context)
        if not runs.home_verified or runs.permit:
            return None
        stage = self.stage(quest, on_cost_change)
        if stage:
            return stage
        if quest.event:
            return self.event(quest.jp, quest.until.isoformat(), context)
        everyone = self.find("みんなと冒険開始!?", (72, 253, 396, 97))
        if everyone and self.find(r"ひとり.*|一人.*|.*冒険.*", (48, 499, 443, 113)):
            return Menu("everyone", "area", everyone, ((57, 246, 414, 116), (48, 499, 443, 113)),
                        ("area",), context)
        area = self.find("旅立ちエリア", (261, 250, 276, 84))
        if area and self.find(r".*(?:エリア|ダンジョン).*", (251, 98, 284, 142)):
            return Menu("area", "stage", area, ((250, 98, 284, 126), (264, 248, 267, 92)),
                        ("stage",), context)

    def outcome(self):
        if self.find("GAMEOVER|全滅.*", (38, 375, 462, 130)):
            return "defeat"
        if self.find(r"(?:DUNGEON|QUEST|ダンジョン)?(?:CLEAR|クリア)!*", (34, 370, 468, 136)):
            return "clear"
