terraform {
  required_version = ">= 1.15"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.93"
    }
  }
}

provider "aws" {
  region = "eu-central-1"
}

variable "bucket_name" {
  description = "The name of the S3 bucket"
  type        = string
}

resource "aws_iam_role" "iam_role" {
  name               = "guess-where-telegram-bot-role-3ytihhvk"
  assume_role_policy = data.aws_iam_policy_document.assume_role_policy.json
  path               = "/service-role/"
}

data "aws_iam_policy_document" "assume_role_policy" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role_policy_attachment" "execution_role" {
  policy_arn = "arn:aws:iam::643987649376:policy/service-role/AWSLambdaBasicExecutionRole-42b92673-7cdf-4239-bd87-134d6a7b6ac8"
  role       = aws_iam_role.iam_role.name
}

resource "aws_iam_role_policy" "bot_data_access" {
  name   = "AccessBotBucketAndTable"
  role   = aws_iam_role.iam_role.id
  policy = data.aws_iam_policy_document.bot_data_access_policy.json
}

data "aws_iam_policy_document" "bot_data_access_policy" {
  # ListBucket is also what makes a missing cache file a NoSuchKey instead of AccessDenied
  statement {
    sid       = "ListPhotos"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.s3_bucket.arn]
  }
  # Presigned photo URLs are signed with this role, so Telegram's downloads need GetObject too
  statement {
    sid       = "ReadPhotosAndCaches"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.s3_bucket.arn}/*"]
  }
  statement {
    sid       = "WriteCaches"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.s3_bucket.arn}/*.json"]
  }
  statement {
    sid       = "GameState"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"]
    resources = [aws_dynamodb_table.dynamodb_table.arn]
  }
}

resource "aws_iam_role_policy" "ssm_parameter_access" {
  name   = "GetParameterFromParameterStore"
  role   = aws_iam_role.iam_role.id
  policy = data.aws_iam_policy_document.ssm_get_parameter_policy.json
}

data "aws_iam_policy_document" "ssm_get_parameter_policy" {
  statement {
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.ssm_parameter.arn, aws_ssm_parameter.webhook_secret_token.arn, aws_ssm_parameter.allowed_chat_ids.arn, aws_ssm_parameter.owner_chat_id.arn]
    sid       = "GetParameterFromParameterStore"
  }
  statement {
    actions   = ["kms:Decrypt"]
    resources = ["*"]
    sid       = "DecryptParametersViaParameterStore"
    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["ssm.eu-central-1.amazonaws.com"]
    }
  }
}

resource "aws_lambda_function" "lambda_function" {
  function_name = "arn:aws:lambda:eu-central-1:643987649376:function:guess-where-telegram-bot"
  role          = aws_iam_role.iam_role.arn
  handler       = "guess_where_telegram_bot_lambda_function.lambda_handler"
  runtime       = "python3.12"
  architectures = ["arm64"]
  timeout       = 60
  memory_size   = 256 # CPU grows with memory; 128 MB peaked at 114 MB with little CPU to read the photo list
  filename      = "placeholder.zip"
  layers        = ["arn:aws:lambda:eu-central-1:187925254637:layer:AWS-Parameters-and-Secrets-Lambda-Extension-Arm64:12"]

  environment {
    variables = {
      S3_BUCKET                              = var.bucket_name
      S3_BUCKET_PREFIX                       = "Photos/"
      PARAMETERS_SECRETS_EXTENSION_LOG_LEVEL = "WARN"
    }
  }

  lifecycle {
    # CI deploys the code; the README's allowlist refresh edits the description to start fresh copies
    ignore_changes = [filename, description]
  }
}

resource "aws_lambda_function_url" "lambda_function_url" {
  function_name      = aws_lambda_function.lambda_function.function_name
  authorization_type = "NONE"
}

resource "aws_dynamodb_table" "dynamodb_table" {
  name         = "guess-where-telegram-bot"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "chat_id"

  attribute {
    name = "chat_id"
    type = "S"
  }
}

resource "aws_s3_bucket" "s3_bucket" {
  bucket = var.bucket_name
}

resource "aws_ssm_parameter" "ssm_parameter" {
  name  = "/guess-where-telegram-bot/TELEGRAM_BOT_TOKEN"
  type  = "SecureString"
  value = "placeholder"

  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_ssm_parameter" "webhook_secret_token" {
  name  = "/guess-where-telegram-bot/WEBHOOK_SECRET_TOKEN"
  type  = "SecureString"
  value = "placeholder"

  lifecycle {
    ignore_changes = [value]
  }
}

# chat ids that may use the bot, comma-separated; the placeholder lets nobody in
resource "aws_ssm_parameter" "allowed_chat_ids" {
  name  = "/guess-where-telegram-bot/ALLOWED_CHAT_IDS"
  type  = "StringList"
  value = "placeholder"

  lifecycle {
    ignore_changes = [value]
  }
}

# the owner's chat id, told about every payment and each player's first free photo of the day; the placeholder turns those notices off
resource "aws_ssm_parameter" "owner_chat_id" {
  name  = "/guess-where-telegram-bot/OWNER_CHAT_ID"
  type  = "String"
  value = "placeholder"

  lifecycle {
    ignore_changes = [value]
  }
}

variable "alert_email" {
  description = "Where the error alarm and the budget alert go; set it in terraform.tfvars (gitignored), not in this public file"
  type        = string
}

resource "aws_sns_topic" "alerts" {
  name = "guess-where-telegram-bot-alerts"
}

# AWS emails a confirmation link first; alarms reach the inbox only after it is clicked
resource "aws_sns_topic_subscription" "alerts_email" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# Telegram resends an update until it gets a 200, so a lasting bug shows up as a burst of errors
resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name          = "guess-where-telegram-bot-errors"
  alarm_description   = "The bot's Lambda keeps failing"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.lambda_function.function_name }
  statistic           = "Sum"
  period              = 900
  evaluation_periods  = 1
  threshold           = 3
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}

# a normal month is about $1 (mostly Infrequent Access storage), so $2 means something unusual; covers the whole account
resource "aws_budgets_budget" "monthly" {
  name         = "guess-where-telegram-bot-monthly"
  budget_type  = "COST"
  limit_amount = "2"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.alert_email]
  }
}

output "lambda_function_url" {
  value = aws_lambda_function_url.lambda_function_url.function_url
}
