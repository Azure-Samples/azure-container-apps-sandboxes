"""Reconcile a dedicated ACA-backed Azure Pipelines agent pool.
All credentials are read in the activity, never supplied to Durable history.
The pool and sandbox group must be dedicated to this controller.
"""
import concurrent.futures
import fnmatch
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
from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError, HttpResponseError
from azure.containerapps.sandbox import (SandboxGroupClient, endpoint_for_region,
    AutoSuspendPolicy, AutoDeletePolicy, LifecyclePolicy, EgressPolicy,
    EgressRule, EgressRuleMatch, EgressRuleAction)
from azure.containerapps.sandbox.models import (CreateSandboxContent, IdentitySetting,
    IdentitySettingLifecycle)
from ado_auth import ado_auth_headers
from policy import LeaseClock, LeaseLost, available, busy, cleanup_reason, count_to_create, is_pending

# Shorter than the 6-minute deadline in Functions.cs, so this process ends (and its lease expires)
# even when the .NET parent is gone.
PASS_DEADLINE_SECONDS = 330
LEASE_SECONDS = 60
EGRESS_DENIED_PROBE = 'example.com'
EGRESS_ALLOWED_PROBE = 'dev.azure.com'


class ConfigError(ValueError):
    """Invalid or missing setting. Carries only the setting's name, never its value."""
    def __init__(self, setting):
        super().__init__(f'Missing or invalid setting: {setting}')
        self.setting = setting


def env(name):
    value = os.environ.get(name, '')
    if not value or value.startswith('@Microsoft.KeyVault('):
        raise ConfigError(name)
    return value


def int_env(name, default=None):
    try: return int(env(name) if default is None else os.environ.get(name, default))
    except ConfigError: raise
    except ValueError: raise ConfigError(name) from None


def error_fields(ex):
    """Sanitized description of an exception: type, HTTP status and setting name; never its message."""
    status = getattr(ex, 'status_code', None)
    if status is None:  # requests keeps the status on the response
        status = getattr(getattr(ex, 'response', None), 'status_code', None)
    fields = {'errorType': type(ex).__name__, 'status': status}
    if isinstance(ex, ConfigError): fields['setting'] = ex.setting
    return fields


def event(kind, **fields):
    print(json.dumps({'event': kind, **fields}), flush=True)


def allowlist_egress_policy(hosts_csv):
    """Deny-by-default HTTP egress allowing only the listed host patterns.

    SDK 1.0.0b2 rejects writes of the legacy host_rules field (ValueError); each host must be an
    ordered EgressRule. Rule names must not use the SDK-reserved 'aca-host-rule-' prefix.
    """
    hosts = list(dict.fromkeys(h.strip() for h in hosts_csv.split(',') if h.strip()))
    if not hosts:
        raise ConfigError('EGRESS_HOSTS')
    return EgressPolicy(default_action='Deny', traffic_inspection='Full', rules=[
        EgressRule(name=f'allow-{i}', match=EgressRuleMatch(host=h), action=EgressRuleAction(type='Allow'))
        for i, h in enumerate(hosts, 1)])


def wait_for_egress_enforcement(sandbox, hosts_csv, timeout=60, interval=1):
    """Return only once the proxy denies an unlisted host and still serves a listed one.

    Policy changes propagate asynchronously. A 403 alone could come from the host itself, so the
    proxy's own decision log must also show the denial. The sandbox is new and starts without a
    policy, so any denied probe in its log is a result of the policy just set. Raises (fail closed)
    when enforcement is never confirmed.
    """
    if any(fnmatch.fnmatch(EGRESS_DENIED_PROBE, h.strip()) for h in hosts_csv.split(',')):
        raise ConfigError('EGRESS_HOSTS')  # must not allow the denied-host probe

    def status(host):
        result = sandbox.exec("curl -sS -o /dev/null -w '%{http_code}' --max-time 8 "
                              f'https://{host} 2>/dev/null || true')
        return (result.stdout or '').strip()

    def proxy_denied(host):
        return any((e.host or '').lower().partition(':')[0] == host
                   for e in sandbox.get_egress_decisions().http.denied or [])

    deadline = time.monotonic() + timeout
    while True:
        if (status(EGRESS_DENIED_PROBE) == '403' and proxy_denied(EGRESS_DENIED_PROBE)
                and status(EGRESS_ALLOWED_PROBE) not in ('', '000', '403')):
            return
        if time.monotonic() >= deadline:
            raise RuntimeError('Egress policy enforcement not confirmed')
        time.sleep(interval)


