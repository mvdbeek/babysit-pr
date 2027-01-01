"""Fake gh/herdr/hc/ssh/tmux/cmux/agent executables shared by the process integration tests.

Every fake records its argv in the JSON state file named by ``$FAKE_HERDR`` so tests
can assert on the exact commands issued. Nothing here touches a live herdr, herdr-core,
tmux or cmux, and no real agent is ever started.
"""

import json
import os
import sys
from pathlib import Path

import hc_panes
import pytest
import remote_probe
import safe_git
import sandbox
import workspace_agents

GH = """import json,os,sys,subprocess
from pathlib import Path
p=Path(os.environ['FAKE_HERDR']); data=json.loads(p.read_text()); a=sys.argv[1:]
data.setdefault('gh',[]).append(a); p.write_text(json.dumps(data))
if os.environ.get('FAKE_GH_FAIL'):
 print(os.environ['FAKE_GH_FAIL'],file=sys.stderr); sys.exit(1)
if a[:2] == ['repo','clone']:
 subprocess.check_call(['git','clone',os.environ['FAKE_HEAD'],a[3]])
 subprocess.check_call(['git','-C',a[3],'remote','set-url','origin','https://github.com/base/repo.git'])
elif a[:1] == ['api'] and a[2:] == ['--jq','.default_branch']:
 print(os.environ.get('FAKE_GH_DEFAULT_BRANCH','main'))
elif a[:2] == ['issue','create']:
 print(os.environ.get('FAKE_GH_CREATED','https://github.com/base/repo/issues/12'))
elif 'issue' in a:
 print(os.environ.get('FAKE_GH_ISSUE','{"number": 12, "title": "Crash on start!"}'))
else:
 print(os.environ.get('FAKE_GH_PR','{"headRefName": "feature", "headRepository": {"name": "repo"}, "headRepositoryOwner": {"login": "fork"}}'))
"""

