import copy
import hmac
import http.client
import json
import logging
import os
import random
import time
from collections import Counter
from datetime import datetime, timezone
from functools import partial

import boto3

from botocore.client import Config
from botocore.exceptions import ClientError

import helper

S3_BUCKET = os.environ['S3_BUCKET']
S3_BUCKET_PREFIX = os.environ['S3_BUCKET_PREFIX']

s3_client = boto3.client('s3', 'eu-central-1', config=Config(signature_version='s3v4'))
dynamodb = boto3.resource('dynamodb', 'eu-central-1')
table = dynamodb.Table('guess-where-telegram-bot')
ssm_client = boto3.client('ssm', 'eu-central-1')
TELEGRAM_BOT_TOKEN = ssm_client.get_parameter(Name='/guess-where-telegram-bot/TELEGRAM_BOT_TOKEN', WithDecryption=True)['Parameter']['Value']
WEBHOOK_SECRET_TOKEN = ssm_client.get_parameter(Name='/guess-where-telegram-bot/WEBHOOK_SECRET_TOKEN', WithDecryption=True)['Parameter']['Value']

logger = logging.getLogger()
logger.setLevel(logging.INFO)

TICK = '✅ '
CB_TOGGLE = 'filter_toggle:'
CB_ALL = 'filter_all'
CB_DONE = 'filter_done'
CB_COUNTRIES = 'filter_countries'
CB_COUNTRY = 'filter_country:'
CB_ALL_COUNTRIES = 'filter_all_countries'
CB_COUNTRIES_DONE = 'filter_countries_done'
CB_YEARS = 'filter_years'
COUNTRY_PAGE = 'Pick countries for years: '
ALL_PHOTOS = 'cache/all.json'
ALLOWLIST_PARAMETER = '/guess-where-telegram-bot/ALLOWED_CHAT_IDS'
OWNER_PARAMETER = '/guess-where-telegram-bot/OWNER_CHAT_ID'
SUPPORT_CONTACT = '@berk_erol'  # shown by /paysupport
SUBSCRIPTION_SECONDS = 2592000  # Telegram only allows 30-day Star subscriptions
# invoice payload: price in Stars; at 2 per photo the month pays off from 250 photos, so packs suit casual players
PRODUCTS = {'month': 500, 'photos:5': 10, 'photos:10': 20, 'photos:50': 100, 'photos:100': 200}
INVOICE_LINKS = {}  # payload: invoice link, created once per Lambda copy
PRICES_TEXT = ('⭐ 500 a month for unlimited photos (renews until you cancel), or a photo pack at ⭐ 2 per photo.\n'
               'By paying you agree to the /terms.')
FREE_PHOTOS_PER_DAY = 3  # for chats without a month, reset at midnight UTC
ACCESS_SAVE_ATTEMPTS = 5  # saves of one chat's access record that clash before the update fails and Telegram resends it
OUT_OF_PHOTOS_TEXT = f"You've used today's {FREE_PHOTOS_PER_DAY} free photos. Come back tomorrow, or get more now:\n" + PRICES_TEXT
PACK_USED_UP_TEXT = f"You've used all your pack photos and today's {FREE_PHOTOS_PER_DAY} free photos. Come back tomorrow, or get more now:\n" + PRICES_TEXT
MONTH_ENDED_TEXT = f"Your month has ended and today's {FREE_PHOTOS_PER_DAY} free photos are used. Come back tomorrow, or get more now:\n" + PRICES_TEXT
PRICE_CHANGED_TEXT = 'This offer has changed. Send /start to see the current one.'
TERMS_TEXT = (
    'Terms\n'
    '• You pay in Telegram Stars for access to this guessing game: a month of unlimited photos that renews every 30 days '
    'until you cancel it in Telegram, or a pack of photos where each photo shown uses one. Pack photos never expire.\n'
    "• The photos are the owner's own travel photos, shown only for the game. Don't copy or share them.\n"
    '• For problems or refunds, use /paysupport. Telegram support can\'t help with purchases made in this bot.\n'
    '• The game may change or stop. If it stops, the unused part of a month and unused pack photos are refunded on request.\n\n'
    'Privacy\n'
    'The bot stores your chat id, the photo you are guessing, your filter, score and payments, only to run the game. '
    'Nothing is shared. Ask via /paysupport to have it deleted.')
BUTTONS_PER_ROW = 2  # labels carry photo counts, so 3 per row would get cut off on a phone
PHOTO_EXTENSIONS = ('.jpg', '.jpeg', '.png')
MAX_PHOTO_ATTEMPTS = 3
GUESS_LIKE_MEDIA = ('sticker', 'photo', 'voice')
NO_PHOTO_TEXT = 'No photo is open. Send /skip to get one!'
CITY_LABEL, COUNTRY_LABEL, BOTH_LABEL = '💡 City Hint', '💡 Country Hint', '💡 Both Hints'
CHOOSE_CITY_LABEL, CHOOSE_LABEL = '🏙️ Choose City', '🌍 Choose Country'
SKIP_LABEL, SCORE_LABEL, FILTER_LABEL = '⏭️ Skip', '📊 Score', '🔍 Filter'
# shown where the phone keyboard is; tapping the text field still opens the normal keyboard for typing a guess
REPLY_KEYBOARD = {'keyboard': [[{'text': CITY_LABEL}, {'text': COUNTRY_LABEL}, {'text': BOTH_LABEL}],
                               [{'text': CHOOSE_CITY_LABEL}, {'text': CHOOSE_LABEL}],
                               [{'text': SKIP_LABEL}, {'text': SCORE_LABEL}, {'text': FILTER_LABEL}]],
                  'resize_keyboard': True, 'is_persistent': True, 'input_field_placeholder': 'Type the city or country'}
