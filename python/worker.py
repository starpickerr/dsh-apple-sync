from __future__ import annotations

import inspect
import json
import os
from contextlib import closing
import sqlite3
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

from apple_sync.calendar import AppleCalendarSync
from apple_sync.reminders import AppleReminderSync
from apple_sync.bridge import AppleCalendarBridge
from apple_sync.direct import DirectApple
from apple_sync.group_scan_claims import mark_interrupted_scans


class Peer:
    def __init__(self, domain, call):
        self.domain = domain
        self.call = call

    def __getattr__(self, method):
        return lambda *args, **kwargs: self.call({'domain': self.domain, 'method': method, 'args': args, 'kwargs': kwargs})


class AppleWorker:
    def __init__(self, root, peer, bridge=None):
        verification = os.environ.get('DSH_ALCOR_VERIFY_NO_APPLE')
        if verification not in (None, '1'):
            raise RuntimeError('Invalid Apple verification isolation setting')
        # Process-scoped acceptance isolation; never read a model or Remote argument.
        self.verification_no_apple = verification == '1'
        self.root = Path(root)
        if not self.verification_no_apple:
            self.root.mkdir(parents=True, exist_ok=True)
        self.peer = peer
        self.bridge = None if self.verification_no_apple else bridge or AppleCalendarBridge()
        self.managers = {}
        self.sync_lock = None

    def direct(self, action, kind=None, args=None, allowed=None, operation_id=None, plan=None):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        native = DirectApple(self.root, self.bridge)
        if action == 'sources':
            return native.sources(kind)
        if action == 'access':
            return native.access(kind)
        if action == 'query':
            return native.query(kind, args, allowed)
        if action in ('create', 'update', 'complete'):
            return native.prepare(kind, action, args, allowed, operation_id)
        if action == 'commit':
            return native.commit(plan, lambda identity: self.peer({'route': 'direct_apple_write', 'operation_id': identity}) is True)
        raise ValueError('Unknown direct Apple operation')

    def initialize(self, legacy_directory=None):
        if self.verification_no_apple:
            return True
        if self.managers:
            return True
        if os.name == 'posix' and self.sync_lock is None:
            import fcntl
            lock = (self.root / '.sync-worker.lock').open('a')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                lock.close()
                raise RuntimeError('无法独占 Apple 同步目录，请检查是否还有其他实例运行。') from error
            # Retain ownership until process exit, including while watch threads stop.
            self.sync_lock = lock
        for kind, filename, cls, port, domain in (
            ('calendar', 'apple-calendar.sqlite3', AppleCalendarSync, 'calendar_port', 'calendar'),
            ('reminders', 'apple-reminders.sqlite3', AppleReminderSync, 'todo_port', 'tasks'),
        ):
            target = self.root / filename
            if legacy_directory and not target.exists():
                source = Path(legacy_directory) / filename
                if source.is_file():
                    try:
                        with closing(sqlite3.connect(f'{source.resolve().as_uri()}?mode=ro', uri=True)) as original, closing(sqlite3.connect(target)) as destination, destination:
                            original.backup(destination)
                    except Exception:
                        target.unlink(missing_ok=True)
                        raise
            manager = cls(bridge=self.bridge, db_path=target, **{port: Peer(domain, self.peer)})
            if self.sync_lock is not None:
                mark_interrupted_scans(manager, kind)
            manager.continue_approved_delete = lambda operation_id, kind=kind: self._continue_approved_delete(kind, operation_id)
            manager.finish_approved_delete = lambda plan, kind=kind: self._continue_approved_delete(kind,plan['operation_id'],finish_plan=plan)
            self.managers[kind] = manager
        for manager in self.managers.values():
            manager.prime_bindings()
            manager.resume_auto()
        return True

    def invoke(self, method, arguments=None):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        arguments = dict(arguments or {})
        if method == 'sync' and 'background' in arguments:
            raise ValueError('Background retries are managed by the sync worker')
        if (method in ('one_time', 'transfer_batch') and arguments.get('direction') == 'export'
                or method in ('resolve_conflict', 'resolve_category_conflict') and arguments.get('choice') in ('keep_alcor', 'keep_apple')
                or method in ('sync', 'start_sync') and any(arguments.get(key, False) is not False for key in ('confirm_deletions', 'confirm_local_deletions'))):
            raise PermissionError('此操作缺少真实会话的具体单次审批；页面或 confirm 参数不能授予权限。')
        manager = self.managers[arguments.pop('kind', 'calendar')]
        methods = ('status', 'request_access', 'start_sync', 'configure', 'replace_links', 'disconnect', 'set_auto', 'items', 'lookup_item', 'preview', 'preview_items', 'one_time', 'sync', 'resolve_conflict','resolve_category_conflict','cancel_operation','sync_range', 'preview_batch', 'transfer_batch', 'prepare_delete_snapshot')
        if method == 'catalog':
            return [{'name': name, 'parameters': str(inspect.signature(getattr(manager, name)))} for name in methods if hasattr(manager, name)]
        if method not in methods or not hasattr(manager, method):
            raise ValueError('Unknown Apple operation')
        return getattr(manager, method)(**arguments)

    def dispatch_reminder_completion(self, local_id, operation_id):
        if self.verification_no_apple:
            return False
        from apple_sync.reminder_completion import dispatch
        return dispatch(self.managers['reminders'], local_id, operation_id)

    def preview_category_rebuild(self,kind,apple_id,source_id):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        manager=self.managers[kind]
        owner=manager.todos if kind=='reminders' else manager.calendar
        from apple_sync.category_rebuild import preview
        return preview(manager,owner,kind,apple_id,source_id)

    def rebuild_category(self,kind,apple_id,source_id,snapshot):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        manager=self.managers[kind]
        owner=manager.todos if kind=='reminders' else manager.calendar
        from apple_sync.category_rebuild import rebuild
        with manager._lock:
            return rebuild(manager,owner,kind,apple_id,source_id,snapshot)
    def review_sync(self, kind, action, identity, revision=None):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        from apple_sync import sync_recovery
        manager = self.managers[kind]
        if action == 'open_apple_app':
            import subprocess
            app = {'calendar': 'com.apple.iCal', 'reminders': 'com.apple.reminders'}[kind]
            subprocess.run(['/usr/bin/open', '-b', app], check=True, timeout=10)
            return {'status': 'opened'}
        with manager._lock:
            if action == 'restart_category_check':
                return sync_recovery.check_scan(manager, kind, identity, restart_category=True)
            if action == 'sync_completion' and kind == 'reminders':
                from apple_sync.reminder_completion import dispatch
                row = next((op for op in manager.todos.apple_operations() if op['id'] == identity), None)
                if not row:
                    return {'status': 'gone'}
                if not dispatch(manager, row['local_id'], identity):
                    raise ValueError('请检查同步是否已开启及 Apple 访问权限，并刷新此操作的最新状态。')
                return {'status': 'completed'}
            if action == 'keep_legacy':
                return sync_recovery.keep_legacy(manager, kind, identity, revision)
            if action == 'resume_verified_scan' and revision:
                return sync_recovery.check_scan(manager, kind, identity, revision)
            methods = {'check_scan': sync_recovery.check_scan, 'check_missing': sync_recovery.check_missing, 'preview_legacy': sync_recovery.preview_legacy,
                       'compare_record': sync_recovery.compare_record, 'compare_identity': sync_recovery.compare_identity}
            if action not in methods or revision is not None:
                raise ValueError('Unknown sync review action')
            return methods[action](manager, kind, identity)

    def prepare_approved_export(self, method, arguments, operation_id, revision=None):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        from apple_sync.approved_export import prepare
        kind = arguments.get('kind', 'calendar')
        proposal = prepare(self.managers[kind], kind, method, arguments, operation_id)
        if revision is not None:
            from apple_sync.sync_recovery import conflict_revision
            if method != 'resolve_conflict' or proposal.get('mode') != 'conflict' or conflict_revision(proposal) != revision:
                raise ValueError('同步内容或关联已变化，请重新比较')
        return proposal

    def run_approved_export(self, plan):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        from apple_sync.approved_export import run
        def authorize(operation_id, fingerprint, local_id):
            return self.peer({'route': 'approved_export', 'operation_id': operation_id,
                              'plan_fingerprint': fingerprint, 'local_id': local_id}) is True
        receipt_only = isinstance(plan, dict) and plan.get('mode') == 'receipt_finish'
        if receipt_only:
            if set(plan) != {'mode', 'plan'}:
                raise ValueError('invalid conflict receipt finish envelope')
            plan = plan['plan']
        kind = plan['kind']
        if plan.get('mode') == 'conflict':
            from apple_sync.bound_conflict import run as run_conflict
            context = {'kind': kind, 'operation_id': plan['operation_id'], 'plan_fingerprint': plan['plan_fingerprint'],
                       'local_id': plan['items'][0]['local_id']}
            def owner_call(request):
                if receipt_only and request['method'] != 'apple_verify_bound_conflict':
                    raise PermissionError('receipt verification cannot mutate owner state')
                return self.peer({'route': 'bound_conflict_owner', **context, 'method': request['method'],
                                  'args': list(request['args']), 'kwargs': request['kwargs']})
            owner = Peer('tasks' if kind == 'reminders' else 'calendar', owner_call)
            return run_conflict(self.managers[kind], owner, kind, plan, authorize, receipt_only=receipt_only)
        if receipt_only:
            raise ValueError('receipt finish requires a bound conflict plan')
        return run(self.managers[kind], kind, plan, authorize)

    def prepare_item_restore(self, kind, identity, operation_id, revision=None):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        from apple_sync.item_restore import prepare
        manager=self.managers[kind]
        def owner_call(request):
            return self.peer({'route':'item_restore_prepare','kind':kind,'operation_id':operation_id,
                              'local_id':identity,'method':request['method'],'args':list(request['args']),'kwargs':request['kwargs']})
        owner=Peer('tasks' if kind=='reminders' else 'calendar',owner_call)
        with manager._lock:
            return prepare(manager,owner,kind,identity,operation_id,revision)

    def run_item_restore(self, kind, plan):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        from apple_sync.item_restore import run,finish_prepared
        manager=self.managers[kind]
        receipt_finish=isinstance(plan,dict) and plan.get('mode')=='receipt_finish'
        if receipt_finish:
            if set(plan)!={'mode','plan'}:
                raise ValueError('invalid restore receipt finish envelope')
            plan=plan['plan']
        context={'kind':kind,'operation_id':plan['operation_id'],'plan_fingerprint':plan['plan_fingerprint'],'local_id':plan['local_id']}
        def owner_call(request):
            return self.peer({'route':'item_restore_owner',**context,'method':request['method'],'args':list(request['args']),'kwargs':request['kwargs']})
        owner=Peer('tasks' if kind=='reminders' else 'calendar',owner_call)
        with manager._lock:
            state=(finish_prepared(manager,owner,kind,plan) if receipt_finish else
                   run(manager,owner,kind,plan,lambda:self.peer({'route':'item_restore',**context}) is True))
            return {'status':'success','local_id':plan['local_id'],'state':state}

    def prepare_approved_delete(self, domain, operation_id, local_plan=None, category_id=None):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        from apple_sync.approved_delete import prepare
        kind = 'reminders' if domain == 'tasks' else 'calendar'
        def prepare_owner(action, **arguments):
            return self.peer({'route':'approved_delete_prepare','action':action,'args':arguments})
        return prepare(self.managers[kind], domain, operation_id, local_plan, category_id=category_id, prepare_owner=prepare_owner)

    def run_approved_delete(self, plan):
        if self.verification_no_apple:
            raise RuntimeError('Apple sync is disabled for this verification process')
        from apple_sync.approved_delete import run
        def authorize(operation_id, fingerprint, local_id):
            return self.peer({'route': 'approved_delete', 'operation_id': operation_id,
                              'plan_fingerprint': fingerprint, 'local_id': local_id}) is True
        def owner_action(action, **arguments):
            return self.peer({'route': 'approved_delete_owner', 'action': action,
                              'operation_id': plan['operation_id'], 'plan_fingerprint': plan['plan_fingerprint'],
                              'local_id': plan['local_plan']['id'], 'args': arguments})
        return run(self.managers[plan['kind']], plan, authorize, owner_action)

    def _continue_approved_delete(self, kind, operation_id, *, finish_plan=None):
        domain='tasks' if kind=='reminders' else 'calendar'
        request={'route':'approved_delete_continue','phase':'finish_begin' if finish_plan else 'begin','domain':domain,'operation_id':operation_id}
        if finish_plan is not None:
            request['plan']=finish_plan
        plan=self.peer(request)
        if plan is None:
            return None
        try:
            if plan.get('kind')!=kind or plan.get('domain')!=domain or plan.get('operation_id')!=operation_id:
                raise ValueError('confirmed deletion continuation target changed')
            return self.run_approved_delete(plan)
        finally:
            self.peer({'route':'approved_delete_continue','phase':'end','operation_id':operation_id,
                       'plan_fingerprint':plan['plan_fingerprint'],'local_id':plan['local_plan']['id']})

    def close(self):
        for manager in self.managers.values():
            manager.stop_auto()
        if hasattr(self.bridge, 'close'):
            self.bridge.close()


