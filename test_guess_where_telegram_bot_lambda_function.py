import copy
import hashlib
import http
import io
import itertools
import json
import os
import sys
import types
import unittest
import time
from datetime import datetime, timezone
from decimal import Decimal
from unittest import mock


class NoSuchKey(Exception):
    pass


class ClientError(Exception):
    pass


class NotModified(ClientError):
    response = {'Error': {'Code': '304'}}


def etag(body):
    return f'"{hashlib.md5(body).hexdigest()}"'  # S3's ETag of a one-part upload, quotes included


class FakeS3:
    exceptions = types.SimpleNamespace(NoSuchKey=NoSuchKey)

    def __init__(self):
        self.objects, self.puts, self.downloads = {}, [], []
        self.photos = ['Photos/2018/Italy/Rome/1.jpg']

    def get_object(self, Bucket, Key, IfNoneMatch=None):
        if Key not in self.objects:
            raise NoSuchKey()
        if IfNoneMatch == etag(self.objects[Key]):
            raise NotModified()
        self.downloads.append(Key)
        return {'Body': io.BytesIO(self.objects[Key]), 'LastModified': datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc),
                'ETag': etag(self.objects[Key])}

    def put_object(self, Bucket, Key, Body):
        self.puts.append(Key)
        self.objects[Key] = Body.encode()
        return {'ETag': etag(self.objects[Key])}

    def get_paginator(self, name):
        return types.SimpleNamespace(paginate=self._paginate)

    def _paginate(self, Bucket, Prefix):
        return [{'Contents': [{'Key': k} for k in self.photos if k.startswith(Prefix)]}]

    def generate_presigned_url(self, client_method, Params):
        return f"https://example.invalid/{Params['Key']}"


class ConditionalCheckFailed(ClientError):
    response = {'Error': {'Code': 'ConditionalCheckFailedException'}}


class FakeTable:
    def __init__(self):
        # before_put: item key -> what another Lambda copy does between this copy's read and its save of that item
        self.items, self.puts, self.before_put = {}, [], {}

    def get_item(self, Key):
        item = self.items.get(Key['chat_id'])
        return {'Item': copy.deepcopy(item)} if item else {}  # a fresh copy per read, like DynamoDB

    def put_item(self, Item, **condition):
        hook = self.before_put.pop(Item['chat_id'], None)
        if hook:
            hook()
        # stands in for the bot's one condition: saved only if the version is still the one it read (none counts as 0)
        if condition and self.items.get(Item['chat_id'], {}).get('version', 0) != condition['ExpressionAttributeValues'][':version']:
            raise ConditionalCheckFailed()
        self.puts.append(Item)
        self.items[Item['chat_id']] = Item

    def delete_item(self, Key):
        self.items.pop(Key['chat_id'], None)


# The module under test calls SSM and reads env vars at import time, so fakes go in first.
S3, TABLE = FakeS3(), FakeTable()
ALLOWLIST = '/guess-where-telegram-bot/ALLOWED_CHAT_IDS'
SSM_VALUES = {
    '/guess-where-telegram-bot/TELEGRAM_BOT_TOKEN': 'TEST_TOKEN',
    '/guess-where-telegram-bot/WEBHOOK_SECRET_TOKEN': 'TEST_SECRET',
    ALLOWLIST: '123,456',  # read once at import, like the token
    '/guess-where-telegram-bot/OWNER_CHAT_ID': '555',
}


class ParameterNotFound(ClientError):
    pass


def _get_parameter(Name, WithDecryption=False):
    if Name not in SSM_VALUES:
        raise ParameterNotFound()
    return {'Parameter': {'Value': SSM_VALUES[Name]}}


_ssm = types.SimpleNamespace(get_parameter=_get_parameter)
_boto3 = types.ModuleType('boto3')
_boto3.client = lambda service, *a, **k: S3 if service == 's3' else _ssm
_boto3.resource = lambda *a, **k: types.SimpleNamespace(Table=lambda name: TABLE)
_botocore_client = types.ModuleType('botocore.client')
_botocore_client.Config = lambda **k: None
_botocore_exceptions = types.ModuleType('botocore.exceptions')
_botocore_exceptions.ClientError = ClientError
sys.modules.update({'boto3': _boto3, 'botocore': types.ModuleType('botocore'), 'botocore.client': _botocore_client,
                    'botocore.exceptions': _botocore_exceptions})
os.environ.update(S3_BUCKET='test-bucket', S3_BUCKET_PREFIX='Photos/')

import guess_where_telegram_bot_lambda_function as bot  # noqa: E402


def texts(keyboard):
    return [[b['text'] for b in row] for row in keyboard['inline_keyboard']]


def today():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')


def labels(*names):
    return {name: f'{name} (1)' for name in names}


class BotTestCase(unittest.TestCase):
    def setUp(self):
        S3.__init__()
        TABLE.__init__()
        bot.INVOICE_LINKS.clear()
        bot.PHOTOS.clear()  # each test starts as a fresh Lambda copy
        bot.TELEGRAM.clear()  # and has no connection to Telegram yet
        self.calls, self.fail_methods, self.fail_code, self.bad_photos = [], set(), 400, set()
        self.fail_body, self.broken_methods, self.connections = None, set(), []
        self.chats = {789: {'id': 789, 'type': 'private', 'first_name': 'Ana', 'username': 'stranger'}}
        test = self

        class FakeConnection:
            def __init__(self, host):
                self.host, self.requests, self.closed, self.reply = host, [], False, None
                test.connections.append(self)

            def request(self, verb, path, body, headers):
                method = path.rsplit('/', 1)[1]
                payload = json.loads(body)
                self.requests.append((verb, path, headers))
                test.calls.append((method, payload))
                if method in test.broken_methods:
                    raise ConnectionResetError(104, 'Connection reset by peer')
                rejected_photo = method == 'sendPhoto' and payload['photo'].removeprefix('https://example.invalid/') in test.bad_photos
                if method in test.fail_methods or rejected_photo:
                    refusal = {'ok': False, 'error_code': test.fail_code, 'description': 'Error'}
                    self.reply = test.fail_code, test.fail_body or json.dumps(refusal).encode()
                    return
                result = f"https://t.me/$invoice-{payload['payload']}" if method == 'createInvoiceLink' else {'message_id': 55}
                if method == 'getChat':
                    result = test.chats[payload['chat_id']]
                self.reply = 200, json.dumps({'ok': True, 'result': result}).encode()

            def getresponse(self):
                status, body = self.reply
                return types.SimpleNamespace(status=status, reason=http.HTTPStatus(status).phrase, read=lambda: body)

            def close(self):
                self.closed = True

        patcher = mock.patch('http.client.HTTPSConnection', FakeConnection)
        patcher.start()
        self.addCleanup(patcher.stop)
        clock = mock.patch('time.monotonic', side_effect=itertools.count(100.0, 19.8))  # every scan takes 19.8 s
        clock.start()
        self.addCleanup(clock.stop)

    def update(self, headers=None, **body):
        if headers is None:
            headers = {'x-telegram-bot-api-secret-token': 'TEST_SECRET'}
        return bot.lambda_handler({'headers': headers, 'body': json.dumps(body)}, None)

    def send_text(self, text):
        return self.update(message={'chat': {'id': 123}, 'text': text})

    def set_stored_filter(self, value):
        TABLE.items['123_filter'] = {'chat_id': '123_filter', 'filter': value}

    def cache_all(self):
        S3.objects['cache/all.json'] = json.dumps(S3.photos).encode()


class TypedFilterTest(BotTestCase):
    def test_typed_filter_building_cache_shows_progress_then_edits_it(self):
        self.send_text('/filter 2018/Switzerland')
        self.assertEqual(TABLE.items['123_filter']['filter'], '2018/Switzerland')
        self.assertEqual(S3.puts, ['cache/all.json'])  # one list for every filter
        self.assertEqual(self.calls[:2], [
            ('sendMessage', {'chat_id': 123, 'text': '⏳ Setting filter to 2018/Switzerland…'}),
            ('editMessageText', {'chat_id': 123, 'message_id': 55, 'text': 'Filter is set to 2018/Switzerland (0 photos, scanned in 19.8 s)'}),
        ])

    def test_typed_filter_with_existing_list_replies_once(self):
        S3.objects['cache/all.json'] = b'["Photos/2018/Italy/Rome/1.jpg", "Photos/2022/Italy/Bari/2.jpg"]'
        self.send_text('/filter 2018')
        self.assertEqual(S3.puts, [])
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 123, 'text': 'Filter is set to 2018 (1 photo, cached on 25 Dec 2026)'}))

    def test_photo_count_uses_thousands_separator(self):
        S3.photos = [f'Photos/2018/Italy/Rome/{i}.jpg' for i in range(1234)]
        self.send_text('/filter 2018')
        self.assertEqual(self.calls[1][1]['text'], 'Filter is set to 2018 (1,234 photos, scanned in 19.8 s)')

    def test_skip_without_photo_building_cache_sends_only_the_photo(self):
        self.send_text('/skip')
        self.assertEqual(S3.puts, ['cache/all.json'])
        self.assertEqual([method for method, _ in self.calls], ['sendPhoto'])


class SharedCacheTest(BotTestCase):
    def test_chats_with_the_same_filter_share_one_cache(self):
        self.send_text('/skip')
        self.update(message={'chat': {'id': 456}, 'text': '/skip'})
        self.assertEqual(S3.puts, ['cache/all.json'])  # built once, by the first chat
        self.assertEqual([payload['chat_id'] for method, payload in self.calls if method == 'sendPhoto'], [123, 456])

    def test_a_photo_dropped_by_one_chat_is_gone_for_the_other(self):
        S3.objects['cache/all.json'] = json.dumps(['Photos/2018/France/Paris/2.jpg', 'Photos/2018/Italy/Rome/1.jpg']).encode()
        self.bad_photos = {'Photos/2018/France/Paris/2.jpg'}
        with mock.patch('random.choice', side_effect=lambda seq: seq[0]), self.assertLogs(level='WARNING'):
            self.send_text('/skip')
        self.assertEqual(json.loads(S3.objects['cache/all.json']), ['Photos/2018/Italy/Rome/1.jpg'])

    def test_chats_with_different_filters_share_one_list(self):
        self.set_stored_filter('2018')
        self.send_text('/skip')
        self.update(message={'chat': {'id': 456}, 'text': '/skip'})
        self.assertEqual(S3.puts, ['cache/all.json'])

    def test_a_photo_dropped_under_any_filter_is_gone_for_all(self):
        S3.objects['cache/all.json'] = json.dumps(['Photos/2018/France/Paris/2.jpg', 'Photos/2018/Italy/Rome/1.jpg']).encode()
        self.set_stored_filter('2018 | France')
        self.bad_photos = {'Photos/2018/France/Paris/2.jpg'}
        with self.assertLogs(level='WARNING'):
            self.send_text('/skip')
        self.assertEqual(json.loads(S3.objects['cache/all.json']), ['Photos/2018/Italy/Rome/1.jpg'])


