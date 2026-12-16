"""Reconcile a dedicated ACA-backed Azure Pipelines agent pool.
All credentials are read in the activity, never supplied to Durable history.
The pool and sandbox group must be dedicated to this controller.
"""
import concurrent.futures
import json
import os
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager

import requests
from azure.identity import DefaultAzureCredential
from azure.storage.blob import ContainerClient
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError, HttpResponseError
from azure.containerapps.sandbox import (SandboxGroupClient, endpoint_for_region,
    AutoSuspendPolicy, AutoDeletePolicy, LifecyclePolicy, EgressPolicy,
    EgressRule, EgressRuleMatch, EgressRuleAction)
from ado_auth import ado_auth_headers
from policy import is_pending, busy, completed, count_to_create, cleanup_reason


def env(name):
    value = os.environ.get(name, '')
    if not value or value.startswith('@Microsoft.KeyVault('):
        raise ValueError(f'Missing configuration: {name}')
    return value


def event(kind, **fields):
    print(json.dumps({'event': kind, **fields}), flush=True)


def allowlist_egress_policy(hosts_csv):
    """Deny-by-default HTTP egress allowing only the listed host patterns.

    SDK 1.0.0b2 rejects writes of the legacy host_rules field (ValueError); each host must be an
    ordered EgressRule. Rule names must not use the SDK-reserved 'aca-host-rule-' prefix.
    """
    hosts = list(dict.fromkeys(h.strip() for h in hosts_csv.split(',') if h.strip()))
    if not hosts:
        raise ValueError('EGRESS_HOSTS is empty')
    return EgressPolicy(default_action='Deny', traffic_inspection='Full', rules=[
        EgressRule(name=f'allow-{i}', match=EgressRuleMatch(host=h), action=EgressRuleAction(type='Allow'))
        for i, h in enumerate(hosts, 1)])


@contextmanager
def controller_lock():
    # Lease is acquired per reconciliation, renewed while activities are in flight.
    container = ContainerClient.from_connection_string(env('AzureWebJobsStorage'), 'aca-ado-controller')
    try:
        container.create_container()
    except ResourceExistsError:
        pass
    blob = container.get_blob_client('pool.lock')
    try:
        blob.upload_blob(b'lock', overwrite=False)
    except ResourceExistsError:
        pass
    try:
        lease = blob.acquire_lease(lease_duration=60)
    except HttpResponseError as ex:
        if ex.status_code == 409:
            yield None
            return
        raise
    stop, lost = threading.Event(), threading.Event()
    def renew():
        while not stop.wait(20):
            try: lease.renew()
            except Exception:
                lost.set(); return
    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    def guard():
        if lost.is_set():
            raise RuntimeError('Controller lease lost')
    try:
        yield guard
    finally:
        stop.set(); thread.join(timeout=5)
        try: lease.release()
        except Exception: pass