def identity_hidden(sandbox):
    """True only when the service confirms that no group identity is served to the sandbox."""
    def hidden(setting):
        # A missing lifecycle is Python None, not the service's explicit 'None'; never accept it.
        value = getattr(setting.lifecycle, 'value', setting.lifecycle)
        return isinstance(value, str) and value.lower() == 'none'

    settings = sandbox.identity_settings or []
    return (any(str(s.identity).lower() == 'system' for s in settings)
            and all(hidden(s) for s in settings))


def start_deadline(seconds=PASS_DEADLINE_SECONDS):
    """Hard-exit a hung pass. os._exit is deliberate: a blocked SDK call cannot be interrupted."""
    def expire():
        # Logging may raise (stdout closed because the parent died) or block, so it runs in its own
        # thread with a time limit and can never prevent the exit.
        try:
            log = threading.Thread(target=event, args=('reconcile-error',),
                                   kwargs={'errorType': 'DeadlineExceeded', 'status': None}, daemon=True)
            log.start()
            log.join(2)
        finally:
            os._exit(1)
    timer = threading.Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    return timer


@contextmanager
def close_on_lease_loss(session, guard, interval=1):
    """Close a blocking exec session as soon as the lease is lost."""
    done = threading.Event()
    def watch():
        while not done.wait(interval):
            try: guard()
            except LeaseLost:
                session.close(); return
    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try: yield
    finally:
        done.set(); thread.join(timeout=5)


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
    started = time.monotonic()
    try:
        lease = blob.acquire_lease(lease_duration=LEASE_SECONDS)
    except HttpResponseError as ex:
        if ex.status_code == 409:
            yield None
            return
        raise
    clock, stop = LeaseClock(started, LEASE_SECONDS), threading.Event()
    def renew():
        while not stop.wait(10):
            attempt = time.monotonic()
            try:
                # Bounded and without SDK retries; the loop retries until the clock runs out.
                lease.renew(connection_timeout=5, read_timeout=5, retry_total=0)
                clock.renewed(attempt)
            except HttpResponseError as ex:
                if ex.status_code in (404, 409, 412):
                    clock.lose(); return
            except Exception:
                pass
    thread = threading.Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield clock.guard
    finally:
        stop.set(); thread.join(timeout=5)
        try: lease.release()
        except Exception: pass