class PhotoListTest(BotTestCase):
    ROME, BARI = 'Photos/2018/Italy/Rome/1.jpg', 'Photos/2022/Italy/Bari/2.jpg'

    def sent_photos(self):
        return [payload['photo'].removeprefix('https://example.invalid/') for method, payload in self.calls if method == 'sendPhoto']

    def test_the_list_is_downloaded_once_per_lambda_copy(self):
        S3.objects['cache/all.json'] = json.dumps([self.ROME]).encode()
        self.send_text('/skip')
        self.send_text('/skip')
        self.assertEqual((S3.downloads, self.sent_photos()), (['cache/all.json'], [self.ROME, self.ROME]))

    def test_a_changed_list_is_downloaded_again(self):
        S3.objects['cache/all.json'] = json.dumps([self.ROME]).encode()
        self.send_text('/skip')
        S3.objects['cache/all.json'] = json.dumps([self.BARI]).encode()
        self.send_text('/skip')
        self.assertEqual((len(S3.downloads), self.sent_photos()), (2, [self.ROME, self.BARI]))

    def test_a_deleted_list_is_rebuilt_on_the_next_request(self):
        S3.objects['cache/all.json'] = json.dumps([self.ROME]).encode()
        self.send_text('/skip')
        del S3.objects['cache/all.json']  # the owner's step after a sync
        S3.photos = [self.BARI]
        self.send_text('/skip')
        self.assertEqual((S3.puts, self.sent_photos()), (['cache/all.json'], [self.ROME, self.BARI]))

    def test_a_filter_is_worked_out_once_per_list(self):
        S3.objects['cache/all.json'] = json.dumps([self.ROME, self.BARI]).encode()
        self.set_stored_filter('all | Italy')
        with mock.patch.object(bot, 'folder_country', wraps=bot.folder_country) as country:
            self.send_text('/skip')
            self.send_text('/skip')
        self.assertEqual(country.call_count, 2)  # once per photo in the list, not per request


class FilterMenuTest(BotTestCase):
    def test_bare_filter_shows_current_filter_and_year_buttons_with_counts(self):
        S3.photos = ['Photos/2018/Italy/Rome/1.jpg', 'Photos/2022/2022-06-16 - 1 - NRW - Köln/2.jpg', 'Photos/2022/2022-06-16 - 1 - NRW - Köln/3.jpg',
                     'Photos/2023/2023-05-18 - 1 - Italy - Desenzano del Garda/4.jpg', 'Photos/2024/2024-03-20 - 1 - Portugal - Faro/5.jpg']
        self.cache_all()
        self.set_stored_filter('2022 2023')
        self.send_text('/filter')
        [(method, payload)] = self.calls
        self.assertEqual(method, 'sendMessage')
        self.assertEqual(payload['text'], 'Current filter: 2022 2023')
        self.assertEqual(texts(payload['reply_markup']), [['2018 (1)', '✅ 2022 (2)'], ['✅ 2023 (1)', '2024 (1)'], ['All', 'Countries ▸', 'Done']])
        self.assertEqual(S3.puts, [])  # counted from the existing 'all' cache
        self.assertEqual(payload['reply_markup']['inline_keyboard'][0][0]['callback_data'], 'filter_toggle:2018')
        self.assertEqual([b['callback_data'] for b in payload['reply_markup']['inline_keyboard'][-1]], ['filter_all', 'filter_countries', 'filter_done'])
        self.assertEqual(TABLE.puts, [])  # showing the menu must not change the filter

    def test_bare_filter_with_trailing_space_shows_menu(self):
        self.cache_all()
        self.send_text('/filter ')
        self.assertEqual(self.calls[0][0], 'sendMessage')
        self.assertTrue(self.calls[0][1]['text'].startswith('Current filter: '))
        self.assertEqual(TABLE.puts, [])

    def test_shows_all_for_missing_empty_or_all_filter(self):
        for stored in (None, '', 'all'):
            with self.subTest(stored=stored):
                self.setUp()
                self.cache_all()
                if stored is not None:
                    self.set_stored_filter(stored)
                self.send_text('/filter')
                self.assertEqual(self.calls[0][1]['text'], 'Current filter: all')
                self.assertEqual(texts(self.calls[0][1]['reply_markup']), [['✅ 2018 (1)'], ['All', 'Countries ▸', 'Done']])

    def test_deeper_prefix_is_shown_but_not_ticked(self):
        S3.photos = ['Photos/2018/Italy/Rome/1.jpg', 'Photos/2022/2022-06-16 - 1 - NRW - Köln/2.jpg']
        self.cache_all()
        self.set_stored_filter('2018/Switzerland 2022')
        self.send_text('/filter')
        self.assertEqual(self.calls[0][1]['text'], 'Current filter: 2018/Switzerland 2022')
        self.assertEqual(texts(self.calls[0][1]['reply_markup']), [['2018 (1)', '✅ 2022 (1)'], ['All', 'Countries ▸', 'Done']])

    def test_skips_folders_with_spaces_or_too_long_and_loose_files(self):
        S3.photos = ['Photos/2018/Italy/Rome/1.jpg', 'Photos/Bing UHD/a/1.jpg', f"Photos/{'x' * 51}/a/1.jpg", 'Photos/loose.jpg']
        self.cache_all()  # 'filter_toggle:' (14) + 51 = 65 bytes
        self.send_text('/filter')  # no filter yet means all, so the one shown year is ticked
        self.assertEqual(texts(self.calls[0][1]['reply_markup']), [['✅ 2018 (1)'], ['All', 'Countries ▸', 'Done']])

    def test_counts_use_thousands_separator(self):
        S3.photos = [f'Photos/2018/Italy/Rome/{i}.jpg' for i in range(1234)]
        self.cache_all()
        self.send_text('/filter')
        self.assertEqual(texts(self.calls[0][1]['reply_markup'])[0], ['✅ 2018 (1,234)'])

    def test_menu_builds_the_all_cache_when_missing(self):
        self.send_text('/filter')
        self.assertEqual(S3.puts, ['cache/all.json'])
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 123, 'text': '⏳ Counting photos…'}))
        method, payload = self.calls[1]
        self.assertEqual((method, payload['chat_id'], payload['message_id'], payload['text']), ('editMessageText', 123, 55, 'Current filter: all'))
        self.assertEqual(texts(payload['reply_markup']), [['✅ 2018 (1)'], ['All', 'Countries ▸', 'Done']])