SCORE_FIELDS = ('city', 'country', 'hint', 'city_choice', 'choice', 'wrong', 'skipped', 'streak', 'best_streak')
CB_CHOICE, CB_CITY_CHOICE = 'choice:', 'city_choice:'
# per part: its button, the open photo's field for the options, the button data prefix and the score field for a right pick;
# country keeps the names it had before city choices, so open photos and scores from then still work
CHOICES = {'city': (CHOOSE_CITY_LABEL, 'city_choices', CB_CITY_CHOICE, 'city_choice'), 'country': (CHOOSE_LABEL, 'choices', CB_CHOICE, 'choice')}
CB_OLD_HINT_MENU = 'hint_'  # the inline "Which hint?" menu the keyboard replaced; old ones stay in chats
MAX_CHOICES = 4
HINTS = {'/city': (CITY_LABEL, ('city',)), '/country': (COUNTRY_LABEL, ('country',)), '/both': (BOTH_LABEL, ('city', 'country'))}


def split_filter(set_filter: str):
    # '2023 2024 | Italy, Costa Rica' -> (['2023', '2024'], {'italy', 'costa rica'}); no prefix means all
    prefixes, _, countries = set_filter.partition('|')
    return prefixes.split() or ['all'], {country.strip().lower() for country in countries.split(',') if country.strip()}


def folder_country(path):
    return helper.extract_city_and_country(path, S3_BUCKET_PREFIX)[1]


# this Lambda copy's copy of ALL_PHOTOS, with the filter lists and menu totals worked out from it
PHOTOS = {}


def scan_photos():
    files = []
    for page in s3_client.get_paginator('list_objects_v2').paginate(Bucket=S3_BUCKET, Prefix=S3_BUCKET_PREFIX):
        files += [obj['Key'] for obj in page.get('Contents', []) if obj['Key'].lower().endswith(PHOTO_EXTENSIONS)]
    return files


def keep_photos(files, etag, cached_at):
    PHOTOS.clear()
    PHOTOS.update(files=files, etag=etag, cached_at=cached_at, by_filter={}, counts=None)


def save_photos(files):
    keep_photos(files, s3_client.put_object(Bucket=S3_BUCKET, Key=ALL_PHOTOS, Body=json.dumps(files))['ETag'], datetime.now(timezone.utc))


def load_photos(before_build=None):
    # one list of every photo for all chats and filters, kept in memory; S3 sends it again only when it changed,
    # so the owner deleting it after a sync makes every Lambda copy rebuild or reload it on its next request.
    # Returns True when it was just built
    try:
        response = s3_client.get_object(Bucket=S3_BUCKET, Key=ALL_PHOTOS, **({'IfNoneMatch': PHOTOS['etag']} if PHOTOS else {}))
    except s3_client.exceptions.NoSuchKey:
        if before_build:
            before_build()
        save_photos(scan_photos())
        return True
    except ClientError as error:
        if error.response['Error']['Code'] != '304':  # not modified: the list in memory is current
            raise
        return False
    keep_photos(json.loads(response['Body'].read()), response['ETag'], response['LastModified'])
    return False


def get_files(set_filter: str, before_build=None):
    # returns (files, cached_at); cached_at is None when the list was just built
    built = load_photos(before_build)
    if set_filter not in PHOTOS['by_filter']:
        prefixes, countries = split_filter(set_filter)
        starts = [S3_BUCKET_PREFIX + ('' if prefix == 'all' else prefix) for prefix in prefixes]
        PHOTOS['by_filter'][set_filter] = [key for start in starts for key in PHOTOS['files']
                                           if key.startswith(start) and (not countries or folder_country(key).lower() in countries)]
    return list(PHOTOS['by_filter'][set_filter]), None if built else PHOTOS['cached_at']


def drop_photos(keys):
    # photos Telegram rejected leave the list for every filter, until the owner deletes it and it's rebuilt
    load_photos()
    save_photos([key for key in PHOTOS['files'] if key not in keys])


# this Lambda copy's connection to Telegram and when it was last used, kept so calls skip the TCP and TLS handshake
TELEGRAM = {}
TELEGRAM_IDLE_LIMIT = 60  # seconds; 91% of requests come within a minute of the one before, and an older connection may have gone stale while this copy was frozen


class TelegramError(Exception):
    """Telegram refused a call; code is the HTTP status."""

    def __init__(self, code, description):
        super().__init__(f'{code} {description}')
        self.code, self.description = code, description


def call_telegram(method, payload):
    now = time.time()
    if TELEGRAM and now - TELEGRAM['used_at'] > TELEGRAM_IDLE_LIMIT:
        close_telegram()
    if not TELEGRAM:
        TELEGRAM['connection'] = http.client.HTTPSConnection('api.telegram.org')
    TELEGRAM['used_at'] = now
    try:
        TELEGRAM['connection'].request('POST', f'/bot{TELEGRAM_BOT_TOKEN}/{method}', json.dumps(payload).encode('utf-8'), {'Content-Type': 'application/json'})
        response = TELEGRAM['connection'].getresponse()
        body = response.read()
    except (OSError, http.client.HTTPException):
        close_telegram()  # the call isn't resent on a new one: Telegram may have acted on it already
        raise
    if response.status != 200:
        try:
            description = json.loads(body)['description']  # e.g. "Bad Request: message is not modified"
        except (ValueError, KeyError, TypeError):
            description = response.reason  # not Telegram's answer, e.g. a proxy's error page
        raise TelegramError(response.status, description)
    return json.loads(body)['result']


def close_telegram():
    TELEGRAM['connection'].close()
    TELEGRAM.clear()


def try_call_telegram(method, payload):
    try:
        return call_telegram(method, payload)
    except TelegramError as error:
        # e.g. a double tap or a webhook retry: "message is not modified", "query is too old"
        logger.warning('Telegram %s failed: %s', method, error)
        return None


def send_telegram_message(chat_id, text):
    return call_telegram('sendMessage', {
        'chat_id': chat_id,
        'text': text
    })


def send_telegram_photo(chat_id, photo):
    call_telegram('sendPhoto', {
        'chat_id': chat_id,
        'photo': photo,
        'caption': 'Guess the city or country!',
        'reply_markup': REPLY_KEYBOARD
    })


