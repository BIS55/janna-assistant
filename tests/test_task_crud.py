"""Offline CRUD, shared workspace and optimistic-concurrency regression tests."""

import asyncio
import secrets
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from english_tony_bot.storage.tasks import TaskConflict, TaskStore
from english_tony_bot.task_handlers import handle_tasks
from english_tony_bot.web.app import create_app
from english_tony_bot.web.config import WebSettings
from test_mini_app import sign
from test_tasks import extraction, item, task_mail


class CrudStoreTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'tasks.db'
        self.store = TaskStore(self.path)

    def test_manual_defaults_multiple_and_reopen(self):
        first = self.store.create_manual('  Задача  ')
        second = self.store.create_manual('Задача')
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual(first['title'], 'Задача')
        self.assertEqual((first['status'], first['priority'], first['source_type']), ('new', 'normal', 'manual'))
        self.assertEqual(first['created_at'], first['updated_at'])
        for key in ('due_text', 'completed_at', 'source_mailbox', 'source_mail_uid', 'source_item_index', 'source_subject', 'source_sender'):
            self.assertIsNone(first[key])
        self.assertEqual(TaskStore(self.path).get(first['id']), first)

    def test_store_validates_without_api(self):
        for fields in ({'title': ''}, {'title': ' '}, {'title': 'x'*251}, {'title': 'ok', 'description': 'x'*3001},
                       {'title': 'ok', 'priority': 'urgent'}, {'title': 'ok', 'due_date': '2026-02-31'}):
            with self.subTest(fields=list(fields)):
                with self.assertRaises(ValueError):
                    self.store.create_manual(**fields)

    def test_email_edit_preserves_receipt_source_and_dedup(self):
        task = self.store.save_extraction('mailbox', task_mail(), extraction(item(due_date='2026-10-20', due_text='до вторника')), 'model')['tasks'][0]
        receipt = self.store.cached('mailbox', task_mail()['uid'])
        edited = self.store.update(task['id'], {'title': 'New', 'description': 'Details', 'priority': 'high'}, task['updated_at'])
        self.assertEqual(edited['due_text'], 'до вторника')
        for key in ('source_type', 'source_mailbox', 'source_mail_uid', 'source_item_index', 'source_subject', 'source_sender', 'created_at'):
            self.assertEqual(edited[key], task[key])
        unchanged = self.store.update(task['id'], {'due_date': '2026-10-20'}, edited['updated_at'])
        self.assertEqual(unchanged['due_text'], 'до вторника')
        moved = self.store.update(task['id'], {'due_date': '2026-10-21'}, unchanged['updated_at'])
        self.assertIsNone(moved['due_text'])
        cleared = self.store.update(task['id'], {'due_date': None}, moved['updated_at'])
        self.assertIsNone(cleared['due_date'])
        self.assertIsNone(cleared['due_text'])
        again = self.store.save_extraction('mailbox', task_mail(), extraction(item()), 'different-model')
        self.assertEqual(len(again['tasks']), 1)
        self.assertEqual(again['tasks'][0]['title'], 'New')
        self.assertEqual(again['extracted_at'], receipt['extracted_at'])
        self.assertEqual(again['model'], receipt['model'])

    def test_explicit_null_clears_relative_only_deadline(self):
        task = self.store.save_extraction('box', task_mail(), extraction(item(due_date=None, due_text='позже')), 'm')['tasks'][0]
        edited = self.store.update(task['id'], {'due_date': None}, task['updated_at'])
        self.assertIsNone(edited['due_text'])

    def test_stale_edit_and_status_after_bot_done(self):
        task = self.store.create_manual('Manual')
        self.store.done(task['id'])
        with self.assertRaises(TaskConflict):
            self.store.update(task['id'], {'title': 'Stale'}, task['updated_at'])
        with self.assertRaises(TaskConflict):
            self.store.set_status(task['id'], 'waiting', task['updated_at'])
        self.assertEqual(self.store.get(task['id'])['status'], 'done')

    def test_two_admins_edit_same_version_only_one_wins(self):
        task = self.store.create_manual('Original')
        def edit(title):
            try:
                return self.store.update(task['id'], {'title': title}, task['updated_at'])['title']
            except TaskConflict:
                return 'conflict'
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(edit, ('Admin A', 'Admin B')))
        self.assertEqual(outcomes.count('conflict'), 1)
        self.assertIn(self.store.get(task['id'])['title'], outcomes)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')

    def test_terminal_filters_counts_reopen_idempotence(self):
        tasks = [self.store.create_manual(str(i)) for i in range(3)]
        done = self.store.set_status(tasks[0]['id'], 'done')
        self.store.set_status(tasks[1]['id'], 'cancelled')
        self.assertEqual(self.store.set_status(done['id'], 'done', done['updated_at']), done)
        for mode in ('all', 'done', 'cancelled'):
            self.assertEqual(self.store.filtered('2026-10-14', mode)[1], 1)
        self.assertEqual(self.store.dashboard('2026-10-14')['active'], 1)
        for task in tasks[:2]:
            reopened = self.store.set_status(task['id'], 'new')
            self.assertIsNone(reopened['completed_at'])
        self.assertEqual(self.store.filtered('2026-10-14')[1], 3)

    def test_telegram_manual_list_detail_done(self):
        task = self.store.create_manual('Ручная задача')
        update = NS(effective_chat=NS(id=123), effective_user=NS(id=123), message=NS(reply_text=AsyncMock()))
        context = NS(args=[str(task['id'])])
        for command in ('tasks', 'task', 'done'):
            asyncio.run(handle_tasks(update, context, self.store, command))
            self.assertIn('Ручная задача', update.message.reply_text.await_args.args[0])
            if command == 'task':
                text = update.message.reply_text.await_args.args[0]
                self.assertIn('Источник:\nСоздано вручную', text)
                self.assertNotIn('Без темы', text)
        self.assertEqual(self.store.get(task['id'])['status'], 'done')


class CrudApiTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = TaskStore(Path(self.directory.name) / 'tasks.db')
        self.token = secrets.token_hex(32)
        self.client = TestClient(create_app(WebSettings(enabled=True, bot_token=self.token, allowed_user_ids=frozenset({'123', '456'})), self.store))
        self.addCleanup(self.client.close)
        self.headers = {'Authorization': 'tma '+sign(self.token)}

    def create(self, **fields):
        return self.client.post('/api/tasks', json={'title': 'Ручная задача', **fields}, headers=self.headers)

    def edit(self, task, **fields):
        return self.client.patch(f"/api/tasks/{task['id']}", json={'expected_updated_at': task['updated_at'], **fields}, headers=self.headers)

    def test_write_endpoints_require_signed_whitelist(self):
        for method, path, body in (('post', '/api/tasks', {'title':'X'}), ('patch', '/api/tasks/1', {'title':'Y'}), ('patch', '/api/tasks/1/status', {'status':'done'})):
            call = getattr(self.client, method)
            self.assertEqual(call(path, json=body).status_code, 401)
            self.assertEqual(call(path, json=body, headers={'Authorization':'tma '+sign(self.token, user=999)}).status_code, 403)

    def test_create_edit_defaults_and_shared_store(self):
        response = self.create(title='  Title  ', description=' Text\r\nline ')
        self.assertEqual(response.status_code, 201)
        task = response.json()
        self.assertEqual(task['title'], 'Title')
        self.assertEqual(task['description'], 'Text\nline')
        self.assertEqual(self.store.get(task['id'])['source_type'], 'manual')
        edited = self.edit(task, priority='high').json()
        self.assertEqual(edited['title'], 'Title')
        self.assertEqual(edited['priority'], 'high')
        self.assertNotEqual(edited['updated_at'], task['updated_at'])
        self.assertEqual(edited['created_at'], task['created_at'])
        for key in ('source_mailbox', 'source_mail_uid', 'source_item_index'):
            self.assertNotIn(key, edited)
            self.assertNotIn(key, task)

    def test_invalid_create_and_patch_are_generic(self):
        task = self.create().json()
        invalid = ({'title':''}, {'title':'  '}, {'title':'x'*251}, {'description':'x'*3001},
                   {'priority':'urgent'}, {'priority':None}, {'title':None}, {'description':None},
                   {'due_date':'2026-02-31'}, {'due_date':'2026-2-01'}, {'due_date':123},
                   {'due_date':'2026-10-01T00:00:00'}, {'title':123})
        for fields in invalid:
            for response in (self.create(**fields), self.edit(task, **fields)):
                self.assertEqual(response.status_code, 422, (fields.keys(), response.text))
                self.assertEqual(response.json(), {'detail':'Некорректный запрос'})

    def test_valid_dates_null_past_and_leap(self):
        for value in ('2024-02-29', '2000-01-01', None):
            self.assertEqual(self.create(due_date=value).status_code, 201)
        task = self.create(due_date='2026-10-20').json()
        response = self.edit(task, due_date=None)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['due_date'])

    def test_no_mass_assignment_or_empty_patch(self):
        task = self.create().json()
        for key in ('id', 'source_type', 'source_mailbox', 'source_mail_uid', 'source_item_index', 'source_subject', 'source_sender', 'created_at', 'completed_at', 'status', 'due_text', 'user_id'):
            self.assertEqual(self.create(**{key: 'PRIVATE'}).status_code, 422)
            self.assertEqual(self.edit(task, **{key: 'PRIVATE'}).status_code, 422)
        self.assertEqual(self.edit(task).status_code, 422)
        self.assertEqual(self.client.patch(f"/api/tasks/{task['id']}",json={'title':'X'},headers=self.headers).status_code, 422)
        self.assertEqual(self.client.patch(f"/api/tasks/{task['id']}",json={},headers=self.headers).status_code, 422)

    def test_email_task_edit_via_api_preserves_source_and_receipt(self):
        original = self.store.save_extraction('private-mailbox', task_mail(), extraction(item(due_date='2026-10-20', due_text='до вторника')), 'model')['tasks'][0]
        response = self.edit(original, description='Edited', due_date='2026-10-21')
        self.assertEqual(response.status_code, 200)
        public = response.json()
        self.assertEqual(public['description'], 'Edited')
        self.assertIsNone(public['due_text'])
        self.assertNotIn('private-mailbox', response.text)
        cached = self.store.cached('private-mailbox', task_mail()['uid'])
        self.assertEqual(cached['model'], 'model')
        self.assertEqual(cached['tasks'][0]['source_mail_uid'], original['source_mail_uid'])
        self.assertEqual(cached['tasks'][0]['source_subject'], original['source_subject'])

    def test_missing_task_returns_404(self):
        self.create()
        self.assertEqual(self.edit({'id':999, 'updated_at':'old'}, title='Title').status_code, 404)

    def test_two_admins_stale_edit_and_status_409(self):
        task = self.create().json()
        newer = self.edit(task, title='Newer').json()
        self.headers = {'Authorization':'tma '+sign(self.token,user=456)}
        response = self.edit(task, description='Stale')
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('Stale', response.text)
        self.assertEqual(self.store.get(task['id'])['title'], 'Newer')
        status = self.client.patch(f"/api/tasks/{task['id']}/status",json={'status':'done','expected_updated_at':task['updated_at']},headers=self.headers)
        self.assertEqual(status.status_code, 409)
        self.assertEqual(self.edit(newer, description='Latest').status_code, 200)

    def test_bot_done_blocks_stale_api_edit(self):
        task = self.create().json()
        self.store.done(task['id'])
        self.assertEqual(self.edit(task, title='Old').status_code, 409)
        self.assertEqual(self.client.get(f"/api/tasks/{task['id']}",headers=self.headers).json()['status'], 'done')

    def test_api_terminal_filters_and_restore(self):
        task = self.create().json()
        for terminal in ('done','cancelled'):
            result = self.client.patch(f"/api/tasks/{task['id']}/status",json={'status':terminal},headers=self.headers)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(self.client.get('/api/tasks',headers=self.headers).json()['total'], 0)
            self.assertEqual(self.client.get('/api/tasks?filter='+terminal,headers=self.headers).json()['total'], 1)
            restored = self.client.patch(f"/api/tasks/{task['id']}/status",json={'status':'new','expected_updated_at':result.json()['updated_at']},headers=self.headers)
            self.assertIsNone(restored.json()['completed_at'])

    def test_database_failure_does_not_log_private_write_body(self):
        with patch.object(self.store, 'create_manual', side_effect=sqlite3.OperationalError('PRIVATE BODY '+self.token)):
            with self.assertLogs('english_tony_bot.web.app',level='WARNING') as logs:
                response = self.create(title='PRIVATE TITLE')
        self.assertEqual(response.status_code,503)
        text=str(logs.output)+response.text
        for private in ('PRIVATE BODY','PRIVATE TITLE',self.token,self.headers['Authorization']):
            self.assertNotIn(private,text)

    def test_static_crud_controls_and_safe_forms(self):
        html=self.client.get('/').text
        script=self.client.get('/app.js').text
        for control in ('create-task','edit-task','task-form','task-title','task-description','task-date','task-priority','reload-form'):
            self.assertIn('id="'+control+'"',html)
        for terminal in ('done','cancelled'):
            self.assertIn('data-filter="'+terminal+'"',html)
        self.assertIn('type="date"',html)
        for forbidden in ('innerHTML','eval(','localStorage','serviceWorker','response.text(', 'result.text('):
            self.assertNotIn(forbidden,script)
        for required in ('expected_updated_at','"POST"','"PATCH"','"Authorization"','error.status === 409','Создано вручную'):
            self.assertIn(required,script)