class FilterButtonsTest(BotTestCase):
    def menu(self, ticked=('2018', '2023')):
        return {'message_id': 77, 'chat': {'id': 123},
                'reply_markup': bot.filter_keyboard(labels('2018', '2022', '2023'), set(ticked))}

    def tap(self, data, message):
        return self.update(callback_query={'id': 'cb1', 'data': data, 'message': message})

    def test_toggle_flips_one_year_in_place(self):
        for data, expected in (('filter_toggle:2022', [['✅ 2018 (1)', '✅ 2022 (1)'], ['✅ 2023 (1)']]),
                               ('filter_toggle:2018', [['2018 (1)', '2022 (1)'], ['✅ 2023 (1)']])):
            with self.subTest(data=data):
                self.setUp()
                self.tap(data, self.menu())
                self.assertEqual(self.calls[0], ('answerCallbackQuery', {'callback_query_id': 'cb1'}))
                method, payload = self.calls[1]
                self.assertEqual(method, 'editMessageReplyMarkup')
                self.assertEqual((payload['chat_id'], payload['message_id']), (123, 77))
                self.assertEqual(texts(payload['reply_markup']), expected + [['All', 'Countries ▸', 'Done']])
                self.assertEqual(TABLE.puts, [])
                self.assertEqual(S3.puts, [])  # counts ride along in the labels, nothing is recounted

    def test_done_building_cache_shows_progress_then_result(self):
        response = self.tap('filter_done', self.menu())
        self.assertEqual(response['statusCode'], 200)
        self.assertEqual(TABLE.items['123_filter']['filter'], '2018 2023')
        self.assertEqual(S3.puts, ['cache/all.json'])
        self.assertEqual(self.calls[:3], [
            ('answerCallbackQuery', {'callback_query_id': 'cb1'}),
            ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': '⏳ Setting filter to 2018 2023…'}),
            ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': 'Filter is set to 2018 2023 (1 photo, scanned in 19.8 s)'}),
        ])

    def test_done_with_existing_list_edits_once(self):
        S3.objects['cache/all.json'] = b'["Photos/2022/Italy/Bari/2.jpg"]'
        self.tap('filter_done', self.menu())
        self.assertEqual(S3.puts, [])
        self.assertEqual(self.calls[:2], [
            ('answerCallbackQuery', {'callback_query_id': 'cb1'}),
            ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': 'Filter is set to 2018 2023 (0 photos, cached on 25 Dec 2026)'}),
        ])

    def test_done_with_nothing_ticked_keeps_menu(self):
        self.tap('filter_done', self.menu(ticked=()))
        self.assertEqual(self.calls, [('answerCallbackQuery', {'callback_query_id': 'cb1', 'text': 'Tick at least one year, or press All'})])
        self.assertEqual(TABLE.puts, [])

    def test_all_ticks_every_year_or_unticks_them_without_saving(self):
        for ticked, expected in ((('2018', '2023'), [['✅ 2018 (1)', '✅ 2022 (1)'], ['✅ 2023 (1)']]),
                                 ((), [['✅ 2018 (1)', '✅ 2022 (1)'], ['✅ 2023 (1)']]),
                                 (('2018', '2022', '2023'), [['2018 (1)', '2022 (1)'], ['2023 (1)']])):
            with self.subTest(ticked=ticked):
                self.setUp()
                self.tap('filter_all', self.menu(ticked))
                self.assertEqual(self.calls[0], ('answerCallbackQuery', {'callback_query_id': 'cb1'}))
                method, payload = self.calls[1]
                self.assertEqual((method, payload['chat_id'], payload['message_id']), ('editMessageReplyMarkup', 123, 77))
                self.assertEqual(texts(payload['reply_markup']), expected + [['All', 'Countries ▸', 'Done']])
                self.assertEqual(TABLE.puts, [])
                self.assertEqual(S3.puts, [])  # counts ride along in the labels, nothing is recounted

    def test_done_with_every_year_ticked_saves_all(self):
        self.tap('filter_done', self.menu(('2018', '2022', '2023')))
        self.assertEqual(TABLE.items['123_filter']['filter'], 'all')
        self.assertEqual(self.calls[-2], ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': 'Filter is set to all (1 photo, scanned in 19.8 s)'}))

    def test_expired_menu(self):
        for message in ({'message_id': 77, 'chat': {'id': 123}, 'date': 0}, None):
            with self.subTest(message=message):
                self.setUp()
                self.tap('filter_done', message)
                self.assertEqual(self.calls, [('answerCallbackQuery', {'callback_query_id': 'cb1', 'text': 'Menu expired, send /filter again'})])
                self.assertEqual(TABLE.puts, [])

    def test_telegram_errors_do_not_fail_the_update(self):
        self.fail_methods = {'answerCallbackQuery', 'editMessageText'}
        with self.assertLogs(level='WARNING') as logs:
            self.assertEqual(self.tap('filter_done', self.menu())['statusCode'], 200)
        self.assertEqual(TABLE.items['123_filter']['filter'], '2018 2023')
        self.assertEqual(len(logs.records), 3)  # answer + progress edit + final edit


class CountryFilterTest(BotTestCase):
    ROME = 'Photos/2018/Italy/Rome/1.jpg'
    PARIS = 'Photos/2018/France/Paris/2.jpg'
    GARDA = 'Photos/2023/2023-05-18 - 1 - Italy - Desenzano del Garda/3.jpg'
    TORTUGUERO = 'Photos/2023/2023-07-10 - 2 - Costa Rica - Tortuguero/4.jpg'
    FARO = 'Photos/2024/2024-03-20 - 1 - Portugal - Faro/5.jpg'
    PAGE = 'Pick countries for years: '

    def setUp(self):
        super().setUp()
        S3.photos = [self.ROME, self.PARIS, self.GARDA, self.TORTUGUERO, self.FARO]
        self.cache_all()

    def tap(self, data, message):
        return self.update(callback_query={'id': 'cb1', 'data': data, 'message': message})

    def year_menu(self, ticked):
        return {'message_id': 77, 'chat': {'id': 123}, 'reply_markup': bot.filter_keyboard(labels('2018', '2023', '2024'), set(ticked))}

    def country_menu(self, years, countries, ticked):
        return {'message_id': 77, 'chat': {'id': 123}, 'text': self.PAGE + years,
                'reply_markup': bot.country_keyboard(labels(*countries), set(ticked))}

    def test_typed_country_filter_keeps_only_those_countries(self):
        self.send_text('/filter 2018 2023 | italy, Costa Rica')
        self.assertEqual(bot.get_files('2018 2023 | italy, Costa Rica')[0], [self.ROME, self.GARDA, self.TORTUGUERO])
        self.assertEqual(self.calls[0][1]['text'], 'Filter is set to 2018 2023 | italy, Costa Rica (3 photos, cached on 25 Dec 2026)')
        self.assertEqual(S3.puts, [])  # worked out from the one list

    def test_typed_country_filter_across_all_years(self):
        self.send_text('/filter all | Italy')
        self.assertEqual(bot.get_files('all | Italy')[0], [self.ROME, self.GARDA])

    def test_year_screen_ticks_years_of_a_country_filter(self):
        self.set_stored_filter('2023 | Italy')
        self.send_text('/filter')
        self.assertEqual(self.calls[0][1]['text'], 'Current filter: 2023 | Italy')
        self.assertEqual(texts(self.calls[0][1]['reply_markup']), [['2018 (2)', '✅ 2023 (2)'], ['2024 (1)'], ['All', 'Countries ▸', 'Done']])

    def test_countries_button_lists_countries_of_ticked_years(self):
        self.tap('filter_countries', self.year_menu({'2023'}))
        self.assertEqual(self.calls[0], ('answerCallbackQuery', {'callback_query_id': 'cb1'}))
        method, payload = self.calls[1]
        self.assertEqual((method, payload['chat_id'], payload['message_id'], payload['text']), ('editMessageText', 123, 77, self.PAGE + '2023'))
        self.assertEqual(texts(payload['reply_markup']), [['Costa Rica (1)', 'Italy (1)'], ['◂ Years', 'All', 'Done']])
        self.assertEqual([b['callback_data'] for row in payload['reply_markup']['inline_keyboard'] for b in row],
                         ['filter_country:Costa Rica', 'filter_country:Italy', 'filter_years', 'filter_all_countries', 'filter_countries_done'])
        self.assertEqual(TABLE.puts, [])

    def test_countries_of_all_years_when_none_or_every_year_ticked(self):
        for ticked in ((), ('2018', '2023', '2024')):
            with self.subTest(ticked=ticked):
                self.setUp()
                self.tap('filter_countries', self.year_menu(ticked))
                self.assertEqual(self.calls[1][1]['text'], self.PAGE + 'all')
                self.assertEqual(texts(self.calls[1][1]['reply_markup']), [['Costa Rica (1)', 'France (1)'], ['Italy (2)', 'Portugal (1)'], ['◂ Years', 'All', 'Done']])

    def test_countries_of_current_filter_start_ticked(self):
        self.set_stored_filter('2023 | italy')
        self.tap('filter_countries', self.year_menu({'2023'}))
        self.assertEqual(texts(self.calls[1][1]['reply_markup'])[0], ['Costa Rica (1)', '✅ Italy (1)'])

    def test_skips_countries_that_cannot_be_buttons(self):
        S3.photos = [self.ROME, 'Photos/2018/Bosnia, Herzegovina/Sarajevo/1.jpg', 'Photos/2018/A|B/C/1.jpg', f"Photos/2018/{'x' * 50}/C/1.jpg"]
        self.cache_all()
        self.tap('filter_countries', self.year_menu({'2018'}))  # 'filter_country:' (15) + 50 = 65 bytes
        self.assertEqual(texts(self.calls[1][1]['reply_markup']), [['Italy (1)'], ['◂ Years', 'All', 'Done']])

    def test_years_button_goes_back_with_the_years_still_ticked(self):
        for years, expected in (('2023', [['2018 (2)', '✅ 2023 (2)'], ['2024 (1)']]), ('all', [['✅ 2018 (2)', '✅ 2023 (2)'], ['✅ 2024 (1)']])):
            with self.subTest(years=years):
                self.setUp()
                self.set_stored_filter('2023 | Italy')
                self.tap('filter_years', self.country_menu(years, ['Costa Rica', 'Italy'], {'Italy'}))
                self.assertEqual(self.calls[0], ('answerCallbackQuery', {'callback_query_id': 'cb1'}))
                method, payload = self.calls[1]
                self.assertEqual((method, payload['chat_id'], payload['message_id'], payload['text']),
                                 ('editMessageText', 123, 77, 'Current filter: 2023 | Italy'))
                self.assertEqual(texts(payload['reply_markup']), expected + [['All', 'Countries ▸', 'Done']])
                self.assertEqual((TABLE.puts, S3.puts), ([], []))  # nothing saved, nothing rebuilt

    def test_country_toggle_flips_one_country_in_place(self):
        self.tap('filter_country:Costa Rica', self.country_menu('2023', ['Costa Rica', 'Italy'], {'Italy'}))
        method, payload = self.calls[1]
        self.assertEqual((method, payload['chat_id'], payload['message_id']), ('editMessageReplyMarkup', 123, 77))
        self.assertEqual(texts(payload['reply_markup']), [['✅ Costa Rica (1)', '✅ Italy (1)'], ['◂ Years', 'All', 'Done']])
        self.assertEqual(TABLE.puts, [])

    def test_done_saves_years_and_countries(self):
        self.tap('filter_countries_done', self.country_menu('2023', ['Costa Rica', 'Italy'], {'Italy'}))
        self.assertEqual(TABLE.items['123_filter']['filter'], '2023 | Italy')
        self.assertEqual(self.calls[1], ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': 'Filter is set to 2023 | Italy (1 photo, cached on 25 Dec 2026)'}))

    def test_done_with_all_years(self):
        self.tap('filter_countries_done', self.country_menu('all', ['Costa Rica', 'France', 'Italy'], {'Italy', 'Costa Rica'}))
        self.assertEqual(TABLE.items['123_filter']['filter'], 'all | Costa Rica, Italy')

    def test_all_countries_ticks_every_country_or_unticks_them_without_saving(self):
        for ticked, expected in ((('Italy',), [['✅ Costa Rica (1)', '✅ France (1)'], ['✅ Italy (1)']]),
                                 ((), [['✅ Costa Rica (1)', '✅ France (1)'], ['✅ Italy (1)']]),
                                 (('Costa Rica', 'France', 'Italy'), [['Costa Rica (1)', 'France (1)'], ['Italy (1)']])):
            with self.subTest(ticked=ticked):
                self.setUp()
                self.tap('filter_all_countries', self.country_menu('2023', ['Costa Rica', 'France', 'Italy'], ticked))
                self.assertEqual(self.calls[0], ('answerCallbackQuery', {'callback_query_id': 'cb1'}))
                method, payload = self.calls[1]
                self.assertEqual((method, payload['chat_id'], payload['message_id']), ('editMessageReplyMarkup', 123, 77))
                self.assertEqual(texts(payload['reply_markup']), expected + [['◂ Years', 'All', 'Done']])
                self.assertEqual(TABLE.puts, [])

    def test_done_with_every_country_ticked_saves_only_the_years(self):
        self.tap('filter_countries_done', self.country_menu('2023', ['Costa Rica', 'Italy'], {'Costa Rica', 'Italy'}))
        self.assertEqual(TABLE.items['123_filter']['filter'], '2023')

    def test_done_with_nothing_ticked_keeps_menu(self):
        self.tap('filter_countries_done', self.country_menu('2023', ['Costa Rica', 'Italy'], ()))
        self.assertEqual(self.calls, [('answerCallbackQuery', {'callback_query_id': 'cb1', 'text': 'Tick at least one country, or press All'})])
        self.assertEqual(TABLE.puts, [])

    def test_expired_country_menu(self):
        menu = self.country_menu('2023', ['Italy'], {'Italy'})
        for message in ({**menu, 'text': 'something else'}, {k: v for k, v in menu.items() if k != 'reply_markup'}, None):
            with self.subTest(message=message):
                self.setUp()
                self.tap('filter_countries_done', message)
                self.assertEqual(self.calls, [('answerCallbackQuery', {'callback_query_id': 'cb1', 'text': 'Menu expired, send /filter again'})])
                self.assertEqual(TABLE.puts, [])


class PhotoTotalsTest(BotTestCase):
    def test_menus_count_the_list_once_per_lambda_copy(self):
        S3.photos = ['Photos/2018/Italy/Rome/1.jpg', 'Photos/2023/2023-07-10 - 2 - Costa Rica - Tortuguero/3.jpg']
        self.cache_all()
        with mock.patch.object(bot, 'count_photos', wraps=bot.count_photos) as count:
            self.send_text('/filter')
            self.update(callback_query={'id': 'cb1', 'data': 'filter_countries', 'message': {
                'message_id': 77, 'chat': {'id': 123}, 'reply_markup': bot.filter_keyboard(labels('2018', '2023'), {'2023'})}})
        self.assertEqual(count.call_count, 1)
        self.assertEqual(texts(self.calls[0][1]['reply_markup']), [['✅ 2018 (1)', '✅ 2023 (1)'], ['All', 'Countries ▸', 'Done']])
        self.assertEqual(texts(self.calls[-1][1]['reply_markup']), [['Costa Rica (1)'], ['◂ Years', 'All', 'Done']])

    def test_file_without_a_country_does_not_break_counting(self):
        S3.photos = ['Photos/2018/Italy/Rome/1.jpg', 'Photos/2018/loose.jpg']
        self.send_text('/filter')
        self.assertEqual(texts(self.calls[1][1]['reply_markup'])[0], ['✅ 2018 (1)'])


class AllowlistTest(BotTestCase):
    def private(self, chat_id):
        return f'This bot is private. Send this id to the owner: {chat_id}'

    def test_other_groups_get_their_id_and_nothing_else(self):
        for message in ({'text': '/skip'}, {'text': 'rome'}, {'text': '/filter'}, {'sticker': {'file_id': 'x'}}):
            with self.subTest(message=message):
                self.setUp()
                self.assertEqual(self.update(message={'chat': {'id': -100789}, **message})['statusCode'], 200)
                self.assertEqual(self.calls, [('sendMessage', {'chat_id': -100789, 'text': self.private(-100789)})])
                self.assertEqual((TABLE.puts, S3.puts), ([], []))

    def test_other_groups_button_taps_get_the_same_answer(self):
        self.update(callback_query={'id': 'cb1', 'data': 'hint_city', 'from': {'id': 789},
                                    'message': {'message_id': 77, 'chat': {'id': -100789}}})
        self.assertEqual(self.calls, [('answerCallbackQuery', {'callback_query_id': 'cb1', 'text': self.private(-100789)})])

    def test_list_is_read_once_not_per_message(self):
        with mock.patch.dict(SSM_VALUES, clear=False) as values:
            del values[ALLOWLIST]  # a per-message read would now find no list and turn everyone away
            self.send_text('/skip')
        self.assertEqual(self.calls[-1][0], 'sendPhoto')

    def test_list_parsing(self):
        for value, expected in ((' 123 , 456 ', {'123', '456'}), ('placeholder', set()), ('', set())):
            with self.subTest(value=value), mock.patch.dict(SSM_VALUES, {ALLOWLIST: value}):
                self.assertEqual(bot.load_allowed_chat_ids(), expected)

    def test_missing_list_lets_nobody_in(self):
        with mock.patch.dict(SSM_VALUES, clear=False) as values, self.assertLogs(level='ERROR'):
            del values[ALLOWLIST]
            self.assertEqual(bot.load_allowed_chat_ids(), set())
        TABLE.items['123_access'] = {'chat_id': '123_access', 'free_day': today(), 'free_used': 3}
        with mock.patch.object(bot, 'ALLOWED_CHAT_IDS', set()):
            self.send_text('/skip')
        self.assertEqual(self.calls[-1][1]['text'], bot.OUT_OF_PHOTOS_TEXT)  # beyond the daily free photos, the owner pays like anyone
        self.assertNotIn('sendPhoto', [method for method, _ in self.calls])

    def test_updates_without_a_chat_are_still_ignored(self):
        self.assertEqual(self.update(my_chat_member={'chat': {'id': 789}, 'new_chat_member': {'status': 'kicked'}})['statusCode'], 200)
        self.assertEqual(self.calls, [])


class PaymentTest(BotTestCase):
    STRANGER = 789
    MONTH = 30 * 24 * 3600

    def send(self, text, chat=STRANGER):
        return self.update(message={'chat': {'id': chat}, 'text': text})

    def give(self, **fields):
        TABLE.items[f'{self.STRANGER}_access'] = {'chat_id': f'{self.STRANGER}_access', **fields}

    def access(self):
        return TABLE.items.get(f'{self.STRANGER}_access', {})

    def used_up(self, **fields):
        self.give(free_day=today(), free_used=3, **fields)

    def pay(self, payload, stars, **extra):
        return self.update(message={'chat': {'id': self.STRANGER}, 'from': {'id': self.STRANGER, 'first_name': 'Ana', 'username': 'stranger'}, 'successful_payment': {
            'currency': 'XTR', 'total_amount': stars, 'invoice_payload': payload,
            'telegram_payment_charge_id': f'charge-{payload}', 'provider_payment_charge_id': '', **extra}})

    def methods(self):
        return [method for method, _ in self.calls]

    def texts_sent(self):
        return [payload['text'] for method, payload in self.calls if method == 'sendMessage']

    def day(self, timestamp):
        when = datetime.fromtimestamp(timestamp, timezone.utc)
        return f'{when.day} {when:%b %Y}'

    def test_stranger_out_of_free_photos_gets_the_offer_with_five_ways_to_pay(self):
        self.used_up()
        self.send('/skip')
        links = [payload for method, payload in self.calls if method == 'createInvoiceLink']
        self.assertEqual([(p['payload'], p['prices'][0]['amount'], p.get('subscription_period')) for p in links],
                         [('month', 500, 2592000), ('photos:5', 10, None), ('photos:10', 20, None), ('photos:50', 100, None), ('photos:100', 200, None)])
        self.assertTrue(all(p['currency'] == 'XTR' and p['provider_token'] == '' and len(p['prices']) == 1 for p in links))
        self.assertTrue(all(1 <= len(p['title']) <= 32 and 1 <= len(p['description']) <= 255 for p in links))  # Telegram's limits
        method, payload = self.calls[-1]
        self.assertEqual((method, payload['chat_id'], payload['text']), ('sendMessage', 789, bot.OUT_OF_PHOTOS_TEXT))
        self.assertEqual([[(b['text'], b['url']) for b in row] for row in payload['reply_markup']['inline_keyboard']], [
            [('⭐ 500 · 1 month, unlimited', 'https://t.me/$invoice-month')],
            [('⭐ 10 · 5 photos', 'https://t.me/$invoice-photos:5'), ('⭐ 20 · 10 photos', 'https://t.me/$invoice-photos:10')],
            [('⭐ 100 · 50 photos', 'https://t.me/$invoice-photos:50'), ('⭐ 200 · 100 photos', 'https://t.me/$invoice-photos:100')]])
        self.assertIn('⭐ 2 per photo', bot.PRICES_TEXT)
        self.assertEqual(TABLE.puts, [])
        self.assertNotIn('sendPhoto', self.methods())

    def test_invoice_links_are_created_once_per_lambda_copy(self):
        self.used_up()
        self.send('/skip')
        self.send('rome')
        self.assertEqual(self.methods().count('createInvoiceLink'), 5)

    def test_stranger_button_tap_gets_the_offer(self):
        self.used_up()
        self.update(callback_query={'id': 'cb1', 'data': 'hint_city', 'from': {'id': 789},
                                    'message': {'message_id': 77, 'chat': {'id': 789}}})
        self.assertEqual(self.calls[0], ('answerCallbackQuery', {'callback_query_id': 'cb1'}))
        self.assertEqual(self.texts_sent(), [bot.OUT_OF_PHOTOS_TEXT])

    def test_terms_and_paysupport_answer_everyone(self):
        self.send('/terms')
        self.assertEqual(self.calls, [('sendMessage', {'chat_id': 789, 'text': bot.TERMS_TEXT})])
        self.setUp()
        self.send('/paysupport')
        [text] = self.texts_sent()
        self.assertIn(bot.SUPPORT_CONTACT, text)
        self.assertIn('789', text)
        self.assertIn("Telegram support can't help", text)

    def test_pre_checkout_accepts_only_known_products_at_their_price(self):
        for payload, amount, currency, ok in (('photos:5', 10, 'XTR', True), ('month', 500, 'XTR', True), ('photos:5', 25, 'XTR', False),
                                              ('photos:7', 35, 'XTR', False), ('month', 500, 'EUR', False)):
            with self.subTest(payload=payload, amount=amount, currency=currency):
                self.setUp()
                self.update(pre_checkout_query={'id': 'pc1', 'from': {'id': 789}, 'currency': currency,
                                                'total_amount': amount, 'invoice_payload': payload})
                expected = {'pre_checkout_query_id': 'pc1', 'ok': ok}
                if not ok:
                    expected['error_message'] = bot.PRICE_CHANGED_TEXT
                self.assertEqual(self.calls, [('answerPreCheckoutQuery', expected)])

    def test_pack_payment_adds_photos_and_starts_the_game(self):
        self.pay('photos:10', 20)
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 789, 'text': '⭐ Thanks! 10 photos added.'}))
        self.assertEqual([method for method, payload in self.calls if payload.get('chat_id') == 789 and method.startswith('send')][-1], 'sendPhoto')
        self.assertEqual((self.access()['credits'], self.access()['free_used']), (10, 1))  # free photos come first
        self.assertEqual(self.access()['payments'], [{'charge_id': 'charge-photos:10', 'payload': 'photos:10', 'stars': 20, 'paid_at': mock.ANY}])

    def test_photos_count_down_and_the_last_one_can_still_be_answered(self):
        self.used_up(credits=1)
        self.send('/skip')
        self.assertEqual((self.methods(), self.access()['credits']), (['sendPhoto'], 0))
        self.send('rome')  # the open photo was paid for
        self.assertEqual(self.texts_sent(), ['✅ Correct!', "You've used all your pack photos and today's 3 free photos. Come back tomorrow, or get more now:\n" + bot.PRICES_TEXT])
        self.assertEqual(self.methods().count('sendPhoto'), 1)

    def test_out_of_photos_repeats_the_prices_and_terms(self):
        self.assertEqual(bot.OUT_OF_PHOTOS_TEXT.splitlines(), ["You've used today's 3 free photos. Come back tomorrow, or get more now:",
                                                               '⭐ 500 a month for unlimited photos (renews until you cancel), or a photo pack at ⭐ 2 per photo.',
                                                               'By paying you agree to the /terms.'])

    def test_out_of_photos_message_says_what_ran_out(self):
        for fields, expected in (({}, bot.OUT_OF_PHOTOS_TEXT), ({'credits': 0}, "You've used all your pack photos and today's 3 free photos. Come back tomorrow, or get more now:\n" + bot.PRICES_TEXT),
                                 ({'subscribed_until': int(time.time()) - 1, 'credits': 0}, "Your month has ended and today's 3 free photos are used. Come back tomorrow, or get more now:\n" + bot.PRICES_TEXT)):
            with self.subTest(fields=fields):
                self.setUp()
                self.used_up(**fields)
                self.send('/skip')
                self.assertEqual(self.texts_sent(), [expected])

    def test_a_rejected_photo_uses_no_photo(self):
        self.used_up(credits=2)
        S3.objects['cache/all.json'] = json.dumps(['Photos/2018/France/Paris/2.jpg', 'Photos/2018/Italy/Rome/1.jpg']).encode()
        self.bad_photos = {'Photos/2018/France/Paris/2.jpg'}
        with mock.patch('random.choice', side_effect=lambda seq: seq[0]), self.assertLogs(level='WARNING'):
            self.send('/skip')
        self.assertEqual(self.access()['credits'], 1)

    def test_month_gives_unlimited_photos_and_keeps_pack_photos(self):
        expiry = int(time.time()) + self.MONTH
        self.give(credits=5)
        self.pay('month', 500, is_recurring=True, is_first_recurring=True, subscription_expiration_date=expiry)
        self.assertEqual(self.texts_sent()[0], f'⭐ Thanks! Unlimited photos until {self.day(expiry)}.')
        self.send('/skip')
        self.assertEqual(self.methods().count('sendPhoto'), 2)
        self.assertEqual((self.access()['credits'], self.access()['subscribed_until']), (5, expiry))

    def test_renewal_extends_the_month_without_sending_a_photo(self):
        self.give(subscribed_until=int(time.time()) + 100)
        expiry = int(time.time()) + self.MONTH
        self.pay('month', 500, is_recurring=True, subscription_expiration_date=expiry)
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 789, 'text': f'⭐ Your month renewed: unlimited photos until {self.day(expiry)}.'}))
        self.assertNotIn('sendPhoto', self.methods())  # the owner's notice is the only other message
        self.assertEqual(self.access()['subscribed_until'], expiry)

    def test_expired_month_without_photos_gets_the_offer(self):
        self.used_up(subscribed_until=int(time.time()) - 1, credits=0)
        self.send('/skip')
        self.assertEqual(self.texts_sent(), ["Your month has ended and today's 3 free photos are used. Come back tomorrow, or get more now:\n" + bot.PRICES_TEXT])
        self.assertNotIn('sendPhoto', self.methods())

    def test_new_player_gets_3_free_photos_a_day(self):
        for guess in ('/skip', 'rome', 'rome', 'rome'):
            self.send(guess)
        self.assertEqual(self.methods().count('sendPhoto'), 3)
        self.assertEqual(self.texts_sent()[-1], bot.OUT_OF_PHOTOS_TEXT)  # the third one could still be answered
        self.assertEqual((self.access()['free_day'], self.access()['free_used']), (today(), 3))

    def test_free_photos_reset_the_next_day(self):
        self.give(free_day='2000-01-01', free_used=3)
        self.send('/skip')
        self.assertEqual(self.methods(), ['sendPhoto', 'getChat', 'sendMessage'])
        self.assertEqual((self.access()['free_day'], self.access()['free_used']), (today(), 1))

    def test_free_photos_come_before_pack_photos(self):
        self.give(credits=5)
        self.send('/skip')
        self.assertEqual((self.access()['credits'], self.access()['free_used']), (5, 1))

    def test_month_uses_no_free_photos(self):
        self.give(subscribed_until=int(time.time()) + 1000)
        self.send('/skip')
        self.assertEqual(self.methods(), ['sendPhoto'])
        self.assertNotIn('free_used', self.access())

    def test_owner_is_told_about_each_payment(self):
        expiry = int(time.time()) + self.MONTH
        for args, extra, expected in (
                (('photos:10', 20), {}, '⭐ New payment: 20 Stars for 10 photos from @stranger (789).\nRefund: /refund 789 charge-photos:10'),
                (('month', 500), {'is_recurring': True, 'is_first_recurring': True, 'subscription_expiration_date': expiry},
                 '⭐ New payment: 500 Stars for 1 month from @stranger (789).\nRefund: /refund 789 charge-month'),
                (('month', 500), {'is_recurring': True, 'subscription_expiration_date': expiry},
                 '⭐ Renewal: 500 Stars for 1 month from @stranger (789).\nRefund: /refund 789 charge-month')):
            with self.subTest(args=args, extra=extra):
                self.setUp()
                self.pay(*args, **extra)
                self.assertIn(('sendMessage', {'chat_id': 555, 'text': expected}), self.calls)

    def test_owner_notice_names_payers_without_a_username(self):
        self.update(message={'chat': {'id': 789}, 'from': {'id': 789, 'first_name': 'Ana'}, 'successful_payment': {
            'currency': 'XTR', 'total_amount': 10, 'invoice_payload': 'photos:5', 'telegram_payment_charge_id': 'c1', 'provider_payment_charge_id': ''}})
        self.assertIn(('sendMessage', {'chat_id': 555, 'text': '⭐ New payment: 10 Stars for 5 photos from Ana (789).\nRefund: /refund 789 c1'}), self.calls)

    def test_without_an_owner_payments_work_without_a_notice(self):
        with mock.patch.object(bot, 'OWNER_CHAT_ID', None):
            self.pay('photos:10', 20)
        self.assertEqual([payload['chat_id'] for method, payload in self.calls if method == 'sendMessage'], [789])
        self.assertEqual(self.access()['credits'], 10)  # the first photo was a free one

    FREE_PLAY = "🆓 Free play: @stranger (789) got today's first free photo."

    def owner_texts(self):
        return [payload['text'] for method, payload in self.calls if method == 'sendMessage' and payload['chat_id'] == 555]

    def test_owner_is_told_about_the_first_free_photo_of_each_day(self):
        for guess in ('/skip', 'rome', 'rome'):
            self.send(guess)
        self.assertEqual(self.owner_texts(), [self.FREE_PLAY])
        self.assertEqual([payload for method, payload in self.calls if method == 'getChat'], [{'chat_id': 789}])
        self.setUp()
        self.give(free_day='2000-01-01', free_used=3)
        self.send('/skip')
        self.assertEqual(self.owner_texts(), [self.FREE_PLAY])

    def test_free_play_notice_names_players_without_a_username(self):
        self.chats[789] = {'id': 789, 'type': 'private', 'first_name': 'Ana'}
        self.send('/skip')
        self.assertEqual(self.owner_texts(), ["🆓 Free play: Ana (789) got today's first free photo."])

    def test_free_play_notice_survives_a_failed_name_lookup(self):
        self.fail_methods = {'getChat'}
        with self.assertLogs(level='WARNING'):
            self.send('/skip')
        self.assertEqual(self.owner_texts(), ["🆓 Free play: someone (789) got today's first free photo."])
        self.assertEqual(self.access()['free_used'], 1)

    def test_no_free_play_notice_for_packs_months_the_allowlist_or_without_an_owner(self):
        for setup, chat in ((lambda: self.used_up(credits=5), 789), (lambda: self.give(subscribed_until=int(time.time()) + 1000), 789),
                            (lambda: None, 123)):
            with self.subTest(chat=chat):
                self.setUp()
                setup()
                self.send('/skip', chat=chat)
                self.assertIn('sendPhoto', self.methods())
                self.assertEqual(self.owner_texts(), [])
        self.setUp()
        with mock.patch.object(bot, 'OWNER_CHAT_ID', None):
            self.send('/skip')
        self.assertEqual(self.methods(), ['sendPhoto'])

    def test_owner_id_parsing(self):
        for value, expected in (('555', 555), (' 555 ', 555), ('placeholder', None), ('', None)):
            with self.subTest(value=value), mock.patch.dict(SSM_VALUES, {'/guess-where-telegram-bot/OWNER_CHAT_ID': value}):
                self.assertEqual(bot.load_owner_chat_id(), expected)
        with mock.patch.dict(SSM_VALUES, clear=False) as values, self.assertLogs(level='WARNING'):
            del values['/guess-where-telegram-bot/OWNER_CHAT_ID']
            self.assertIsNone(bot.load_owner_chat_id())

    PACK = {'charge_id': 'c-pack', 'payload': 'photos:10', 'stars': 20, 'paid_at': 1}
    MONTH_PAID = {'charge_id': 'c-month', 'payload': 'month', 'stars': 500, 'paid_at': 1}

    def refund(self, args, chat=555):
        return self.update(message={'chat': {'id': chat}, 'text': f'/refund {args}'.strip()})

    def owner_replies(self):
        return [payload['text'] for method, payload in self.calls if method == 'sendMessage' and payload['chat_id'] == 555]

    def test_owner_refunds_a_pack_and_takes_its_photos_back(self):
        self.give(credits=7, payments=[dict(self.PACK)])
        self.refund('789 c-pack')
        self.assertIn(('refundStarPayment', {'user_id': 789, 'telegram_payment_charge_id': 'c-pack'}), self.calls)
        self.assertIn(('sendMessage', {'chat_id': 789, 'text': 'Your payment of 20 Stars was refunded.'}), self.calls)
        self.assertEqual(self.owner_replies(), ['✅ Refunded 20 Stars to 789. Took back 7 of 10 photos.'])
        self.assertEqual((self.access()['credits'], self.access()['payments'][0]['refunded']), (0, True))

    def test_owner_refunds_a_month_and_ends_it(self):
        self.give(subscribed_until=int(time.time()) + 1000, payments=[dict(self.MONTH_PAID)])
        self.refund('789 c-month')
        self.assertIn(('refundStarPayment', {'user_id': 789, 'telegram_payment_charge_id': 'c-month'}), self.calls)
        self.assertIn(('editUserStarSubscription', {'user_id': 789, 'telegram_payment_charge_id': 'c-month', 'is_canceled': True}), self.calls)
        self.assertEqual(self.owner_replies(), ["✅ Refunded 500 Stars to 789. The month ended and won't renew."])
        self.assertLessEqual(self.access()['subscribed_until'], time.time())

    def test_refund_problems_change_nothing(self):
        refunded = dict(self.PACK, refunded=True)
        for args, payments, fail, expected in (
                ('789 nope', [self.PACK], set(), 'No payment nope for chat 789.'),
                ('789 c-pack', [refunded], set(), 'Payment c-pack was already refunded.'),
                ('', [self.PACK], set(), 'Usage: /refund <chat id> <charge id>'),
                ('789', [self.PACK], set(), 'Usage: /refund <chat id> <charge id>'),
                ('x c-pack', [self.PACK], set(), 'Usage: /refund <chat id> <charge id>'),
                ('789 c-pack', [self.PACK], {'refundStarPayment'}, "Telegram didn't refund c-pack: Error")):
            with self.subTest(args=args, fail=fail):
                self.setUp()
                self.give(credits=7, payments=[dict(p) for p in payments])
                before = json.dumps(self.access(), sort_keys=True)
                self.fail_methods = fail
                self.refund(args)
                self.assertEqual(self.owner_replies(), [expected])
                self.assertEqual(json.dumps(self.access(), sort_keys=True), before)
                self.assertNotIn(789, [payload['chat_id'] for method, payload in self.calls if method == 'sendMessage'])

    def test_a_refusal_without_telegram_details_shows_the_http_reason(self):
        self.give(credits=7, payments=[dict(self.PACK)])
        self.fail_methods, self.fail_code, self.fail_body = {'refundStarPayment'}, 502, b'<html>Bad Gateway</html>'
        self.refund('789 c-pack')
        self.assertEqual(self.owner_replies(), ["Telegram didn't refund c-pack: Bad Gateway"])

    def test_only_the_owner_can_refund(self):
        self.give(credits=7, payments=[dict(self.PACK)])
        self.refund('789 c-pack', chat=123)
        self.assertNotIn('refundStarPayment', self.methods())
        self.assertEqual(self.access()['credits'], 7)

    def test_allowlisted_chats_play_free(self):
        self.send('/skip', chat=123)
        self.assertEqual(self.methods(), ['sendPhoto'])
        self.assertNotIn('123_access', TABLE.items)

    def test_a_resent_payment_counts_once(self):
        # the first photo after the payment fails, so Telegram resends the payment
        self.used_up()
        self.fail_methods, self.fail_code = {'sendPhoto'}, 500
        with self.assertRaises(bot.TelegramError):
            self.pay('photos:10', 20)
        self.fail_methods = set()
        self.calls.clear()
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.pay('photos:10', 20)['statusCode'], 200)
        self.assertEqual((self.access()['credits'], len(self.access()['payments'])), (10, 1))
        self.assertEqual(self.calls, [])  # no second thanks, owner notice or photo

    def test_two_copies_of_a_payment_at_once_count_once(self):
        self.used_up()
        TABLE.before_put['789_access'] = lambda: self.pay('photos:10', 20)
        with self.assertLogs(level='WARNING'):
            self.pay('photos:10', 20)
        self.assertEqual((self.access()['credits'], len(self.access()['payments'])), (9, 1))  # one photo came with the payment
        self.assertEqual((self.texts_sent().count('⭐ Thanks! 10 photos added.'), self.methods().count('sendPhoto')), (1, 1))

    def test_a_payment_saved_while_a_photo_is_counted_is_kept(self):
        self.used_up(credits=1)
        TABLE.before_put['789_access'] = lambda: self.pay('photos:10', 20)
        self.send('/skip')
        self.assertEqual((self.access()['credits'], len(self.access().get('payments', []))), (10, 1))

    def test_a_photo_counted_while_a_payment_is_saved_is_kept(self):
        self.used_up(credits=1)
        TABLE.before_put['789_access'] = lambda: self.send('/skip')
        self.pay('photos:10', 20)
        self.assertEqual((self.access()['credits'], len(self.access()['payments'])), (10, 1))

    def test_a_refund_saved_while_a_photo_is_counted_is_kept(self):
        self.used_up(credits=7, payments=[dict(self.PACK)])
        TABLE.before_put['789_access'] = lambda: self.refund('789 c-pack')
        self.send('/skip')
        self.assertEqual((self.access()['credits'], self.access()['payments'][0].get('refunded')), (0, True))

    def test_saving_gives_up_when_the_record_keeps_changing(self):
        self.used_up(credits=1)

        def keep_changing():
            TABLE.items['789_access'] = {**self.access(), 'version': self.access().get('version', 0) + 1}
            TABLE.before_put['789_access'] = keep_changing
        TABLE.before_put['789_access'] = keep_changing
        with self.assertRaises(ConditionalCheckFailed):  # the update fails, so Telegram resends it later
            self.pay('photos:10', 20)
        self.assertEqual((self.access()['credits'], self.texts_sent()), (1, []))


