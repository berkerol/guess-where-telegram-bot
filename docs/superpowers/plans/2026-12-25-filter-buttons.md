# Filter Buttons Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A bare `/filter` shows the current filter with year buttons (tick several, then Done/All), and setting a filter that must build the cache shows "⏳ Setting filter to …" right away.

**Architecture:** All code stays in `guess_where_telegram_bot_lambda_function.py`. `get_files` gets an optional `before_build` hook, called only on a cache miss, which the filter paths use to show the progress message. The menu is a Telegram inline keyboard; the in-progress selection lives in the ✅ marks of the message's own keyboard, so nothing is stored until Done/All. Button taps arrive as `callback_query` updates and are routed before the existing `message` handling.

**Tech Stack:** Python 3.12, boto3 (S3, DynamoDB), Telegram Bot HTTP API via `urllib.request`, stdlib `unittest`.

**Spec:** `docs/superpowers/specs/2026-12-25-filter-buttons-design.md`

## Global Constraints

- Python 3.12. No new dependencies (tests use stdlib `unittest` + `unittest.mock` only).
- CI lint must stay clean: `flake8 --ignore=E501` and `pylint --disable=C0301,C0114,C0116` on `guess_where_telegram_bot_lambda_function.py helper.py` (baseline today: 10.00/10).
- Cache behaviour is unchanged: what is built, when, and its keys. `/random`, guessing, the DynamoDB layout (`{chat_id}_filter`) and what typed `/filter X` saves are unchanged. The polling bot `guess_where_telegram_bot.py` is not touched.
- Exact copy: `⏳ Setting filter to {filter}…` (`…` is U+2026), `Filter is set to {filter}`, `Current filter: {filter}`, `Tick at least one year, or press All`, `Menu expired, send /filter again`, buttons `All`, `Done`, tick prefix `✅ ` (tick + space).
- An empty or missing stored filter displays as `all`.
- **Pushing any branch that changes the bot files deploys to the live Lambda** (the workflow has no branch filter). Do not push without the user's go-ahead.
- Commits: Conventional Commits, subject ≤50 chars, no `Co-Authored-By` or other trailers.

## Review Focus

1. A double tap or a Telegram webhook retry makes Telegram answer 400 (`message is not modified`, `query is too old`) → the update must still return 200, not crash into a retry loop. (Task 3: `test_telegram_errors_do_not_fail_the_update`)
2. A top-level folder whose name has a space or makes `callback_data` exceed 64 bytes → Telegram would reject the whole menu; such folders are left out of the buttons. (Task 2: `test_skips_folders_with_spaces_or_too_long`)
3. The legacy empty filter `''` saved by the old bare `/filter` → shows as `all`, nothing ticked. (Task 2: `test_shows_all_for_missing_empty_or_all_filter`)
4. Tapping a menu Telegram no longer includes (old/inaccessible message) → expired notice, no edits. (Task 3: `test_expired_menu`)
5. Done or typed filter when the cache file already exists → no rebuild and no ⏳ message. (Task 1: `test_typed_filter_with_existing_cache_replies_once`, Task 3: `test_done_with_existing_cache_edits_once`)

---

### Task 1: Progress message for typed `/filter X` (+ test harness, CI step)

**Files:**
- Create: `test_guess_where_telegram_bot_lambda_function.py`
- Modify: `guess_where_telegram_bot_lambda_function.py` (`get_files:26-39`, `send_telegram:42-44` and its callers, `/filter` branch in `lambda_handler:109-113`)
- Modify: `.github/workflows/lint_and_deploy.yml`

**Interfaces:**
- Produces: `call_telegram(method: str, payload: dict)` — replaces `send_telegram(payload, type_name)`; POSTs to `https://api.telegram.org/bot{TOKEN}/{method}` and returns the parsed `result` field of Telegram's JSON reply. Callers pass `'sendMessage'` / `'sendPhoto'`.
- Produces: `send_telegram_message(chat_id, text) -> dict` — now returns the sent Message (has `message_id`).
- Produces: `get_files(chat_id, set_filter: str, before_build=None) -> list` — unchanged, except that on a cache miss it calls `before_build()` (if given) right before listing S3.
- Produces: `save_filter(chat_id, set_filter: str, before_build=None) -> None` — `table.put_item` `{chat_id}_filter` + `get_files(chat_id, set_filter, before_build)`.

