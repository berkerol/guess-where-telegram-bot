# Filter buttons (Lambda bot)

Status: draft, awaiting approval
Scope: `guess_where_telegram_bot_lambda_function.py` only (the webhook bot that Terraform deploys)

## Why

The current filter can't be seen: the only way is to scroll back to the last "Filter is set to"
message. Worse, tapping `/filter` in the Telegram command menu sends it with no argument, which
silently sets the filter to an empty string and replies "Filter is set to ".

Setting a filter whose cache file doesn't exist yet takes long (about 20 seconds for `all`, ~30k photos)
with no feedback.

## Goals

- A bare `/filter` (the menu tap) shows the current filter and lets you pick years with buttons.
- Typed filters keep working exactly as today, e.g. `/filter 2022 2023`, `/filter 2018/Switzerland`.
- When setting a filter has to build the cache, show "⏳ Setting filter to …" right away and turn that
  same message into "Filter is set to …" when done. When the cache exists, nothing changes (one reply).

## Non-goals

- Cache refresh. Photos change 2-4 times a year; the owner deletes the affected cache JSON files by
  hand after each `aws s3 sync --delete`. Cache behaviour stays exactly as it is.
- A progress message for `/random` building the cache (first `/random` in a chat with no filter).
- Handling a photo deleted from S3 while still in a cache (Telegram can't fetch it → Lambda errors).
- Buttons for the second level (year → country/trip folders). Typing covers it.
- Filter values that contain spaces (e.g. `2026-02-27 - 1 - France - Wissembourg`): the filter is
  stored space-separated, so these can't be used as filters. Unchanged.
- The polling bot (`guess_where_telegram_bot.py`).
- `/filter@BotName` in group chats.

## Anti-goals (a failure even if it works)

- Existing typed filters or existing cache files stop working.
- Any change to how or when caches are built.
- New dependencies or new AWS infrastructure.

## Approaches considered

| | Approach | Verdict |
|---|---|---|
| **A** | **Tick several years, then Done** | **Picked**: matches the existing multi-prefix filter |
| B | One tap sets the filter | Rejected: multi-year only by typing |

Telegram has no dropdown or argument picker for bot commands; buttons under a message (inline
keyboard) are the native way.

Cache refresh (expiry, rebuild on `/filter`, S3 events) was considered and dropped: manual cleanup
2-4 times a year is enough.

Progress message while the cache builds:

| | Approach | Verdict |
|---|---|---|
| **A** | **One message, edited in place from "⏳ Setting…" to "Filter is set to…"** | **Picked**: clean chat |
| B | Two separate messages | Rejected: extra message |
| - | Show it on every filter set, cache or not | Rejected: `get_files` may change, so show it only when building |

## Design

### `/filter` with no argument

Reply:

```
Current filter: 2022 2023
[✅ 2018] [2022] [2023]
[2024] [2025] [2026]
[All]            [Done]
```

- Buttons = the top-level folders under `S3_BUCKET_PREFIX`, from one S3 listing with `Delimiter='/'`.
- Initially ticked: the current filter's parts that equal a top-level folder. Deeper parts
  (e.g. `2018/Switzerland`) are shown in the text line only. An empty or `all` filter shows as `all`.
- Tap a year: toggle its ✅, edit the keyboard in place (`editMessageReplyMarkup`).
- **Done**: filter = ticked years joined by spaces, in button order. Then what a typed `/filter X`
  does: save to DynamoDB and call `get_files` (builds the cache only if missing). If it builds, first
  edit the menu to "⏳ Setting filter to …". Finally edit it to "Filter is set to …", buttons removed. With nothing ticked, show a short
  notice ("Tick at least one year, or press All") and keep the menu.
- **All**: same as Done with filter `all`.
- Every button tap is answered with `answerCallbackQuery` (it clears Telegram's loading spinner).

### Progress message (typed filter and buttons)

- `get_files(chat_id, set_filter, before_build=None)`: on a cache miss it calls `before_build()`
  just before listing S3. Caching itself (when/what is built, keys) is unchanged. `/random` passes
  nothing.
- Typed `/filter X`: `before_build` sends "⏳ Setting filter to X…" and keeps its message id; when done,
  that message is edited to "Filter is set to X". With no build, a single "Filter is set to X" as today.
- Buttons: `before_build` edits the menu message (see Done above).

### Where the in-progress selection lives

In the message itself: the ✅ marks on the buttons. A tap reads the keyboard from
`callback_query.message.reply_markup`. No DynamoDB writes until Done/All. If the message is too old
for Telegram to include it (inaccessible message), answer with "Menu expired, send /filter again".

### Webhook routing

- Button taps arrive as `callback_query` updates (delivered by default). Route them before the
  existing `message.chat.id`/`message.text` check, which would answer 400 today.
- `callback_data` (max 64 bytes): one value per year button plus one each for All and Done.

### Unchanged

`/random`, guessing, what typed `/filter X` saves, cache behaviour and keys, DynamoDB layout
(`{chat_id}_filter`).

## Testing

TDD with the standard library only (`unittest` + `unittest.mock`), no new dependencies.

- The module calls SSM and reads env vars at import, so tests put fake `boto3`/`botocore` modules in
  `sys.modules` before importing it, and patch `urllib.request.urlopen` to capture Telegram calls.
- Cover: typed filter with and without a cache build (progress message, then edit);
  `/random` building a cache sends no progress message; bare `/filter` reply and initial ticks (including deeper and empty filters); toggle; Done
  with selection; Done with nothing ticked; All; expired menu; typed `/filter X` unchanged; callback
  updates no longer get 400.
- CI: add a `python -m unittest` step to the lint job, so a failing test blocks deploy.

## Manual steps (not code)

- BotFather `/setcommands`: change the `filter` description to `Show or change which photos you get`.
- After deploy, check the running Lambda is the new code before trying it in Telegram.

## Docs

Update the `/filter` paragraph in `README.md` and `index.md`.

## Left to the builder

Exact `callback_data` strings, button row width, helper function names.

## Calls made by Claude (not discussed)

- Progress wording "⏳ Setting filter to …" and option A were proposed and not objected to.
- No progress message for `/random`.