class TelegramConnectionTest(BotTestCase):
    def setUp(self):
        super().setUp()
        clock = mock.patch('time.time', return_value=1000.0)
        self.clock = clock.start()
        self.addCleanup(clock.stop)

    def test_calls_go_to_the_bot_api(self):
        self.send_text('/skip')
        connection, = self.connections
        self.assertEqual(connection.host, 'api.telegram.org')
        self.assertEqual(connection.requests, [('POST', f'/bot{bot.TELEGRAM_BOT_TOKEN}/sendPhoto', {'Content-Type': 'application/json'})])

    def test_calls_within_a_minute_share_one_connection(self):
        self.send_text('/filter 2018')  # progress message, its edit, then the photo
        self.clock.return_value = 1060.0
        self.send_text('/skip')
        connection, = self.connections
        self.assertEqual(len(connection.requests), len(self.calls))
        self.assertEqual([method for method, _ in self.calls].count('sendPhoto'), 2)
        self.assertFalse(connection.closed)

    def test_a_connection_idle_over_a_minute_is_replaced(self):
        # it may have gone stale while this Lambda copy was frozen
        self.send_text('/skip')
        self.clock.return_value = 1060.1
        self.send_text('/skip')
        old, new = self.connections
        self.assertTrue(old.closed)
        self.assertEqual(len(old.requests), 1)  # only the first photo
        self.assertFalse(new.closed)

    def test_a_broken_connection_is_replaced_and_the_call_not_resent(self):
        self.broken_methods = {'sendPhoto'}
        with self.assertRaises(ConnectionResetError):
            self.send_text('/skip')
        self.assertEqual([method for method, _ in self.calls], ['sendPhoto'])  # Telegram may have sent the photo already
        self.broken_methods = set()
        self.send_text('/skip')
        old, new = self.connections
        self.assertTrue(old.closed)
        self.assertEqual(len(new.requests), 1)