- [ ] **Step 1: Write the test harness and tests**

Harness (top of the test file; fakes must be in `sys.modules` before the import because the module calls SSM and reads env vars at import time):

```python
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
```

Tests (class `TypedFilterTest(BotTestCase)`):

```python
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
```

- [ ] **Step 2: Run tests to verify the new behaviour fails**

Run: `uv run --no-project --python 3.12 python -m unittest -v`
Expected: `test_typed_filter_building_cache_shows_progress_then_edits_it` FAIL (one plain `Filter is set to` reply today); the two safety nets PASS.

- [ ] **Step 3: Implement `call_telegram`, the `get_files` hook, `save_filter`, and the typed path**

Per the Interfaces block. In the typed `/filter X` branch, `before_build` sends the ⏳ message and remembers its `message_id`; afterwards, edit that message to the final text (`editMessageText` via `call_telegram`) if it was sent, otherwise send the final text as today.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --no-project --python 3.12 python -m unittest -v`
Expected: 3 tests, `OK`

- [ ] **Step 5: Add the test step to CI**

In `.github/workflows/lint_and_deploy.yml`: add `test_guess_where_telegram_bot_lambda_function.py` to `on.push.paths`, and in the `lint` job after "Install dependencies" add a step `Run unit tests` with `run: python -m unittest -v`.

- [ ] **Step 6: Lint (same as CI)**

Run: `uvx -q --python 3.12 flake8 guess_where_telegram_bot_lambda_function.py helper.py --ignore=E501`
Expected: no output, exit 0
Run: `uvx -q --python 3.12 --with boto3==1.36.24 pylint guess_where_telegram_bot_lambda_function.py helper.py --disable=C0301,C0114,C0116`
Expected: `rated at 10.00/10`, exit 0

- [ ] **Step 7: Commit**

```bash
git add guess_where_telegram_bot_lambda_function.py test_guess_where_telegram_bot_lambda_function.py .github/workflows/lint_and_deploy.yml
git commit -m "feat: show progress while filter cache builds"
```

---

### Task 2: Bare `/filter` shows the menu

**Files:**
- Modify: `guess_where_telegram_bot_lambda_function.py` (new constants and functions; `lambda_handler` `/filter` branches)
- Modify: `test_guess_where_telegram_bot_lambda_function.py`

**Interfaces:**
- Consumes: `call_telegram`, `BotTestCase`, `texts`, `S3`, `TABLE` from Task 1.
- Produces (module constants): `TICK = '✅ '`, `CB_TOGGLE = 'filter_toggle:'`, `CB_ALL = 'filter_all'`, `CB_DONE = 'filter_done'`, `BUTTONS_PER_ROW = 3`
- Produces: `list_top_level_dirs() -> list[str]` — folder names directly under `S3_BUCKET_PREFIX`, in S3 order, via `s3_client.get_paginator('list_objects_v2').paginate(Bucket=S3_BUCKET, Prefix=S3_BUCKET_PREFIX, Delimiter='/')` → `CommonPrefixes`, prefix and trailing `/` stripped; skips names containing a space or where `len((CB_TOGGLE + name).encode()) > 64`.
- Produces: `filter_keyboard(dirs: list[str], ticked: set[str]) -> dict` — `{'inline_keyboard': rows}`; one button per dir (`text` = `TICK + d` if ticked else `d`, `callback_data` = `CB_TOGGLE + d`), `BUTTONS_PER_ROW` per row, last row `All` (`CB_ALL`) and `Done` (`CB_DONE`).
- Produces: `send_filter_menu(chat_id) -> None`

- [ ] **Step 1: Write the failing tests**

Class `FilterMenuTest(BotTestCase)`:

```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --no-project --python 3.12 python -m unittest -v`
Expected: Task 1's 3 tests PASS; the 5 new tests FAIL (bare `/filter` currently saves an empty filter).

- [ ] **Step 3: Implement**

Per the Interfaces block. `send_filter_menu` reads `{chat_id}_filter` (no write), displays `all` when missing or `''`, ticks the stored filter's space-separated parts that are in `list_top_level_dirs()`, and sends `sendMessage` with `text` and `reply_markup`. In `lambda_handler`, add `elif text.strip() == '/filter': send_filter_menu(chat_id)` before the existing `startswith('/filter')` branch.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --no-project --python 3.12 python -m unittest -v`
Expected: 8 tests, `OK`