def main():
    pending = {}
    lock = threading.Lock()
    output = threading.Lock()
    stopping = threading.Event()

    def emit(value):
        with output:
            print(json.dumps(value, ensure_ascii=False), flush=True)

    def peer(input):
        if stopping.is_set():
            raise RuntimeError('Apple sync is stopping')
        identity = str(uuid4())
        ready = threading.Event()
        receipt = {}
        with lock:
            pending[identity] = (ready, receipt)
        try:
            emit({'type': 'peer', 'id': identity, 'input': input})
            if not ready.wait(30):
                raise RuntimeError('Business operation timed out; verify saved data before retrying')
            if not receipt.get('ok'):
                error = {'KeyError': KeyError, 'ValueError': ValueError}.get(receipt.get('errorType'), RuntimeError)
                raise error(receipt.get('error') or 'Business connection stopped')
            return receipt.get('value')
        finally:
            with lock:
                pending.pop(identity, None)

    worker = AppleWorker(sys.argv[1], peer)

    def execute(request):
        try:
            action = request['action']
            if action not in ('direct', 'initialize', 'invoke', 'review_sync', 'preview_category_rebuild', 'rebuild_category', 'prepare_approved_export', 'run_approved_export', 'prepare_approved_delete', 'run_approved_delete', 'prepare_item_restore', 'run_item_restore', 'dispatch_reminder_completion'):
                raise ValueError('Unknown Apple worker action')
            value = getattr(worker, action)(**request.get('input', {}))
            emit({'id': request['id'], 'ok': True, 'value': value})
        except Exception as error:
            # Report shipped code locations and literal reasons, never frame locals or formatted user input.
            origin = error.__cause__ or error
            root = Path(__file__).resolve().parent
            frames = [(frame.f_code, Path(frame.f_code.co_filename).resolve(), line)
                      for frame, line in traceback.walk_tb(origin.__traceback__)]
            locations = [f"{path.relative_to(root).as_posix()}:{line} in {code.co_name}"
                         for code, path, line in frames if path.is_relative_to(root)][-8:]
            reason = origin.args[0] if origin.args and isinstance(origin.args[0], str) else None
            literal = reason if frames and frames[-1][1].is_relative_to(root) and reason in frames[-1][0].co_consts else None
            emit({'id': request['id'], 'ok': False, 'error': str(error), 'errorType': type(error).__name__,
                        'locations': locations, 'reason': literal, 'diagnosticType': type(origin).__name__,
                        'businessCode': getattr(error, 'business_code', None),
                        'systemCode': getattr(origin, 'sqlite_errorname', None) or getattr(origin, 'errno', None)})

    executor = ThreadPoolExecutor(max_workers=1)
    try:
        for line in sys.stdin:
            request = json.loads(line)
            if 'replyTo' in request:
                with lock:
                    entry = pending.get(request['replyTo'])
                    if entry:
                        entry[1].update(request)
                        entry[0].set()
            else:
                executor.submit(execute, request)
    finally:
        stopping.set()
        worker.close()
        with lock:
            for ready, receipt in pending.values():
                ready.set()
        executor.shutdown(wait=True)
        worker.close()


if __name__ == '__main__':
    main()