HERDR = """import json,os,sys,subprocess
from pathlib import Path
p=Path(os.environ['FAKE_HERDR']); store=json.loads(p.read_text()); a=sys.argv[1:]
def save():
 # Replaced whole, so a concurrent call (one machine's load beside another's) never
 # reads half a file.
 t=p.with_name(f'{p.name}.{os.getpid()}'); t.write_text(json.dumps(store)); os.replace(t,p)
store['calls'].append(a); data=store; label=None
if a[:1] and a[0].startswith('--machine='):
 # Each saved machine keeps its own workspaces and agents, so two hosts can both hand out w1.
 label=a[0].split('=',1)[1]; a=a[1:]
elif os.environ.get('FAKE_HERDR_LOCAL'):
 label=os.environ['FAKE_HERDR_LOCAL']  # Run on that machine (over the fake ssh): its own server.
if label:
 data=store.setdefault('machines',{}).setdefault(label,{'workspaces':[],'agents':[],'calls':[]})
 data['calls'].append(a)
 if label in os.environ.get('FAKE_HERDR_DOWN','').split(','):
  save(); print(json.dumps({'error':{'message':f'cannot reach {label}'}})); sys.exit(1)
result={}
if a[:2] == ['status','server']: result={'running':os.environ.get('FAKE_HERDR_RUNNING','true')=='true'}
elif a[:2] == ['machine','list']:
 save(); print(os.environ.get('FAKE_HERDR_SAVED','')); sys.exit(0)
elif a[:2] == ['workspace','list']: result={'workspaces':data['workspaces']}
elif a[:2] == ['agent','list']: result={'agents':data['agents']}
elif a[:2] == ['worktree','open']:
 if os.environ.get('FAKE_HERDR_OPEN_ERROR'):
  save(); print(json.dumps({'error':{'message':os.environ['FAKE_HERDR_OPEN_ERROR']}})); sys.exit(1)
 path=a[a.index('--path')+1]; root=a[a.index('--cwd')+1]
 existing=next((w for w in data['workspaces'] if (w.get('worktree') or {}).get('checkout_path')==path),None)
 if not existing:
  # One made in the repository without a checkout ('opened_in', as `workspace create`
  # leaves it) is taken for the checkout's, and lists it from now on.
  existing=next((w for w in data['workspaces'] if not w.get('worktree') and w.get('opened_in')==path),None)
  if existing: existing['worktree']={'repo_root':root,'checkout_path':path}
 if existing: wid=existing['workspace_id']
 else:
  n=len(data['workspaces'])+1
  while any(w['workspace_id']=='w'+str(n) for w in data['workspaces']): n+=1
  wid='w'+str(n)
  data['workspaces'].append({'workspace_id':wid,'label':a[a.index('--label')+1] if '--label' in a else 'Reopened','agent_status':'unknown','worktree':{'repo_root':root,'checkout_path':path}})
 result={'already_open':bool(existing),'root_pane':{'pane_id':wid+':p1'}}
 if os.environ.get('FAKE_HERDR_NO_ROOT'): result={'already_open':False}
elif a[:2] == ['workspace','close']:
 data['workspaces']=[w for w in data['workspaces'] if w['workspace_id']!=a[2]]
 data['agents']=[g for g in data['agents'] if g.get('workspace_id')!=a[2]]
 if os.environ.get('FAKE_HERDR_CLOSE_ERROR'):
  save(); print(json.dumps({'error':{'message':os.environ['FAKE_HERDR_CLOSE_ERROR']}})); sys.exit(1)
elif a[:2] == ['agent','prompt']:
 if os.environ.get('FAKE_HERDR_PROMPT_ERROR'):
  save(); print(json.dumps({'error':{'code':os.environ['FAKE_HERDR_PROMPT_ERROR'],'message':'refused'}})); sys.exit(1)
 data.setdefault('prompts',[]).append(a[2:4])
elif a[:2] == ['pane','send-text']:
 data.setdefault('typed_text',[]).append([a[2], ' '.join(a[3:])])
elif a[:2] == ['agent','send-keys']:
 if not os.environ.get('FAKE_HERDR_KEEP_AGENT'):
  data['agents']=[g for g in data['agents'] if g.get('pane_id')!=a[2]]
  # Only the pane's shell is left in its foreground.
  procs=data.get('process_info',{}).get(a[2])
  if procs: procs['foreground_processes']=[{'pid':procs['shell_pid']}]
elif a[:2] == ['pane','send-keys']:
 data.setdefault('pane_keys',[]).append(a[2:])
elif a[:2] == ['pane','read']:
 save(); print(data.get('screens',{}).get(a[2],[''])[-1]); sys.exit(0)
elif a[:2] == ['agent','read']:
 # A scripted dialog: each key or text sent to the pane advances to its next screen.
 sent=[c for c in data['calls'] if c[:2] in (['agent','send-keys'],['pane','send-text']) and c[2]==a[2]]
 screens=data.get('screens',{}).get(a[2]) or ['']
 save(); print(screens[min(len(sent),len(screens)-1)]); sys.exit(0)
elif a[:2] == ['pane','list']:
 wid=a[a.index('--workspace')+1] if '--workspace' in a else None
 result={'panes':[x for x in data.get('panes',[]) if wid is None or x['workspace_id']==wid]}
elif a[:2] == ['pane','get']:
 agent=next((g for g in data['agents'] if g.get('pane_id')==a[2]),{})
 pane=next((x for x in data.get('panes',[]) if x['pane_id']==a[2]),{})
 result={'pane':dict(pane,**agent,terminal_id='terminal',scroll={'offset_from_bottom':0})}
elif a[:2] == ['agent','get']:
 result={'agent':{'state_change_seq':1}}
elif a[:2] == ['pane','process-info']:
 agent=next((g for g in data['agents'] if g.get('pane_id')==a[a.index('--pane')+1]),{})
 default={'shell_pid':1,'foreground_processes':[{'pid':200,'argv0':agent.get('agent','codex')}] if agent else []}
 result={'process_info':data.get('process_info',{}).get(a[a.index('--pane')+1],default)}
 if label:
  # herdr on Linux names a process by its argv and name only; only macOS adds argv0.
  result={'process_info':{**result['process_info'],'foreground_processes':[{k:v for k,v in f.items() if k!='argv0'} for f in result['process_info'].get('foreground_processes',[])]}}
elif a[:2] == ['pane','split']:
 wid=a[2].split(':')[0]; pid=f"{wid}:p{len(data.setdefault('panes',[]))+10}"
 data['panes'].append({'pane_id':pid,'workspace_id':wid,'cwd':a[a.index('--cwd')+1]})
 data.setdefault('splits',[]).append(a[2:])
 result={'pane':{'pane_id':pid}}
elif a[:2] == ['pane','rename']:
 for x in data.get('panes',[]):
  if x['pane_id']==a[2]: x['label']=' '.join(a[3:])
elif a[:2] == ['pane','run']:
 w=next(w for w in data['workspaces'] if a[2].startswith(w['workspace_id']+':'))
 data.setdefault('runs',[]).append(a[2:])
 save()
 env={**os.environ,'FAKE_WORKSPACE':w['workspace_id'],'FAKE_PANE':a[2]}
 if label: env['FAKE_MACHINE']=label  # The agent starts on that machine.
 subprocess.check_call(['/bin/zsh','-fc',a[3]],cwd=w['worktree']['checkout_path'],env=env)
 sys.exit(0)
save()
# Like herdr's, keys and text typed print nothing when they succeed.
if a[1:2] not in (['send-keys'],['send-text']): print(json.dumps({'result':result}))
"""