- [ ] **Step 5: Lint (same as CI)**

Same two commands and expected output as Task 1 Step 6.

- [ ] **Step 6: Commit**

```bash
git add guess_where_telegram_bot_lambda_function.py test_guess_where_telegram_bot_lambda_function.py
git commit -m "feat: show current filter on bare /filter"
```

---

### Task 3: Button taps (toggle, Done, All) + docs

**Files:**
- Modify: `guess_where_telegram_bot_lambda_function.py` (new functions; `lambda_handler` routing)
- Modify: `test_guess_where_telegram_bot_lambda_function.py`
- Modify: `README.md`, `index.md` (the `/filter` sentence in Overview)

**Interfaces:**
- Consumes: `call_telegram`, `save_filter(chat_id, set_filter, before_build)` from Task 1; `TICK`, `CB_TOGGLE`, `CB_ALL`, `CB_DONE`, `filter_keyboard` from Task 2.
- Produces: `try_call_telegram(method: str, payload: dict) -> None` — like `call_telegram` but catches `urllib.error.HTTPError` and logs a warning. Used for every call made while handling a tap (`answerCallbackQuery`, `editMessageReplyMarkup`, `editMessageText`).
- Produces: `handle_filter_callback(callback_query: dict) -> None`

- [ ] **Step 1: Write the failing tests**

Class `FilterButtonsTest(BotTestCase)`:

