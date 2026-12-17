import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
import reconcile
from model import identity, initial
from registry import image_problem

SERVICE=json.loads((Path(__file__).parent/'manifest.json').read_text())
IMAGE='registry.neomatik.eu/skymist/'+SERVICE['service']+'@sha256:'+'b'*64
READER={'REGISTRY_READER_USER':'robot$reader','REGISTRY_READER_PASSWORD':'not-a-real-password'}


class ImageCheckTests(unittest.TestCase):
    def check(self, *results, env=READER):
        calls=[]
        def run(command, **options):
            auth=Path(command[command.index('--authfile')+1])
            calls.append((command,json.loads(auth.read_text()),auth.stat().st_mode&0o777,auth))
            result=results[len(calls)-1]
            if isinstance(result,Exception):raise result
            return subprocess.CompletedProcess(command,1 if result else 0,None,result)
        with patch.dict(os.environ,env,clear=True),patch('registry.subprocess.run',side_effect=run),\
             patch('registry.time.sleep'),redirect_stdout(io.StringIO()) as output:
            problem=image_problem(IMAGE)
        return problem,calls,output.getvalue()
    def test_present_image_passes(self):
        problem,calls,_=self.check('')
        self.assertIsNone(problem);self.assertEqual(len(calls),1)
        self.assertEqual(calls[0][0][-1],'docker://'+IMAGE)
    def test_login_stays_off_the_command_line_and_is_removed(self):
        _,[(command,auth,mode,path)],_=self.check('')
        self.assertNotIn(READER['REGISTRY_READER_PASSWORD'],' '.join(command))
        self.assertEqual(list(auth['auths']),['registry.neomatik.eu'])
        self.assertEqual(mode,0o600);self.assertFalse(path.exists())
    def test_missing_image_is_final(self):
        for message in ('reading manifest: manifest unknown','artifact skymist/x NOT FOUND'):
            with self.subTest(message=message):
                problem,calls,_=self.check('level=info\n'+message+'\n')
                self.assertIn('no longer has '+IMAGE,problem);self.assertEqual(len(calls),1)
    def test_passing_trouble_is_retried(self):
        problem,calls,_=self.check('connection refused',subprocess.TimeoutExpired('skopeo',60),'')
        self.assertIsNone(problem);self.assertEqual(len(calls),3)
    def test_unanswered_question_is_not_called_missing(self):
        problem,calls,_=self.check(*['unauthorized: authentication required']*3)
        self.assertIn('could not check',problem);self.assertIn('unauthorized',problem)
        self.assertNotIn('no longer has',problem);self.assertEqual(len(calls),3)
    def test_without_a_login_the_check_says_it_was_skipped(self):
        for env in ({},{'REGISTRY_READER_USER':'','REGISTRY_READER_PASSWORD':''}):
            problem,calls,output=self.check(env=env)
            self.assertIsNone(problem);self.assertEqual(calls,[]);self.assertIn('skipped',output)


class FakeGitHub:
    def __init__(self, state, chart):
        self.value,self.chart,self.commits=state,chart,[]
    def ref(self, repo, branch):return 'a'*40 if repo.endswith('-chart') else 'f'*40
    def state(self, repo):return ('s',json.loads(json.dumps(self.value))) if repo==self.chart else (None,None)
    def save(self, repo, sha, state):self.value=json.loads(json.dumps(state));return 's'
    def trusted_candidate(self, service):return 'f'*40,None
    def commit(self, repo, branch, *args, **options):self.commits.append(branch);return 'd'*40
    def api(self, path, *args):return {'tree':[]}


class Deployed(Exception):pass


class PromotionTests(unittest.TestCase):
    def run_main(self, problem, event, recover=False):
        service=SERVICE['service']
        value=dict(SERVICE,provides={},requires={},schemaMigrations=[],sourceSha='f'*40,image=IMAGE,runId=1,runAttempt=1)
        state=dict(initial(),enabled=True,candidates={identity(value):value})
        release=reconcile.release(value,'a'*40)
        state['releases'][release['id']]={**release,'archive':'e'*40,'jobs':['job']}
        if recover:state['paused']={'release':release['id'],'reason':'Argo hook failed','at':1}
        gh=FakeGitHub(state,'SkyMist-Next/'+service+'-chart')
        def stamped(*args):raise Deployed # Reached only once the release is reserved.
        with patch.multiple(reconcile,GitHub=lambda:gh,prepare=lambda *a,**k:({},['job']),kube=lambda *a:{'spec':{}},
                            image_problem=lambda image:problem,stamp_attempt=stamped),\
             patch.object(reconcile,'Lease') as lease,\
             patch('reconcile.subprocess.check_output',return_value='a'*40+'\n'),\
             patch('reconcile.signal.signal'),\
             patch('sys.argv',['reconcile.py','--recover',release['id'] if recover else '']),\
             patch.dict(os.environ,{'GITHUB_EVENT_NAME':event},clear=True),redirect_stdout(io.StringIO()) as output:
            error=None
            try:reconcile.main()
            except (RuntimeError,Deployed) as caught:error=caught
        lease.return_value.release.assert_called_once()
        return gh,state,error,output.getvalue()
    def test_missing_image_fails_the_run_and_changes_nothing(self):
        for event,recover in (('push',False),('workflow_dispatch',True)):
            with self.subTest(event=event):
                gh,before,error,output=self.run_main('the registry no longer has it',event,recover)
                self.assertIn('no longer has',str(error));self.assertIn('Not deployed',output)
                self.assertEqual(gh.commits,[]);self.assertEqual(gh.value,before)
    def test_scheduled_run_only_reports(self):
        gh,before,error,output=self.run_main('the registry no longer has it','schedule')
        self.assertIsNone(error);self.assertIn('Not deployed',output)
        self.assertEqual(gh.commits,[]);self.assertEqual(gh.value,before)
    def test_present_image_is_deployed(self):
        gh,_,error,_=self.run_main(None,'push')
        self.assertIsInstance(error,Deployed)
        self.assertEqual(gh.value['paused']['reason'],'Promotion controller failed; inspect workflow diagnostics')
