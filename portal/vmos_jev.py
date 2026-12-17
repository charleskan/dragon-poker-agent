"""Worker-only, tenant-scoped trial of one ordinary grassland round."""

from contextlib import closing
import os
from time import monotonic

from drapo.jev import JevClient, JevError
from drapo.quests import CATALOGUE
from .http import Problem
from .provision import SetupError
from .vmos_route import V08Identity


def _client():
    if os.getenv("DRAPO_COMPONENT") != "worker":
        raise SetupError("Jev 只供 VMOS 工作程序使用。")
    try:
        return JevClient(os.getenv("OPENROUTER_API_KEY", ""))
    except JevError:
        raise SetupError("未設定有效的 OpenRouter 金鑰，已停止 Jev 測試。") from None


def _selected(tenant, key, count, sp):
    return (os.getenv("DRAPO_JEV_TENANT") == str(tenant.pk) and tenant.provider == "vmos"
            and key == "grass" and count == 1 and sp == "off")


def preflight(tenant, choice, *, linking):
    """Reject an unavailable trial before a pooled job claims or displaces a phone."""
    if not _selected(tenant, choice["id"], choice["count"], choice["sp"]):
        return
    # A first binding has no stored tag until its separate link job succeeds.
    if not linking or tenant.signature:
        try:
            if not tenant.signature:
                raise ValueError
            V08Identity(tenant.signature)
        except (TypeError, ValueError):
            raise Problem("未能核對 Jev 測試角色，沒有分配手機。") from None
    try:
        _client().close()
    except SetupError as exc:
        raise Problem(str(exc)) from None


def configured(tenant, runner, args) -> bool:
    """Recheck the selected trial before any order or restore. No network calls."""
    if (runner.action != "run" or getattr(args, "inspect_account", None) is not None
            or not _selected(tenant, args.quest, getattr(runner, "requested_count", runner.leg_count), args.sp)
            or runner.leg_count != 1 or args.runs != 1 or args.execute is not True):
        return False
    if (args.quest_entry != CATALOGUE["grass"] or not isinstance(args.identity, V08Identity)
            or args.identity.raw != tenant.signature):
        raise SetupError("未能核對 Jev 測試角色或關卡，已停止。")
    _client().close()
    return True


def run(phone, args, stop) -> int:
    from drapo.jev_engine import run_round

    with closing(_client()) as client:
        return run_round(phone, client, identity=args.identity, stop=stop, finish=args.finish_round,
                         deadline=min(args.vmos_until, monotonic() + args.seconds), report=args.report)