```python
def menu(self, ticked=('2018', '2023')):
    return {'message_id': 77, 'chat': {'id': 123},
            'reply_markup': bot.filter_keyboard(['2018', '2022', '2023'], set(ticked))}

def tap(self, data, message):
    return self.update(callback_query={'id': 'cb1', 'data': data, 'message': message})

def test_toggle_flips_one_year_in_place(self):
    for data, expected in (('filter_toggle:2022', ['✅ 2018', '✅ 2022', '✅ 2023']),
                           ('filter_toggle:2018', ['2018', '2022', '✅ 2023'])):
        with self.subTest(data=data):
            self.setUp()
            self.tap(data, self.menu())
            self.assertEqual(self.calls[0], ('answerCallbackQuery', {'callback_query_id': 'cb1'}))
            method, payload = self.calls[1]
            self.assertEqual(method, 'editMessageReplyMarkup')
            self.assertEqual((payload['chat_id'], payload['message_id']), (123, 77))
            self.assertEqual(texts(payload['reply_markup']), [expected, ['All', 'Done']])
            self.assertEqual(TABLE.puts, [])

def test_done_building_cache_shows_progress_then_result(self):
    response = self.tap('filter_done', self.menu())
    self.assertEqual(response['statusCode'], 200)
    self.assertEqual(TABLE.items['123_filter']['filter'], '2018 2023')
    self.assertEqual(S3.puts, ['123_2018 2023.json'])
    self.assertEqual(self.calls, [
        ('answerCallbackQuery', {'callback_query_id': 'cb1'}),
        ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': '⏳ Setting filter to 2018 2023…'}),
        ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': 'Filter is set to 2018 2023'}),
    ])

def test_done_with_existing_cache_edits_once(self):
    S3.objects['123_2018 2023.json'] = b'[]'
    self.tap('filter_done', self.menu())
    self.assertEqual(S3.puts, [])
    self.assertEqual(self.calls, [
        ('answerCallbackQuery', {'callback_query_id': 'cb1'}),
        ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': 'Filter is set to 2018 2023'}),
    ])

def test_done_with_nothing_ticked_keeps_menu(self):
    self.tap('filter_done', self.menu(ticked=()))
    self.assertEqual(self.calls, [('answerCallbackQuery', {'callback_query_id': 'cb1', 'text': 'Tick at least one year, or press All'})])
    self.assertEqual(TABLE.puts, [])

def test_all_sets_filter_all(self):
    self.tap('filter_all', self.menu())
    self.assertEqual(TABLE.items['123_filter']['filter'], 'all')
    self.assertEqual(self.calls[-1], ('editMessageText', {'chat_id': 123, 'message_id': 77, 'text': 'Filter is set to all'}))

def test_expired_menu(self):
    for message in ({'message_id': 77, 'chat': {'id': 123}, 'date': 0}, None):
        with self.subTest(message=message):
            self.setUp()
            self.tap('filter_done', message)
            self.assertEqual(self.calls, [('answerCallbackQuery', {'callback_query_id': 'cb1', 'text': 'Menu expired, send /filter again'})])
            self.assertEqual(TABLE.puts, [])

def test_telegram_errors_do_not_fail_the_update(self):
    self.fail_methods = {'answerCallbackQuery', 'editMessageText'}
    self.assertEqual(self.tap('filter_done', self.menu())['statusCode'], 200)
    self.assertEqual(TABLE.items['123_filter']['filter'], '2018 2023')
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run --no-project --python 3.12 python -m unittest -v`
Expected: the 8 earlier tests PASS; the 7 new tests FAIL (callback updates get `statusCode` 400 and no Telegram calls).

- [ ] **Step 3: Implement `try_call_telegram` and `handle_filter_callback`; route in `lambda_handler`**

`lambda_handler`: parse the body once; if it has `callback_query`, call `handle_filter_callback(body['callback_query'])` and return the existing 200 response, before the `chat_id`/`text` check. `handle_filter_callback`: if `message` or its `reply_markup` is missing → answer with the expired text and stop. Otherwise read dirs (in order) and ticks from the buttons whose `callback_data` starts with `CB_TOGGLE` (ticked = text starts with `TICK`). Always answer the callback first (with the notice text only for Done-with-nothing-ticked). Toggle → `editMessageReplyMarkup` with `filter_keyboard(dirs, new_ticked)`. Done/All → `save_filter(chat_id, value, before_build)` where `before_build` edits the menu message to the ⏳ text; then `editMessageText` with the set-to text and no `reply_markup` (that removes the buttons). Keep functions small enough for pylint's branch/return limits.

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run --no-project --python 3.12 python -m unittest -v`
Expected: 15 tests, `OK`

- [ ] **Step 5: Update docs**

In both `README.md` and `index.md`, replace ``You can also use `/filter` command to filter with prefixes for intermediate directories, for example for year it will be `/filter 2022 2023`.`` with ``Send `/filter` on its own to see the current filter and pick years with buttons, or type prefixes for intermediate directories directly, for example `/filter 2022 2023` or `/filter 2018/Italy`.``

- [ ] **Step 6: Lint (same as CI)**

Same two commands and expected output as Task 1 Step 6.

- [ ] **Step 7: Commit**

```bash
git add guess_where_telegram_bot_lambda_function.py test_guess_where_telegram_bot_lambda_function.py README.md index.md
git commit -m "feat: pick filter years with buttons"
```

---

## After all tasks (user, not code)

- BotFather `/setcommands`: `filter` description → `Show or change which photos you get`.
- Push only with the user's go-ahead (deploys). After deploy, confirm the live Lambda runs the new code (e.g. `aws lambda get-function` `LastModified`/`CodeSha256` against the CI run) before trying it in Telegram.