def save_filter(chat_id, set_filter: str, before_build=None):
    table.put_item(Item={'chat_id': f'{chat_id}_filter', 'filter': set_filter})
    started = time.monotonic()
    files, cached_at = get_files(set_filter, before_build)
    photos = f"{len(files):,} photo{'' if len(files) == 1 else 's'}"
    if cached_at:
        return f'{photos}, cached on {cached_at.day} {cached_at:%b %Y}'
    return f'{photos}, scanned in {time.monotonic() - started:.1f} s'


def set_typed_filter(chat_id, set_filter: str):
    progress = {}

    def show_progress():
        progress['message'] = send_telegram_message(chat_id, f'⏳ Setting filter to {set_filter}…')

    text = f'Filter is set to {set_filter} ({save_filter(chat_id, set_filter, show_progress)})'
    if progress:
        call_telegram('editMessageText', {'chat_id': chat_id, 'message_id': progress['message']['message_id'], 'text': text})
    else:
        send_telegram_message(chat_id, text)
    send_random_photo(chat_id, set_filter)


def top_folder(file_key):
    return file_key.removeprefix(S3_BUCKET_PREFIX).split('/')[0]


def count_photos(files):
    # {top-level folder: {country: photos}}; loose files directly under the prefix are not folders
    counts = {}
    for key in files:
        if '/' not in key.removeprefix(S3_BUCKET_PREFIX):
            continue
        try:
            country = folder_country(key)
        except IndexError:  # a file directly in a year folder has no country
            continue
        per_country = counts.setdefault(top_folder(key), {})
        per_country[country] = per_country.get(country, 0) + 1
    return counts


def photo_counts(before_build):
    load_photos(before_build)
    if PHOTOS['counts'] is None:
        PHOTOS['counts'] = count_photos(PHOTOS['files'])
    return PHOTOS['counts']


def year_labels(counts):
    totals = {name: sum(per_country.values()) for name, per_country in counts.items()}
    # filters are stored space-separated, and Telegram rejects callback_data over 64 bytes
    return {name: f'{name} ({n:,})' for name, n in sorted(totals.items()) if ' ' not in name and len((CB_TOGGLE + name).encode()) <= 64}


def country_labels(counts, years):
    # photos per country within the years, names merged case-insensitively
    names, totals = {}, Counter()
    for year in years:
        for country, n in counts.get(year, {}).items():
            names.setdefault(country.lower(), country)
            totals[country.lower()] += n
    # filters separate countries with ',' and '|', and Telegram rejects callback_data over 64 bytes
    return {names[c]: f'{names[c]} ({totals[c]:,})' for c in sorted(names)
            if not set(',|') & set(names[c]) and len((CB_COUNTRY + names[c]).encode()) <= 64}


def toggle_keyboard(labels, ticked, prefix, last_row):
    # labels: name -> button text (the name and its photo count)
    buttons = [{'text': TICK + label if name in ticked else label, 'callback_data': prefix + name} for name, label in labels.items()]
    rows = [buttons[i:i + BUTTONS_PER_ROW] for i in range(0, len(buttons), BUTTONS_PER_ROW)]
    return {'inline_keyboard': rows + [last_row]}


def filter_keyboard(labels, ticked):
    return toggle_keyboard(labels, ticked, CB_TOGGLE, [{'text': 'All', 'callback_data': CB_ALL},
                                                       {'text': 'Countries ▸', 'callback_data': CB_COUNTRIES},
                                                       {'text': 'Done', 'callback_data': CB_DONE}])


def country_keyboard(labels, ticked):
    return toggle_keyboard(labels, ticked, CB_COUNTRY, [{'text': '◂ Years', 'callback_data': CB_YEARS},
                                                        {'text': 'All', 'callback_data': CB_ALL_COUNTRIES},
                                                        {'text': 'Done', 'callback_data': CB_COUNTRIES_DONE}])


def stored_filter(chat_id):
    return table.get_item(Key={'chat_id': f'{chat_id}_filter'}).get('Item', {}).get('filter') or 'all'


def send_filter_menu(chat_id):
    progress = {}

    def show_progress():
        progress['message'] = send_telegram_message(chat_id, '⏳ Counting photos…')

    labels = year_labels(photo_counts(show_progress))
    current = stored_filter(chat_id)
    years = split_filter(current)[0]
    menu = {'chat_id': chat_id, 'text': f'Current filter: {current}',
            'reply_markup': filter_keyboard(labels, set(labels) if years == ['all'] else set(years))}
    if progress:
        call_telegram('editMessageText', {**menu, 'message_id': progress['message']['message_id']})
    else:
        call_telegram('sendMessage', menu)


def send_photo(chat_id, file_key):
    city, country = helper.extract_city_and_country(file_key, S3_BUCKET_PREFIX)
    file_url = s3_client.generate_presigned_url('get_object', Params={'Bucket': S3_BUCKET, 'Key': file_key})
    logger.info(file_key)
    logger.info(city)
    logger.info(country)
    logger.info(file_url)

    try:
        send_telegram_photo(chat_id, file_url)
    except TelegramError as error:
        if error.code != 400:
            raise
        # deleted from S3 since the photo list was built, not an image, or over Telegram's 5 MB limit for photos sent by URL
        logger.warning('Telegram rejected %s: %s', file_key, error)
        return False
    # saved only after sending, so a guess is never graded against a photo that never arrived
    table.put_item(Item={'chat_id': str(chat_id), 'city': city.lower(), 'country': country.lower(), 'key': file_key})
    use_photo_credit(chat_id)
    return True


def send_random_photo(chat_id, set_filter: str):
    if not can_get_photo(chat_id):
        send_offer(chat_id, out_of_photos_text(chat_id))
        return
    files, _ = get_files(set_filter)
    sent, rejected = False, []
    while files and not sent and len(rejected) < MAX_PHOTO_ATTEMPTS:
        file_key = random.choice(files)
        sent = send_photo(chat_id, file_key)
        if not sent:
            files.remove(file_key)
            rejected.append(file_key)
    if rejected:
        drop_photos(rejected)
    if not files:
        send_telegram_message(chat_id, f"No photos match the filter {set_filter or 'all'}. Change it with /filter.")
    elif not sent:
        send_telegram_message(chat_id, "Couldn't send a photo, try /skip again")


