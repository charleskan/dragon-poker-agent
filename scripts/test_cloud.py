"""Mock gcloud, so validation never builds or deploys outside this Mac."""
from pathlib import Path
import json
import tarfile
from contextlib import contextmanager
from threading import Barrier
from types import SimpleNamespace
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import numpy as np
from drapo.device import Frame,PACKAGE
from drapo.route import known_route,teach,GRASSLAND,LABEL_COUNTS
from scripts.stage_route import stage
from scripts.pack_cloud import package,APP_FILES
from scripts.cloud_deploy import deploy,verify
from drapo.__main__ import main


class CloudJob(unittest.TestCase):
    def arguments(self,*args,**overrides):
        with tempfile.TemporaryDirectory() as tmp:
            binary=Path(tmp)/'gcloud'
            binary.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n')
            binary.chmod(0o700)
            env=dict(PATH=tmp+':/bin:/usr/bin',GCP_PROJECT='demo',RUN_AS='test@example.invalid')
            env.update(overrides)
            return subprocess.run(['bash','scripts/cloud-job.sh',*args],
                                  env=env,text=True,capture_output=True)

    def test_plain_deploy_stays_read_only(self):
        r=self.arguments('one')
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn('drapo-observe',r.stdout)
        self.assertNotIn('--execute',r.stdout)
        self.assertNotIn('--manage',r.stdout)

    def test_farm_is_bounded_and_read_only_mount(self):
        r=self.arguments('--grassland','one','two','three','four',
                         DRAPO_ROUTE_BUCKET='demo-private',DRAPO_RUNS='2')
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn('drapo-grassland',r.stdout)
        self.assertIn('readonly=true',r.stdout)
        self.assertIn('one,two,three,four',r.stdout)
        self.assertIn('--route,/profiles/{phone},--runs,2,--seconds,840',r.stdout)
        self.assertIn('--sp,off',r.stdout)
        self.assertIn('--max-retries=0',r.stdout)
        self.assertNotIn('--execute-now',r.stdout)
        self.assertNotIn('private/clousd.key',r.stdout)

    def test_preflight_prevents_invalid_inputs(self):
        self.assertNotEqual(self.arguments('--grassland','one',DRAPO_SP='bad',
                            DRAPO_ROUTE_BUCKET='demo-private').returncode,0)
        for bad in [(),('--grassland','one'),('a','a'),('one/../user',),
                    ('a','b','c','d','e'),('--manage',)]:
            self.assertNotEqual(self.arguments(*bad).returncode,0)
        self.assertNotEqual(self.arguments('--grassland','one',DRAPO_RUNS='40',
                            DRAPO_ROUTE_BUCKET='demo-private').returncode,0)
        self.assertNotEqual(self.arguments('--grassland','one',DRAPO_ROUTE_PREFIX='../../',
                            DRAPO_ROUTE_BUCKET='demo-private').returncode,0)
        good=self.arguments('--grassland','one',DRAPO_ROUTE_PREFIX='batch-ff00112233445566',
                            DRAPO_ROUTE_BUCKET='demo-private')
        self.assertEqual(good.returncode,0)
        self.assertIn('/profiles/batch-ff00112233445566/{phone}',good.stdout)


