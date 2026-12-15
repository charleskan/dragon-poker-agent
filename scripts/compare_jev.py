"""Optional post-game Jev comparison. No connection to input, devices or live screens."""
import argparse
import json
import math
import os
from pathlib import Path
import time

import requests

from drapo.policy import LABELS, decide, value
from drapo.tactics import Situation, choose
from drapo.vision import Board

API='https://api.typesafe.ai/v1/systemone'


def prepare(record):
    """Rebuild an allowlisted request, never serialize a log line or screenshot."""
    field,hand=(tuple(LABELS.index(x) for x in record[key]) for key in ('field','hand'))
    state=Situation(**record.get('situation',{}))
    team=record.get('team','mixed')
    if team not in ('mixed','human','cpu') or tuple(record['enabled'])!=(1,2,3,4):
        raise ValueError('Only ordinary playable PvE hands can be compared')
    board=Board(field,hand,0,0.)
    local,why,_=choose(board,team,state)
    criteria={}
    for c in sorted(decide(field,hand,'cpu' if state.cpu_only else team),key=lambda c:c['slot']):
        pos=c['slot']-1
        role=value(tuple(sorted(field+(hand[pos],))))[0]
        criteria['slot_'+str(pos+1)]=(f"Rank {c['rank']}, skill {state.skills[pos]}, "
            f"current role {role}, expected participation {c['participation']}, "
            f"straight chance {c['straight']}")
    facts={'team':'cpu' if state.cpu_only else team,'field':[LABELS[x] for x in field],
           'ally_priority_ranks':[LABELS[x] for x in state.protected],
           'low_hp':state.low_hp,'fusion_target':state.fusion_target,
           'sp_ready':state.sp_ready and not state.sp_used}
    prompt=('Choose the best next card for cooperative Dragon Poker PvE. Five players play one '
            'card each. Aim for four or five consecutive ranks, with Ace low or high but not '
            'both. A pair beats a three-rank mini straight. Keep important allies in the role. '
            'Skills need participation. Prefer an attack on close choices, healing if HP is low, '
            'and fusion only with a compatible target. CPU players tend to extend runs.')
    request={'model':'jev-latest','state':facts,'questions':{'play':{
             'type':'choice','instructions':prompt,'criteria':criteria}}}
    return request,{'slot':local['slot'],'reason':why}


def query(session,key,request):
    started=time.monotonic()
    response=session.post(API,json=request,headers={'Authorization':'Bearer '+key},
                          timeout=(2,4),allow_redirects=False)
    if response.status_code!=200:
        raise RuntimeError('Jev HTTP '+str(response.status_code))
    answer=response.json()['answers']['play']
    choice=answer['choice']
    confidence=answer['confidence']
    if (answer['type']!='choice' or choice not in request['questions']['play']['criteria']
            or type(confidence) not in (float,int) or not math.isfinite(confidence)
            or not 0<=confidence<=1):
        raise ValueError('Invalid Jev choice')
    return {'slot':int(choice[-1]),'confidence':round(confidence,4),
            'elapsed_ms':round(1000*(time.monotonic()-started))}


def hands(path):
    with path.open() as file:
        for line in file:
            if not line.startswith('{'):continue
            event=json.loads(line)
            if 'pick' in event and event.get('sent') and event.get('enabled')==[1,2,3,4]:
                yield prepare(event)


def main():
    parser=argparse.ArgumentParser(description='離線比較牌局。加 --send 才會送出精簡牌況到 TypeSafe。')
    parser.add_argument('log',type=Path)
    parser.add_argument('--send',action='store_true')
    parser.add_argument('--limit',type=int,default=10)
    args=parser.parse_args()
    if not 1<=args.limit<=100:parser.error('Use 1 to 100 hands.')
    key=os.getenv('TYPESAFE_API_KEY') or os.getenv('JEV_API_KEY')
    if args.send and not key:parser.error('Missing TYPESAFE_API_KEY. No request sent.')
    size=same=0
    with requests.Session() as session:
        for packet,local in hands(args.log):
            size+=1
            result={'hand_number':size,'local':local}
            if not args.send:
                result['preview']=packet
            else:
                try:
                    result['jev']=query(session,key,packet)
                except (ValueError,KeyError,TypeError,RuntimeError,requests.RequestException):
                    raise SystemExit('Jev comparison stopped. No automatic retries.') from None
                same+=int(local['slot']==result['jev']['slot'])
            print(json.dumps(result,ensure_ascii=False))
            if size>=args.limit:break
    print(json.dumps({'hands':size,'requests':size if args.send else 0,
                      'same_slot':same if args.send else None}))

if __name__=='__main__':
    main()
