"""Trusted-source promotion, resumable observation, and explicit immutable recovery."""
import argparse
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import urllib.error
from github import GitHub, Lease
from model import SERVICES, compatible, enqueue, initial, observe, release, reserve, select
from registry import image_problem
from snapshot import prepare, stamp_attempt
from verify import evidence, diagnostics, kube


def report(message):
    print(message)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as output:output.write(message+'\n\n')


def interrupted(signum, frame):
    # Cancellation must still run the finally blocks that release the lease.
    raise SystemExit(128+signum)


def lease_owner():
    return os.environ.get('GITHUB_RUN_ID','local')+':'+os.environ.get('GITHUB_RUN_ATTEMPT','1')


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--recover',default='')
    parser.add_argument('--release-lease',action='store_true',help='Release the promotion lease only if this run attempt owns it')
    args=parser.parse_args()
    if args.release_lease:
        report('Promotion lease released' if Lease(GitHub(),lease_owner()).release_if_owner() else 'Promotion lease not owned by this run')
        return
    for sig in (signal.SIGTERM,signal.SIGINT):signal.signal(sig,interrupted)
    root=Path(__file__).resolve().parents[1]
    chart=json.loads((root/'delivery/manifest.json').read_text());service=chart['service'];repo='SkyMist-Next/'+service+'-chart'
    gh=GitHub();branch='master' if service=='bgs' else 'main'
    sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
    if gh.ref(repo,branch)!=sha:raise ValueError('Stale chart workflow; reconcile current default branch')
    state_sha,state=gh.state(repo);state=state or initial()
    def save():
        nonlocal state_sha
        state_sha=gh.save(repo,state_sha,state)
    # Expiry processing does not need the global lock: it cannot promote anything.
    if state['pending'] and time.time()>=state['pending']['deadline']:
        state=observe(state,int(time.time()),False);save()
    head,value=gh.trusted_candidate(service)
    if value:
        updated=enqueue(state,value)
        if updated!=state:state=updated;save()
    if not state['enabled']:
        report('Delivery disabled pending reviewed baseline adoption');return
    lease=Lease(gh,lease_owner())
    if not lease.acquire():
        report('Waiting: another service is promoting; periodic reconciliation will retry');return
    try:
        if not state['pending']:
            selected=select(state,chart,head)
            if selected:
                proposed=release(selected,sha)
                if proposed['id'] not in state['releases']:
                    files,jobs=prepare(root,proposed,project=kube('-n','argocd','get','appproject','skymist-'+service,'-o','json')['spec'])
                    archive=gh.commit(repo,'delivery-releases',gh.ref(repo,'delivery-releases'),files,'Archive '+proposed['id'],replace=True)
                    state['releases'][proposed['id']]={**proposed,'archive':archive,'jobs':jobs}
                    save()
            if state['paused'] and not args.recover:
                report('Promotion paused: '+state['paused']['reason']+'. Select a recorded release ID through explicit recovery.');return
            if args.recover:
                if args.recover not in state['releases']:raise ValueError('Recovery requires a recorded immutable release ID')
                target=state['releases'][args.recover]
            else:
                selected=select(state,chart,head)
                if not selected:
                    report('Waiting for matching application/chart contract');return
                target=state['releases'][release(selected,sha)['id']]
            deployed={};healthy={}
            for other in SERVICES:
                _,s=gh.state('SkyMist-Next/'+other+'-chart')
                if not s or not s['lastSuccessful']:continue
                r=s['releases'][s['lastSuccessful']];deployed[other]=r
                healthy[other]=False
                if other in target['requires'] and not s['paused'] and not s['pending']:
                    try:healthy[other]=evidence(other,r['snapshot'],r['image'],r['jobs'])[0]
                    except (subprocess.SubprocessError,KeyError,ValueError):pass
            ok,reason=compatible(target,deployed,healthy)
            if not ok:
                report('Waiting: '+reason);return
            if not args.recover and target['id']==state['lastSuccessful']:
                report('Release already accepted: '+state['lastSuccessful']);return
            problem=image_problem(target['image'])
            if problem:
                report('Not deployed: '+problem)
                # Nothing was reserved, so delivery is not paused. The run that asked for
                # the deployment fails; the periodic runs after it only report.
                if os.environ.get('GITHUB_EVENT_NAME')=='schedule':return
                raise RuntimeError('Not deployed: '+problem)
            # A recovery uses the original exact snapshot contents, not today's chart.
            if args.recover:
                files={}
                tree=gh.api(f'repos/{repo}/git/trees/{target.get('archive', target.get('snapshot'))}?recursive=1')
                if tree.get('truncated'):raise ValueError('Recovery snapshot tree truncated')
                for item in tree['tree']:
                    if item['type']=='blob':files[item['path']]=gh.file(repo,item['path'],target.get('archive',target.get('snapshot')))
                jobs=target['jobs']
            else:files,jobs=prepare(root,target,project=kube('-n','argocd','get','appproject','skymist-'+service,'-o','json')['spec'])
            if not args.recover and (gh.ref(repo,branch)!=sha or gh.ref('SkyMist-Next/'+service,'master' if service=='bgs' else 'main')!=head):
                print('Sources advanced while preparing snapshot; wait for the current candidate')
                return
            state=reserve(state,target,int(time.time()),recovery=bool(args.recover))
            state['releases'][target['id']]['jobs']=jobs
            save() # Durable reservation BEFORE deploy mutation.
            files=stamp_attempt(files,service,target['id'],str(state['pending']['started'])+':'+lease.owner)
            parent=gh.ref(repo,'deploy')
            revision=gh.commit(repo,'deploy',parent,files,'Deploy '+service+' '+target['id'],replace=True)
            state['pending']['revision']=revision
            state['releases'][target['id']]['snapshot']=revision
            save()
        pending=state['pending'];target=state['releases'][pending['release']]
        if not pending['revision']:
            # A killed workflow may have advanced deploy without persisting its revision.
            revision=gh.ref(repo,'deploy')
            actual=json.loads(gh.file(repo,'release.json',revision)) if revision else {}
            if actual.get('id')!=pending['release']:
                state=observe(state,int(time.time()),False,'Interrupted before deploy revision was recorded; select explicit recovery')
                save();return
            pending['revision']=revision;target['snapshot']=revision;save()
        last_detail,last_print=None,0
        while state['pending']:
            healthy=False;failure=None;detail='evidence unavailable'
            try:
                healthy,failure,detail=evidence(service,pending['revision'],target['image'],target['jobs'],since=pending['started'])
                for dependency in target['requires']:
                    _,ds=gh.state('SkyMist-Next/'+dependency+'-chart')
                    if not ds or ds['paused'] or ds['pending'] or not ds['lastSuccessful']:
                        if healthy:detail='dependency '+dependency+' has no settled accepted release'
                        healthy=False
                        continue
                    dr=ds['releases'][ds['lastSuccessful']]
                    if healthy:
                        healthy,_,dependency_detail=evidence(dependency,dr['snapshot'],dr['image'],dr['jobs'])
                        if not healthy:detail='dependency '+dependency+': '+dependency_detail
            except (subprocess.SubprocessError,KeyError,ValueError) as error:
                detail='evidence unavailable: '+type(error).__name__
            now=int(time.time())
            # Report changes, plus a heartbeat, so a long observation is visibly alive.
            if detail!=last_detail or now-last_print>=60:
                since=state['pending']['healthySince'] if healthy else None
                progress=f'healthy for {now-since}s of 120s' if since else detail
                print(time.strftime('%H:%M:%S',time.gmtime(now)),'observing:' if healthy else 'waiting:',progress,
                      f"(deadline in {state['pending']['deadline']-now}s)",flush=True)
                last_detail,last_print=detail,now
            state=observe(state,now,healthy,failure)
            if state['paused']:state['paused']['diagnostics']=diagnostics(service)
            save()
            if state['pending']:time.sleep(10)
        if state['paused']:raise RuntimeError('Promotion paused: '+state['paused']['reason'])
        report('Accepted release: '+state['lastSuccessful'])
        # Wake dependants; scheduled reconciliation remains the reliable fallback.
        for other in SERVICES:
            if other!=service:
                try:gh.api(f'repos/SkyMist-Next/{other}-chart/dispatches',{'event_type':'prerequisite-deployed'})
                except urllib.error.HTTPError:print('Wakeup unavailable for',other)
    except Exception:
        if state['pending']:
            state=observe(state,int(time.time()),False,'Promotion controller failed; inspect workflow diagnostics')
            save()
        raise
    finally:lease.release()

if __name__=='__main__':main()
