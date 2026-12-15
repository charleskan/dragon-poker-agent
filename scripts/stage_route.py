"""Prepare a local, phone-specific profile. Never upload anything or open a device."""
import argparse
import json
from pathlib import Path
import tempfile

import cv2 as cv
import numpy as np

from drapo.route import known_route
from drapo.device import Frame,PACKAGE
from drapo.vision import normalize


def personalize(route, base, image):
    if (image is None or image.ndim!=3 or image.shape[2]!=3 or image.shape[1]<540
            or abs(image.shape[0]-image.shape[1]*20/9)>1):
        raise ValueError('請使用完整的 20:9 直向遊戲首頁原圖，寬度至少 540 像素。')
    frame=Frame(image,PACKAGE,1080,2400)
    # Reject the source character and previously enrolled names. Nothing
    # from this image except the small name mask is written to disk.
    if route.match(frame):
        raise ValueError('此畫面對應原有角色或其他已知頁面，沒有登記。')
    for folder in base.iterdir():
        if folder.is_dir() and not folder.name.startswith('.'):
            prior=known_route(folder,folder.name)
            if prior.match(frame):
                raise ValueError('已有相符的角色範本，沒有重複登記。')
    screen=cv.cvtColor(normalize(image),cv.COLOR_BGR2GRAY)
    label=screen[44:64,34:146].copy()
    if label.std()<25 or (label>=155).sum()<50:
        raise ValueError('無法確認首頁左上角的名稱。')
    route.pages['dungeon']=(*route.pages['dungeon'][:3],label)
    route.anchors['dungeon'][3]=(34,44)
    # All three original menu labels must still match, and no other page.
    hit=route.match(frame)
    if not hit or hit[0]!='dungeon':
        raise ValueError('未能同時確認首頁的三個按鈕和名稱，沒有登記。')
    return frame


def stage(src, base, name, *, home=None):
    route=known_route(src,name)
    base.mkdir(mode=0o700,parents=True,exist_ok=True)
    if (base/name).exists() or (base/name).is_symlink():
        raise ValueError('Profile already staged. Choose a fresh destination.')
    target=personalize(route,base,home) if home is not None else None
    with tempfile.TemporaryDirectory(dir=base) as folder:
        dest=Path(folder)/name
        dest.mkdir(mode=0o700)
        for key,labels in route.pages.items():
            # Re-encode only the classifier arrays. This rejects unexpected
            # data from a source archive, even if its filename looks correct.
            np.savez_compressed(dest/(key+'.npz'),heading=labels[0],button=labels[1],
                                anchors=route.anchors[key],
                                **{f'context{i}':v for i,v in enumerate(labels[2:])})
        checked=known_route(dest,name)
        if target is not None and checked.match(target)!=route.match(target):
            raise ValueError('Profile failed local verification')
        dest.rename(base/name)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='只在本機建立角色辨識範本。')
    parser.add_argument('--phone')
    parser.add_argument('--home',type=Path)
    args=parser.parse_args()
    if bool(args.phone)!=bool(args.home):
        parser.error('新角色須同時指定 --phone 和 --home。')
    path=Path('private/profiles')
    phone=json.loads(Path('private/probe.json').read_text())['name']
    image=None
    if args.phone:
        if args.phone==phone:
            parser.error('不能替換首部測試手機。')
        image=cv.imread(str(args.home))
        if image is None:
            parser.error('無法讀取遊戲首頁。')
    try:
        stage(Path('private/pve'),path,args.phone or phone,home=image)
    except (OSError,KeyError,ValueError) as err:
        parser.error(str(err))
    print('已在本機 private/profiles 建立範本，沒有上傳或開機。')
