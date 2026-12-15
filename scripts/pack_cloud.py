"""Build a private Cloud Shell transfer bundle from a fixed source allowlist."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory

from drapo.route import known_route
from scripts.stage_route import stage

APP_FILES=(
    'Dockerfile','.dockerignore','.gcloudignore','requirements.txt',
    'requirements-stream.txt','model/pve.npz','scripts/cloud-job.sh',
    'drapo/__init__.py','drapo/__main__.py','drapo/device.py','drapo/policy.py',
    'drapo/route.py','drapo/runtime.py','drapo/stream.py','drapo/vision.py',
    'tests/test_core.py','tests/test_policy.py','tests/test_stream.py',
    'tests/test_live_cases.py','drapo/tactics.py','drapo/skills.py',
    'tests/test_tactics.py','drapo/sp_turn.py','tests/test_sp_turn.py','model/skills.npz',
)


def package(phones,out,profiles=Path('private/profiles')):
    if not 1<=len(phones)<=4 or len(phones)!=len(set(phones)):
        raise ValueError('Choose one to four distinct enrolled phones')
    route=profiles/'{phone}'
    checked=[known_route(route,name) for name in phones]
    identities=[r.pages['dungeon'][-1].tobytes() for r in checked]
    if len(set(identities))!=len(phones):
        raise ValueError('Duplicate role in phone profiles')
    with TemporaryDirectory() as tmp:
        root=Path(tmp)/'dragon-poker-cloud'
        root.mkdir(mode=0o700)
        for name in phones:
            stage(route,root/'profiles',name)
        for item in APP_FILES:
            path=Path(item)
            if path.is_symlink() or not path.resolve().is_relative_to(Path.cwd()):
                raise ValueError('Unexpected app source path')
            dest=root/'app'/path
            dest.parent.mkdir(exist_ok=True,parents=True)
            shutil.copy(path,dest)
        shutil.copy('scripts/cloud_deploy.py',root/'deploy.py')
        shutil.copy('CLOUD.md',root/'README.md')
        digests={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(root.rglob('*')) if p.is_file()}
        (root/'manifest.json').write_text(json.dumps(digests,sort_keys=True,indent=2)+'\n')
        out.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with out.open('xb') as f:
            os.fchmod(f.fileno(),0o600)
            with tarfile.open(fileobj=f,mode='w:gz') as archive:
                def anonymous(header):
                    header.uid=header.gid=0
                    header.uname=header.gname=''
                    return header
                archive.add(root,arcname=root.name,filter=anonymous)
        return len(digests)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='在本機製作私人 Cloud Shell 部署包。')
    parser.add_argument('--phone',nargs='+')
    parser.add_argument('--out',type=Path,default=Path('private/dragon-poker-cloud-v2.tar.gz'))
    args=parser.parse_args()
    phones=args.phone or [json.loads(Path('private/probe.json').read_text())['name']]
    try:
        count=package(phones,args.out)
    except (ValueError,KeyError,OSError) as error:
        parser.error(str(error))
    print(f'已在本機封裝 {len(phones)} 部手機，共 {count} 個檔案及清單。未上傳。')