class PhotoLogTest(BotTestCase):
    def test_photo_links_stay_out_of_the_logs(self):
        # a presigned link opens the photo for an hour, for anyone who reads the logs
        with self.assertLogs(level='INFO') as logs:
            self.send_text('/skip')
        self.assertIn('Photos/2018/Italy/Rome/1.jpg', '\n'.join(logs.output))
        self.assertNotIn('https://', '\n'.join(logs.output))


class WebhookSecretTest(BotTestCase):
    def assert_rejected(self, response):
        self.assertEqual(response['statusCode'], 403)
        self.assertEqual(self.calls, [])
        self.assertEqual(TABLE.puts, [])

    def test_rejects_update_without_or_with_wrong_secret(self):
        for headers in ({}, {'x-telegram-bot-api-secret-token': 'WRONG'}, {'x-telegram-bot-api-secret-token': 'ü'}):
            with self.subTest(headers=headers):
                self.setUp()
                self.assert_rejected(self.update(headers=headers, message={'chat': {'id': 123}, 'text': '/skip'}))

    def test_rejects_event_without_headers_or_body(self):
        self.assert_rejected(bot.lambda_handler({'body': 'not json'}, None))

    def test_rejects_terraform_placeholder_as_secret(self):
        with mock.patch.object(bot, 'WEBHOOK_SECRET_TOKEN', 'placeholder'):
            self.assert_rejected(self.update(headers={'x-telegram-bot-api-secret-token': 'placeholder'},
                                             message={'chat': {'id': 123}, 'text': '/skip'}))


