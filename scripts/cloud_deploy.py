"""Run from the extracted archive. No imports from the user workspace."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess

LABELS={'start','dungeon','everyone','area','stage','grassland','results','teammates',
        'level_energy','startup_retry','startup_timeout'}


def verify(root):
    expected=json.loads((root/'manifest.json').read_text())
    files=list(root.rglob('*'))
    if any(p.is_symlink() for p in files):
        raise ValueError('部署包中不能有符號連結。')
    actual={p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
            for p in files if p.is_file() and p!=root/'manifest.json'}
    if expected!=actual:
        raise ValueError('檔案已變更，請使用新解壓的原始部署包。')
    phones=sorted(p.name for p in (root/'profiles').iterdir())
    if not 1<=len(phones)<=4:
        raise ValueError('需要一至四份手機設定。')
    for name in phones:
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}',name):
            raise ValueError('無法辨認裝置名稱。')
        folder=root/'profiles'/name
        if {p.name for p in folder.iterdir() if p.is_file()}!={x+'.npz' for x in LABELS}:
            raise ValueError('關卡特徵不完整。')
    return phones


def deploy(root,phones,runs,env):
    project=env.get('GCP_PROJECT','')
    bucket=env.get('DRAPO_ROUTE_BUCKET','')
    account=env.get('RUN_AS','')
    if (not re.fullmatch(r'[a-z][a-z0-9-]{4,28}[a-z0-9]',project)
            or not re.fullmatch(r'[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]',bucket)
            or not re.fullmatch(r'[a-z][a-z0-9-]{4,28}[a-z0-9]@'+re.escape(project)
                                +r'\.iam\.gserviceaccount\.com',account)):
        raise ValueError('請先設定目標專案 GCP_PROJECT、服務帳戶 RUN_AS 及 DRAPO_ROUTE_BUCKET。')
    if runs not in range(1,21):
        raise ValueError('輪數必須在 1 至 20 之間。')
    if env.get('DRAPO_SP','off') not in ('off','absolute','both'):
        raise ValueError('DRAPO_SP 只接受 off、absolute 或 both。未上傳。')
    def info(*args):
        output=subprocess.check_output(['gcloud',*args,'--project='+project,'--format=json'])
        return json.loads(output)
    project_number=info('projects','describe',project)['projectNumber']
    storage=info('storage','buckets','describe','gs://'+bucket,'--raw')
    if (str(storage.get('projectNumber'))!=str(project_number)
            or storage.get('iamConfiguration',{}).get('publicAccessPrevention')!='enforced'):
        raise ValueError('目標 bucket 須屬於此專案並啟用禁止公開存取。未上傳。')
    info('iam','service-accounts','describe',account)
    if info('secrets','versions','describe','latest','--secret=clousd-api-key')['state']!='ENABLED':
        raise ValueError('找不到已啟用的 clousd-api-key 版本。未上傳。')
    prefix='batch-'+secrets.token_hex(8)
    for name in phones:
        files=sorted(str(root/'profiles'/name/(key+'.npz')) for key in LABELS)
        subprocess.run(['gcloud','storage','cp','--if-generation-match=0','--project='+project,
                        *files,f'gs://{bucket}/{prefix}/{name}/'],check=True)
    subprocess.run(['bash',str(root/'app/scripts/cloud-job.sh'),'--grassland',*phones],
                   env=dict(env,DRAPO_RUNS=str(runs),DRAPO_ROUTE_PREFIX=prefix),check=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description='預設只離線核對，不會部署或啟動手機。')
    parser.add_argument('--apply',action='store_true',help='上傳範本並部署到指定的 Google Cloud 專案')
    parser.add_argument('--runs',type=int,default=1)
    args=parser.parse_args()
    root=Path(__file__).resolve().parent
    try:
        names=verify(root)
        if args.runs not in range(1,21):
            raise ValueError('輪數必須在 1 至 20 之間。')
        print(f'已核對 {len(names)} 份手機設定，每部預計 {args.runs} 輪。',flush=True)
        if args.apply:
            deploy(root,names,args.runs,os.environ)
            print('已部署至東京，尚未啟動手機。只有手動執行任務才會刷關。')
        else:
            print('離線檢查完成，未上傳、部署或開機。')
    except (ValueError,KeyError,OSError,subprocess.CalledProcessError) as error:
        parser.error(str(error))