# herdr-core: the API over ``hc connect`` (one JSON-RPC request on stdin), and the two CLI
# commands the worker broker runs. Its state is the ``hc`` key of the same file:
# ``terminals`` (records as hc gives them, a worker's addressed ``<label>/t1``),
# ``machines`` (the lines to workers), ``calls`` (every request), ``sent`` and ``keys``
# (what was typed), and optionally ``screens`` (per terminal, stepped by what was typed)
# and ``trees`` (per pid, what ``machine.exec`` finds under a foreground program).
# A line sent to a shell terminal is run, as fake herdr's ``pane run`` is, so a fake agent
# started by it takes the terminal's foreground and reports a status there.
HC = """import json,os,sys,subprocess
from pathlib import Path
p=Path(os.environ['FAKE_HERDR']); store=json.loads(p.read_text()); a=sys.argv[1:]
if a[:1] == ['--version']: print('hc 0.0.0-fixture'); sys.exit()
def state(s): return s.setdefault('hc',{'terminals':[],'machines':[],'calls':[]})
hc=state(store)
def save():
 t=p.with_name(f'{p.name}.{os.getpid()}'); t.write_text(json.dumps(store)); os.replace(t,p)
# Run on a worker (over the fake ssh), hc there sees that machine's terminals as its own.
here=os.environ.get('FAKE_HERDR_LOCAL')
def full(address): return f'{here}/{address}' if here and '/' not in address else address
def shown(t): return dict(t,address=t['address'].split('/')[-1]) if here else t
def find(address): return next((t for t in hc['terminals'] if t['address']==full(address)),None)
def leave(t):
 t['foreground']={'pid':t['pid'],'name':'zsh','argv':t['argv'],'cwd':t['foreground']['cwd']}
 t['status']=None
def fail(kind,message): raise SystemExit(json.dumps({'kind':kind,'message':message}))
def call(method,q):
 global store,hc
 hc['calls'].append([method,q])
 target=q.get('terminal'); machine=(full(target).split('/')[0] if target and '/' in full(target) else q.get('on'))
 if machine and machine in os.environ.get('FAKE_HC_DOWN','').split(','): fail('unavailable',f'{machine} is reconnecting')
 if method == 'server.status': return {'version':'0.0.0-fixture'}
 if method == 'terminal.list':
  down=os.environ.get('FAKE_HC_DOWN','').split(',')
  lines=[dict(m,state='reconnecting' if m['name'] in down else m.get('state','connected')) for m in hc['machines']]
  found=[t for t in hc['terminals'] if t['state']=='live' or q.get('all')]
  if here: return {'terminals':[shown(t) for t in found if t['address'].startswith(here+'/')],'machines':[]}
  return {'terminals':[t for t in found if t['address'].split('/')[0] not in down],'machines':lines}
 if method == 'terminal.run':
  if q.get('on') and not any(m['name']==q['on'] for m in hc['machines']): fail('machine_unknown',f"no machine {q['on']}")
  if os.environ.get('FAKE_HC_RUN_ERROR'): fail('spawn_failed',os.environ['FAKE_HC_RUN_ERROR'])
  if q.get('name') and any(t.get('name')==q['name'] and t['state']=='live' for t in hc['terminals']): fail('name_taken',f"a live terminal is already named {q['name']}")
  n=hc['next']=hc.get('next',0)+1; pid=1000+n; argv=['/bin/zsh','-l']
  t={'address':full(f"{q['on']}/t{n}" if q.get('on') else f't{n}'),'name':q.get('name'),'cwd':q['cwd'],'labels':q.get('labels',{}),
     'argv':argv,'pid':pid,'foreground':{'pid':pid,'name':'zsh','argv':argv,'cwd':q['cwd']},'state':'live','status':None,
     'status_ms':None,'turn':0,'keep':bool(q.get('keep')),'title':'','rows':120,'parent':None}
  hc['terminals'].append(t); return shown(t)
 t=find(target) if target else None
 if method == 'machine.exec':
  hc.setdefault('executed',[]).append(q)
  return {'exit_code':0,'stdout':json.dumps(hc.get('trees',{}).get(q['argv'][-1],[])),'stderr':''}
 if t is None: fail('not_found',f'no terminal {target}')
 if method == 'terminal.get': return shown(t)
 if method == 'terminal.label':
  for k,v in q['labels'].items():
   if v: t['labels'][k]=v
   else: t['labels'].pop(k,None)
  return shown(t)
 if method == 'terminal.kill': t['state']='finished'; t['foreground']=None; return shown(t)
 if method == 'terminal.rm': hc['terminals'].remove(t); return {'removed':target}
 if t['state'] != 'live': fail('finished',f'{target} has ended')
 if method == 'terminal.read':
  typed=[c for c in hc['calls'] if c[0] in ('terminal.send','terminal.keys') and c[1].get('terminal')==target]
  screens=hc.get('screens',{}).get(t['address']) or ['']
  return {'text':screens[min(len(typed),len(screens)-1)],'complete':True,'how':'screen'}
 if method == 'terminal.wait': return {'ended':os.environ.get('FAKE_HC_WAIT','ended')=='ended','terminal':target,'reason':'status'}
 if method == 'terminal.keys':
  hc.setdefault('keys',[]).append([t['address'],q['keys']])
  if 'ctrl+d' in q['keys'] and t['foreground']['pid'] != t['pid'] and not os.environ.get('FAKE_HERDR_KEEP_AGENT'): leave(t)
  return {'status':None,'turn':t['turn']}
 if method == 'terminal.send':
  # A person typing there: hc holds the line, here for as long as the test says.
  if os.environ.get('FAKE_HC_HOLD'): save(); import time; time.sleep(float(os.environ['FAKE_HC_HOLD'])); store=json.loads(p.read_text()); hc=state(store); t=find(target)
  status=(t.get('status') or {}).get('state')
  if status == 'blocked' and not q.get('force'): fail('blocked',f'{target} is blocked (permission)')
  # Decided when the hold ends: an agent that left for its shell reports nothing.
  if q.get('if') and status != q['if']: fail('status_mismatch',f"{target} is {status or 'silent'}, not {q['if']}")
  hc.setdefault('sent',[]).append([t['address'],q['text'],bool(q.get('force'))])
  hc.setdefault('required',[]).append(q.get('if'))
  if t['foreground']['pid'] == t['pid']:
   # A line typed at the shell's prompt runs there; a fake agent then takes the foreground.
   save(); env={**os.environ,'FAKE_HC_TERMINAL':t['address'],'FAKE_WORKSPACE':'','HC_TERMINAL_ID':t['address'].split('/')[-1]}
   env.pop('FAKE_HERDR_LOCAL',None)
   if '/' in t['address']: env['FAKE_MACHINE']=t['address'].split('/')[0]
   subprocess.check_call(['/bin/zsh','-fc',q['text']],cwd=t['foreground']['cwd'],env=env)
   store=json.loads(p.read_text()); hc=state(store)
   return {'started':None,'status':None,'turn':t['turn']}
  if q['text'] == '/exit' and not os.environ.get('FAKE_HERDR_KEEP_AGENT'): leave(t)
  return {'started':os.environ.get('FAKE_HC_STARTED','true')=='true','status':status,'turn':t['turn']}
 fail('invalid_params',f'no fake for {method}')
if a[:1] == ['connect']:
 request=json.loads(sys.stdin.readline())
 try: reply={'result':call(request['method'],request.get('params') or {})}
 except SystemExit as stop:
  e=json.loads(str(stop)); reply={'error':{'code':-32000,'message':e['message'],'data':{'kind':e['kind'],'hint':''}}}
 save(); print(json.dumps({'jsonrpc':'2.0','id':request['id'],**reply}))
elif a[:1] in (['label'],['get']):
 words=[w for w in a[2:] if w != '--json']
 try:
  out=call('terminal.label',{'terminal':a[1],'labels':dict(w.split('=',1) for w in words)}) if a[0]=='label' else call('terminal.get',{'terminal':a[1]})
 except SystemExit as stop: save(); print(str(stop),file=sys.stderr); sys.exit(3)
 save(); print(json.dumps(out))
else: sys.exit(2)
"""