def answer_callback(callback_query, text=None):
    payload = {'callback_query_id': callback_query['id']}
    if text:
        payload['text'] = text
    try_call_telegram('answerCallbackQuery', payload)


def read_toggles(message, prefix):
    # a menu keeps its state in its own buttons: names in callback_data, labels (with counts) and ticks in the text
    buttons = [b for row in message['reply_markup']['inline_keyboard'] for b in row if b.get('callback_data', '').startswith(prefix)]
    labels = {b['callback_data'].removeprefix(prefix): b['text'].removeprefix(TICK) for b in buttons}
    return labels, {b['callback_data'].removeprefix(prefix) for b in buttons if b['text'].startswith(TICK)}


def years_filter(dirs, ticked):
    # every year ticked (or none, for Countries ▸) means all
    return 'all' if not ticked or ticked == set(dirs) else ' '.join(d for d in dirs if d in ticked)


def apply_menu_filter(target, new_filter):
    summary = save_filter(target['chat_id'], new_filter, lambda: try_call_telegram('editMessageText', {**target, 'text': f'⏳ Setting filter to {new_filter}…'}))
    try_call_telegram('editMessageText', {**target, 'text': f'Filter is set to {new_filter} ({summary})'})
    send_random_photo(target['chat_id'], new_filter)


def handle_filter_callback(callback_query):
    message = callback_query.get('message')
    if not message or 'reply_markup' not in message:
        answer_callback(callback_query, 'Menu expired, send /filter again')
        return
    labels, ticked = read_toggles(message, CB_TOGGLE)
    data = callback_query.get('data', '')
    if data == CB_DONE and not ticked:
        answer_callback(callback_query, 'Tick at least one year, or press All')
        return
    answer_callback(callback_query)
    target = {'chat_id': message['chat']['id'], 'message_id': message['message_id']}
    if data.startswith(CB_TOGGLE):
        ticked ^= {data.removeprefix(CB_TOGGLE)}
        try_call_telegram('editMessageReplyMarkup', {**target, 'reply_markup': filter_keyboard(labels, ticked)})
    elif data == CB_ALL:
        # ticks every year, or unticks them all; Done or Countries ▸ then applies it
        ticked = set() if ticked == set(labels) else set(labels)
        try_call_telegram('editMessageReplyMarkup', {**target, 'reply_markup': filter_keyboard(labels, ticked)})
    elif data == CB_COUNTRIES:
        counts = photo_counts(lambda: try_call_telegram('editMessageText', {**target, 'text': '⏳ Counting photos…'}))
        countries = country_labels(counts, ticked or set(labels))
        current = split_filter(stored_filter(target['chat_id']))[1]
        # the years ride along in the text, so the country screen needs no stored state
        try_call_telegram('editMessageText', {**target, 'text': COUNTRY_PAGE + years_filter(labels, ticked),
                                              'reply_markup': country_keyboard(countries, {c for c in countries if c.lower() in current})})
    elif data == CB_DONE:
        apply_menu_filter(target, years_filter(labels, ticked))


def handle_country_callback(callback_query):
    message = callback_query.get('message')
    if not message or 'reply_markup' not in message or not message.get('text', '').startswith(COUNTRY_PAGE):
        answer_callback(callback_query, 'Menu expired, send /filter again')
        return
    countries, ticked = read_toggles(message, CB_COUNTRY)
    years = message['text'].removeprefix(COUNTRY_PAGE)
    data = callback_query.get('data', '')
    if data == CB_COUNTRIES_DONE and not ticked:
        answer_callback(callback_query, 'Tick at least one country, or press All')
        return
    answer_callback(callback_query)
    target = {'chat_id': message['chat']['id'], 'message_id': message['message_id']}
    if data.startswith(CB_COUNTRY):
        ticked ^= {data.removeprefix(CB_COUNTRY)}
        try_call_telegram('editMessageReplyMarkup', {**target, 'reply_markup': country_keyboard(countries, ticked)})
    elif data == CB_ALL_COUNTRIES:
        # ticks every country, or unticks them all; Done then applies it
        ticked = set() if ticked == set(countries) else set(countries)
        try_call_telegram('editMessageReplyMarkup', {**target, 'reply_markup': country_keyboard(countries, ticked)})
    elif data == CB_COUNTRIES_DONE:
        # every country ticked means no country limit
        apply_menu_filter(target, years if ticked == set(countries) else f"{years} | {', '.join(c for c in countries if c in ticked)}")
    elif data == CB_YEARS:
        # back to the year screen with the years from the text; unsaved country ticks are dropped
        labels = year_labels(photo_counts(lambda: try_call_telegram('editMessageText', {**target, 'text': '⏳ Counting photos…'})))
        try_call_telegram('editMessageText', {**target, 'text': f"Current filter: {stored_filter(target['chat_id'])}",
                                              'reply_markup': filter_keyboard(labels, set(labels) if years == 'all' else set(years.split()))})


def current_filter(chat_id):
    item = table.get_item(Key={'chat_id': f'{chat_id}_filter'}).get('Item')
    if item:
        return item['filter']
    table.put_item(Item={'chat_id': f'{chat_id}_filter', 'filter': 'all'})
    return 'all'


def open_photo(chat_id):
    return table.get_item(Key={'chat_id': str(chat_id)}).get('Item')


