"""Offline JP menu and battle regressions using this handset's private data."""
import argparse
from itertools import product
from pathlib import Path
from datetime import timedelta
import cv2 as cv
import numpy as np

from drapo.quests import CATALOGUE, ROOT, preview_steps, select_route
from drapo.device import Frame, PACKAGE
from drapo.route import known_route
from drapo.runtime import Runs


def frame(source):
    if isinstance(source,Path):
        source=cv.imread(str(source))
    return Frame(source,PACKAGE,1080,2400,100)


def regression(*,vision=False):
    with np.load(ROOT/'tests.npz',allow_pickle=False) as file:
        samples={name:file[name] for name in file.files}
    base=known_route('private/pve','local')
    routes={key:select_route(base,key,preview=True) for key,q in CATALOGUE.items() if not q.unlock}
    for key,route in routes.items():
        checked=[name for name,_ in preview_steps(route)]
        assert checked==['start',*route.steps]
        if route.quest.event:
            until=route.quest.until
            assert route.quest.expired(until) and not route.quest.expired(until-timedelta(seconds=1))
        old=frame(route.samples['depart'])
        assert not route.match(frame(np.uint8(old.image*.65)))
        f=frame(route.samples[route.steps[-2]])
        item=route.match(f)
        assert route.cost_ok(item,f,(100,42))
        assert not route.cost_ok(item,f,(route.quest.stp-1,42))
        # A cost cannot be inferred from whiteness or 'STP' alone.
        y=315+115*route.quest.row
        f.image[y:y+19,355:381]=255
        assert not route.cost_ok(item,f,(100,42))
    for (key,r),(other,s) in product(routes.items(),repeat=2):
        found=r.match(frame(s.samples['depart']))
        assert bool(found)==(key==other),(key,other)
    print(f'{len(routes)} routes, {len(routes)**2} destination pairs, price checks OK')

    easy=routes['ranma-easy']
    hard=routes['ranma-hard']
    daily=frame(easy.samples['daily_bonus'])
    daily.image[207:237,306:400]=0
    daily.image[253:509,19:521]=0
    daily.image[550:669,39:505]=0
    assert easy.match(daily)[0]=='daily_bonus'
    for x,y,w,h in ((47,32,55,23),(305,706,184,31),(44,131,449,47),(160,206,143,31)):
        altered=daily.image.copy()
        altered[y:y+h,x:x+w]=0
        assert not easy.match(frame(altered))
    print('Daily notice requires Sora, both headings and the tap prompt OK')
    for offset in (-370,-185,0,140):
        f=frame(easy.samples['event_list'])
        f.image[100:1060]=np.roll(f.image[100:1060],offset,axis=0)
        name,action=easy.match(f)
        assert name=='event_list' and abs(action['y']-1330-offset*2)<3
    f=frame(easy.samples['event_list'])
    f.image[256:420]=f.image[626:790]
    assert not easy.match(f),'Two matching banners must not lead to a tap'
    f=frame(easy.samples['event_list'])
    f.image[760:800]=0
    assert not easy.match(f),'Date is required'
    f=frame(easy.samples['difficulty'])
    f.image[378:401,270:450]=f.image[263:286,270:450]
    assert not hard.match(f),'Wrong difficulty'
    print('Moved, duplicate and missing event labels OK')

    party=frame(samples['party'].copy())
    name,btn=easy.match(party)
    assert name=='teammates' and 760<btn['x']<820
    single=frame(Path('private/samples/party-next.png'))
    assert 500<easy.match(single)[1]['x']<550
    # Overlay a copy of the button on the opposite side.
    party.image[1065:1130,28:248]=party.image[1065:1130,287:507]
    assert not easy.match(party)
    for name,want in [('normal_clear','clear'),('event_clear','clear'),
                      ('game_over','defeat'),('hint','defeat'),
                      ('revive',None)]:
        sample=frame(samples[name])
        assert easy.outcome(sample)==want
        assert not easy.match(sample)
    print('Clear, defeat, revival prompt and both party screen layouts OK')

    # Replay the event win on safe, recorded samples. The final menu and its
    # return position are simulated here, independent of the actual live run.
    runs=Runs(2,require_home=True,steps=easy.steps)
    def commit(source,expected):
        hit=easy.match(frame(source))
        assert hit and hit[0]==expected and runs.allowed(hit),(expected,hit)
        runs.commit(hit)
    for step in ('start',*easy.steps):
        commit(easy.samples[step],step)
    for n in range(1,3):
        commit(samples['level'],'level_energy')
        commit(samples['result'],'results')
        commit(samples['party'],'teammates')
        page=easy.match(frame(easy.samples['difficulty']))
        assert runs.returned(page) and runs.finished==n
        assert not runs.returned(page)
        if n==1:
            commit(easy.samples['difficulty'],'difficulty')
            commit(easy.samples['depart'],'depart')
    assert not runs.allowed(page)
    print('Recorded event victory, simulated two-round return OK')
    if vision:
        for k,name,amount in [('red','normal_menu',38),('ranma-hard','low',30),
                              ('ranma-hard','enough',88)]:
            r=routes[k]
            screen=frame(samples[name])
            total=r.balance(screen)
            assert total and total[0]==amount,(name,total)
            assert bool(r.cost_ok(r.match(screen),screen,total))==(total[0]>=r.quest.stp)
        print('Local Apple Vision balance check OK')


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--vision',action='store_true')
    regression(**vars(parser.parse_args()))
