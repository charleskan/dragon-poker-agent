"""Offline event import, mismatch checks and persistence. Uses only local Vision."""
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from drapo.device import Frame, PACKAGE
from drapo.quests import ROOT, preview_steps, read, select_route
from drapo.registration import discover, learn, recognize, Unrecognized
from drapo.route import known_route

DATE=datetime(2026,12,14,tzinfo=timezone.utc)


def check():
    base=known_route('private/pve','local')
    root=ROOT/'event'
    names=('levels','list','info','beginner','higher')
    paths={name:root/(name+'.png') for name in names}
    texts={name:recognize(read(path)) for name,path in paths.items()}
    def files(kind):
        return [paths[k] for k in (kind,'levels','info','list')]
    with TemporaryDirectory() as tmp:
        folder=Path(tmp)
        for kind,stp in [('beginner',24),('higher',60)]:
            with patch('drapo.registration.recognize',side_effect=[
                     texts[k] for k in (kind,'levels','info','list')]):
                q=learn(files(kind),base,folder=folder,now=DATE)
            assert q.jp=='必殺シャンプー' and q.stp==stp
            assert q.until==datetime(2026,12,25,2,59,tzinfo=timezone.utc)
            rt=select_route(base,q.key,entry=q,preview=True)
            assert len(list(preview_steps(rt)))==6
            for key in ('beginner','higher'):
                hit=rt.match(Frame(read(paths[key]),PACKAGE,1080,2400))
                assert bool(hit)==(key==kind)
            assert set(p.name for p in q.folder.iterdir())=={
                'profile.json','event_list.png','collab.png','difficulty.png','depart.png'}
            assert not read(q.folder/'depart.png')[274:555].any()
            print(q.jp,q.difficulty,q.stp,'STP, opposite difficulty rejected')
        assert len(list(discover(folder)))==2
        for order,now in [(('higher','levels','info','list'),datetime(2027,1,2,tzinfo=timezone.utc)),
                          (('higher','levels','info','info'),DATE)]:
            try:
                with patch('drapo.registration.recognize',side_effect=[texts[i] for i in order]):
                    learn([paths[k] for k in order],base,folder=folder,now=now)
            except Unrecognized:
                pass
            else:
                raise AssertionError('Invalid event accepted')
        assert len(list(discover(folder)))==2
        note=q.folder/'profile.json'
        info=json.loads(note.read_text())
        info['regions']['depart'][1][0]=0
        note.write_text(json.dumps(info))
        assert len(list(discover(folder)))==1
        print('Active dates, repeated input, privacy and changed labels OK')


if __name__=='__main__':
    check()