AGENT = """import json,os,sys
from pathlib import Path
if sys.argv[1:] == ['--version']:
    print(os.environ.get('FAKE_AGENT_VERSION', 'fixture-cli 0.0.1')); sys.exit()
if sys.argv[1:] == ['models']:
    print('fixture-agy-high\tFixture (High)'); sys.exit()
if sys.argv[1:] in (['auth', 'status'], ['login', 'status']):
    ok = os.environ.get('FAKE_AGENT_AUTH', '1') == '1'
    print(json.dumps({'loggedIn': ok})); sys.exit(0 if ok else 1)
p=Path(os.environ['FAKE_HERDR']); data=json.loads(p.read_text())
if os.environ.get('FAKE_HC_TERMINAL'):
 # Typed into an hc terminal: the agent takes its foreground and reports a status there.
 t=next(x for x in data['hc']['terminals'] if x['address']==os.environ['FAKE_HC_TERMINAL'])
 name=Path(sys.argv[0]).name
 t['foreground']={'pid':t['pid']+500,'name':name,'argv':[name,*sys.argv[1:]],'cwd':os.getcwd()}
 # agy reports no status; it is told by its program's name.
 if name != 'agy': t['status']={'state':'working','app':'claude-code' if name == 'claude' else 'codex'}; t['status_ms']=1
 t['task']=sys.argv[-1]
 t['env']={k:os.environ[k] for k in ('SAFE_ENABLE','SAFEHOUSE_ADD_DIRS','CLAUDE_CONFIG_DIR') if k in os.environ}
 for flag in ('resume','--resume'):
  # As the sandbox's broker labels it; this machine's own agents are read from the process.
  if flag in sys.argv[1:]: t['labels']['babysit.session']=sys.argv[sys.argv.index(flag)+1]
 p.write_text(json.dumps(data)); sys.exit()
agent={'workspace_id':os.environ['FAKE_WORKSPACE'],'agent':Path(sys.argv[0]).name,'cwd':os.getcwd(),'task':sys.argv[-1],'argv':sys.argv[1:]}
if os.environ.get('FAKE_PANE'): agent.update(pane_id=os.environ['FAKE_PANE'],agent_status='working')
if os.environ.get('SAFE_ENABLE'): agent['safe_enable']=os.environ['SAFE_ENABLE']
if os.environ.get('SAFEHOUSE_ADD_DIRS'): agent['safehouse_add_dirs']=os.environ['SAFEHOUSE_ADD_DIRS']
if os.environ.get('CLAUDE_CONFIG_DIR'): agent['claude_config_dir']=os.environ['CLAUDE_CONFIG_DIR']
for flag in ('resume','--resume'):
 if flag in sys.argv[1:]: agent['agent_session']={'value':sys.argv[sys.argv.index(flag)+1]}
store=data
if os.environ.get('FAKE_MACHINE'): data=data['machines'][os.environ['FAKE_MACHINE']]
data['agents'].append(agent)
p.write_text(json.dumps(store))
"""