class RandomPhotoTest(BotTestCase):
    ROME = 'Photos/2018/Italy/Rome/1.jpg'
    PARIS = 'Photos/2018/France/Paris/2.jpg'
    LYON = 'Photos/2018/France/Lyon/3.jpg'
    NICE = 'Photos/2018/France/Nice/4.jpg'

    def setUp(self):
        super().setUp()
        self.set_stored_filter('all')
        first = mock.patch('random.choice', side_effect=lambda seq: seq[0])  # deterministic: always the first left
        first.start()
        self.addCleanup(first.stop)

    def cache(self, files):
        S3.objects['cache/all.json'] = json.dumps(files).encode()

    def sent_photos(self):
        return [payload['photo'].removeprefix('https://example.invalid/') for method, payload in self.calls if method == 'sendPhoto']

    def test_skips_photo_telegram_rejects_and_drops_it_from_cache(self):
        self.cache([self.PARIS, self.ROME])
        self.bad_photos = {self.PARIS}
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.send_text('/skip')['statusCode'], 200)
        self.assertEqual(self.sent_photos(), [self.PARIS, self.ROME])
        self.assertEqual(json.loads(S3.objects['cache/all.json']), [self.ROME])
        self.assertEqual(TABLE.items['123'], {'chat_id': '123', 'city': 'rome', 'country': 'italy', 'key': self.ROME})

    def test_a_dropped_photo_leaves_the_menu_totals(self):
        self.cache([self.PARIS, self.ROME])
        self.send_text('/filter')  # counted before the drop
        self.bad_photos = {self.PARIS}
        with self.assertLogs(level='WARNING'):
            self.send_text('/skip')
        self.send_text('/filter')
        self.assertEqual(texts(self.calls[-1][1]['reply_markup'])[0], ['✅ 2018 (1)'])

    def test_gives_up_after_three_rejected_photos_without_saving_an_answer(self):
        self.cache([self.PARIS, self.LYON, self.NICE, self.ROME])
        self.bad_photos = {self.PARIS, self.LYON, self.NICE, self.ROME}
        with self.assertLogs(level='WARNING'):
            self.send_text('/skip')
        self.assertEqual(self.sent_photos(), [self.PARIS, self.LYON, self.NICE])
        self.assertEqual(json.loads(S3.objects['cache/all.json']), [self.ROME])
        self.assertNotIn('123', TABLE.items)
        self.assertEqual(self.calls[-1], ('sendMessage', {'chat_id': 123, 'text': "Couldn't send a photo, try /skip again"}))

    def test_filter_without_photos_replies_instead_of_crashing(self):
        self.set_stored_filter('2030')
        self.assertEqual(self.send_text('/skip')['statusCode'], 200)
        self.assertEqual(self.calls, [('sendMessage', {'chat_id': 123, 'text': 'No photos match the filter 2030. Change it with /filter.'})])

    def test_rejecting_every_photo_left_says_no_photos(self):
        self.cache([self.PARIS])
        self.bad_photos = {self.PARIS}
        with self.assertLogs(level='WARNING'):
            self.send_text('/skip')
        self.assertEqual(json.loads(S3.objects['cache/all.json']), [])
        self.assertEqual(self.calls[-1], ('sendMessage', {'chat_id': 123, 'text': 'No photos match the filter all. Change it with /filter.'}))

    def test_other_telegram_errors_still_raise(self):
        self.cache([self.ROME])
        self.fail_methods, self.fail_code = {'sendPhoto'}, 500
        with self.assertRaises(bot.TelegramError):
            self.send_text('/skip')
        self.assertEqual(json.loads(S3.objects['cache/all.json']), [self.ROME])

    def test_cache_build_keeps_only_images(self):
        S3.photos = ['Photos/2018/Italy/Rome/a.JPG', 'Photos/2018/Italy/Rome/b.jpeg', 'Photos/2018/Italy/Rome/c.png',
                     'Photos/2018/Italy/Rome/d.MOV', 'Photos/2018/Italy/Rome/e.mp4', 'Photos/2018/Italy/Rome/f.aac']
        self.send_text('/filter 2018')
        self.assertEqual(json.loads(S3.objects['cache/all.json']), S3.photos[:3])
        self.assertEqual(self.calls[1][1]['text'], 'Filter is set to 2018 (3 photos, scanned in 19.8 s)')


class UnhandledUpdateTest(BotTestCase):
    def test_ignores_updates_it_does_not_handle(self):
        for body in ({'edited_message': {'chat': {'id': 123}, 'text': 'rome'}},
                     {'my_chat_member': {'chat': {'id': 123}, 'new_chat_member': {'status': 'kicked'}}},
                     {'message': {'chat': {'id': 123}, 'video': {'file_id': 'x'}}},
                     {'message': {'chat': {'id': 123}, 'new_chat_members': [{'id': 1}]}}):
            with self.subTest(body=body):
                self.setUp()
                self.assertEqual(self.update(**body)['statusCode'], 200)
                self.assertEqual(self.calls, [])
                self.assertEqual(TABLE.puts, [])

    def test_asks_for_text_when_guess_is_sticker_photo_or_voice(self):
        for media in ('sticker', 'photo', 'voice'):
            with self.subTest(media=media):
                self.setUp()
                TABLE.items['123'] = {'chat_id': '123', 'city': 'rome', 'country': 'italy'}
                self.assertEqual(self.update(message={'chat': {'id': 123}, media: {'file_id': 'x'}})['statusCode'], 200)
                self.assertEqual(self.calls, [('sendMessage', {'chat_id': 123, 'text': 'Send your guess as text'})])
                self.assertIn('123', TABLE.items)  # the open question is not used up


class HintAndSkipTest(BotTestCase):
    NO_PHOTO = 'No photo is open. Send /skip to get one!'

    def open_photo(self, city, country):
        TABLE.items['123'] = {'chat_id': '123', 'city': city, 'country': country}

    def tap(self, data):
        return self.update(callback_query={'id': 'cb1', 'data': data,
                                           'message': {'message_id': 77, 'chat': {'id': 123}, 'reply_markup': {'inline_keyboard': []}}})

    def test_hint_buttons_and_commands_show_masked_names(self):
        for label, expected in (('💡 City Hint', 'City: S _ _ _ _ _ _ _ _ _ _'), ('/city', 'City: S _ _ _ _ _ _ _ _ _ _'),
                                ('💡 Country Hint', 'Country: S _ _ _ _ _ _ _'), ('/country', 'Country: S _ _ _ _ _ _ _'),
                                ('💡 Both Hints', 'City: S _ _ _ _ _ _ _ _ _ _\nCountry: S _ _ _ _ _ _ _'),
                                ('/both', 'City: S _ _ _ _ _ _ _ _ _ _\nCountry: S _ _ _ _ _ _ _')):
            with self.subTest(label=label):
                self.setUp()
                self.open_photo('saarbrücken', 'saarland')
                self.assertEqual(self.send_text(label)['statusCode'], 200)
                self.assertEqual(self.calls, [('sendMessage', {'chat_id': 123, 'text': expected})])
                self.assertIn('123', TABLE.items)  # a hint doesn't close the question

    def test_hint_buttons_and_commands_without_open_photo(self):
        for label in ('💡 City Hint', '💡 Country Hint', '💡 Both Hints', '/city', '/country', '/both'):
            with self.subTest(label=label):
                self.setUp()
                self.send_text(label)
                self.assertEqual(self.calls, [('sendMessage', {'chat_id': 123, 'text': self.NO_PHOTO})])

    def test_hint_keeps_word_breaks_and_punctuation(self):
        for city, expected in (('rothenburg ob der tauber', 'City: R _ _ _ _ _ _ _ _ _  O _  D _ _  T _ _ _ _ _'),
                               ('baden-baden', 'City: B _ _ _ _ - _ _ _ _ _')):
            with self.subTest(city=city):
                self.setUp()
                self.open_photo(city, 'germany')
                self.send_text('💡 City Hint')
                self.assertEqual(self.calls[-1][1]['text'], expected)

    def hints(self, label, taps):
        for _ in range(taps):
            self.send_text(label)
        return [payload['text'] for method, payload in self.calls if method == 'sendMessage']

    def test_each_tap_shows_one_more_letter_up_to_half(self):
        self.open_photo('rome', 'italy')
        self.assertEqual(self.hints('💡 City Hint', 3), ['City: R _ _ _', 'City: R o _ _', 'City: R o _ _\nNo more city hints. Try 🏙️ Choose City or ⏭️ Skip.'])

    def test_long_names_stop_at_half_their_letters(self):
        # 21 letters: the 4 word starts plus 6 more from the left
        self.open_photo('rothenburg ob der tauber', 'germany')
        texts = self.hints('/city', 8)
        self.assertEqual(texts[6], 'City: R o t h e n b _ _ _  O _  D _ _  T _ _ _ _ _')
        self.assertEqual(texts[7], texts[6] + '\nNo more city hints. Try 🏙️ Choose City or ⏭️ Skip.')

    def test_punctuation_is_skipped_when_revealing(self):
        self.open_photo('baden-baden', 'germany')
        self.assertEqual(self.hints('/city', 6)[4:], ['City: B a d e n - _ _ _ _ _', 'City: B a d e n - _ _ _ _ _\nNo more city hints. Try 🏙️ Choose City or ⏭️ Skip.'])

    def test_city_and_country_hints_count_separately(self):
        self.open_photo('rome', 'italy')
        self.send_text('💡 City Hint')
        self.assertEqual(self.hints('💡 Both Hints', 3), [
            'City: R _ _ _', 'City: R o _ _\nCountry: I _ _ _ _', 'City: R o _ _\nCountry: I t _ _ _',
            'City: R o _ _\nCountry: I t _ _ _\nNo more city or country hints. Try 🏙️ Choose City, 🌍 Choose Country or ⏭️ Skip.'])

    def test_old_hint_menu_buttons_point_to_the_keyboard(self):
        # "Which hint?" menus sent before the change stay in chats
        for data in ('hint_city', 'hint_country', 'hint_both', 'hint_choose'):
            with self.subTest(data=data):
                self.setUp()
                self.open_photo('paris', 'france')
                self.assertEqual(self.tap(data)['statusCode'], 200)
                self.assertEqual(self.calls, [('answerCallbackQuery', {'callback_query_id': 'cb1',
                                                                       'text': 'This menu is gone. Use the buttons under the text field.'})])

    def test_skip_reveals_answer_and_sends_next_photo(self):
        self.open_photo('paris', 'france')
        self.set_stored_filter('all')
        self.send_text('/skip')
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 123, 'text': '⏭️ Skipped. It was Paris in France'}))
        self.assertEqual([method for method, _ in self.calls[1:]], ['sendPhoto'])
        self.assertEqual(TABLE.items['123'], {'chat_id': '123', 'city': 'rome', 'country': 'italy', 'key': 'Photos/2018/Italy/Rome/1.jpg'})

    def test_skip_without_open_photo_just_sends_one(self):
        self.send_text('/skip')
        self.assertEqual([method for method, _ in self.calls], ['sendPhoto'])
        self.assertNotIn('123_score', TABLE.items)

    def test_start_works_like_skip(self):
        self.send_text('/start')
        self.assertEqual([method for method, _ in self.calls], ['sendPhoto'])
        self.setUp()
        self.open_photo('paris', 'france')
        self.send_text('/start')
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 123, 'text': '⏭️ Skipped. It was Paris in France'}))
        self.assertEqual([method for method, _ in self.calls[1:]], ['sendPhoto'])
        self.assertEqual(TABLE.items['123_score']['skipped'], 1)

    def test_random_is_no_longer_a_command(self):
        self.send_text('/random')
        self.assertEqual(self.calls, [('sendMessage', {'chat_id': 123, 'text': self.NO_PHOTO})])