class Controller:
    def __init__(self, guard):
        self.guard = guard
        self.org = env('ADO_ORG_URL').rstrip('/')
        if not re.fullmatch(r'https://dev\.azure\.com/[A-Za-z0-9_.-]+', self.org):
            raise ValueError('Invalid organization URL')
        self.pool = env('ADO_POOL_NAME')
        self.poolid = int(env('ADO_POOL_ID'))
        self.prefix = env('CONTROLLER_PREFIX')
        if not re.fullmatch(r'[a-z0-9-]{3,30}', self.prefix):
            raise ValueError('Invalid controller prefix')
        self.placeholder = self.prefix + '-placeholder'
        self.max = int(os.environ.get('MAX_SANDBOXES','3'))
        self.idle = int(os.environ.get('IDLE_SECONDS','300'))
        self.hard = int(os.environ.get('MAX_LIFETIME_SECONDS','4500'))
        self.cred = DefaultAzureCredential()
        self.sbg = SandboxGroupClient(endpoint_for_region(env('SANDBOX_REGION')), self.cred,
            subscription_id=env('AZURE_SUBSCRIPTION_ID'), resource_group=env('SANDBOX_RESOURCE_GROUP'),
            sandbox_group=env('SANDBOX_GROUP'))
        self.api = f'{self.org}/_apis/distributedtask/pools/{self.poolid}'

    def ado(self, method, route, **kw):
        self.guard()
        headers = ado_auth_headers(os.environ.get('ADO_AUTH_MODE', 'pat'), self.cred, env)
        response = requests.request(method, self.api + route,
            headers=headers,
            timeout=(10,30), **kw)
        if response.status_code == 404 and method == 'DELETE': return None
        response.raise_for_status()
        return response.json() if response.content else None

    def agents(self):
        data = self.ado('GET','/agents?includeAssignedRequest=true&includeLastCompletedRequest=true&api-version=7.1')
        return {a['name']: a for a in data['value']}

    def jobs(self):
        data = self.ado('GET','/jobrequests?completedRequestCount=0&api-version=7.1')
        return data['value']

    def sandboxes(self):
        self.guard()
        return list(self.sbg.list_sandboxes(labels={'controller':self.prefix}))

    def delete_sandbox(self, item):
        self.guard()
        try: self.sbg.get_sandbox_client(item.id).delete()
        except ResourceNotFoundError: pass
        event('sandbox-delete-requested', sandboxId=item.id)

    def delete_agent(self, agent):
        self.ado('DELETE',f'/agents/{agent["id"]}?api-version=7.1')
        event('agent-removed', agent=agent['name'])

    def disable(self, agent):
        self.ado('PATCH',f'/agents/{agent["id"]}?api-version=7.1',json={'id':agent['id'],'enabled':False})
        event('agent-draining', agent=agent['name'])

    def boot(self, name, placeholder=False):
        self.guard()
        # Unique names + ownership labels are our recovery journal; don't blindly retry creation.
        sandbox = self.sbg.begin_create_sandbox(disk_id=env('SANDBOX_DISK_ID'),
            cpu=os.environ.get('SANDBOX_CPU','4000m'), memory=os.environ.get('SANDBOX_MEMORY','8192Mi'),
            labels={'controller':self.prefix,'agent':name,'created':str(int(time.time())),
                    'role':'placeholder' if placeholder else 'worker'}).result()
        try:
            self.guard()
            # Agent traffic alone is not a reliable activity signal for native auto-suspend.
            sandbox.set_lifecycle_policy(LifecyclePolicy(
                auto_suspend=AutoSuspendPolicy(enabled=False,interval=300,mode='Memory'),
                auto_delete=AutoDeletePolicy(enabled=True,delete_interval_seconds=600)))
            self.guard()
            mode = os.environ.get('EGRESS_MODE','allowlist')
            if mode == 'allowlist':
                sandbox.set_egress_policy(allowlist_egress_policy(env('EGRESS_HOSTS')))
                time.sleep(5)  # allow policy propagation before registration
            elif mode != 'trusted-open':
                raise ValueError('Invalid egress mode')
            self.guard()
            pat = env('AZP_REGISTRATION_PAT')
            if any('\n' in v or '\r' in v for v in (self.org,self.pool,name,pat)):
                raise ValueError('Invalid registration input')
            # Registration secret travels on exec stdin, not command args, labels, guest env or a file.
            payload = ('\n'.join((self.org,self.pool,name,pat))+'\n').encode()
            with sandbox.start_exec_session('/usr/local/bin/azp-register',user='root',allocate_terminal=False) as session:
                session.send_input(payload)
                session.close_input()
                rc = None
                for message in session:
                    if message.type == 'exit_code': rc=message.exit_code; break
                    if message.type == 'error': raise RuntimeError('Registration stream error')
                if rc != 0: raise RuntimeError('Agent registration failed')
            del payload, pat
            self.guard()
            if not placeholder:
                with sandbox.start_exec_session('/usr/local/bin/azp-listen',user='root',
                        allocate_terminal=False,run_detached=True):
                    pass
            event('agent-provisioned', agent=name, sandboxId=sandbox.sandbox_id, placeholder=placeholder)
            if placeholder:
                self.guard(); sandbox.delete()
        except Exception:
            # A request may have succeeded remotely before failing locally; the next reconciliation
            # observes the sandbox and registration. Never launch a listener twice.
            event('bootstrap-incomplete', agent=name, sandboxId=sandbox.sandbox_id)
            raise

    def reconcile(self):
        agents = self.agents()
        items = self.sandboxes()
        now = int(time.time())
        # Recover the offline template automatically before enabling scale-from-zero.
        template_ready = self.placeholder in agents
        placeholders = [s for s in items if s.labels.get('role')=='placeholder']
        if not template_ready and not placeholders and len(items)<self.max:
            self.boot(self.placeholder, placeholder=True)
            return
        queue_ok = template_ready
        pending = 0
        if template_ready:
            try:
                pending = sum(is_pending(j) for j in self.jobs())
            except Exception as ex:
                queue_ok = False
                event('queue-unavailable', errorType=type(ex).__name__)
        # Continue cleanup even if the queue API is unavailable or the placeholder is missing.
        workers = []
        names = {s.labels['agent'] for s in items}
        for s in items:
            name = s.labels['agent']
            if name == self.placeholder:
                if template_ready or now-int(s.labels['created'])>=self.idle: self.delete_sandbox(s)
                continue
            age = now-int(s.labels['created'])
            a = agents.get(name)
            reason = cleanup_reason(age,a,self.idle,self.hard,pending)
            state = str(getattr(s.state,'value',s.state)).lower()
            if state in ('stopped','disabled') and not busy(a): reason='not-running'
            if reason:
                # Disable first to stop new assignments, then observe again on a later pass.
                # Hard lifetime is an explicit emergency cutoff, even for a stuck job.
                if a and a.get('enabled',True):
                    self.disable(a); workers.append((s,a,True)); continue
                if a and busy(a) and reason!='hard-lifetime':
                    workers.append((s,a,True)); continue
                self.delete_sandbox(s)
                # Keep registration until the sandbox no longer appears; next pass removes it.
                workers.append((s,a,True)); continue
            # Disabled agents are draining; don't count them as available or re-enable them.
            if a and not a.get('enabled',True):
                if not busy(a): self.delete_sandbox(s)
                workers.append((s,a,True)); continue
            workers.append((s,a,False))
        # Clean offline registrations whose sandbox disappeared. Never remove the placeholder.
        for name,a in agents.items():
            if name == self.placeholder or name in names: continue
            if re.fullmatch(re.escape(self.prefix)+r'-\d+-[0-9a-f]{8}',name):
                age=now-int(name.split('-')[-2])
                if a.get('enabled',True): self.disable(a)
                elif not busy(a) or age>=self.hard: self.delete_agent(a)
        available = sum(not draining and not busy(a) and not completed(a) for _,a,draining in workers)
        # Count every existing sandbox, including those being deleted, against the hard limit.
        target = count_to_create(pending,available,len(items),self.max) if queue_ok else 0
        event('pool-state',pending=pending,existing=len(items),available=available,create=target)
        if target:
            with concurrent.futures.ThreadPoolExecutor(max_workers=target) as executor:
                futures=[executor.submit(self.boot,f'{self.prefix}-{int(time.time())}-{uuid.uuid4().hex[:8]}') for _ in range(target)]
                for f in futures: f.result()


def main():
    with controller_lock() as guard:
        if guard is None:
            event('lease-busy'); return
        c=Controller(guard)
        try: c.reconcile()
        finally: c.sbg.close(); c.cred.close()

if __name__=='__main__':
    try: main()
    except Exception as ex:
        # Never emit response bodies, URLs with credentials, guest output or raw exceptions.
        event('reconcile-error', errorType=type(ex).__name__, status=getattr(ex,'status_code',None))
        sys.exit(1)