TMUX = """import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_HERDR']); data=json.loads(p.read_text()); a=sys.argv[1:]
data.setdefault('tmux',[]).append(a)
sessions=data.setdefault('tmux_sessions',[])
code=0
if a[0] == 'has-session': code=0 if a[2].lstrip('=') in sessions else 1
elif a[0] == 'new-session': sessions.append(a[a.index('-s')+1])
p.write_text(json.dumps(data)); sys.exit(code)
"""

CMUX = """import json,os,sys
from pathlib import Path
p=Path(os.environ['FAKE_HERDR']); data=json.loads(p.read_text()); a=sys.argv[1:]
data.setdefault('cmux',[]).append(a)
workspaces=data.setdefault('cmux_workspaces',[]); groups=data.setdefault('cmux_groups',[])
if a[:1] == ['list-workspaces']: print(json.dumps({'workspaces':workspaces}))
elif a[:2] == ['workspace-group','list']: print(json.dumps({'groups':groups}))
elif a[:2] == ['workspace-group','create']:
 group={'name':a[a.index('--name')+1],'ref':'g'+str(len(groups)+1)}; groups.append(group)
 print(json.dumps({'group':group}))
elif a[:1] == ['new-workspace']:
 workspaces.append({'ref':'ws'+str(len(workspaces)+1),'name':a[a.index('--name')+1],'current_directory':a[a.index('--cwd')+1]})
p.write_text(json.dumps(data))
"""

