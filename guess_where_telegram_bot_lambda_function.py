import hmac
import json
import logging
import os
import random
import time
import urllib.error
import urllib.request

import boto3

from botocore.client import Config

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
BUTTONS_PER_ROW = 3
PHOTO_EXTENSIONS = ('.jpg', '.jpeg', '.png')
MAX_PHOTO_ATTEMPTS = 3
GUESS_LIKE_MEDIA = ('sticker', 'photo', 'voice')
NO_PHOTO_TEXT = 'No photo has been sent yet. Use /random first!'
SCORE_FIELDS = ('city', 'country', 'wrong', 'skipped', 'streak', 'best_streak')
HINT_PARTS = {'hint_city': ('city',), 'hint_country': ('country',), 'hint_both': ('city', 'country')}
HINT_KEYBOARD = {'inline_keyboard': [[{'text': 'City', 'callback_data': 'hint_city'},
                                      {'text': 'Country', 'callback_data': 'hint_country'},
                                      {'text': 'Both', 'callback_data': 'hint_both'}]]}


def get_files(chat_id, set_filter: str, before_build=None):
    # returns (files, cached_at); cached_at is None when the list was just built
    files = []
    cached_at = None
    try:
        response = s3_client.get_object(Bucket=S3_BUCKET, Key=f'{chat_id}_{set_filter}.json')
        files = json.loads(response['Body'].read())
        cached_at = response['LastModified']
    except s3_client.exceptions.NoSuchKey:
        if before_build:
            before_build()
        paginator = s3_client.get_paginator('list_objects_v2')
        for prefix in set_filter.split(' '):
            if prefix == 'all':
                prefix = ''
            for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=S3_BUCKET_PREFIX + prefix):
                files.extend([obj['Key'] for obj in page.get('Contents', []) if obj['Key'].lower().endswith(PHOTO_EXTENSIONS)])
        save_cache(chat_id, set_filter, files)
    return files, cached_at


def save_cache(chat_id, set_filter: str, files):
    s3_client.put_object(Bucket=S3_BUCKET, Key=f'{chat_id}_{set_filter}.json', Body=json.dumps(files))


def call_telegram(method, payload):
    with urllib.request.urlopen(urllib.request.Request(f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}', json.dumps(payload).encode('utf-8'), {'Content-Type': 'application/json'})) as response:
        return json.loads(response.read())['result']


def try_call_telegram(method, payload):
    try:
        call_telegram(method, payload)
    except urllib.error.HTTPError as error:
        # e.g. a double tap or a webhook retry: "message is not modified", "query is too old"
        logger.warning('Telegram %s failed: %s', method, error)


def send_telegram_message(chat_id, text):
    return call_telegram('sendMessage', {
        'chat_id': chat_id,
        'text': text
    })


def send_telegram_photo(chat_id, photo):
    call_telegram('sendPhoto', {
        'chat_id': chat_id,
        'photo': photo,
        'caption': 'Guess the city or country!'
    })


def save_filter(chat_id, set_filter: str, before_build=None):
    table.put_item(Item={'chat_id': f'{chat_id}_filter', 'filter': set_filter})
    started = time.monotonic()
    files, cached_at = get_files(chat_id, set_filter, before_build)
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


def list_top_level_dirs():
    dirs = []
    paginator = s3_client.get_paginator('list_objects_v2')
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=S3_BUCKET_PREFIX, Delimiter='/'):
        for common_prefix in page.get('CommonPrefixes', []):
            name = common_prefix['Prefix'].removeprefix(S3_BUCKET_PREFIX).rstrip('/')
            # filters are stored space-separated, and Telegram rejects callback_data over 64 bytes
            if ' ' not in name and len((CB_TOGGLE + name).encode()) <= 64:
                dirs.append(name)
    return dirs


def filter_keyboard(dirs, ticked):
    buttons = [{'text': TICK + d if d in ticked else d, 'callback_data': CB_TOGGLE + d} for d in dirs]
    rows = [buttons[i:i + BUTTONS_PER_ROW] for i in range(0, len(buttons), BUTTONS_PER_ROW)]
    return {'inline_keyboard': rows + [[{'text': 'All', 'callback_data': CB_ALL}, {'text': 'Done', 'callback_data': CB_DONE}]]}