class ScoreTest(BotTestCase):
    def open_photo(self, city, country):
        TABLE.items['123'] = {'chat_id': '123', 'city': city, 'country': country}

    def set_score(self, **fields):
        TABLE.items['123_score'] = {'chat_id': '123_score', **fields}

    def score(self):
        return {k: v for k, v in TABLE.items['123_score'].items() if k != 'chat_id'}

    def test_correct_city_counts_and_grows_streak(self):
        self.open_photo('rome', 'italy')
        self.send_text('rome')
        self.open_photo('paris', 'france')
        self.send_text('paris')
        self.assertEqual([payload['text'] for method, payload in self.calls if method == 'sendMessage'], ['✅ Correct!', '✅ Correct! 🔥 2 in a row, new best!'])
        self.assertEqual(self.score(), {'city_choice': 0, 'choice': 0, 'hint': 0, 'city': 2, 'country': 0, 'wrong': 0, 'skipped': 0, 'streak': 2, 'best_streak': 2})

    def test_country_guess_counts_as_country(self):
        self.open_photo('rome', 'italy')
        self.send_text('italy')
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 123, 'text': '✅ Correct! City was Rome'}))
        self.assertEqual(self.score(), {'city_choice': 0, 'choice': 0, 'hint': 0, 'city': 0, 'country': 1, 'wrong': 0, 'skipped': 0, 'streak': 1, 'best_streak': 1})

    def test_correct_guess_after_a_hint_counts_with_hints(self):
        for guess, reply in (('rome', '✅ Correct!'), ('italy', '✅ Correct! City was Rome')):
            with self.subTest(guess=guess):
                self.setUp()
                self.open_photo('rome', 'italy')
                self.send_text('💡 Country Hint')
                self.send_text(guess)
                self.assertEqual([payload['text'] for method, payload in self.calls if method == 'sendMessage'][1], reply)
                self.assertEqual(self.score(), {'city_choice': 0, 'choice': 0, 'hint': 1, 'city': 0, 'country': 0, 'wrong': 0, 'skipped': 0, 'streak': 1, 'best_streak': 1})

    def test_wrong_guess_after_a_hint_counts_as_wrong(self):
        self.open_photo('rome', 'italy')
        self.send_text('/city')
        self.send_text('paris')
        self.assertEqual((self.score()['wrong'], self.score()['hint']), (1, 0))

    def test_wrong_guess_resets_streak_but_keeps_best(self):
        self.set_score(city=3, country=0, wrong=0, skipped=0, streak=3, best_streak=5)
        self.open_photo('rome', 'italy')
        self.send_text('paris')
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 123, 'text': '❌ Wrong! The correct location was: Rome in Italy\n💔 Your streak of 3 ended (best 5)'}))
        self.assertEqual(self.score(), {'city_choice': 0, 'choice': 0, 'hint': 0, 'city': 3, 'country': 0, 'wrong': 1, 'skipped': 0, 'streak': 0, 'best_streak': 5})

    def test_skip_counts_and_resets_streak(self):
        self.set_score(city=2, country=0, wrong=0, skipped=0, streak=2, best_streak=2)
        self.set_stored_filter('all')
        self.open_photo('paris', 'france')
        self.send_text('/skip')
        self.assertEqual(self.calls[0], ('sendMessage', {'chat_id': 123, 'text': '⏭️ Skipped. It was Paris in France\n💔 Your streak of 2 ended (best 2)'}))
        self.assertEqual(self.score(), {'city_choice': 0, 'choice': 0, 'hint': 0, 'city': 2, 'country': 0, 'wrong': 0, 'skipped': 1, 'streak': 0, 'best_streak': 2})

    def test_new_best_is_announced_only_above_the_old_best(self):
        for streak, best, expected in ((12, 12, '✅ Correct! 🔥 13 in a row, new best!'), (3, 12, '✅ Correct! 🔥 4 in a row'), (0, 5, '✅ Correct!')):
            with self.subTest(streak=streak, best=best):
                self.setUp()
                self.set_score(streak=streak, best_streak=best)
                self.open_photo('rome', 'italy')
                self.send_text('rome')
                self.assertEqual(self.calls[0][1]['text'], expected)

    def test_streak_below_two_ends_silently(self):
        self.set_score(streak=1, best_streak=4)
        self.open_photo('rome', 'italy')
        self.send_text('paris')
        self.assertEqual(self.calls[0][1]['text'], '❌ Wrong! The correct location was: Rome in Italy')

    def test_score_command_shows_totals(self):
        # real DynamoDB returns numbers as Decimal
        self.set_score(city=Decimal(31), country=Decimal(11), hint=Decimal(3), city_choice=Decimal(2), choice=Decimal(5), wrong=Decimal(18), skipped=Decimal(5), streak=Decimal(4), best_streak=Decimal(12))
        self.send_text('/score')
        self.assertEqual(self.calls, [('sendMessage', {'chat_id': 123, 'text':
                                       '✅ 52 correct (31 city, 11 country, 3 with hints, 2 city by choice, 5 country by choice)\n❌ 18 wrong · ⏭️ 5 skipped\n🔥 Streak: 4 (best 12)'})])

    def test_score_from_before_city_choices_counts_none(self):
        self.set_score(city=3, choice=2, streak=1, best_streak=4)
        self.send_text('/score')
        self.assertTrue(self.calls[0][1]['text'].startswith('✅ 5 correct (3 city, 0 country, 0 with hints, 0 city by choice, 2 country by choice)'))

    def test_score_starts_at_zero(self):
        self.send_text('/score')
        self.assertEqual(self.calls[0][1]['text'], '✅ 0 correct (0 city, 0 country, 0 with hints, 0 city by choice, 0 country by choice)\n❌ 0 wrong · ⏭️ 0 skipped\n🔥 Streak: 0 (best 0)')