SSH = """import json,os,subprocess,sys
from pathlib import Path
p=Path(os.environ['FAKE_HERDR']); data=json.loads(p.read_text()); a=sys.argv[1:]
while a and a[0].startswith('-') and a[0] != '--':
 a=a[2:] if a[0] in ('-o','-p','-l','-i','-F','-S','-J') else a[1:]
target=a[0]; a=a[2:] if a[1:2] == ['--'] else a[1:]
command=' '.join(a)
data.setdefault('ssh',[]).append({'target':target,'command':command})
# Replaced whole, like herdr's state, so a herdr call beside it never reads half a file.
t=p.with_name(f'{p.name}.{os.getpid()}'); t.write_text(json.dumps(data)); os.replace(t,p)
if os.environ.get('FAKE_SSH_DOWN') == target:
 print(f'ssh: connect to host {target} port 22: Connection refused',file=sys.stderr); sys.exit(255)
# The remote side: the command line through a shell, from a per-host home.
home=p.parent/'hosts'/target; home.mkdir(parents=True,exist_ok=True)
env={**os.environ,'HOME':str(home)}
# herdr run there reaches that machine's server, which the controller names by its label.
label=json.loads(os.environ.get('FAKE_HOST_LABELS','{}')).get(target)
if label: env['FAKE_HERDR_LOCAL']=label
drop=os.environ.get('FAKE_SSH_DROP','').split(':')
if drop[0] == target and drop[1] in subprocess.run(['/bin/sh','-c',command.replace('eval','printf %s',1)],capture_output=True,text=True).stdout:
 # The network fails mid-command: this client exits 255, the remote side runs on (in its
 # own session, as on another host) until its stdin, the guardian's pipe, ends.
 import time
 subprocess.Popen(['/bin/sh','-c',command],cwd=home,env=env,start_new_session=True)
 time.sleep(float(drop[2])); sys.exit(255)
sys.exit(subprocess.call(['/bin/sh','-c',command],cwd=home,env=env))
"""

