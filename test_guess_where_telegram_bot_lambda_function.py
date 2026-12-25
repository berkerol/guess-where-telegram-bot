import contextlib
import io
import json
import os
import sys
import types
import unittest
import urllib.error
from unittest import mock


class NoSuchKey(Exception):
    pass


class FakeS3:
    exceptions = types.SimpleNamespace(NoSuchKey=NoSuchKey)

    def __init__(self):
        self.objects, self.puts, self.top_level = {}, [], []
        self.photos = ['Photos/2018/Italy/Rome/1.jpg']

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise NoSuchKey()
        return {'Body': io.BytesIO(self.objects[Key])}

    def put_object(self, Bucket, Key, Body):
        self.puts.append(Key)
        self.objects[Key] = Body.encode()

    def get_paginator(self, name):
        return types.SimpleNamespace(paginate=self._paginate)

    def _paginate(self, Bucket, Prefix, Delimiter=None):
        if Delimiter:
            return [{'CommonPrefixes': [{'Prefix': f'Photos/{d}/'} for d in self.top_level]}]
        return [{'Contents': [{'Key': k} for k in self.photos if k.startswith(Prefix)]}]

    def generate_presigned_url(self, *args, **kwargs):
        return 'https://example.invalid/photo.jpg'


class FakeTable:
    def __init__(self):
        self.items, self.puts = {}, []

    def get_item(self, Key):
        item = self.items.get(Key['chat_id'])
        return {'Item': item} if item else {}

    def put_item(self, Item):
        self.puts.append(Item)
        self.items[Item['chat_id']] = Item

    def delete_item(self, Key):
        self.items.pop(Key['chat_id'], None)


# The module under test calls SSM and reads env vars at import time, so fakes go in first.
S3, TABLE = FakeS3(), FakeTable()
_ssm = types.SimpleNamespace(get_parameter=lambda **kw: {'Parameter': {'Value': 'TEST_TOKEN'}})
_boto3 = types.ModuleType('boto3')
_boto3.client = lambda service, *a, **k: S3 if service == 's3' else _ssm
_boto3.resource = lambda *a, **k: types.SimpleNamespace(Table=lambda name: TABLE)
_botocore_client = types.ModuleType('botocore.client')
_botocore_client.Config = lambda **k: None
sys.modules.update({'boto3': _boto3, 'botocore': types.ModuleType('botocore'), 'botocore.client': _botocore_client})
os.environ.update(S3_BUCKET='test-bucket', S3_BUCKET_PREFIX='Photos/')

import guess_where_telegram_bot_lambda_function as bot  # noqa: E402


def texts(keyboard):
    return [[b['text'] for b in row] for row in keyboard['inline_keyboard']]


class BotTestCase(unittest.TestCase):
    def setUp(self):
        S3.__init__()
        TABLE.__init__()
        self.calls, self.fail_methods = [], set()

        def fake_urlopen(request):
            method = request.full_url.rsplit('/', 1)[1]
            self.calls.append((method, json.loads(request.data)))
            if method in self.fail_methods:
                raise urllib.error.HTTPError(request.full_url, 400, 'Bad Request', {}, None)
            reply = {'ok': True, 'result': {'message_id': 55}}
            return contextlib.nullcontext(io.BytesIO(json.dumps(reply).encode()))

        patcher = mock.patch('urllib.request.urlopen', fake_urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)

    def update(self, **body):
        return bot.lambda_handler({'body': json.dumps(body)}, None)

    def send_text(self, text):
        return self.update(message={'chat': {'id': 123}, 'text': text})

    def set_stored_filter(self, value):
        TABLE.items['123_filter'] = {'chat_id': '123_filter', 'filter': value}


class TypedFilterTest(BotTestCase):
    def test_typed_filter_building_cache_shows_progress_then_edits_it(self):
        self.send_text('/filter 2018/Switzerland')
        self.assertEqual(TABLE.items['123_filter']['filter'], '2018/Switzerland')
        self.assertEqual(S3.puts, ['123_2018/Switzerland.json'])
        self.assertEqual(self.calls, [
            ('sendMessage', {'chat_id': 123, 'text': '⏳ Setting filter to 2018/Switzerland…'}),
            ('editMessageText', {'chat_id': 123, 'message_id': 55, 'text': 'Filter is set to 2018/Switzerland'}),
        ])

    def test_typed_filter_with_existing_cache_replies_once(self):  # safety net: passes before and after
        S3.objects['123_2018.json'] = b'["Photos/2018/Italy/Rome/1.jpg"]'
        self.send_text('/filter 2018')
        self.assertEqual(S3.puts, [])
        self.assertEqual(self.calls, [('sendMessage', {'chat_id': 123, 'text': 'Filter is set to 2018'})])

    def test_random_building_cache_sends_only_the_photo(self):  # safety net: passes before and after
        self.send_text('/random')
        self.assertEqual(S3.puts, ['123_all.json'])
        self.assertEqual([method for method, _ in self.calls], ['sendPhoto'])


if __name__ == '__main__':
    unittest.main()