def mask(name, taps=1):
    # first letter of each word, then one more letter per extra tap from the left, up to half the letters;
    # word breaks and punctuation (Baden-Baden) stay visible
    title = name.title()
    letters = sum(ch.isalpha() for ch in title)
    hidden = [i for i, ch in enumerate(title) if ch.isalpha() and i > 0 and not title[i - 1].isspace()]
    shown = set(hidden[:max(0, min(taps - 1, letters // 2 - (letters - len(hidden))))])
    masked = ''.join('_' if i in hidden and i not in shown else ch for i, ch in enumerate(title))
    return '  '.join(' '.join(word) for word in masked.split())


def send_hint(chat_id, parts):
    photo = open_photo(chat_id)
    if not photo:
        send_telegram_message(chat_id, NO_PHOTO_TEXT)
        return
    # taps are kept on the open photo, so the next photo starts from the first letter again
    taps = {part: int(photo.get(f'{part}_hints', 0)) + 1 for part in parts}
    lines = [f'{part.title()}: {mask(photo[part], taps[part])}' for part in parts]
    if all(taps[part] > 1 and mask(photo[part], taps[part]) == mask(photo[part], taps[part] - 1) for part in parts):
        buttons = [CHOICES[part][0] for part in parts] + [SKIP_LABEL]
        lines.append(f"No more {' or '.join(parts)} hints. Try {', '.join(buttons[:-1])} or {buttons[-1]}.")
    else:
        table.put_item(Item={**photo, **{f'{part}_hints': n for part, n in taps.items()}})
    send_telegram_message(chat_id, '\n'.join(lines))


def photo_year(file_key):
    year = top_folder(file_key)
    return year if len(year) == 4 and year.isdigit() else None


def pick_choices(chat_id, photo, part):
    # the photo's city or country plus up to 3 others from the filter, likeliest mix-ups first:
    # for a city the same country's cities, then (for both) the same year's, since one trip's places get mixed up
    answer, year = photo[part], photo_year(photo.get('key', ''))
    names, tier = {}, {}
    for file_key in get_files(current_filter(chat_id))[0]:
        city, country = helper.extract_city_and_country(file_key, S3_BUCKET_PREFIX)
        name = city if part == 'city' else country
        names.setdefault(name.lower(), name)
        rank = 0 if part == 'city' and country.lower() == photo['country'] else 1 if year and photo_year(file_key) == year else 2
        tier[name.lower()] = min(rank, tier.get(name.lower(), 2))
    tier.pop(answer, None)
    wrong = []
    for rank in (0, 1, 2):
        pool = sorted(name for name, r in tier.items() if r == rank)
        wrong += random.sample(pool, min(MAX_CHOICES - 1 - len(wrong), len(pool)))
    choices = [names.get(answer, answer.title())] + [names[name] for name in wrong]
    random.shuffle(choices)
    return choices


def send_choices(chat_id, part):
    photo = open_photo(chat_id)
    if not photo:
        send_telegram_message(chat_id, NO_PHOTO_TEXT)
        return
    _, field, prefix, _ = CHOICES[part]
    choices = photo.get(field) or pick_choices(chat_id, photo, part)
    if len(choices) < 2:
        send_telegram_message(chat_id, f"Your filter has only one {part}, so there's nothing to choose from.")
        return
    if field not in photo:
        # saved with the open question: tapping again shows the same options, and the next photo drops them
        table.put_item(Item={**photo, field: choices})
    buttons = [{'text': choice, 'callback_data': f'{prefix}{i}'} for i, choice in enumerate(choices)]
    keyboard = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    call_telegram('sendMessage', {'chat_id': chat_id, 'text': f'Which {part}?', 'reply_markup': {'inline_keyboard': keyboard}})


def handle_choice_callback(callback_query, part):
    answer_callback(callback_query)
    message = callback_query.get('message')
    if not message:
        return
    chat_id = message['chat']['id']
    photo = open_photo(chat_id)
    label, field, prefix, score_field = CHOICES[part]
    options = {f'{prefix}{i}': choice for i, choice in enumerate((photo or {}).get(field, []))}
    picked = options.get(callback_query.get('data'))
    if not photo:
        text = NO_PHOTO_TEXT
    elif picked is None:
        text = f'These options were for an earlier photo. Tap {label} again.'
    elif picked.lower() != photo[part]:
        text = grade(chat_id, photo, 'wrong')
    else:
        # the reply for a right city pick is the one for a typed city; the score keeps picks apart
        text = grade(chat_id, photo, 'city' if part == 'city' else 'choice', score_field)
    try_call_telegram('editMessageText', {'chat_id': chat_id, 'message_id': message['message_id'], 'text': text})
    if photo and picked is not None:
        send_random(chat_id)


def handle_callback(callback_query):
    data = callback_query.get('data', '')
    if data.startswith(CB_OLD_HINT_MENU):
        answer_callback(callback_query, 'This menu is gone. Use the buttons under the text field.')
    elif data.startswith(CB_CHOICE):
        handle_choice_callback(callback_query, 'country')
    elif data.startswith(CB_CITY_CHOICE):
        handle_choice_callback(callback_query, 'city')
    elif data.startswith(CB_COUNTRY) or data in (CB_ALL_COUNTRIES, CB_COUNTRIES_DONE, CB_YEARS):
        handle_country_callback(callback_query)
    else:
        handle_filter_callback(callback_query)


def skip_photo(chat_id):
    # with no photo open (a new chat, or after a failed send) it just sends one
    photo = open_photo(chat_id)
    if photo:
        table.delete_item(Key={'chat_id': str(chat_id)})
        streak = streak_text(*record_result(chat_id, 'skipped'))
        send_telegram_message(chat_id, f"⏭️ Skipped. It was {photo['city'].title()} in {photo['country'].title()}{streak}")
    send_random(chat_id)


def get_score(chat_id):
    item = table.get_item(Key={'chat_id': f'{chat_id}_score'}).get('Item', {})
    return {field: int(item.get(field, 0)) for field in SCORE_FIELDS}


def record_result(chat_id, result):
    # result is 'city', 'country', 'hint', 'city_choice' or 'choice' (correct), 'wrong' or 'skipped'; returns the score before and after
    before = get_score(chat_id)
    score = dict(before)
    score[result] += 1
    if result in ('city', 'country', 'hint', 'city_choice', 'choice'):
        score['streak'] += 1
        score['best_streak'] = max(score['best_streak'], score['streak'])
    else:
        score['streak'] = 0
    table.put_item(Item={'chat_id': f'{chat_id}_score', **score})
    return before, score


def streak_text(before, score):
    # a growing streak, a new best, or the streak that just ended; short streaks stay quiet
    if score['streak'] >= 2:
        return f" 🔥 {score['streak']} in a row" + (', new best!' if score['streak'] > before['best_streak'] else '')
    if score['streak'] == 0 and before['streak'] >= 2:
        return f"\n💔 Your streak of {before['streak']} ended (best {score['best_streak']})"
    return ''


def send_score(chat_id):
    score = get_score(chat_id)
    correct = score['city'] + score['country'] + score['hint'] + score['city_choice'] + score['choice']
    send_telegram_message(chat_id, f"✅ {correct} correct ({score['city']} city, {score['country']} country, "
                                   f"{score['hint']} with hints, {score['city_choice']} city by choice, {score['choice']} country by choice)\n"
                                   f"❌ {score['wrong']} wrong · ⏭️ {score['skipped']} skipped\n"
                                   f"🔥 Streak: {score['streak']} (best {score['best_streak']})")


def grade(chat_id, photo, result, counted_as=None):
    # closes the open question, records the result (or counted_as) and returns the reply
    table.delete_item(Key={'chat_id': str(chat_id)})
    streak = streak_text(*record_result(chat_id, counted_as or result))
    city, country = photo['city'].title(), photo['country'].title()
    if result == 'wrong':
        return f'❌ Wrong! The correct location was: {city} in {country}{streak}'
    if result == 'city':
        return f'✅ Correct!{streak}'
    return f'✅ Correct! City was {city}{streak}'


def check_location_guess(chat_id, text):
    user_guess = text.lower().strip()
    photo = open_photo(chat_id)
    if not photo:
        send_telegram_message(chat_id, NO_PHOTO_TEXT)
        return
    city, country = photo['city'], photo['country']
    if user_guess == city or user_guess in city.split(' '):
        result = 'city'
    elif user_guess == country or user_guess in country.split(' '):
        result = 'country'
    else:
        result = 'wrong'
    hinted = result != 'wrong' and any(photo.get(f'{part}_hints') for part in ('city', 'country'))
    send_telegram_message(chat_id, grade(chat_id, photo, result, 'hint' if hinted else None))
    send_random(chat_id)


def load_allowed_chat_ids():
    # read once when a Lambda copy starts, like the token; a missing or placeholder list lets nobody in
    try:
        value = ssm_client.get_parameter(Name=ALLOWLIST_PARAMETER)['Parameter']['Value']
    except ClientError as error:
        logger.error('Cannot read %s, so nobody is let in: %s', ALLOWLIST_PARAMETER, error)
        return set()
    return {chat.strip() for chat in value.split(',') if chat.strip()} - {'placeholder'}


ALLOWED_CHAT_IDS = load_allowed_chat_ids()


def load_owner_chat_id():
    # read once when a Lambda copy starts; without it payments still work, only the owner's notice is skipped
    try:
        value = ssm_client.get_parameter(Name=OWNER_PARAMETER)['Parameter']['Value']
    except ClientError as error:
        logger.warning('Cannot read %s, so payment notices are off: %s', OWNER_PARAMETER, error)
        return None
    try:
        return int(value.strip())
    except ValueError:  # still Terraform's placeholder
        return None


OWNER_CHAT_ID = load_owner_chat_id()


def paid_access(chat_id):
    return table.get_item(Key={'chat_id': f'{chat_id}_access'}).get('Item', {})


def change_access(chat_id, change, attempts=ACCESS_SAVE_ATTEMPTS):
    # every save of the access record goes through here: it is saved only if nobody saved it since it was read, else read
    # and changed again, so a photo, a payment and a refund at the same moment can't undo each other; change must not send anything
    access = paid_access(chat_id) or {'chat_id': f'{chat_id}_access'}
    before = copy.deepcopy(access)
    result = change(access)
    if access == before:
        return result
    version = int(before.get('version', 0))
    try:
        table.put_item(Item={**access, 'version': version + 1}, ConditionExpression='attribute_not_exists(#version) OR #version = :version',
                       ExpressionAttributeNames={'#version': 'version'}, ExpressionAttributeValues={':version': version})
    except ClientError as error:
        if error.response['Error']['Code'] != 'ConditionalCheckFailedException' or attempts == 1:
            raise
        return change_access(chat_id, change, attempts - 1)
    return result


def has_month(access):
    return int(access.get('subscribed_until', 0)) > time.time()


def utc_today():
    return datetime.now(timezone.utc).strftime('%Y-%m-%d')


def free_photos_used(access):
    return int(access.get('free_used', 0)) if access.get('free_day') == utc_today() else 0


def can_get_photo(chat_id):
    if str(chat_id) in ALLOWED_CHAT_IDS:
        return True
    access = paid_access(chat_id)
    return has_month(access) or free_photos_used(access) < FREE_PHOTOS_PER_DAY or int(access.get('credits', 0)) > 0


def take_photo(access):
    # today's free photos go first, then pack photos; a running month counts nothing.
    # Returns how many free photos today had before this one, or None when it wasn't a free one
    if has_month(access):
        return None
    used = free_photos_used(access)
    if used < FREE_PHOTOS_PER_DAY:
        access.update(free_day=utc_today(), free_used=used + 1)
        return used
    if int(access.get('credits', 0)) > 0:
        access['credits'] = int(access['credits']) - 1
    return None


def use_photo_credit(chat_id):
    # once a photo arrived; the allowlist counts nothing
    if str(chat_id) in ALLOWED_CHAT_IDS:
        return
    if change_access(chat_id, take_photo) == 0:
        tell_owner_about_free_play(chat_id)


def invoice_link(payload):
    # anyone can pay a link and the payer comes with the payment, so one link per product and Lambda copy is enough
    if payload not in INVOICE_LINKS:
        if payload == 'month':
            title, extra = 'Guess Where: 1 month', {'subscription_period': SUBSCRIPTION_SECONDS}
            description = 'Unlimited photos for 30 days. Renews every 30 days until you cancel it in Telegram.'
        else:
            photos = payload.removeprefix('photos:')
            title, extra = f'Guess Where: {photos} photos', {}
            description = f'{photos} photos to guess. Each photo shown uses one, and they never expire.'
        INVOICE_LINKS[payload] = call_telegram('createInvoiceLink', {
            'title': title, 'description': description, 'payload': payload, 'provider_token': '', 'currency': 'XTR',
            'prices': [{'label': title, 'amount': PRODUCTS[payload]}], **extra})
    return INVOICE_LINKS[payload]


def out_of_photos_text(chat_id):
    # says what ran out: a month leaves its end date, a pack its photo count at 0
    access = paid_access(chat_id)
    if 'subscribed_until' in access:
        return MONTH_ENDED_TEXT
    if 'credits' in access:
        return PACK_USED_UP_TEXT
    return OUT_OF_PHOTOS_TEXT


def send_offer(chat_id, text):
    buttons = [{'text': f"⭐ {stars} · {'1 month, unlimited' if payload == 'month' else payload.removeprefix('photos:') + ' photos'}",
                'url': invoice_link(payload)} for payload, stars in PRODUCTS.items()]
    keyboard = [buttons[:1]] + [buttons[i:i + 2] for i in range(1, len(buttons), 2)]
    try_call_telegram('sendMessage', {'chat_id': chat_id, 'text': text, 'reply_markup': {'inline_keyboard': keyboard}})


def day_text(timestamp):
    when = datetime.fromtimestamp(int(timestamp), timezone.utc)
    return f'{when.day} {when:%b %Y}'


def answer_pre_checkout(query):
    # Telegram cancels the payment unless this is answered within 10 seconds
    ok = query.get('currency') == 'XTR' and PRODUCTS.get(query.get('invoice_payload')) == query.get('total_amount')
    answer = {'pre_checkout_query_id': query['id'], 'ok': ok}
    if not ok:
        answer['error_message'] = PRICE_CHANGED_TEXT
    call_telegram('answerPreCheckoutQuery', answer)


def display_name(user):
    return f"@{user['username']}" if user.get('username') else user.get('first_name', 'someone')


def tell_owner(payer, chat_id, payment, what, renewal):
    if OWNER_CHAT_ID is None:
        return
    kind = '⭐ Renewal' if renewal else '⭐ New payment'
    try_call_telegram('sendMessage', {'chat_id': OWNER_CHAT_ID, 'text': f"{kind}: {payment['total_amount']} Stars for {what} from {display_name(payer)} ({chat_id}).\n"
                                                                        f"Refund: /refund {chat_id} {payment['telegram_payment_charge_id']}"})


def refund_payment(text):
    # owner only: /refund <chat id> <charge id>, as the payment notice offers it; returns the reply for the owner
    parts = text.split()
    try:
        chat_id, charge_id = int(parts[1]), parts[2]
    except (IndexError, ValueError):
        return 'Usage: /refund <chat id> <charge id>'
    if len(parts) != 3:
        return 'Usage: /refund <chat id> <charge id>'
    access = paid_access(chat_id)
    payment = next((p for p in access.get('payments', []) if p['charge_id'] == charge_id), None)
    if payment is None:
        return f'No payment {charge_id} for chat {chat_id}.'
    if payment.get('refunded'):
        return f'Payment {charge_id} was already refunded.'
    try:
        call_telegram('refundStarPayment', {'user_id': chat_id, 'telegram_payment_charge_id': charge_id})
    except TelegramError as error:
        return f"Telegram didn't refund {charge_id}: {error.description}"
    stars = int(payment['stars'])
    if payment['payload'] == 'month':
        # the refund may already have stopped it, so a failure here is fine
        try_call_telegram('editUserStarSubscription', {'user_id': chat_id, 'telegram_payment_charge_id': charge_id, 'is_canceled': True})
    result = change_access(chat_id, partial(take_back, charge_id=charge_id))
    try_call_telegram('sendMessage', {'chat_id': chat_id, 'text': f'Your payment of {stars} Stars was refunded.'})
    return f'✅ Refunded {stars} Stars to {chat_id}. {result}'


def take_back(access, charge_id):
    # marks the payment refunded and takes back what it gave; returns what happened, for the owner
    payment = next(p for p in access['payments'] if p['charge_id'] == charge_id)
    payment['refunded'] = True
    payload = payment['payload']
    if payload == 'month':
        access['subscribed_until'] = int(time.time())
        return "The month ended and won't renew."
    if payload.startswith('photos:'):
        photos = int(payload.removeprefix('photos:'))
        taken = min(photos, int(access.get('credits', 0)))
        access['credits'] = int(access.get('credits', 0)) - taken
        return f'Took back {taken} of {photos} photos.'
    return 'There was nothing to take back.'


def tell_owner_about_free_play(chat_id):
    if OWNER_CHAT_ID is None:
        return
    # the photo code knows only the chat id, so the name comes from Telegram, once per player and day
    player = try_call_telegram('getChat', {'chat_id': chat_id}) or {}
    try_call_telegram('sendMessage', {'chat_id': OWNER_CHAT_ID, 'text': f"🆓 Free play: {display_name(player)} ({chat_id}) got today's first free photo."})


def add_payment(access, receipt, until):
    # False when this charge is already in, so no payment counts twice
    if any(p['charge_id'] == receipt['charge_id'] for p in access.get('payments', [])):
        return False
    access['payments'] = access.get('payments', []) + [receipt]
    if receipt['payload'] == 'month':
        access['subscribed_until'] = until
    elif receipt['payload'] in PRODUCTS:
        access['credits'] = int(access.get('credits', 0)) + int(receipt['payload'].removeprefix('photos:'))
    return True


def record_payment(chat_id, payment, payer):
    payload, now = payment.get('invoice_payload'), int(time.time())
    # the charge id is what a refund needs
    receipt = {'charge_id': payment['telegram_payment_charge_id'], 'payload': payload, 'stars': payment['total_amount'], 'paid_at': now}
    until = payment.get('subscription_expiration_date', now + SUBSCRIPTION_SECONDS)
    if not change_access(chat_id, partial(add_payment, receipt=receipt, until=until)):
        # Telegram resends an update whose handling failed, and that can be after the payment was saved
        logger.warning('Payment %s is already recorded', receipt['charge_id'])
        return
    renewal, start_game = False, True
    if payload == 'month':
        renewal = bool(payment.get('is_recurring') and not payment.get('is_first_recurring'))
        text = f'⭐ Your month renewed: unlimited photos until {day_text(until)}.' if renewal else f'⭐ Thanks! Unlimited photos until {day_text(until)}.'
        what = '1 month'
    elif payload in PRODUCTS:
        photos = int(payload.removeprefix('photos:'))
        text, what = f'⭐ Thanks! {photos} photos added.', f'{photos} photos'
    else:  # only if the products changed between checkout and payment
        logger.error('Payment for unknown product %s', payload)
        start_game, what = False, payload
        text = 'Thanks! Something went wrong with this payment, please use /paysupport.'
    send_telegram_message(chat_id, text)
    tell_owner(payer, chat_id, payment, what, renewal)
    if start_game and not renewal and not open_photo(chat_id):
        send_random(chat_id)


def send_terms(chat_id):
    send_telegram_message(chat_id, TERMS_TEXT)


def send_paysupport(chat_id):
    send_telegram_message(chat_id, f'For payment problems or a refund, message {SUPPORT_CONTACT} and include your chat id: {chat_id}. '
                                   "Telegram support can't help with purchases made in this bot.")


def turned_away(body, chat_id, text):
    # the photos are private: groups need the allowlist, a private chat can also pay
    callback_query = body.get('callback_query')
    if callback_query:
        chat_id = (callback_query.get('message') or {}).get('chat', {}).get('id') or callback_query.get('from', {}).get('id', '')
    if chat_id == '' or str(chat_id) in ALLOWED_CHAT_IDS or text in ('/terms', '/paysupport'):
        return False
    if int(chat_id) < 0:  # a group: a month or pack belongs to one person
        reply = f'This bot is private. Send this id to the owner: {chat_id}'
        if callback_query:
            answer_callback(callback_query, reply)
        else:
            try_call_telegram('sendMessage', {'chat_id': chat_id, 'text': reply})
        return True
    if can_get_photo(chat_id) or open_photo(chat_id):  # an open photo was paid for, so it can still be answered
        return False
    if callback_query:
        answer_callback(callback_query)
    send_offer(chat_id, out_of_photos_text(chat_id))
    return True


def handled_payment(body, message, chat_id):
    if 'pre_checkout_query' in body:
        answer_pre_checkout(body['pre_checkout_query'])
        return True
    if 'successful_payment' in message:
        record_payment(chat_id, message['successful_payment'], message.get('from', {}))
        return True
    if OWNER_CHAT_ID is not None and chat_id == OWNER_CHAT_ID and message.get('text', '').split()[:1] == ['/refund']:
        send_telegram_message(chat_id, refund_payment(message['text']))
        return True
    return False


def is_from_telegram(event):
    # Terraform creates the parameter with this value and the repo is public, so it must never count as a secret
    if WEBHOOK_SECRET_TOKEN == 'placeholder':
        return False
    received = (event.get('headers') or {}).get('x-telegram-bot-api-secret-token', '')
    return hmac.compare_digest(received.encode(), WEBHOOK_SECRET_TOKEN.encode())


def send_random(chat_id):
    send_random_photo(chat_id, current_filter(chat_id))


# /start is what Telegram's Start button sends in a new chat, and a keyboard button sends its label as a message.
# Keys drop the emoji variation selector (U+FE0F), so a label matches whether or not a client keeps it.
COMMANDS = {key.replace('\ufe0f', ''): handler for key, handler in (
    ('/start', skip_photo), ('/skip', skip_photo), (SKIP_LABEL, skip_photo),
    ('/score', send_score), (SCORE_LABEL, send_score), (FILTER_LABEL, send_filter_menu),
    ('/choose', partial(send_choices, part='country')), (CHOOSE_LABEL, partial(send_choices, part='country')),
    ('/choosecity', partial(send_choices, part='city')), (CHOOSE_CITY_LABEL, partial(send_choices, part='city')),
    ('/terms', send_terms), ('/paysupport', send_paysupport),
    *((key, partial(send_hint, parts=parts)) for command, (label, parts) in HINTS.items() for key in (command, label)))}


def lambda_handler(event, context):  # pylint: disable=W0613
    if not is_from_telegram(event):
        return {
            'statusCode': 403,
            'body': json.dumps('Forbidden')
        }
    body = json.loads(event.get('body', '{}'))
    message = body.get('message', {})
    chat_id = message.get('chat', {}).get('id', '')
    text = message.get('text', '')
    # payments come before the access check: the payer isn't allowed in yet
    if handled_payment(body, message, chat_id):
        return {'statusCode': 200, 'body': json.dumps('Payment is handled')}
    if turned_away(body, chat_id, text):
        return {'statusCode': 200, 'body': json.dumps('Chat is not allowed')}
    command = COMMANDS.get(text.replace('\ufe0f', ''))
    if 'callback_query' in body:
        handle_callback(body['callback_query'])
    elif chat_id == '' or text == '':
        # edited messages, status updates, other media: still answered with 200, or Telegram keeps resending them
        if chat_id != '' and any(key in message for key in GUESS_LIKE_MEDIA):
            send_telegram_message(chat_id, 'Send your guess as text')
    elif command:
        command(chat_id)
    elif text.strip() == '/filter':
        send_filter_menu(chat_id)
    elif text.startswith('/filter'):
        set_typed_filter(chat_id, text[8:])
    else:
        check_location_guess(chat_id, text)
    return {
        'statusCode': 200,
        'body': json.dumps('Telegram message is handled successfully!')
    }