# The user's `safe` shell function on macOS, which agy's line calls itself: Safehouse
# runs the agent with the words it is given.
SAFE = """import os,sys
os.execvp(sys.argv[1], sys.argv[1:])
"""

FAKES = {
    "gh": GH,
    "herdr": HERDR,
    "hc": HC,
    "ssh": SSH,
    "tmux": TMUX,
    "cmux": CMUX,
    "codex": AGENT,
    "claude": AGENT,
    "agy": AGENT,
    "safe": SAFE,
}


def install_fakes(bin_dir: Path) -> None:
    # -S: the fakes need only the stdlib, and skipping site keeps coverage's subprocess
    # hook from starting (and slowing) every fake call; scripts they launch still measure.
    for name, body in FAKES.items():
        path = bin_dir / name
        path.write_text(f"#!{sys.executable} -S\n" + body)
        path.chmod(0o700)


@pytest.fixture(scope="session", autouse=True)
def delete_output_dir():
    """Overrides pytest-playwright's per-session wipe of the screenshot directory.

    Under xdist every worker is a session, so a late-starting worker would delete
    an earlier one's failure screenshots; tox clears the directory once instead.
    """


# This machine's Git, asked while PATH is still the real one: safe_git caches the first
# answer per process, and one asked under a fake PATH would be (0,).
safe_git._version.clear()
REAL_GIT = safe_git.git_version()


@pytest.fixture(autouse=True)
def real_git_version(monkeypatch):
    """Every test sees the real Git version, whichever test asked first in this worker."""
    monkeypatch.setattr(safe_git, "_version", [REAL_GIT])


@pytest.fixture(autouse=True)
def github_token_from_env(monkeypatch):
    """No test opens the system keyring: gh gets its token from the environment."""
    monkeypatch.setenv("GH_TOKEN", "gho_fixture_token_0000000000000000000000")


@pytest.fixture(autouse=True)
def no_user_git_config(monkeypatch, tmp_path_factory):
    """Git reads none of the user's own configuration, as on CI, unless a test names one.

    With the user's ``commit.gpgsign`` every fixture commit would be signed with their
    key: one gpg-agent call each, which queue up behind each other under xdist, and a
    failure wherever the key is locked.
    """
    config = tmp_path_factory.mktemp("git") / "config"
    config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def herdr_terminals(monkeypatch):
    """Terminals are herdr's unless a test chooses herdr-core, whatever this machine's own
    setting is and whether or not the tests themselves run in an hc terminal."""
    monkeypatch.setenv("BABYSIT_TERMINALS", "herdr")
    # A test run inside a real herdr pane or hc terminal must never report to either.
    for name in ("HC_TERMINAL_ID", "HERDR_ENV", "HERDR_PANE_ID", "HERDR_BIN_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def hc_terminals(monkeypatch):
    """This machine keeps its terminals in herdr-core (the fake ``hc``)."""
    monkeypatch.setenv("BABYSIT_TERMINALS", "hc")


@pytest.fixture(autouse=True)
def own_sandbox_cache(monkeypatch, tmp_path_factory):
    """Removing a checkout never looks for its scratch directories in this machine's own
    sandbox cache; the housekeeping tests point it at their fake home again."""
    cache = tmp_path_factory.mktemp("sandbox-cache")
    monkeypatch.setattr(remote_probe, "SANDBOX_CACHE", str(cache))


@pytest.fixture(autouse=True)
def no_agy_side_effects(monkeypatch):
    """The model picker never asks a real `agy` for its models; the agy tests turn it
    back on."""
    monkeypatch.setattr(workspace_agents, "_agy", {})
    monkeypatch.setattr(workspace_agents, "_refresh_agy", lambda home: None)


@pytest.fixture(autouse=True)
def no_claude_trust(monkeypatch):
    """Launches never mark folders trusted in the user's real Claude config; the trust
    tests turn it back on against a fake home."""
    monkeypatch.setenv("BABYSIT_CLAUDE_TRUST", "0")


@pytest.fixture(autouse=True)
def safehouse_sandbox(monkeypatch, tmp_path_factory):
    """Launch lines are Safehouse's on every platform; the bwrap tests name their backend.

    Child Python processes (``wt``, cron and dashboard helpers) get the same default from
    a test-only ``sitecustomize``, since no production setting selects a sandbox. The same
    file keeps herdr-core's terminals, here and in those processes, from being matched
    against this machine's real processes.
    """
    monkeypatch.setattr(sandbox, "DEFAULT", "safehouse")
    # The suite may itself run inside an agent's sandbox, which is not the tests' own:
    # those about a confined run say so themselves.
    monkeypatch.setattr(sandbox, "confined", lambda: False)
    monkeypatch.setattr(hc_panes, "processes", lambda: [])
    site = tmp_path_factory.getbasetemp() / "sandbox-site"
    if not (site / "sitecustomize.py").exists():
        site.mkdir(exist_ok=True)
        (site / "sitecustomize.py").write_text(
            f"import sys\nsys.path.append({str(Path(sandbox.__file__).parent)!r})\n"
            "import sandbox\nsandbox.DEFAULT = 'safehouse'\n"
            "sandbox.confined = lambda: False\n"
            # The fake hc's terminals name made-up process ids; a real process that
            # happens to have one must never be taken for what runs in them.
            "import hc_panes\nhc_panes.processes = lambda: []\n"
            # Nor does a dashboard ask a real `agy` for its models.
            "import workspace_agents\nworkspace_agents._refresh_agy = lambda home: None\n"
        )
    paths = [str(site), *filter(None, [os.environ.get("PYTHONPATH")])]
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(paths))


