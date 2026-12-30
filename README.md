# Guess Where Telegram Bot

[![Sonarcloud Status](https://sonarcloud.io/api/project_badges/measure?project=berkerol_guess-where-telegram-bot&metric=alert_status)](https://sonarcloud.io/dashboard?id=berkerol_guess-where-telegram-bot)
[![CI](https://github.com/berkerol/guess-where-telegram-bot/actions/workflows/lint_and_deploy.yml/badge.svg?branch=master)](https://github.com/berkerol/guess-where-telegram-bot/actions/workflows/lint_and_deploy.yml)
[![contributions welcome](https://img.shields.io/badge/contributions-welcome-brightgreen.svg)](https://github.com/berkerol/guess-where-telegram-bot/issues)
[![license](https://img.shields.io/badge/license-GNU%20GPL%20v3.0-blue.svg)](https://github.com/berkerol/guess-where-telegram-bot/blob/master/LICENSE)

Telegram bot that lets you guess the location of a random photo. Inspired by another game of mine [guess-where](https://github.com/berkerol/guess-where).

Play it on Telegram: [@berkerolPhotoBot](https://t.me/berkerolPhotoBot)

## Overview

### How to play

1. Tap **Start** (or send `/start`) to receive a random photo.
2. Send your guess, a city or a country, as a message. You get feedback (correct or wrong), and the next photo arrives right away.
3. Use the buttons in place of the phone keyboard, or the commands below. Tap the text field to type your guess.

### Commands

| Command | What it does |
| --- | --- |
| `/city` (`💡 City Hint`) | Shows the city's first letter and a blank for each other letter, like `R _ _ _`. Each word of a longer name gets its own first letter. Tap again for one more letter, up to half the name. A right guess after any hint counts as "with hints" in `/score`. |
| `/country` (`💡 Country Hint`) | Shows the same for the country. |
| `/both` (`💡 Both Hints`) | Shows the same for the city and the country. |
| `/choosecity` (`🏙️ Choose City`) | Lets you pick the city from up to 4 options, cities from the same country first. A right pick counts as "city by choice" in `/score`. |
| `/choose` (`🌍 Choose Country`) | Lets you pick the country from up to 4 options, countries from the same year first. A right pick counts as "country by choice" in `/score`. |
| `/skip` (`⏭️ Skip`) | Reveals the answer and sends the next photo. With no photo open, it just sends one. |
| `/score` (`📊 Score`) | Shows how many you got right, wrong or skipped, and your current and best streak. |
| `/filter` (`🔍 Filter`) | Shows the current filter and lets you pick years with buttons, then narrow them down to countries with `Countries ▸` (`◂ Years` goes back). Each button shows how many photos it holds. |
| `/terms` | Shows the terms and privacy note. |
| `/paysupport` | Shows how to get help with a payment. |

### Typed filters

Instead of the buttons, you can type a filter directly. Setting a filter sends the first photo from it.

* Prefixes for intermediate directories, for example `/filter 2022 2023` or `/filter 2018/Italy`
* Countries after a `|`, for example `/filter 2023 | Italy, Costa Rica` or `/filter all | Italy`

### Access

Chats on the allowlist play for free. Other chats get 3 free photos every day (reset at midnight UTC), and can pay with Telegram Stars for more: ⭐ 500 a month for unlimited photos, or packs of 5, 10, 50 or 100 photos at ⭐ 2 per photo.

### Scripts

There are 2 scripts that use the Telegram API in 2 different ways.

* `guess_where_telegram_bot.py` (old and unmaintained): This is using the polling method (fetching new messages from Telegram API periodically) with python-telegram-bot library (`getUpdates`). It needs to be run on a server (e.g. AWS EC2).
* `guess_where_telegram_bot_lambda_function.py`: This is used as a webhook that will be called by Telegram to receive new messages. It needs to be run as a function (e.g. AWS Lambda).

## Polling (`guess_where_telegram_bot.py`)

> This script is old and unmaintained. It has none of the newer features (filter buttons, hints, scores, payments, allowlist) and shares one photo list across all chats. The webhook below is what runs. It is made with [python-telegram-bot](https://python-telegram-bot.org/).

### Installation & Usage

```sh
pipenv install
pipenv shell # without this you can also do: pipenv run python3 guess_where_telegram_bot.py
python3 guess_where_telegram_bot.py
```

### Prerequisites

Following environment variables have to be set.

* S3_BUCKET
* S3_BUCKET_PREFIX
* AWS_ACCESS_KEY
* AWS_SECRET_ACCESS_KEY
* TELEGRAM_BOT_TOKEN

## Webhook (`guess_where_telegram_bot_lambda_function.py`)

### Usage

It is using the following AWS services.

* **Lambda** to run the Python script
* **DynamoDB** to store each chat's current photo, filter, score and payments
* **S3** to store the photos, and one list of every photo in `cache/all.json`. Each Lambda copy keeps it in memory, works every filter and the filter menus' totals out of it, and downloads it again only when it changed. After adding or deleting photos, delete `cache/all.json`; the next request rebuilds it
* **Systems Manager Parameter Store** to store the `TELEGRAM_BOT_TOKEN`, `WEBHOOK_SECRET_TOKEN`, `ALLOWED_CHAT_IDS` and `OWNER_CHAT_ID`
* **CloudWatch** to store the logs, with an alarm that emails when the function keeps failing
* **AWS Budgets** to email when the month's cost passes $2 (a normal month is about $1)

### Prerequisites

AWS services need to be set up with Terraform using `main.tf`. Put the email for the error alarm and the budget alert in `terraform.tfvars` (gitignored) as `alert_email = "you@example.com"`, and click the confirmation link AWS sends to it.

Telegram webhook needs to be set with a secret token, so the function only accepts requests that come from Telegram (all others get `403`). Set a random secret, then register the webhook with it (nothing secret is printed):

```sh
aws ssm put-parameter --region eu-central-1 --name /guess-where-telegram-bot/WEBHOOK_SECRET_TOKEN --type SecureString --overwrite --value "$(openssl rand -hex 32)"
SECRET=$(aws ssm get-parameter --region eu-central-1 --name /guess-where-telegram-bot/WEBHOOK_SECRET_TOKEN --with-decryption --query Parameter.Value --output text)
TOKEN=$(aws ssm get-parameter --region eu-central-1 --name /guess-where-telegram-bot/TELEGRAM_BOT_TOKEN --with-decryption --query Parameter.Value --output text)
curl -s "https://api.telegram.org/bot$TOKEN/setWebhook" --form-string "url={LAMBDA_FUNCTION_URL}" --form-string "secret_token=$SECRET"
```

While the parameter still holds Terraform's `placeholder` value, every request is rejected.

Only the chats listed in `ALLOWED_CHAT_IDS` can play; any other chat only gets a reply with its id, to send to the owner. To allow chats, list all of their ids (the list is replaced). The function reads it once when it starts, so the second command makes it start fresh and apply the change right away:

```sh
aws ssm put-parameter --region eu-central-1 --name /guess-where-telegram-bot/ALLOWED_CHAT_IDS --type StringList --overwrite --value "111111111,222222222"
aws lambda update-function-configuration --region eu-central-1 --function-name guess-where-telegram-bot --description "allowlist updated $(date -u +%FT%TZ)"
```

While the parameter is missing or still holds Terraform's `placeholder` value, nobody can play for free.

The bot tells the owner about every payment and renewal (amount, product, payer and charge id), and about each player's first free photo of the day (player and chat id), when `OWNER_CHAT_ID` holds the owner's chat id. It is read once when the function starts, like the allowlist:

```sh
aws ssm put-parameter --region eu-central-1 --name /guess-where-telegram-bot/OWNER_CHAT_ID --type String --overwrite --value "111111111"
```

Payments are stored per chat in the DynamoDB item `{chat_id}_access`: `free_day` and `free_used` (today's free photos), `credits` (pack photos left), `subscribed_until` (Unix time) and `payments`, which keeps each payment's `charge_id`, so a payment Telegram sends again is counted once. `version` goes up with every save, and a save only goes through if nobody saved the item since it was read, so a photo, a payment and a refund at the same moment can't undo each other. To refund a payment, send `/refund {CHAT_ID} {CHARGE_ID}` to the bot from the owner chat; every payment notice ends with that line, ready to copy. It refunds the Stars, takes back the pack's unused photos or ends the month and stops its renewal, marks the payment as refunded and tells the payer. Without `OWNER_CHAT_ID`, refund by hand, then adjust or delete that item:

```sh
TOKEN=$(aws ssm get-parameter --region eu-central-1 --name /guess-where-telegram-bot/TELEGRAM_BOT_TOKEN --with-decryption --query Parameter.Value --output text)
curl -s "https://api.telegram.org/bot$TOKEN/refundStarPayment" --form-string "user_id={CHAT_ID}" --form-string "telegram_payment_charge_id={CHARGE_ID}"
curl -s "https://api.telegram.org/bot$TOKEN/editUserStarSubscription" --form-string "user_id={CHAT_ID}" --form-string "telegram_payment_charge_id={CHARGE_ID}" --form-string "is_canceled=true"
```

## Photo Structure

Photos can only be read if they are structured in a specific way. Only `.jpg`, `.jpeg` and `.png` files count as photos; videos and other files are skipped.

### Directories by city as last directory

`{PATH}/{COUNTRY}/{CITY}/**/{PHOTO}.jpg`

City or country directory name should be guessed. `{COUNTRY}` **DOESN'T** have to be country, it can be anything. It is just my current setup. `**` in between can contain any number of directories from 0 to N.

### Directory by city as last element

`{PATH}/{DATE} - {ORDER} - {COUNTRY} - {CITY}/**/{PHOTO}.jpg`

City or country name should be guessed. `{DATE} - {ORDER} - {COUNTRY}` part **DOESN'T** have to be in that structure as long as elements are separated with ` - ` and city is the last element. It is just my current setup. `**` in between can contain any number of directories from 0 to N.

## Photo Source

Photos can be read from S3 bucket.

### S3 Bucket

Use with or without prefix, for example `s3://{BUCKET}` or `s3://{BUCKET}/{PREFIX}/`

There must be at least one directory between bucket and photo directories in your structure, for example `s3://{BUCKET}/Photos/{COUNTRY}/{CITY}/**/{PHOTO}.jpg` or `s3://{BUCKET}/Photos/2022/{DATE} - {ORDER} - {COUNTRY} - {CITY}/**/{PHOTO}.jpg`

## References

* [boto3 S3](https://boto3.amazonaws.com/v1/documentation/api/latest/reference/services/s3.html)

## Continuous Integration

It is set up using GitHub Actions in `.github/workflows/lint_and_deploy.yml`: the `test` job runs the unit tests and the `lint` job runs flake8 and pylint, side by side. Deploy waits for both. To run the tests locally (they fake AWS and Telegram, so nothing needs to be set up):

```sh
python3 -m unittest
```

`.github/workflows/terraform.yml` checks `main.tf` when it, the lock file or `.tflint.hcl` changes: `terraform fmt`, `terraform validate` (without AWS credentials) and [TFLint](https://github.com/terraform-linters/tflint) with its AWS rules. To run them locally:

```sh
terraform fmt -check -recursive
terraform validate
tflint --init && tflint
```

## Continuous Delivery

`guess_where_telegram_bot_lambda_function.py` is deployed to AWS Lambda automatically using GitHub Actions in the `deploy` job in `.github/workflows/lint_and_deploy.yml`, on every push (to any branch) that changes the bot or its tests. It skips the upload when the same code is already live, like the merge to `master` right after a branch deploy.

## Contribution

Feel free to [contribute](https://github.com/berkerol/guess-where-telegram-bot/issues).

## Distribution

You can distribute this software freely under [GNU GPL v3.0](https://github.com/berkerol/guess-where-telegram-bot/blob/master/LICENSE).
