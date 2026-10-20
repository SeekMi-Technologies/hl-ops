"""Bounded Stevin config rollout and Larry2 -> Acme Twilio ingress transition.

Runs on the manager. Plaintext credentials stay in memory; only SOPS ciphertext
leaves the manager. This never invokes an application's incoming-call endpoint.
"""
import base64
import copy
import hashlib
import importlib.util
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path

BUILDS = {"acme": "740dbd080cd4173b20ec49a953c7a50945399f1f",
          "larry2": "6d118bce859dac996e42ffd0feeba9256c433473"}
NUMBER = "+18583844047"
ACCOUNT = "AC538ef247b3cd370fe3bfeae7c50d6b45"
NUMBER_SID = "PNd93b69c63d433e70781af0bc1cd16cff"
OLD_URL = "https://larry2.hl.olatech.ai/api/phone/incoming"
NEW_URL = "https://acme.hl.olatech.ai/api/phone/incoming"
VOICE = {"HL_PHONE_ASSISTANT_NAME": "Stevin", "HL_REALTIME_VOICE": "cedar"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def load_control(directory):
    spec = importlib.util.spec_from_file_location("control", str(directory / "control.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def decrypt(control, path, age_key):
    raw = control.run(["sops", "--decrypt", "--input-type", "dotenv", "--output-type",
                       "dotenv", str(path)], env=dict(os.environ, SOPS_AGE_KEY=age_key))
    values = {}
    for line in raw.decode().splitlines():
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(sep and key not in values, "Invalid secret document")
        values[key] = value
    return values


def inspect(control, org):
    return json.loads(control.docker("service", "inspect", org + "_core"))[0]


def get_json(url):
    request = urllib.request.Request(url, headers={"User-Agent": "Codex-phone-rollout",
                                                 "Cache-Control": "no-cache"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)


def healthy(org):
    origin = "https://" + org + ".hl.olatech.ai"
    require(get_json(origin + "/version").get("build") == BUILDS[org], "Build changed: " + org)
    require(get_json(origin + "/readyz").get("status") == "ready", "Unhealthy: " + org)


def twilio(token, changes=None):
    url = "https://api.twilio.com/2010-04-01/Accounts/" + ACCOUNT
    url += "/IncomingPhoneNumbers/" + NUMBER_SID + ".json"
    auth = base64.b64encode((ACCOUNT + ":" + token).encode()).decode()
    headers = {"Authorization": "Basic " + auth, "User-Agent": "Codex-phone-rollout"}
    data = None
    if changes is not None:
        require(changes == {"VoiceUrl": NEW_URL, "VoiceMethod": "POST"}, "Unexpected Twilio write")
        data = urllib.parse.urlencode(changes).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers, data=data), timeout=20) as r:
        value = json.load(r)
    require(value.get("phone_number") == NUMBER and value.get("account_sid") == ACCOUNT,
            "Twilio number scope differs")
    return value


def db_counts(control, service, secrets):
    env = control.env_map(service["Spec"]["TaskTemplate"]["ContainerSpec"])
    args = ["run", "--rm", "--network", "hl-data", "--memory", "256m", "--cpus", "0.5",
            "-e", "PGPASSWORD", "--entrypoint", "python"]
    code = """import json,os,psycopg
with psycopg.connect(host=os.environ['DBHOST'],port=os.environ['DBPORT'],dbname=os.environ['DBNAME'],user=os.environ['DBUSER'],password=os.environ['PGPASSWORD'],options='-c default_transaction_read_only=on -c statement_timeout=10000') as c:
 out={'phone_bindings':c.execute(\"SELECT count(*) FROM user_identities WHERE provider='phone' AND kind='e164'\").fetchone()[0]}
 if c.execute(\"SELECT to_regclass('public.phone_live_calls')\").fetchone()[0]:
  out['active_phone_calls']=c.execute(\"SELECT count(*) FROM phone_live_calls WHERE state IN ('admitted','streaming') AND (started>now()-interval '1 day' OR (started IS NULL AND expires>now()))\").fetchone()[0]
print(json.dumps(out,sort_keys=True))
"""
    for key, source in (("DBHOST", "HL_PG_HOST"), ("DBPORT", "HL_PG_PORT"),
                        ("DBNAME", "HL_PG_DBNAME"), ("DBUSER", "HL_PG_USER")):
        require(env.get(source), "Database coordinates unavailable")
        args.extend(["-e", key + "=" + env[source]])
    args.extend([service["Spec"]["TaskTemplate"]["ContainerSpec"]["Image"], "-c", code])
    return json.loads(control.docker(*args, env=dict(os.environ, PGPASSWORD=secrets["pg_password"]), timeout=180))


def diagnose_acme_call(control, secrets):
    """Bounded read-only call metadata and error evidence; no call-control requests."""
    service = inspect(control, "acme")
    container = service["Spec"]["TaskTemplate"]["ContainerSpec"]
    env = control.env_map(container)
    require(env.get("HL_PG_DBNAME") == "hl_acme", "Wrong diagnostic database")
    code = '''import json,os,psycopg
from psycopg.rows import dict_row
with psycopg.connect(host=os.environ['DBHOST'],port=os.environ['DBPORT'],dbname=os.environ['DBNAME'],user=os.environ['DBUSER'],password=os.environ['PGPASSWORD'],options='-c default_transaction_read_only=on -c statement_timeout=10000',row_factory=dict_row) as c:
 out={}
 out['bindings']=c.execute("SELECT right(i.external_id,4) phone_last4,p.status,p.role,(p.password_hash IS NOT NULL) login_enabled FROM user_identities i JOIN person p ON p.id=i.person_id WHERE i.provider='phone' AND i.kind='e164' LIMIT 10").fetchall()
 out['calls']=c.execute("SELECT call_sid,state,stream_sid,end_reason,created,started,ended,right(phone,4) phone_last4,channel FROM phone_live_calls WHERE created>now()-interval '2 hours' ORDER BY created DESC LIMIT 10").fetchall()
 out['challenges']=c.execute("SELECT purpose,state,attempts,created,call_sid,right(phone,4) phone_last4 FROM phone_challenges WHERE created>now()-interval '2 hours' ORDER BY created DESC LIMIT 12").fetchall()
 out['events']=c.execute("SELECT scope_id,kind,created,jsonb_strip_nulls(jsonb_build_object('reason',payload->'reason','end_reason',payload->'end_reason','error_type',payload->'error_type','model',payload#>'{session,model}','voice',payload#>'{session,audio,output,voice}','session_id',payload->'session_id','transport',payload->'transport','finalization',payload->'finalization','usage_seconds',payload->'usage_seconds')) evidence FROM interaction_events WHERE scope_id IN (SELECT 'live:'||call_sid FROM phone_live_calls WHERE created>now()-interval '2 hours' ORDER BY created DESC LIMIT 10) ORDER BY id DESC LIMIT 80").fetchall()
 out['sip_webhook_seen']=c.execute("SELECT source_id,message_id,received FROM webhook_seen WHERE source_id='live_sip' AND received>now()-interval '2 hours' ORDER BY received DESC LIMIT 10").fetchall()
print(json.dumps(out,default=str,sort_keys=True))
'''
    args = ["run", "--rm", "--network", "hl-data", "--memory", "256m", "--cpus", "0.5",
            "-e", "PGPASSWORD", "--entrypoint", "python"]
    for key, source in (("DBHOST", "HL_PG_HOST"), ("DBPORT", "HL_PG_PORT"),
                        ("DBNAME", "HL_PG_DBNAME"), ("DBUSER", "HL_PG_USER")):
        args.extend(["-e", key + "=" + env[source]])
    args.extend([container["Image"], "-c", code])
    result = json.loads(control.docker(*args, env=dict(os.environ, PGPASSWORD=secrets["pg_password"]), timeout=180))
    def clean(value):
        text = str(value or "")
        for secret in secrets.values():
            if len(secret) >= 8:
                text = text.replace(secret, "[secret]")
        text = re.sub(r"(?i)(X-HL-Admission(?:=|%3D))[A-Za-z0-9_%+-]+", r"\1[capability]", text)
        text = re.sub(r'(?i)(name="token"\s+value=")[^"]+', r'\1[capability]', text)
        text = re.sub(r"\+\d{8,15}\b", lambda m: "***" + m.group()[-4:], text)
        text = re.sub(r"\b(?:sk|rk|pk)[-_][A-Za-z0-9_-]{8,}|whsec_[A-Za-z0-9_=-]+", "[secret]", text)
        return text[:1600]
    token = secrets["twilio_auth_token"]
    auth = base64.b64encode((ACCOUNT + ":" + token).encode()).decode()
    def read_twilio(path):
        require(path.startswith("/2010-04-01/Accounts/" + ACCOUNT + "/Calls"), "Unexpected diagnostic API")
        request = urllib.request.Request("https://api.twilio.com" + path,
                    headers={"Authorization": "Basic " + auth, "User-Agent": "Codex-readonly-call-diagnostic"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            return {"diagnostic_http_status": exc.code}
    base = "/2010-04-01/Accounts/" + ACCOUNT + "/Calls"
    parents = read_twilio(base + ".json?" + urllib.parse.urlencode({"To": NUMBER, "PageSize": 2}))
    calls = []
    for parent in parents.get("calls", [])[:2]:
        calls.append(parent)
        sid = parent.get("sid", "")
        require(re.fullmatch(r"CA[0-9a-fA-F]{32}", sid), "Invalid call id")
        children = read_twilio(base + ".json?" + urllib.parse.urlencode({"ParentCallSid": sid, "PageSize": 5}))
        calls.extend(children.get("calls", [])[:5])
    result['twilio_calls'] = []
    for call in calls:
        sid = call['sid']
        item = {k: clean(call.get(k)) for k in ('sid','parent_call_sid','status','duration','start_time','end_time','direction','error_code','answered_by')}
        item['from_last4'] = str(call.get('from',''))[-4:]
        item['to'] = clean(str(call.get('to','')).split('?')[0])
        for resource in ('notifications','events'):
            path = call.get('subresource_uris',{}).get(resource)
            if not path:
                continue
            response = read_twilio(path + '?PageSize=10')
            if resource == 'notifications':
                item[resource] = [{k:clean(x.get(k)) for k in ('date_created','error_code','message_text','log','more_info')} for x in response.get('notifications',[])[:10]]
            else:
                item[resource] = [{'request_url':str(x.get('request',{}).get('url','')).split('?')[0],
                                  'response_code':x.get('response',{}).get('response_code'),
                                  'response_body':clean(x.get('response',{}).get('response_body'))}
                                 for x in response.get('events',[])[:10]]
        result['twilio_calls'].append(item)
    def authenticated_get(url):
        require(url.startswith(('https://insights.twilio.com/v1/Voice/','https://monitor.twilio.com/v1/Alerts?')), 'Unexpected diagnostic host')
        request=urllib.request.Request(url, headers={'Authorization':'Basic '+auth,'User-Agent':'Codex-readonly-call-diagnostic'})
        try:
            with urllib.request.urlopen(request,timeout=20) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            return {'diagnostic_http_status':exc.code}
    wanted={'last_sip_response_num','last_sip_response','disconnected_by','call_state','call_type','processing_state','error_code','errors','diagnostic_http_status'}
    def summarize(value, path=''):
        out={}
        if isinstance(value,dict):
            for k,v in value.items():
                if k in wanted:
                    out[path+k]=clean(v)
                elif isinstance(v,(dict,list)):
                    out.update(summarize(v,path+k+'.'))
        elif isinstance(value,list):
            for n,v in enumerate(value[:10]):
                out.update(summarize(v,path+str(n)+'.'))
        return out
    result['sip_summaries']={c['sid']:summarize(authenticated_get('https://insights.twilio.com/v1/Voice/'+c['sid']+'/Summary?ProcessingState=partial')) for c in calls}
    alerts=authenticated_get('https://monitor.twilio.com/v1/Alerts?'+urllib.parse.urlencode({'StartDate':'2026-10-20T02:18:00Z','PageSize':30}))
    result['twilio_alerts']=[{k:clean(a.get(k)) for k in ('date_created','resource_sid','error_code','alert_text','more_info')} for a in alerts.get('alerts',[])[:30]]
    if 'diagnostic_http_status' in alerts:
        result['twilio_alerts_http_status']=alerts['diagnostic_http_status']
    logs = control.run(['bash','-c','docker service logs --since 2h --tail 500 --timestamps acme_core 2>&1'],timeout=30).decode(errors='replace')
    result['log_line_count']=len(logs.splitlines())
    result['error_logs'] = [clean(line) for line in logs.splitlines() if any(mark in line for mark in ('Phone SIP','Live session connect failed','Web live bridge failed','/webhook/live_sip','/api/phone/incoming','/api/phone/verify'))][-100:]
    print(json.dumps(result,sort_keys=True),flush=True)


def diagnose_provider_config(control, directory, age_key, source, target):
    shared = decrypt(control, directory / 'shared.enc', age_key)
    result = {'provider_endpoints': {}, 'signing_mounts': {}, 'ingress': {}}
    for label, values in (('shared', shared), ('larry2', source)):
        key = values.get('realtime_api_key', '')
        require(key, 'Missing provider credential')
        request = urllib.request.Request('https://api.openai.com/v1/webhook_endpoints?limit=20',
                         headers={'Authorization':'Bearer '+key,'User-Agent':'Codex-readonly-call-diagnostic'})
        try:
            with urllib.request.urlopen(request,timeout=20) as response:
                body = json.load(response)
                result['provider_endpoints'][label] = [{k:e.get(k) for k in ('id','name','url','event_types','created_at','updated_at')} for e in body.get('data',[])]
                for endpoint in body.get('data',[]):
                    if endpoint.get('url') != 'https://acme.hl.olatech.ai/webhook/live_sip':
                        continue
                    tail=re.search(r'([A-Za-z0-9+/=_-]{4,})$',endpoint.get('signing_secret_hint',''))
                    result.setdefault('signing_hint_matches',{})[label]=(target['phone_sip_webhook_secret'].endswith(tail.group()) if tail else None)
        except urllib.error.HTTPError as exc:
            error = json.load(exc).get('error',{})
            result['provider_endpoints'][label] = {'http_status':exc.code,'code':error.get('code'),'type':error.get('type')}
    for org, values in (('acme',target),('larry2',source)):
        container=inspect(control,org)['Spec']['TaskTemplate']['ContainerSpec']
        mounts=[m for m in container.get('Secrets',[]) if m.get('File',{}).get('Name')=='phone_sip_webhook_secret']
        require(len(mounts)==1,'Signing mount unavailable')
        metadata=json.loads(control.docker('secret','inspect',mounts[0]['SecretID']))[0]
        labels=metadata['Spec'].get('Labels') or {}
        digest=hashlib.sha256(values['phone_sip_webhook_secret'].encode()).hexdigest()
        result['signing_mounts'][org]={'name':metadata['Spec']['Name'],'created_at':metadata.get('CreatedAt'),
                  'legacy_digest_label_matches_config':labels.get('hl.larry2.sip.sha256')==digest if 'hl.larry2.sip.sha256' in labels else None}
        result['signing_mounts'][org]['repair_digest_matches_config']=labels.get('hl.signing.sha256')==digest if 'hl.signing.sha256' in labels else None
        signing=values['phone_sip_webhook_secret']
        parsed=control.run(['bash','-c',"IFS='=' read -r key val; printf '%s' \"$val\""],data=('key='+signing+'\n').encode()).decode()
        result['signing_mounts'][org]['configured_has_single_trailing_equals']=signing.endswith('=') and not signing.endswith('==')
        result['signing_mounts'][org]['standard_parser_preserves_configured_value']=parsed==signing
        result['signing_mounts'][org]['standard_parser_removed_bytes']=len(signing)-len(parsed)
        entries=[m for m in container.get('Configs',[]) if m.get('File',{}).get('Name')=='/usr/local/bin/hl-entry.sh']
        require(len(entries)==1,'Entrypoint config unavailable')
        entry=json.loads(control.docker('config','inspect',entries[0]['ConfigID']))[0]
        shim=base64.b64decode(entry['Spec']['Data'])
        result['signing_mounts'][org]['entrypoint_config']=entry['Spec']['Name']
        result['signing_mounts'][org]['entrypoint_exports_sip_secret']=b'phone_sip_webhook_secret:HL_PHONE_SIP_WEBHOOK_SECRET' in shim
        if org=='acme':
            current=inspect(control,'acme')
            result['acme_update_status']=current.get('UpdateStatus',{})
            result['acme_ready']=get_json('https://acme.hl.olatech.ai/readyz')
            tasks=control.service_tasks(current)
            tasks=sorted(tasks,key=lambda t:t.get('UpdatedAt',''),reverse=True)[:10]
            result['acme_tasks']=[{'id':t.get('ID'),'node':t.get('NodeID'),
                'desired':t.get('DesiredState'),'state':t.get('Status',{}).get('State'),
                'error':str(t.get('Status',{}).get('Err','')).split('?')[0][:1200],
                'exit_code':t.get('Status',{}).get('ContainerStatus',{}).get('ExitCode'),
                'updated_at':t.get('UpdatedAt')} for t in tasks]
            node_ids=sorted({t['NodeID'] for t in tasks if t.get('NodeID')})
            nodes=json.loads(control.docker('node','inspect',*node_ids)) if node_ids else []
            result['acme_nodes']=[{'id':n['ID'],'hostname':n['Description']['Hostname'],
                'memory_bytes':n['Description'].get('Resources',{}).get('MemoryBytes'),
                'state':n.get('Status',{}).get('State'),'availability':n['Spec'].get('Availability'),
                'landlock':n['Spec'].get('Labels',{}).get('landlock')} for n in nodes]
            previous=current.get('PreviousSpec')
            if previous:
                expected=replace_acme_signing_mount(previous,mounts[0]['SecretID'],mounts[0]['SecretName'])
                def differences(a,b,path=''):
                    if isinstance(a,dict) and isinstance(b,dict):
                        return [p for k in sorted(set(a)|set(b)) for p in differences(a.get(k),b.get(k),path+'.'+k)]
                    if isinstance(a,list) and isinstance(b,list) and len(a)==len(b):
                        return [p for i,(x,y) in enumerate(zip(a,b)) for p in differences(x,y,path+'.'+str(i))]
                    return [] if a==b else [path]
                result['acme_normalization_difference_paths']=differences(expected,current['Spec'])
    names=control.docker('service','ls','--format','{{.Name}}').decode().splitlines()
    for name in names:
        if 'traefik' not in name.lower():
            continue
        service=json.loads(control.docker('service','inspect',name))[0]
        args=service['Spec']['TaskTemplate']['ContainerSpec'].get('Args',[])
        settings=[a for a in args if a.startswith(('--accesslog','--log.'))]
        logs=control.run(['bash','-c','docker service logs --since 2026-10-20T02:18:00Z --tail 1000 --timestamps '+name+' 2>&1'],timeout=30).decode(errors='replace')
        lines=[]
        for line in logs.splitlines():
            if 'acme.hl.olatech.ai' not in line and '/webhook/live_sip' not in line:
                continue
            text=re.sub(r'(?i)(x-hl-admission=)[A-Za-z0-9_%+-]+',r'\1[capability]',line)
            lines.append(text[:1600])
        result['ingress'][name]={'logging_args':settings,'line_count':len(logs.splitlines()),'acme_lines':lines[-50:]}
    print(json.dumps(result,sort_keys=True),flush=True)


def probe_acme_webhook(control, directory, age_key):
    """Exactly one user-approved batch sample; no retries or call creation."""
    shared=decrypt(control,directory/'shared.enc',age_key)
    key=shared.get('realtime_api_key','')
    require(key,'Provider credential unavailable')
    endpoint='https://api.openai.com/v1/webhook_endpoints/whe_6ad00602fe7c8190b8519ae196f1394b'
    headers={'Authorization':'Bearer '+key,'User-Agent':'Codex-approved-single-webhook-test'}
    with urllib.request.urlopen(urllib.request.Request(endpoint,headers=headers),timeout=20) as response:
        current=json.load(response)
    require(current.get('url')=='https://acme.hl.olatech.ai/webhook/live_sip','Callback target changed')
    require(current.get('event_types')==['live.transport.incoming'],'Callback subscription changed')
    request=urllib.request.Request(endpoint+'/test',data=b'{"event_type":"batch.completed"}',
                    headers=dict(headers,**{'Content-Type':'application/json'}))
    try:
        with urllib.request.urlopen(request,timeout=30) as response:
            body=json.load(response)
            out={k:body.get(k) for k in ('status_code','success','event_type','webhook_endpoint_id')}
    except urllib.error.HTTPError as exc:
        error=json.load(exc).get('error',{})
        out={'api_http_status':exc.code,'error_code':error.get('code'),'error_type':error.get('type')}
    print(json.dumps({'single_approved_probe':out},sort_keys=True),flush=True)


def patch_voice(spec):
    require(spec["Name"] == "larry2_core", "Wrong voice service")
    target = copy.deepcopy(spec)
    container = target["TaskTemplate"]["ContainerSpec"]
    original = container.get("Env", [])
    keys = [item.partition("=")[0] for item in original]
    require(len(keys) == len(set(keys)), "Duplicate environment")
    require(target.get("UpdateConfig", {}).get("Order") == "stop-first", "Stop-first required")
    env = dict(item.split("=", 1) for item in original)
    require(env.get("HL_PHONE_SIP_ENABLED") == "true", "Larry2 SIP disabled")
    if all(env.get(key) == value for key, value in VOICE.items()):
        return target
    container["Env"] = [item for item in original if item.partition("=")[0] not in VOICE]
    container["Env"].extend(key + "=" + value for key, value in sorted(VOICE.items()))
    return target


def replace_acme_signing_mount(spec, secret_id, secret_name):
    require(spec['Name']=='acme_core','Wrong signing repair service')
    require(secret_name.startswith('acme_phone_sip_webhook_secret'),'Wrong signing repair secret')
    candidate=copy.deepcopy(spec)
    slots=[s for s in candidate['TaskTemplate']['ContainerSpec'].get('Secrets',[])
           if s.get('File',{}).get('Name')=='phone_sip_webhook_secret']
    require(len(slots)==1,'Ambiguous signing repair mount')
    slots[0].update(SecretID=secret_id,SecretName=secret_name)
    return candidate


def acme_tasks_ready(control, service):
    require(service['Spec']['Name']=='acme_core','Wrong repair task scope')
    replicas=service['Spec'].get('Mode',{}).get('Replicated',{}).get('Replicas')
    tasks=[t for t in control.service_tasks(service) if t.get('DesiredState')=='running']
    expected=control.runtime_container(service['Spec']['TaskTemplate']['ContainerSpec'])
    return isinstance(replicas,int) and replicas>0 and len(tasks)==replicas and all(
        t.get('ServiceID')==service['ID'] and t.get('Status',{}).get('State')=='running'
        and control.runtime_container(t.get('Spec',{}).get('ContainerSpec',{}))==expected for t in tasks)


def pin_acme_for_repair(spec, hostname):
    require(spec['Name']=='acme_core','Wrong placement repair service')
    require(re.fullmatch(r'[A-Za-z0-9._-]+',hostname),'Invalid repair hostname')
    candidate=copy.deepcopy(spec)
    placement=candidate['TaskTemplate'].setdefault('Placement',{})
    constraints=list(placement.get('Constraints',[]))
    pins=[c for c in constraints if c.startswith('node.hostname==')]
    require(not pins or pins==['node.hostname=='+hostname],'Existing Acme pin differs')
    if not pins:
        constraints.insert(1 if constraints and constraints[0].startswith('node.role') else 0,'node.hostname=='+hostname)
    placement['Constraints']=constraints
    candidate['UpdateConfig']['Order']='stop-first'
    candidate['RollbackConfig']['Order']='stop-first'
    return candidate


def repair_acme_signing_secret(control, target):
    """Preserve the provider key bytes; change only Acme's signing-secret mount."""
    before=inspect(control,'acme')
    require(acme_tasks_ready(control,before),'Acme not converged')
    healthy('acme')
    require(inspect(control,'larry1')['Version']['Index']==54748,'Protected Larry1 changed')
    require(db_counts(control,before,target).get('active_phone_calls',0)==0,'Acme has an active call')
    signing=target['phone_sip_webhook_secret'].encode()
    require(signing.startswith(b'whsec_'),'Invalid signing format')
    base64.b64decode(signing[len(b'whsec_'):],validate=True)
    digest=hashlib.sha256(signing).hexdigest()
    canonical='acme_phone_sip_webhook_secret'
    slots=[s for s in before['Spec']['TaskTemplate']['ContainerSpec']['Secrets']
           if s.get('File',{}).get('Name')=='phone_sip_webhook_secret']
    require(len(slots)==1 and slots[0]['SecretName']==canonical,'Unexpected Acme signing source')
    old_id=slots[0]['SecretID']
    temporary=canonical+'_repair_'+digest[:12]
    running=[t for t in control.service_tasks(before) if t.get('DesiredState')=='running' and t.get('Status',{}).get('State')=='running']
    require(len(running)==1,'Ambiguous current Acme node')
    node=json.loads(control.docker('node','inspect',running[0]['NodeID']))[0]
    require(node.get('Status',{}).get('State')=='ready' and node['Spec'].get('Availability')=='active','Current Acme node unavailable')
    require(node['Spec'].get('Labels',{}).get('landlock')=='true','Current Acme node lacks Landlock')
    hostname=node['Description']['Hostname']
    def create(name):
        return control.docker('secret','create','--label','hl.org=acme','--label',
                  'hl.signing.sha256='+digest,name,'-',data=signing).decode().strip()
    def wait(spec):
        deadline=time.monotonic()+330
        while time.monotonic()<deadline:
            current=inspect(control,'acme')
            require(current['Spec']==spec,'Acme changed outside repair')
            state=current.get('UpdateStatus',{}).get('State','')
            require(state not in ('paused','rollback_started','rollback_paused','rollback_completed'),'Acme repair rollout failed')
            if state in ('','completed') and acme_tasks_ready(control,current):
                healthy('acme')
                return current
            time.sleep(3)
        raise RuntimeError('Acme repair convergence timeout')
    if control.docker('secret','ls','--filter','name='+temporary,'--format','{{.Name}}').decode().strip():
        metadata=json.loads(control.docker('secret','inspect',temporary))[0]
        require(metadata['Spec'].get('Labels',{}).get('hl.signing.sha256')==digest,'Existing repair secret differs')
        temporary_id=metadata['ID']
    else:
        temporary_id=create(temporary)
    placement_spec=pin_acme_for_repair(before['Spec'],hostname)
    candidate=replace_acme_signing_mount(placement_spec,temporary_id,temporary)
    print('PHASE: Acme signing secret temporary source; all other spec fields retained',flush=True)
    try:
        require(inspect(control,'acme')==before,'Acme changed before repair')
        control.update(before,candidate)
        current=wait(candidate)
    except Exception:
        current=inspect(control,'acme')
        if current['Spec']==candidate:
            control.update(current,before['Spec'])
            wait(before['Spec'])
        raise
    # Acme is healthy with the full key and the old canonical object is unused.
    # Keep the temporary correct source available until the canonical roll succeeds.
    metadata=json.loads(control.docker('secret','inspect',canonical))[0]
    require(metadata['ID']==old_id,'Canonical signing object changed externally')
    control.docker('secret','rm',old_id)
    corrected_id=create(canonical)
    final_spec=replace_acme_signing_mount(current['Spec'],corrected_id,canonical)
    print('PHASE: canonical Acme signing source recreated with exact configured bytes',flush=True)
    try:
        require(inspect(control,'acme')==current,'Acme changed before canonical repair')
        control.update(current,final_spec)
        final=wait(final_spec)
    except Exception:
        current=inspect(control,'acme')
        if current['Spec']==final_spec:
            control.update(current,candidate)
            wait(candidate)
        raise RuntimeError('Canonical repair incomplete; correct temporary source retained')
    control.docker('secret','rm',temporary_id)
    require(inspect(control,'larry1')['Version']['Index']==54748,'Protected Larry1 changed')
    require(replace_acme_signing_mount(final['Spec'],old_id,canonical)==placement_spec,'Unexpected Acme spec change')
    print(json.dumps({'acme_signing_repair':'complete','acme_version':final['Version']['Index'],
        'image':final['Spec']['TaskTemplate']['ContainerSpec']['Image'],'canonical_source':canonical,
        'protected_larry1_version':54748,'acme_node_hostname':hostname,
        'only_changed_fields':['SIP signing secret source id','Acme node pin','Acme stop-first order'],
        'provider_key_not_rotated':True,'additional_callback_tests':0},sort_keys=True),flush=True)


def prepare_secret(control, directory, age_key, source, target, include_sip=False):
    require(source.get("twilio_auth_token"), "Larry2 Twilio credential missing")
    require(not target.get("twilio_auth_token") or target["twilio_auth_token"] == source["twilio_auth_token"],
            "Acme has a different Twilio credential")
    for key in ("jwt_secret", "pg_password"):
        require(source.get(key) and target.get(key) and source[key] != target[key], "Org isolation differs")
    updated = dict(target, twilio_auth_token=source["twilio_auth_token"])
    if include_sip:
        signing = source.get("phone_sip_webhook_secret", "")
        require(signing.startswith("whsec_"), "Existing SIP signing credential missing")
        require(not target.get("phone_sip_webhook_secret") or target["phone_sip_webhook_secret"] == signing,
                "Acme has a different SIP signing credential")
        updated["phone_sip_webhook_secret"] = signing
    plain = "".join(key + "=" + value + "\n" for key, value in updated.items()).encode()
    cipher = control.run(["sops", "--encrypt", "--filename-override", "orgs/acme/secrets.plain.env",
                          "--config", str(directory / ".sops.yaml"), "--input-type", "dotenv",
                          "--output-type", "dotenv", "/dev/stdin"], data=plain,
                         env=dict(os.environ, SOPS_AGE_KEY=age_key))
    path = directory / "acme.next.enc"
    path.write_bytes(cipher)
    path.chmod(0o600)
    require(decrypt(control, path, age_key) == updated, "Encrypted credential verification failed")
    sys.stdout.buffer.write(cipher)


def main(payload_path):
    os.environ["DOCKER_HOST"] = "unix:///var/run/docker.sock"
    for key in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        os.environ.pop(key, None)
    directory = Path(payload_path).parent
    payload = json.loads(Path(payload_path).read_text())
    require(set(payload) == {"mode", "sops_age_key"}, "Invalid payload")
    mode, age_key = payload["mode"], payload["sops_age_key"]
    require(mode in ("preflight", "prepare-acme-secret", "prepare-acme-sip-secret",
                     "provider-project-check", "deploy-larry2", "switch-twilio", "diagnose-acme-call", "diagnose-provider-config", "probe-acme-webhook", "repair-acme-signing-secret"), "Invalid mode")
    control = load_control(directory)
    source = decrypt(control, directory / "larry2.enc", age_key)
    target = decrypt(control, directory / "acme.enc", age_key)
    if mode == 'repair-acme-signing-secret':
        repair_acme_signing_secret(control,target)
        return
    if mode == 'probe-acme-webhook':
        probe_acme_webhook(control,directory,age_key)
        return
    if mode == 'diagnose-provider-config':
        diagnose_provider_config(control,directory,age_key,source,target)
        return
    if mode == "diagnose-acme-call":
        diagnose_acme_call(control, target)
        return
    if mode in ("prepare-acme-secret", "prepare-acme-sip-secret"):
        prepare_secret(control, directory, age_key, source, target, mode == "prepare-acme-sip-secret")
        return
    if mode == "provider-project-check":
        shared = decrypt(control, directory / "shared.enc", age_key)
        key = shared.get("realtime_api_key", "")
        require(key, "Shared Live provider credential missing")
        request = urllib.request.Request("https://api.openai.com/v1/models",
                                         headers={"Authorization": "Bearer " + key})
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.load(response)
            summary = {"same_key_as_verified_larry2": key == source.get("realtime_api_key"),
                       "project": response.headers.get("openai-project"),
                       "organization": response.headers.get("openai-organization"),
                       "voice_models": sorted(x["id"] for x in data.get("data", [])
                                              if x.get("id") in ("gpt-live-1", "gpt-realtime-2.1"))}
        print(json.dumps(summary, sort_keys=True))
        return
    services = {org: inspect(control, org) for org in BUILDS}
    for org in BUILDS:
        healthy(org)
    safe_keys = set(VOICE) | {"HL_PHONE_VERIFICATION_ENABLED", "HL_PHONE_LIVE_ENABLED", "HL_PHONE_SIP_ENABLED",
                            "HL_PHONE_PUBLIC_ORIGIN", "HL_PHONE_NUMBER", "HL_REALTIME_MODEL", "HL_LIVE_MODEL",
                            "HL_PHONE_SIP_URI", "HL_WEB_LIVE_ENABLED"}
    summaries = {}
    for org, service in services.items():
        print("PHASE: read-only database counts for " + org, flush=True)
        container = service["Spec"]["TaskTemplate"]["ContainerSpec"]
        env = control.env_map(container)
        summaries[org] = {"image": container["Image"], "version": service["Version"]["Index"],
                          "settings": {key: env[key] for key in sorted(safe_keys) if key in env},
                          "secret_targets": sorted(s.get("File", {}).get("Name", "") for s in container.get("Secrets", [])),
                          "counts": db_counts(control, service, source if org == "larry2" else target)}
        if org=='acme':
            slot=next(s for s in container.get('Secrets',[]) if s.get('File',{}).get('Name')=='phone_sip_webhook_secret')
            metadata=json.loads(control.docker('secret','inspect',slot['SecretID']))[0]
            summaries[org]['signing_source']={'name':metadata['Spec']['Name'],
                'correct_bytes_digest_matches':metadata['Spec'].get('Labels',{}).get('hl.signing.sha256')==hashlib.sha256(target['phone_sip_webhook_secret'].encode()).hexdigest()}
            summaries[org]['placement']=service['Spec']['TaskTemplate'].get('Placement',{})
            summaries[org]['update_order']=service['Spec'].get('UpdateConfig',{}).get('Order')
    route = twilio(source["twilio_auth_token"])
    protected = inspect(control, "larry1")
    protected_container = protected["Spec"]["TaskTemplate"]["ContainerSpec"]
    protected_values = control.env_map(protected_container)
    protected_summary = {"image": protected_container["Image"], "version": protected["Version"]["Index"],
                         "settings": {key: protected_values[key] for key in sorted(safe_keys) if key in protected_values}}
    print(json.dumps({"services": summaries, "protected_larry1": protected_summary,
                      "twilio": {"number": NUMBER, "voice_url": route.get("voice_url"),
                                                        "voice_method": route.get("voice_method")}}, sort_keys=True), flush=True)
    if mode == "preflight":
        return
    if mode == "deploy-larry2":
        before = services["larry2"]
        require(summaries["larry2"]["counts"].get("active_phone_calls", 0) == 0, "Larry2 has an active call")
        require(control.tasks_ready(before), "Larry2 tasks not converged")
        candidate = patch_voice(before["Spec"])
        others = control.other_versions()
        if candidate == before["Spec"]:
            print("PASS: Larry2 already has Stevin/cedar")
            return
        require(control.inspect_service() == before, "Larry2 changed before update")
        try:
            control.update(before, candidate)
            require(control.wait_ready(candidate, BUILDS["larry2"], others, before["Version"]["Index"]),
                    "Larry2 config convergence failed")
            manifest = get_json("https://larry2.hl.olatech.ai/live/manifest.webmanifest")
            require(manifest.get("name") == "Stevin", "Larry2 name readback differs")
        except Exception:
            control.recover(before, candidate, BUILDS["larry2"], others)
            raise
        print("PASS: Larry2 Stevin/cedar deployed; exact image, SIP, mounts and other services preserved")
        return
    acme = summaries["acme"]
    for key, value in dict(VOICE, HL_PHONE_VERIFICATION_ENABLED="true", HL_PHONE_LIVE_ENABLED="true",
                           HL_PHONE_PUBLIC_ORIGIN="https://acme.hl.olatech.ai", HL_PHONE_NUMBER=NUMBER,
                           HL_PHONE_SIP_ENABLED="true", HL_LIVE_MODEL="gpt-live-1").items():
        require(acme["settings"].get(key) == value, "Acme phone setting missing: " + key)
    require("phone_sip_webhook_secret" in acme["secret_targets"] and
            target.get("phone_sip_webhook_secret") == source.get("phone_sip_webhook_secret"),
            "Acme SIP callback credential not wired")
    require(protected["Version"]["Index"] == 54748, "Protected Larry1 service version changed")
    require("twilio_auth_token" in acme["secret_targets"] and target.get("twilio_auth_token") == source["twilio_auth_token"],
            "Acme Twilio credential not wired")
    require(route.get("voice_url") in (OLD_URL, NEW_URL), "Twilio route changed externally")
    require(route.get("voice_method") == "POST", "Unexpected Twilio method")
    # Re-read immediately before the authorized configuration write. Only these two
    # routing fields are submitted; SMS, fallback, number ownership and callers stay intact.
    require(twilio(source["twilio_auth_token"]) == route, "Twilio number changed before update")
    if route["voice_url"] != NEW_URL:
        twilio(source["twilio_auth_token"], {"VoiceUrl": NEW_URL, "VoiceMethod": "POST"})
    after = twilio(source["twilio_auth_token"])
    require(after.get("voice_url") == NEW_URL and after.get("voice_method") == "POST", "Twilio readback differs")
    excluded = {"voice_url", "voice_method", "date_updated"}
    require({k: v for k, v in after.items() if k not in excluded} ==
            {k: v for k, v in route.items() if k not in excluded}, "Unexpected Twilio configuration change")
    require(all(inspect(control, org) == services[org] for org in BUILDS), "Service changed during routing switch")
    print("PASS: +18583844047 VoiceUrl=" + NEW_URL + "; VoiceMethod=POST; other number fields unchanged")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except Exception as exc:
        # Never print subprocess output, request headers, payloads or secret values.
        print("FAILED: " + (str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__), file=sys.stderr)
        sys.exit(1)