class Controller:
    def __init__(self, guard):
        self.guard = guard
        self.org = env('ADO_ORG_URL').rstrip('/')
        if not re.fullmatch(r'https://dev\.azure\.com/[A-Za-z0-9_.-]+', self.org):
            raise ConfigError('ADO_ORG_URL')
        self.pool = env('ADO_POOL_NAME')
        self.poolid = int_env('ADO_POOL_ID')
        self.prefix = env('CONTROLLER_PREFIX')
        if not re.fullmatch(r'[a-z0-9-]{3,30}', self.prefix):
            raise ConfigError('CONTROLLER_PREFIX')
        if os.environ.get('ADO_AUTH_MODE','pat') not in ('pat','managed-identity'):
            raise ConfigError('ADO_AUTH_MODE')
        self.placeholder = self.prefix + '-placeholder'
        self.max = int_env('MAX_SANDBOXES','3')
        self.idle = int_env('IDLE_SECONDS','300')
        self.hard = int_env('MAX_LIFETIME_SECONDS','4500')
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

    def create_sandbox(self, name, placeholder):
        # By default every sandbox can get tokens for the group's identity, which holds AcrPull for
        # disk image import. lifecycle None keeps it out of the sandbox. begin_create_sandbox() has
        # no parameter for this in 1.0.0b2/b3, so send the SDK's own model through its generated
        # client. This is a private attribute: re-check it when changing the pinned SDK version.
        body = CreateSandboxContent({
            'sourcesRef': {'diskImage': {'id': env('SANDBOX_DISK_ID')}},
            'resources': {'cpu': os.environ.get('SANDBOX_CPU','4000m'),
                          'memory': os.environ.get('SANDBOX_MEMORY','8192Mi')},
            'labels': {'controller':self.prefix,'agent':name,'created':str(int(time.time())),
                       'role':'placeholder' if placeholder else 'worker'},
            'identitySettings': [IdentitySetting(identity='system',
                                                 lifecycle=IdentitySettingLifecycle.NONE)]})
        return self.sbg._generated.sandboxes.create(body).id

    def wait_running(self, sandbox_id, timeout=240, interval=3):
        deadline = time.monotonic() + timeout
        while True:
            current = self.sbg.get_sandbox(sandbox_id)
            state = str(getattr(current.state,'value',current.state)).lower()
            if state == 'running': return current
            if state in ('failed','deleting') or time.monotonic() >= deadline:
                raise RuntimeError('Sandbox did not reach Running')
            time.sleep(interval)

    def boot(self, name, placeholder=False):
        self.guard()
        # Unique names + ownership labels are our recovery journal; don't blindly retry creation.
        sandbox = self.sbg.get_sandbox_client(self.create_sandbox(name, placeholder))
        listening = False
        try:
            if not identity_hidden(self.wait_running(sandbox.sandbox_id)):
                raise RuntimeError('Group identity is not confirmed hidden from the sandbox')
            self.guard()
            # Agent traffic alone is not a reliable activity signal for native auto-suspend.
            sandbox.set_lifecycle_policy(LifecyclePolicy(
                auto_suspend=AutoSuspendPolicy(enabled=False,interval=300,mode='Memory'),
                auto_delete=AutoDeletePolicy(enabled=True,delete_interval_seconds=600)))
            self.guard()
            mode = os.environ.get('EGRESS_MODE','allowlist')
            if mode == 'allowlist':
                hosts = env('EGRESS_HOSTS')
                sandbox.set_egress_policy(allowlist_egress_policy(hosts))
                wait_for_egress_enforcement(sandbox, hosts)
            elif mode != 'trusted-open':
                raise ConfigError('EGRESS_MODE')
            self.guard()
            pat = env('AZP_REGISTRATION_PAT')
            if any('\n' in v or '\r' in v for v in (self.org,self.pool,name,pat)):
                raise ValueError('Invalid registration input')
            # Registration secret travels on exec stdin, not command args, labels, guest env or a file.
            payload = ('\n'.join((self.org,self.pool,name,pat))+'\n').encode()
            with sandbox.start_exec_session('/usr/local/bin/azp-register',user='root',allocate_terminal=False,
                    connect_timeout=5,handshake_timeout=5) as session:
                # Opening the session can block for longer than the lease lasts; check again before
                # sending the input that starts the registration.
                self.guard()
                rc = None
                with close_on_lease_loss(session, self.guard):
                    session.send_input(payload)
                    session.close_input()
                    for message in session:
                        if message.type == 'exit_code': rc=message.exit_code; break
                        if message.type == 'error': raise RuntimeError('Registration stream error')
                self.guard()
                if rc != 0: raise RuntimeError('Agent registration failed')
            del payload, pat
            self.guard()
            if not placeholder:
                listening = True
                with sandbox.start_exec_session('/usr/local/bin/azp-listen',user='root',
                        allocate_terminal=False,run_detached=True,connect_timeout=5,handshake_timeout=5):
                    pass
            event('agent-provisioned', agent=name, sandboxId=sandbox.sandbox_id, placeholder=placeholder)
            if placeholder:
                self.guard(); sandbox.delete()
        except Exception as ex:
            if not listening and not self.owns_lease():
                # Fence our own half-built sandbox: closing the session does not stop the process in
                # it. No listener was started, so no job can be running. This is the one change made
                # without the lease; it only touches the sandbox this call created.
                try: sandbox.delete()
                except AzureError as failed:
                    event('sandbox-delete-failed', sandboxId=sandbox.sandbox_id, **error_fields(failed))
            # A request may have succeeded remotely before failing locally; the next reconciliation
            # observes the sandbox and registration. Never launch a listener twice.
            event('bootstrap-incomplete', agent=name, sandboxId=sandbox.sandbox_id, **error_fields(ex))
            raise

    def owns_lease(self):
        try: self.guard()
        except LeaseLost: return False
        return True

    def attempt(self, action, item):
        """Run one cleanup request. A failure is recorded and must not stop cleanup of the others.

        LeaseLost is not caught: it aborts the pass immediately.
        """
        try: action(item)
        except (AzureError, requests.RequestException) as ex:
            self.cleanup_failures += 1
            event('cleanup-failed', action=action.__name__, **error_fields(ex))
            return False
        return True

    def delete_expired(self, items, now):
        """Emergency cutoff that needs no Azure DevOps call. Younger workers are left alone."""
        for s in items:
            if now-int(s.labels['created']) < self.hard: continue
            self.attempt(self.delete_sandbox, s)

    def reconcile(self):
        self.cleanup_failures = 0
        agents_error = None
        try: agents = self.agents()
        except Exception as ex: agents_error = ex
        items = self.sandboxes()
        now = int(time.time())
        # Actual inventory on every pass; the worker-lifetime alert is based on this event.
        event('inventory', existing=len(items),
              oldestAgeSeconds=max((now-int(s.labels['created']) for s in items), default=0))
        if agents_error is not None:
            event('agents-unavailable', **error_fields(agents_error))
            self.delete_expired(items, now)
            raise agents_error
        template_ready = self.placeholder in agents
        placeholders = [s for s in items if s.labels.get('role')=='placeholder']
        queue_ok = template_ready
        pending = 0
        if template_ready:
            try:
                pending = sum(is_pending(j) for j in self.jobs())
            except Exception as ex:
                queue_ok = False
                event('queue-unavailable', **error_fields(ex))
        # Continue cleanup even if the queue API is unavailable or the placeholder is missing.
        workers = []
        names = {s.labels['agent'] for s in items}
        for s in items:
            name = s.labels['agent']
            if name == self.placeholder:
                if template_ready or now-int(s.labels['created'])>=self.idle: self.attempt(self.delete_sandbox, s)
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
                    # If disabling fails, the hard lifetime still deletes the sandbox in this pass.
                    if self.attempt(self.disable, a) or reason!='hard-lifetime':
                        workers.append((s,a,True)); continue
                if a and busy(a) and reason!='hard-lifetime':
                    workers.append((s,a,True)); continue
                self.attempt(self.delete_sandbox, s)
                # Keep registration until the sandbox no longer appears; next pass removes it.
                workers.append((s,a,True)); continue
            # Disabled agents are draining; don't count them as available or re-enable them.
            if a and not a.get('enabled',True):
                if not busy(a): self.attempt(self.delete_sandbox, s)
                workers.append((s,a,True)); continue
            workers.append((s,a,False))
        # Clean offline registrations whose sandbox disappeared. Never remove the placeholder.
        for name,a in agents.items():
            if name == self.placeholder or name in names: continue
            if re.fullmatch(re.escape(self.prefix)+r'-\d+-[0-9a-f]{8}',name):
                age=now-int(name.split('-')[-2])
                if a.get('enabled',True): self.attempt(self.disable, a)
                elif not busy(a) or age>=self.hard: self.attempt(self.delete_agent, a)
        ready = sum(available(a,draining,now-int(s.labels['created'])) for s,a,draining in workers)
        # Count every existing sandbox, including those being deleted, against the hard limit.
        target = count_to_create(pending,ready,len(items),self.max) if queue_ok else 0
        event('pool-state',pending=pending,existing=len(items),available=ready,create=target)
        # Recover the offline template after cleanup, so a failing boot cannot block retirement.
        # Scale-from-zero stays off (queue_ok) until the template is registered again.
        if not template_ready and not placeholders and len(items)<self.max:
            self.boot(self.placeholder, placeholder=True)
        elif target:
            with concurrent.futures.ThreadPoolExecutor(max_workers=target) as executor:
                futures=[executor.submit(self.boot,f'{self.prefix}-{int(time.time())}-{uuid.uuid4().hex[:8]}') for _ in range(target)]
                for f in futures: f.result()
        if self.cleanup_failures:
            # Everything else was still attempted; report the pass as failed so the alerts see it.
            raise RuntimeError('Cleanup incomplete')


def main():
    start_deadline()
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
        event('reconcile-error', **error_fields(ex))
        sys.exit(1)