class Profiles(unittest.TestCase):
    def fixture(self,root):
        rng=np.random.default_rng(7)
        src=root/'src'
        profile=root/'staged'
        home=rng.integers(0,256,(1422,640,3),dtype=np.uint8)
        boxes=[(230,1076,168,69),(18,1077,174,71),(439,1079,171,64),(34,44,112,20)]
        blank=rng.integers(0,256,home.shape,dtype=np.uint8)
        for key in GRASSLAND:
            teach(home if key=='dungeon' else blank,boxes[:LABEL_COUNTS[key]],
                  src/(key+'.npz'),local=True)
        other=home.copy()
        other[44:64,34:146]=blank[44:64,34:146]
        return src,profile,home,other

    def test_per_phone_validation_and_secret_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            src,profile,_,_=self.fixture(Path(tmp))
            (src/'clousd.key').write_text('fake')
            stage(src,profile,'demo')
            self.assertEqual({p.name for p in (profile/'demo').iterdir()},
                             {k+'.npz' for k in GRASSLAND})
            folder=profile/'{phone}'
            self.assertEqual(set(known_route(folder,'demo').pages),GRASSLAND)
            for name in ('another','../demo','x/demo',''):
                with self.assertRaises(ValueError):known_route(folder,name)
            with self.assertRaises(ValueError):stage(src,profile,'demo')

    def test_new_home_matches_only_requested_role(self):
        with tempfile.TemporaryDirectory() as tmp:
            src,output,first,other=self.fixture(Path(tmp))
            stage(src,output,'first')
            stage(src,output,'other',home=other)
            for role,good,bad in [('first',first,other),('other',other,first)]:
                r=known_route(output/'{phone}',role)
                self.assertEqual(r.match(Frame(good,PACKAGE,1080,2400))[0],'dungeon')
                self.assertIsNone(r.match(Frame(bad,PACKAGE,1080,2400)))
            for image in (other,first):
                with self.assertRaises(ValueError):
                    stage(src,output,'duplicate',home=image)
            self.assertFalse((output/'duplicate').exists())

    def test_missing_or_dimmed_menu_cannot_enroll(self):
        with tempfile.TemporaryDirectory() as tmp:
            src,output,_,other=self.fixture(Path(tmp))
            missing=other.copy()
            missing[1079:1143,439:610]=0
            no_name=other.copy()
            no_name[44:64,34:146]=0
            for image in (other[:800],other//2,missing,no_name):
                with self.assertRaises(ValueError):
                    stage(src,output,'other',home=image)
            self.assertFalse((output/'other').exists())

    def test_missing_name_context_rejected_at_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            src,output,_,_=self.fixture(Path(tmp))
            path=src/'dungeon.npz'
            with np.load(path,allow_pickle=False) as record:
                partial={k:record[k] for k in ('heading','button','context0')}
                partial['anchors']=record['anchors'][:3]
            np.savez_compressed(path,**partial)
            with self.assertRaises(ValueError):
                stage(src,output,'other')
            self.assertFalse(output.exists())

    def test_export_is_limited_to_verified_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            src,output,_,other=self.fixture(root)
            stage(src,output,'first')
            stage(src,output,'second',home=other)
            (output/'first'/'key.txt').write_text('not for deployment')
            tar=root/'private.tar.gz'
            package(['first','second'],tar,output)
            self.assertEqual(tar.stat().st_mode & 0o777,0o600)
            with tarfile.open(tar) as f:
                for m in f:
                    self.assertTrue(m.isfile() or m.isdir())
                    self.assertFalse(m.uname or m.gname)
                f.extractall(root,filter='data')
            folder=root/'dragon-poker-cloud'
            self.assertEqual(verify(folder),['first','second'])
            expected={'app/'+name for name in APP_FILES}|{'deploy.py','README.md','manifest.json'}
            expected.update(f'profiles/{device}/{label}.npz'
                            for device in ('first','second') for label in GRASSLAND)
            self.assertEqual({p.relative_to(folder).as_posix() for p in folder.rglob('*')
                              if p.is_file()},expected)
            (folder/'app'/'unexpected').write_text('unlisted')
            with self.assertRaises(ValueError):verify(folder)

    def test_duplicate_profiles_cannot_be_exported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            src,output,_,_=self.fixture(root)
            stage(src,output,'first')
            stage(src,output,'second')
            for phones in (['first','first'],['first','second'],[],['wrong']):
                with self.assertRaises(ValueError):package(phones,root/'bad.tar.gz',output)
            self.assertFalse((root/'bad.tar.gz').exists())


class BundleDeployment(unittest.TestCase):
    config=dict(GCP_PROJECT='test-project',DRAPO_ROUTE_BUCKET='example-bucket',
                RUN_AS='runner@test-project.iam.gserviceaccount.com')

    @patch('scripts.cloud_deploy.subprocess.run')
    @patch('scripts.cloud_deploy.subprocess.check_output')
    def test_read_only_preflight_precedes_upload(self,read,write):
        read.side_effect=['{"projectNumber":"123"}',
                          '{"projectNumber":"123","iamConfiguration":{"publicAccessPrevention":"enforced"}}',
                          '{}','{"state":"ENABLED"}']
        deploy(Path('bundle'),['alpha','beta'],2,self.config)
        self.assertEqual(read.call_count,4)
        self.assertEqual(write.call_count,3)
        self.assertNotIn('versions access',str(read.call_args_list))
        for i,device in enumerate(['alpha','beta']):
            cmd=write.call_args_list[i].args[0]
            self.assertIn('--if-generation-match=0',cmd)
            self.assertEqual(sum(word.endswith('.npz') for word in cmd),11)
            self.assertTrue(cmd[-1].endswith('/'+device+'/'))
            self.assertIn(write.call_args.kwargs['env']['DRAPO_ROUTE_PREFIX'],cmd[-1])
        self.assertEqual(write.call_args.args[0][-3:],['--grassland','alpha','beta'])
        self.assertEqual(write.call_args.kwargs['env']['DRAPO_RUNS'],'2')

    @patch('scripts.cloud_deploy.subprocess.run')
    @patch('scripts.cloud_deploy.subprocess.check_output')
    def test_public_or_unrelated_storage_and_disabled_secret_block_upload(self,read,write):
        for number,policy in [('123','inherited'),('456','enforced'),('123','enforced')]:
            storage={'projectNumber':number,'iamConfiguration':{'publicAccessPrevention':policy}}
            read.side_effect=['{"projectNumber":"123"}',json.dumps(storage),'{}','{"state":"DISABLED"}']
            with self.assertRaises(ValueError):
                deploy(Path('bundle'),['first'],1,self.config)
            write.assert_not_called()


class ConcurrentRun(unittest.TestCase):
    names=['first','second','third','fourth']
    arguments=['drapo','run','--phone',*names,'--stream','--launch','--execute','--manage',
               '--grassland','--route','/profiles/{phone}','--runs','2','--seconds','840']

    def setUp(self):
        for ctx in (patch('sys.argv',self.arguments),patch('signal.signal'),
                    patch('drapo.__main__.event'),patch('drapo.__main__.warm_policy'),
                    patch('drapo.__main__.api_key',return_value='test')):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_missing_fourth_profile_prevents_all_leases(self):
        with patch('drapo.__main__.known_route',side_effect=[1,2,3,ValueError('missing')]), \
             patch('drapo.__main__.Clousd') as client:
            with self.assertRaisesRegex(ValueError,'missing'):main()
            client.assert_not_called()

    def simulate(self,fail):
        trace=[]
        barrier=Barrier(4,timeout=5)
        def route(_,name):
            trace.append(('profile',name))
            return SimpleNamespace(owner=name)
        def phone(_key,name):
            @contextmanager
            def lease(manage):
                self.assertTrue(manage)
                trace.append(('on',name))
                try:
                    yield SimpleNamespace(name=name)
                finally:
                    trace.append(('off',name))
            return SimpleNamespace(lease=lease)
        async def play(device,options,stop):
            barrier.wait()
            trace.append(('play',device.name,options.calibrated.owner,options.runs))
            if device.name==fail:
                raise RuntimeError('stream failed')
            return options.runs
        with patch('drapo.__main__.known_route',route),patch('drapo.__main__.Clousd',phone), \
             patch('drapo.stream.run_live',play):
            result=main()
        self.assertEqual(result,1 if fail else 0)
        self.assertEqual(trace[:4],[('profile',n) for n in self.names])
        self.assertCountEqual(trace[4:],[('on',n) for n in self.names]+
                              [('off',n) for n in self.names]+
                              [('play',n,n,2) for n in self.names])

    def test_four_workers_reach_play_with_distinct_profiles(self):
        self.simulate(None)

    def test_one_failure_still_closes_all_four(self):
        self.simulate('second')
