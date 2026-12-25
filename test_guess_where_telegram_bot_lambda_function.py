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


class FilterMenuTest(BotTestCase):
    def test_bare_filter_shows_current_filter_and_year_buttons(self):
        S3.top_level = ['2018', '2022', '2023', '2024']
        self.set_stored_filter('2022 2023')
        self.send_text('/filter')
        [(method, payload)] = self.calls
        self.assertEqual(method, 'sendMessage')
        self.assertEqual(payload['text'], 'Current filter: 2022 2023')
        self.assertEqual(texts(payload['reply_markup']), [['2018', '✅ 2022', '✅ 2023'], ['2024'], ['All', 'Done']])
        self.assertEqual(payload['reply_markup']['inline_keyboard'][0][0]['callback_data'], 'filter_toggle:2018')
        self.assertEqual([b['callback_data'] for b in payload['reply_markup']['inline_keyboard'][-1]], ['filter_all', 'filter_done'])
        self.assertEqual(TABLE.puts, [])  # showing the menu must not change the filter

    def test_bare_filter_with_trailing_space_shows_menu(self):
        self.send_text('/filter ')
        self.assertEqual(self.calls[0][0], 'sendMessage')
        self.assertTrue(self.calls[0][1]['text'].startswith('Current filter: '))
        self.assertEqual(TABLE.puts, [])

    def test_shows_all_for_missing_empty_or_all_filter(self):
        for stored in (None, '', 'all'):
            with self.subTest(stored=stored):
                self.setUp()
                S3.top_level = ['2018']
                if stored is not None:
                    self.set_stored_filter(stored)
                self.send_text('/filter')
                self.assertEqual(self.calls[0][1]['text'], 'Current filter: all')
                self.assertEqual(texts(self.calls[0][1]['reply_markup']), [['2018'], ['All', 'Done']])

    def test_deeper_prefix_is_shown_but_not_ticked(self):
        S3.top_level = ['2018', '2022']
        self.set_stored_filter('2018/Switzerland 2022')
        self.send_text('/filter')
        self.assertEqual(self.calls[0][1]['text'], 'Current filter: 2018/Switzerland 2022')
        self.assertEqual(texts(self.calls[0][1]['reply_markup']), [['2018', '✅ 2022'], ['All', 'Done']])

    def test_skips_folders_with_spaces_or_too_long(self):
        S3.top_level = ['2018', 'Bing UHD', 'x' * 51]  # 'filter_toggle:' (14) + 51 = 65 bytes
        self.send_text('/filter')
        self.assertEqual(texts(self.calls[0][1]['reply_markup']), [['2018'], ['All', 'Done']])


if __name__ == '__main__':
    unittest.main()
