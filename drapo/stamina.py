"""Read just the STP strip at the top of Sora's local stage picker."""
from collections import Counter
from pathlib import Path
import json
import os
import re
import subprocess

import cv2 as cv
import numpy as np

READER=Path('Drapo.app/Contents/MacOS/ReadText')


def reader_available(reader=READER):
    binary = Path('/usr/bin/tesseract') if os.getenv('DRAPO_COMPONENT') or os.getenv('DRAPO_OCR') == 'tesseract' else reader
    return binary.is_file() and os.access(binary, os.X_OK)


def text_lines(data, *, digits=False, reader=READER):
    if os.getenv('DRAPO_COMPONENT') or os.getenv('DRAPO_OCR') == 'tesseract':
        from .linux_ocr import read
        return read(data, digits=digits)
    args = [reader, '--digits'] if digits else [reader]
    out = subprocess.run(args, input=data, capture_output=True, timeout=1.8 if digits else 6, check=True)
    return json.loads(out.stdout)


def strip(image):
    if image.shape[:2]!=(1200,540):
        image=cv.resize(image,(540,1200),interpolation=cv.INTER_AREA)
    return image[73:88,280:394,:]


def parse(rows):
    """Reject joined digits like '2938'. Require agreement across independent crops."""
    totals,amounts=Counter(),Counter()
    seen=set()
    for row in rows:
        line=(int(row['y'])+int(row['h'])//2)//120
        if line in seen or row['confidence']<.8:
            continue
        value=row['text'].replace(' ','')
        if 0<=line<5 and re.fullmatch(r'(0|[1-9]\d{0,3})/[1-9]\d{1,3}',value):
            totals[tuple(map(int,value.split('/')))]+=1
        elif 5<=line<10 and re.fullmatch(r'0|[1-9]\d{0,3}',value):
            amounts[int(value)]+=1
        else:
            continue
        seen.add(line)
    if len(totals)!=1:
        return None
    (available,cap),n=totals.most_common(1)[0]
    if n>=2 and amounts[available]>=2 and amounts[available]*2>sum(amounts.values()):
        return available,cap
    return None


def read_strip(part, reader):
    # Multiple contrast treatments of the complete fraction and the current
    # balance alone, in one local Vision request. No battle images or network.
    low=part.min(axis=2)
    views=[cv.cvtColor(part,cv.COLOR_BGR2GRAY),low,low.clip(64,220),part[:,:,0],part[:,:,1]]
    views+=[np.pad(v[:,:52],((0,0),(24,38))) for v in views]
    rows=[cv.resize(np.pad(255-v,((5,5),(8,8)),constant_values=255),
                    (910,175),interpolation=cv.INTER_CUBIC) for v in views]
    data=cv.imencode('.png',np.vstack(rows))[1].tobytes()
    try:
        return parse(text_lines(data, digits=True, reader=reader))
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError):
        return None


def recognize(image, reader=READER):
    # Decoder chroma speckling can join two glyphs. A second, chroma-smoothed
    # rendition preserves geometry and must pass the same independent checks.
    result=read_strip(strip(image),reader)
    if result is not None:
        return result
    if image.shape[:2]!=(1200,540):
        image=cv.resize(image,(540,1200),interpolation=cv.INTER_AREA)
    # Keep JPEG block alignment with the original 540-wide reference.
    encoded=cv.imencode('.jpg',image[64:96,272:416],[cv.IMWRITE_JPEG_QUALITY,93])[1]
    return read_strip(cv.imdecode(encoded,cv.IMREAD_COLOR)[9:24,8:122],reader)