def send_filter_menu(chat_id):
    current = table.get_item(Key={'chat_id': f'{chat_id}_filter'}).get('Item', {}).get('filter') or 'all'
    call_telegram('sendMessage', {
        'chat_id': chat_id,
        'text': f'Current filter: {current}',
        'reply_markup': filter_keyboard(list_top_level_dirs(), set(current.split(' ')))
    })


def send_photo(chat_id, file_key):
    city, country = helper.extract_city_and_country(file_key, S3_BUCKET_PREFIX)
    file_url = s3_client.generate_presigned_url('get_object', Params={'Bucket': S3_BUCKET, 'Key': file_key})
    logger.info(file_key)
    logger.info(city)
    logger.info(country)
    logger.info(file_url)

    try:
        send_telegram_photo(chat_id, file_url)
    except urllib.error.HTTPError as error:
        if error.code != 400:
            raise
        # deleted from S3 since the cache was built, not an image, or over Telegram's 5 MB limit for photos sent by URL
        logger.warning('Telegram rejected %s: %s', file_key, error)
        return False
    # saved only after sending, so a guess is never graded against a photo that never arrived
    table.put_item(Item={'chat_id': str(chat_id), 'city': city.lower(), 'country': country.lower()})
    return True


def send_random_photo(chat_id, set_filter: str):
    files, _ = get_files(chat_id, set_filter)
    total = len(files)
    sent = False
    while files and not sent and total - len(files) < MAX_PHOTO_ATTEMPTS:
        file_key = random.choice(files)
        sent = send_photo(chat_id, file_key)
        if not sent:
            files.remove(file_key)
    if len(files) < total:
        save_cache(chat_id, set_filter, files)
    if not files:
        send_telegram_message(chat_id, f"No photos match the filter {set_filter or 'all'}. Change it with /filter.")
    elif not sent:
        send_telegram_message(chat_id, "Couldn't send a photo, try /random again")


def answer_callback(callback_query, text=None):
    payload = {'callback_query_id': callback_query['id']}
    if text:
        payload['text'] = text
    try_call_telegram('answerCallbackQuery', payload)


def handle_filter_callback(callback_query):
    message = callback_query.get('message')
    if not message or 'reply_markup' not in message:
        answer_callback(callback_query, 'Menu expired, send /filter again')
        return
    buttons = [b for row in message['reply_markup']['inline_keyboard'] for b in row if b.get('callback_data', '').startswith(CB_TOGGLE)]
    dirs = [b['callback_data'].removeprefix(CB_TOGGLE) for b in buttons]
    ticked = {d for d, b in zip(dirs, buttons) if b['text'].startswith(TICK)}
    data = callback_query.get('data', '')
    if data == CB_DONE and not ticked:
        answer_callback(callback_query, 'Tick at least one year, or press All')
        return
    answer_callback(callback_query)
    target = {'chat_id': message['chat']['id'], 'message_id': message['message_id']}
    if data.startswith(CB_TOGGLE):
        ticked ^= {data.removeprefix(CB_TOGGLE)}
        try_call_telegram('editMessageReplyMarkup', {**target, 'reply_markup': filter_keyboard(dirs, ticked)})
    elif data in (CB_DONE, CB_ALL):
        new_filter = 'all' if data == CB_ALL else ' '.join(d for d in dirs if d in ticked)
        summary = save_filter(target['chat_id'], new_filter, lambda: try_call_telegram('editMessageText', {**target, 'text': f'⏳ Setting filter to {new_filter}…'}))
        try_call_telegram('editMessageText', {**target, 'text': f'Filter is set to {new_filter} ({summary})'})


def current_filter(chat_id):
    item = table.get_item(Key={'chat_id': f'{chat_id}_filter'}).get('Item')
    if item:
        return item['filter']
    table.put_item(Item={'chat_id': f'{chat_id}_filter', 'filter': 'all'})
    return 'all'


def open_photo(chat_id):
    return table.get_item(Key={'chat_id': str(chat_id)}).get('Item')


def mask(name):
    # first letter of each word and a blank per other letter; word breaks and punctuation (Baden-Baden) stay visible
    return '  '.join(' '.join(ch if i == 0 or not ch.isalpha() else '_' for i, ch in enumerate(word)) for word in name.title().split())


def send_hint_menu(chat_id):
    if open_photo(chat_id):
        call_telegram('sendMessage', {'chat_id': chat_id, 'text': 'Which hint?', 'reply_markup': HINT_KEYBOARD})
    else:
        send_telegram_message(chat_id, NO_PHOTO_TEXT)


