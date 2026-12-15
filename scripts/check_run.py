"""Replay a recorded, finished mixed-team grassland run, without network or gestures."""
import argparse
import json
from pathlib import Path
from statistics import median

from drapo.policy import decide,parse
from drapo.runtime import Runs
from drapo.tactics import Situation,choose
from drapo.vision import Board


def check(log):
    messages=[json.loads(s) for s in log.read_text().splitlines() if s.startswith('{')]
    summaries=[d for d in messages if d.get('transport')=='webrtc']
    if len(summaries)!=1 or not summaries[0].get('completed'):
        raise ValueError('這份紀錄沒有一次已完成的執行摘要。')
    summary=summaries[0]
    runs=Runs(summary['completed'],require_home=True)
    ack=[]
    seen=[]
    pending=None
    sp_steps=[]
    sp_counts=dict(sp_opens=0,absolute_requests=0,absolute_selected=0,absolute_banners=0,
                   shuffle_requests=0,shuffles_seen=0)
    watching=None
    played=None
    prior_hand=None
    actions=0
    def ensure(ok):
        if not ok:
            raise ValueError('操作、牌點或回到選單次數不一致。')
    for item in messages:
        if 'returned' in item:
            ensure(runs.returned((item['returned'],{})) and runs.finished==item['results'])
        if 'play' in item:
            ensure(pending is not None and item['slot']==pending)
            if item['play']=='seen_on_field':
                seen.append(item['after_ack_ms'])
                played=item['slot']
            else:
                ensure(item['play']=='unverified')
            pending=None
        if 'sp_result' in item:
            ensure(watching is not None and watching==item['slot'])
            if item['sp_result']=='banner_seen':
                ensure(played==watching)
                sp_counts['absolute_banners']+=1
            else:
                ensure(item['sp_result']=='expired')
            watching=None
        if 'sp' in item and 'action' not in item:
            step=item['sp']
            if step=='hand_unconfirmed':
                ensure(bool(sp_steps))
                sp_steps.clear()
                prior_hand=None
            elif step in ('armed','redrawn','menu_unconfirmed','selection_unconfirmed'):
                if step=='armed':
                    ensure(sp_steps==['open','absolute'])
                    sp_counts['absolute_selected']+=1
                elif step=='redrawn':
                    ensure(sp_steps==['open','shuffle3'])
                    sp_counts['shuffles_seen']+=1
                elif step=='menu_unconfirmed':
                    ensure(sp_steps==['open'])
                else:
                    ensure(sp_steps==['open','absolute'])
                sp_steps.append(step)
            else:
                raise ValueError('未知的 SP 紀錄。')
        if 'action' not in item:
            continue
        ensure(item['sent'] and runs.finished<runs.limit)
        if 'sp' in item:
            ensure(runs.home_verified and runs.in_battle and item['action']['op']=='tap')
            step=item['sp']
            if step=='open':
                ensure(not sp_steps)
                sp_counts['sp_opens']+=1
                prior_hand=item.get('hand')
            else:
                ensure(sp_steps==['open'] and step in ('absolute','shuffle3'))
                sp_counts['absolute_requests' if step=='absolute' else 'shuffle_requests']+=1
            sp_steps.append(step)
            actions+=1
            continue
        if 'page' in item:
            ensure(not sp_steps)
            page=(item['page'],item['action'])
            ensure(runs.allowed(page) and item['action']['op']=='tap')
        else:
            ensure(runs.home_verified and runs.in_battle and item['action']['op']=='swipe')
            page=None
            field,hand=(parse(' '.join(item[k])) for k in ('field','hand'))
            if 'situation' in item:
                state=Situation(**item['situation'])
                board=Board(field,hand,0,item['confidence'],tuple(item['enabled']))
                pick,why,prefer=choose(board,item['team'],state)
                ensure(why==item['reason'] and prefer==item['prefer_absolute'])
                if sp_steps:
                    ensure(state.cpu_only)
                    if 'shuffle3' in sp_steps:
                        ensure('redrawn' in sp_steps and state.sp_used and not prefer)
                        ensure(prior_hand and len(set(prior_hand)&set(item['hand']))==1)
                    else:
                        ensure(prior_hand is None or prior_hand==item['hand'])
                        if 'absolute' in sp_steps:
                            ensure(prefer and state.sp_ready)
            else:
                choices=decide(field,hand)
                pick=next(c for c in choices if c['slot'] in item['enabled'])
            ensure(pick==item['pick'])
            ensure(bool(item.get('absolute_armed'))==('armed' in sp_steps))
            watching=pick['slot'] if item.get('absolute_armed') else None
            played=None
            sp_steps.clear()
            prior_hand=None
            pending=pick['slot']
            ack.append(item['total_ms'])
        runs.commit(page)
        actions+=1
    ensure(runs.started==runs.finished==summary['completed'] and actions==summary['actions'])
    ensure(not sp_steps and len(seen)==summary['confirmed_cards'])
    return dict(rounds=runs.finished,actions=actions,cards=len(ack),confirmed=len(seen),**sp_counts,
                ack_median_ms=median(ack) if ack else None,
                after_ack_median_ms=median(seen) if seen else None)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='用現行牌型和流程重算已完成的混合隊伍紀錄。')
    parser.add_argument('logs',type=Path,nargs='+')
    for path in parser.parse_args().logs:
        print(path.name,json.dumps(check(path),ensure_ascii=False))