@pytest.fixture
def fake_tools(tmp_path, monkeypatch):
    """Fake executables first on PATH plus the JSON state file recording their calls."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_fakes(bin_dir)
    state = tmp_path / "herdr.json"
    state.write_text(json.dumps({"workspaces": [], "agents": [], "calls": []}))
    monkeypatch.setenv("FAKE_HERDR", str(state))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return state


@pytest.fixture(autouse=True)
def fresh_viewer_caches(monkeypatch, tmp_path_factory):
    """Viewer caches are per process; each test starts with none, and with its own
    transcript store, opened on first use."""
    import workspace_viewer

    for name in ("_checkouts", "_details", "_reading", "_sessions"):
        monkeypatch.setattr(workspace_viewer, name, {})
    store = tmp_path_factory.mktemp("transcripts") / "transcripts.sqlite"
    monkeypatch.setattr(workspace_viewer, "_store_path", store)
    monkeypatch.setattr(workspace_viewer, "_store", None)
    # Probes run on this machine cache their bytecode here, never in the real home.
    monkeypatch.setenv("BABYSIT_PROBE_CACHE", str(tmp_path_factory.mktemp("probe-cache")))
    import agent_docker
    import agent_messages

    # Never query the host's Seatbelt policies for the fake agent PIDs.
    monkeypatch.setattr(agent_docker, "has_access", lambda pid: True)
    monkeypatch.setattr(agent_messages, "_recent", {})
    monkeypatch.setattr(agent_messages, "_exiting", set())


@pytest.fixture(autouse=True)
def no_placement_probe(request, monkeypatch):
    """Worker clones stay unknown unless a test opts in with ``placement_sync``.

    Every snapshot of ``MachineLoads`` would otherwise probe each registered worker in the
    background: over the real ssh when a test has no fakes on PATH, and racing the fakes'
    shared log when it does.
    """
    if request.node.get_closest_marker("placement_sync"):
        return
    import pr_workspaces

    def sync(self, machine):
        with self.lock:
            self.syncing.discard(machine.id)

    monkeypatch.setattr(pr_workspaces.MachineLoads, "sync", sync)