def handle_hint_callback(callback_query):
    answer_callback(callback_query)
    message = callback_query.get('message')
    if not message:
        return
    photo = open_photo(message['chat']['id'])
    text = '\n'.join(f'{part.title()}: {mask(photo[part])}' for part in HINT_PARTS[callback_query['data']]) if photo else NO_PHOTO_TEXT
    try_call_telegram('editMessageText', {'chat_id': message['chat']['id'], 'message_id': message['message_id'], 'text': text})


def skip_photo(chat_id):
    photo = open_photo(chat_id)
    if not photo:
        send_telegram_message(chat_id, NO_PHOTO_TEXT)
        return
    table.delete_item(Key={'chat_id': str(chat_id)})
    record_result(chat_id, 'skipped')
    send_telegram_message(chat_id, f"⏭️ Skipped. It was {photo['city'].title()} in {photo['country'].title()}")
    send_random_photo(chat_id, current_filter(chat_id))


def get_score(chat_id):
    item = table.get_item(Key={'chat_id': f'{chat_id}_score'}).get('Item', {})
    return {field: int(item.get(field, 0)) for field in SCORE_FIELDS}


def record_result(chat_id, result):
    # result is 'city' or 'country' (correct), 'wrong' or 'skipped'; returns the updated score
    score = get_score(chat_id)
    score[result] += 1
    if result in ('city', 'country'):
        score['streak'] += 1
        score['best_streak'] = max(score['best_streak'], score['streak'])
    else:
        score['streak'] = 0
    table.put_item(Item={'chat_id': f'{chat_id}_score', **score})
    return score


def streak_text(score):
    return f" 🔥 {score['streak']} in a row" if score['streak'] >= 2 else ''


def send_score(chat_id):
    score = get_score(chat_id)
    send_telegram_message(chat_id, f"✅ {score['city'] + score['country']} correct ({score['city']} city, {score['country']} country)\n"
                                   f"❌ {score['wrong']} wrong · ⏭️ {score['skipped']} skipped\n"
                                   f"🔥 Streak: {score['streak']} (best {score['best_streak']})")


def check_location_guess(chat_id, text):
    user_guess = text.lower().strip()
    correct_location = table.get_item(Key={'chat_id': str(chat_id)})

    if 'Item' not in correct_location:
        send_telegram_message(chat_id, NO_PHOTO_TEXT)
        return

    table.delete_item(Key={'chat_id': str(chat_id)})
    city = correct_location['Item']['city']
    country = correct_location['Item']['country']
    if user_guess == city or user_guess in city.split(' '):
        send_telegram_message(chat_id, f"✅ Correct!{streak_text(record_result(chat_id, 'city'))}")
    elif user_guess == country or user_guess in country.split(' '):
        send_telegram_message(chat_id, f"✅ Correct! City was {city.title()}{streak_text(record_result(chat_id, 'country'))}")
    else:
        record_result(chat_id, 'wrong')
        send_telegram_message(chat_id, f'❌ Wrong! The correct location was: {city.title()} in {country.title()}')


def is_from_telegram(event):
    # Terraform creates the parameter with this value and the repo is public, so it must never count as a secret
    if WEBHOOK_SECRET_TOKEN == 'placeholder':
        return False
    received = (event.get('headers') or {}).get('x-telegram-bot-api-secret-token', '')
    return hmac.compare_digest(received.encode(), WEBHOOK_SECRET_TOKEN.encode())


def send_random(chat_id):
    send_random_photo(chat_id, current_filter(chat_id))


COMMANDS = {'/random': send_random, '/hint': send_hint_menu, '/skip': skip_photo, '/score': send_score}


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
    if 'callback_query' in body:
        if body['callback_query'].get('data') in HINT_PARTS:
            handle_hint_callback(body['callback_query'])
        else:
            handle_filter_callback(body['callback_query'])
    elif chat_id == '' or text == '':
        # edited messages, status updates, other media: still answered with 200, or Telegram keeps resending them
        if chat_id != '' and any(key in message for key in GUESS_LIKE_MEDIA):
            send_telegram_message(chat_id, 'Send your guess as text')
    elif text in COMMANDS:
        COMMANDS[text](chat_id)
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