class ChooseCountryTest(BotTestCase):
    ROME = 'Photos/2018/Italy/Rome/1.jpg'
    EARLIER = 'These options were for an earlier photo. Tap 🌍 Choose Country again.'

    def setUp(self):
        super().setUp()
        self.set_stored_filter('all')
        first = mock.patch('random.sample', side_effect=lambda seq, k: list(seq)[:k])  # deterministic: first k in name order
        first.start()
        self.addCleanup(first.stop)

    def cache(self, *folders):
        S3.objects['cache/all.json'] = json.dumps([f'Photos/{folder}/1.jpg' for folder in folders]).encode()

    def open_photo(self, key=ROME, city='rome', country='italy', **extra):
        TABLE.items['123'] = {'chat_id': '123', 'city': city, 'country': country, 'key': key, **extra}

    def tap(self, data):
        return self.update(callback_query={'id': 'cb1', 'data': data, 'message': {'message_id': 77, 'chat': {'id': 123}}})

    def choose(self):
        return self.send_text('🌍 Choose Country')

    def last_sent(self):
        payload = [payload for method, payload in self.calls if method == 'sendMessage'][-1]
        self.assertEqual(payload['chat_id'], 123)
        return payload

    def last_edit(self):
        payload = [payload for method, payload in self.calls if method == 'editMessageText'][-1]
        self.assertEqual((payload['chat_id'], payload['message_id']), (123, 77))
        return payload

    def shown(self, prefix='choice:'):
        keyboard = self.last_sent()['reply_markup']['inline_keyboard']
        self.assertTrue(all(len(row) <= 2 for row in keyboard))
        buttons = [b for row in keyboard for b in row]
        self.assertEqual([b['callback_data'] for b in buttons], [f'{prefix}{i}' for i in range(len(buttons))])
        return [b['text'] for b in buttons]

    EARLIER_CITY = 'These options were for an earlier photo. Tap 🏙️ Choose City again.'

    def choose_city(self):
        return self.send_text('🏙️ Choose City')

    def test_offers_photo_city_then_same_country_then_same_year_cities(self):
        # Aachen and Amsterdam sort before Italy's cities, so ignoring the country would pick them
        self.cache('2018/Italy/Rome', '2018/Italy/Milano', '2022/Italy/Bari', '2018/Austria/Aachen', '2018/France/Paris', '2022/Netherlands/Amsterdam')
        self.open_photo()
        self.assertEqual(self.choose_city()['statusCode'], 200)
        self.assertEqual(self.last_sent()['text'], 'Which city?')
        self.assertEqual(set(self.shown('city_choice:')), {'Rome', 'Milano', 'Bari', 'Aachen'})
        self.assertEqual(TABLE.items['123']['city_choices'], self.shown('city_choice:'))

    def test_choosecity_command_works_like_the_button(self):
        self.cache('2018/Italy/Rome', '2018/Italy/Milano')
        self.open_photo()
        self.send_text('/choosecity')
        self.assertEqual(self.last_sent()['text'], 'Which city?')
        self.assertEqual(set(self.shown('city_choice:')), {'Rome', 'Milano'})

    def test_filter_with_one_city_has_nothing_to_choose(self):
        self.cache('2018/Italy/Rome', '2022/Italy/Rome')
        self.open_photo()
        self.choose_city()
        self.assertEqual(self.last_sent(), {'chat_id': 123, 'text': "Your filter has only one city, so there's nothing to choose from."})
        self.assertNotIn('city_choices', TABLE.items['123'])

    def test_choose_city_without_open_photo(self):
        self.choose_city()
        self.assertEqual(self.last_sent(), {'chat_id': 123, 'text': 'No photo is open. Send /skip to get one!'})

    def test_city_and_country_options_are_kept_apart(self):
        self.open_photo(choices=['France', 'Italy'], city_choices=['Milano', 'Rome'])
        self.choose_city()
        self.assertEqual(self.shown('city_choice:'), ['Milano', 'Rome'])
        self.choose()
        self.assertEqual(self.shown(), ['France', 'Italy'])
        self.assertEqual(S3.puts, [])

    def test_correct_city_choice_counts_as_city_by_choice(self):
        TABLE.items['123_score'] = {'chat_id': '123_score', 'streak': 2, 'best_streak': 5, 'city': 2}
        self.open_photo(city_choices=['Milano', 'Rome'], city_hints=1)
        self.tap('city_choice:1')
        self.assertEqual(self.last_edit(), {'chat_id': 123, 'message_id': 77, 'text': '✅ Correct! 🔥 3 in a row'})
        score = TABLE.items['123_score']
        self.assertEqual((score['city_choice'], score['choice'], score['hint'], score['streak']), (1, 0, 0, 3))
        self.assertNotIn('city_choices', TABLE.items['123'])  # a fresh photo replaced the answered one

    def test_wrong_city_choice_counts_as_wrong(self):
        self.open_photo(city_choices=['Milano', 'Rome'])
        self.tap('city_choice:0')
        self.assertEqual(self.last_edit()['text'], '❌ Wrong! The correct location was: Rome in Italy')
        self.assertEqual((TABLE.items['123_score']['wrong'], TABLE.items['123_score']['city_choice']), (1, 0))

    def test_city_buttons_from_an_earlier_photo_are_not_graded(self):
        for photo, data in (({'choices': ['France', 'Italy']}, 'city_choice:0'), ({'city_choices': ['Milano', 'Rome']}, 'city_choice:2')):
            with self.subTest(photo=photo, data=data):
                self.setUp()
                self.open_photo(**photo)
                self.tap(data)
                self.assertEqual(self.last_edit()['text'], self.EARLIER_CITY)
                self.assertNotIn('123_score', TABLE.items)

    def test_offers_photo_country_and_others_from_the_same_year_first(self):
        # other years' countries sort first, so ignoring the year would pick them
        self.cache('2018/Italy/Rome', '2018/France/Paris', '2018/Austria/Wien', '2018/Belgium/Bruges', '2022/Albania/Tirana', '2022/Andorra/Canillo')
        self.open_photo()
        self.assertEqual(self.choose()['statusCode'], 200)
        self.assertEqual(self.last_sent()['text'], 'Which country?')
        self.assertEqual(set(self.shown()), {'Italy', 'France', 'Austria', 'Belgium'})
        self.assertEqual(TABLE.items['123']['choices'], self.shown())

    def test_choose_command_works_like_the_button(self):
        self.cache('2018/Italy/Rome', '2018/France/Paris')
        self.open_photo()
        self.send_text('/choose')
        self.assertEqual(self.last_sent()['text'], 'Which country?')
        self.assertEqual(set(self.shown()), {'Italy', 'France'})

    def test_fills_up_from_other_years_and_keeps_folder_spelling(self):
        self.cache('2018/Italy/Rome', '2018/France/Paris', '2022/Spain/Madrid', '2022/NRW/Köln')
        self.open_photo()
        self.choose()
        self.assertEqual(set(self.shown()), {'Italy', 'France', 'Spain', 'NRW'})

    def test_open_question_from_before_this_change_draws_from_whole_filter(self):
        self.cache('2018/Italy/Rome', '2022/Spain/Madrid')
        TABLE.items['123'] = {'chat_id': '123', 'city': 'rome', 'country': 'italy'}
        self.choose()
        self.assertEqual(set(self.shown()), {'Italy', 'Spain'})

    def test_tapping_again_shows_the_same_choices(self):
        self.open_photo(choices=['France', 'Italy'])
        self.choose()
        self.assertEqual(self.shown(), ['France', 'Italy'])
        self.assertEqual(S3.puts, [])

    def test_filter_with_one_country_has_nothing_to_choose(self):
        self.cache('2018/Switzerland/Zürich', '2018/Switzerland/Basel')
        self.open_photo('Photos/2018/Switzerland/Zürich/1.jpg', 'zürich', 'switzerland')
        self.choose()
        self.assertEqual(self.last_sent(), {'chat_id': 123, 'text': "Your filter has only one country, so there's nothing to choose from."})
        self.assertNotIn('choices', TABLE.items['123'])

    def test_choose_without_open_photo(self):
        self.choose()
        self.assertEqual(self.last_sent(), {'chat_id': 123, 'text': 'No photo is open. Send /skip to get one!'})

    def test_correct_choice_counts_as_choice_and_grows_streak(self):
        TABLE.items['123_score'] = {'chat_id': '123_score', 'streak': 2, 'best_streak': 5, 'city': 2}
        self.open_photo(choices=['France', 'Italy'])
        self.tap('choice:1')
        self.assertEqual(self.last_edit(), {'chat_id': 123, 'message_id': 77, 'text': '✅ Correct! City was Rome 🔥 3 in a row'})
        self.assertNotIn('choices', TABLE.items['123'])  # a fresh photo replaced the answered one
        self.assertEqual((TABLE.items['123_score']['choice'], TABLE.items['123_score']['streak']), (1, 3))

    def test_choice_after_a_hint_still_counts_as_choice(self):
        self.open_photo(choices=['France', 'Italy'], city_hints=1)
        self.tap('choice:1')
        self.assertEqual((TABLE.items['123_score']['choice'], TABLE.items['123_score']['hint']), (1, 0))

    def test_wrong_choice_counts_as_wrong(self):
        TABLE.items['123_score'] = {'chat_id': '123_score', 'streak': 2, 'best_streak': 2, 'city': 2}
        self.open_photo(choices=['France', 'Italy'])
        self.tap('choice:0')
        self.assertEqual(self.last_edit()['text'], '❌ Wrong! The correct location was: Rome in Italy\n💔 Your streak of 2 ended (best 2)')
        self.assertNotIn('choices', TABLE.items['123'])  # a fresh photo replaced the answered one
        self.assertEqual((TABLE.items['123_score']['wrong'], TABLE.items['123_score']['streak']), (1, 0))

    def test_buttons_from_an_earlier_photo_are_not_graded(self):
        for photo, data in (({}, 'choice:0'), ({'choices': ['France', 'Italy']}, 'choice:2'), ({'choices': ['France', 'Italy']}, 'choice:x')):
            with self.subTest(photo=photo, data=data):
                self.setUp()
                self.open_photo(**photo)
                self.tap(data)
                self.assertEqual(self.last_edit()['text'], self.EARLIER)
                self.assertIn('123', TABLE.items)
                self.assertNotIn('123_score', TABLE.items)

    def test_choice_without_open_photo(self):
        self.tap('choice:0')
        self.assertEqual(self.last_edit()['text'], 'No photo is open. Send /skip to get one!')


class AutoNextTest(BotTestCase):
    ROME = 'Photos/2018/Italy/Rome/1.jpg'  # the only photo in the fake bucket

    def setUp(self):
        super().setUp()
        self.set_stored_filter('all')

    def methods(self):
        return [method for method, _ in self.calls]

    def tap(self, data, message):
        return self.update(callback_query={'id': 'cb1', 'data': data, 'message': message})

    def test_typed_answer_sends_next_photo(self):
        for guess in ('paris', 'france', 'nowhere'):
            with self.subTest(guess=guess):
                self.setUp()
                TABLE.items['123'] = {'chat_id': '123', 'city': 'paris', 'country': 'france'}
                self.send_text(guess)
                self.assertEqual(self.methods(), ['sendMessage', 'sendPhoto'])
                self.assertEqual(TABLE.items['123']['key'], self.ROME)

    def test_guess_without_open_photo_sends_no_photo(self):
        self.send_text('paris')
        self.assertEqual(self.methods(), ['sendMessage'])

    def test_choice_answer_sends_next_photo(self):
        for picked in ('choice:0', 'choice:1'):
            with self.subTest(picked=picked):
                self.setUp()
                TABLE.items['123'] = {'chat_id': '123', 'city': 'paris', 'country': 'france', 'choices': ['France', 'Italy']}
                self.tap(picked, {'message_id': 77, 'chat': {'id': 123}})
                self.assertEqual(self.methods(), ['answerCallbackQuery', 'editMessageText', 'sendPhoto'])
                self.assertEqual(TABLE.items['123'], {'chat_id': '123', 'city': 'rome', 'country': 'italy', 'key': self.ROME})

    def test_expired_choice_sends_no_photo(self):
        TABLE.items['123'] = {'chat_id': '123', 'city': 'paris', 'country': 'france'}
        self.tap('choice:0', {'message_id': 77, 'chat': {'id': 123}})
        self.assertEqual(self.methods(), ['answerCallbackQuery', 'editMessageText'])

    def test_typed_filter_sends_first_photo_from_it(self):
        TABLE.items['123'] = {'chat_id': '123', 'city': 'paris', 'country': 'france'}
        self.send_text('/filter 2018')
        self.assertEqual(self.methods(), ['sendMessage', 'editMessageText', 'sendPhoto'])
        self.assertEqual(TABLE.items['123']['key'], self.ROME)
        self.assertNotIn('123_score', TABLE.items)  # replacing the photo after a filter change is not a skip

    def test_filter_buttons_send_first_photo(self):
        year_menu = {'message_id': 77, 'chat': {'id': 123}, 'reply_markup': bot.filter_keyboard(labels('2018'), {'2018'})}
        country_menu = {'message_id': 77, 'chat': {'id': 123}, 'text': 'Pick countries for years: 2018',
                        'reply_markup': bot.country_keyboard(labels('France', 'Italy'), {'Italy'})}
        for data, message, expected in (('filter_done', year_menu, 'all'), ('filter_countries_done', country_menu, '2018 | Italy')):
            with self.subTest(data=data):
                self.setUp()
                self.tap(data, message)
                self.assertEqual(TABLE.items['123_filter']['filter'], expected)
                self.assertEqual(self.methods()[-1], 'sendPhoto')
                self.assertEqual(TABLE.items['123']['key'], self.ROME)

    def test_filter_without_photos_says_so(self):
        self.send_text('/filter 2030')
        self.assertEqual(self.calls[-1], ('sendMessage', {'chat_id': 123, 'text': 'No photos match the filter 2030. Change it with /filter.'}))


class ReplyKeyboardTest(BotTestCase):
    def open_photo(self):
        TABLE.items['123'] = {'chat_id': '123', 'city': 'paris', 'country': 'france'}

    def test_every_photo_carries_the_button_row(self):
        self.send_text('/skip')
        [(method, payload)] = self.calls
        self.assertEqual(method, 'sendPhoto')
        self.assertEqual(payload['reply_markup'], {
            'keyboard': [[{'text': '💡 City Hint'}, {'text': '💡 Country Hint'}, {'text': '💡 Both Hints'}],
                         [{'text': '🏙️ Choose City'}, {'text': '🌍 Choose Country'}],
                         [{'text': '⏭️ Skip'}, {'text': '📊 Score'}, {'text': '🔍 Filter'}]],
            'resize_keyboard': True, 'is_persistent': True, 'input_field_placeholder': 'Type the city or country'})

    def test_buttons_work_like_their_commands(self):
        for label, first_reply in (('💡 City Hint', 'City: P _ _ _ _'), ('💡 Country Hint', 'Country: F _ _ _ _ _'),
                                   ('💡 Both Hints', 'City: P _ _ _ _\nCountry: F _ _ _ _ _'), ('📊 Score', '✅ 0 correct (0 city, 0 country, 0 with hints, 0 city by choice, 0 country by choice)\n❌ 0 wrong · ⏭️ 0 skipped\n🔥 Streak: 0 (best 0)'),
                                   ('⏭️ Skip', '⏭️ Skipped. It was Paris in France'), ('⏭ Skip', '⏭️ Skipped. It was Paris in France')):
            with self.subTest(label=label):
                self.setUp()
                self.open_photo()
                self.send_text(label)
                self.assertEqual(self.calls[0][1]['text'], first_reply)
                self.assertEqual(TABLE.items.get('123_score', {}).get('wrong', 0), 0)  # never graded as a guess

    def test_filter_button_opens_the_filter_menu(self):
        self.send_text('/filter')
        by_command = self.calls
        self.assertEqual(by_command[-1][0], 'editMessageText')  # the "Counting photos" message becomes the menu
        self.assertIn('inline_keyboard', by_command[-1][1]['reply_markup'])
        self.setUp()
        self.send_text('🔍 Filter')
        self.assertEqual(self.calls, by_command)
        self.assertNotIn('123_score', TABLE.items)  # never graded as a guess


if __name__ == '__main__':
    unittest.main()
