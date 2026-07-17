terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

# --- Package the Lambda (single file, zero pip deps: stdlib + boto3 only) ---
data "archive_file" "lambda_zip" {
  type        = "zip"
  source_dir  = "${path.module}/../lambda"
  output_path = "${path.module}/build/fishing-agent.zip"
}

# --- FBC availability reports (written by the local scraper, read by Lambda) ---
resource "aws_s3_bucket" "fbc_reports" {
  bucket        = var.fbc_report_bucket
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "fbc_reports" {
  bucket                  = aws_s3_bucket.fbc_reports.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

# Reports, reservations, and forecast state all go stale within days; expire
# everything in the bucket so it self-cleans.
resource "aws_s3_bucket_lifecycle_configuration" "fbc_reports" {
  bucket = aws_s3_bucket.fbc_reports.id
  rule {
    id     = "expire-old-objects"
    status = "Enabled"
    filter {}
    expiration {
      days = 14
    }
  }
}

# --- Google OAuth credentials (Terraform-managed secret) ---
resource "aws_secretsmanager_secret" "google_oauth" {
  name = var.google_secret_name
}

resource "aws_secretsmanager_secret_version" "google_oauth" {
  secret_id = aws_secretsmanager_secret.google_oauth.id
  secret_string = jsonencode({
    client_id     = var.google_client_id
    client_secret = var.google_client_secret
    refresh_token = var.google_refresh_token
  })
}

# --- Notifications ---
resource "aws_sns_topic" "fishing_alerts" {
  name = "fishing-agent-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.fishing_alerts.arn
  protocol  = "email"
  endpoint  = var.notification_email
}

# --- Lambda execution role ---
resource "aws_iam_role" "lambda_role" {
  name = "fishing-agent-lambda-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "lambda_policy" {
  name = "fishing-agent-lambda-policy"
  role = aws_iam_role.lambda_role.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "arn:aws:logs:*:*:*"
      },
      {
        Effect   = "Allow"
        Action   = ["secretsmanager:GetSecretValue"]
        Resource = aws_secretsmanager_secret.google_oauth.arn
      },
      {
        Effect   = "Allow"
        Action   = ["sns:Publish"]
        Resource = aws_sns_topic.fishing_alerts.arn
      },
      {
        Effect   = "Allow"
        Action   = ["bedrock:InvokeModel", "bedrock:Converse"]
        Resource = "*"
      },
      {
        Effect   = "Allow"
        Action   = ["s3:GetObject", "s3:PutObject"]
        Resource = "${aws_s3_bucket.fbc_reports.arn}/*"
      }
    ]
  })
}

resource "aws_lambda_function" "fishing_agent" {
  function_name    = "fishing-agent"
  role             = aws_iam_role.lambda_role.arn
  handler          = "handler.handler"
  runtime          = "python3.12"
  timeout          = 120
  filename         = data.archive_file.lambda_zip.output_path
  source_code_hash = data.archive_file.lambda_zip.output_base64sha256

  environment {
    variables = {
      HOME_LAT                = var.home_lat
      HOME_LON                = var.home_lon
      TIDE_STATION            = var.tide_station
      TIMEZONE                = var.timezone
      LOOKAHEAD_DAYS          = "2"
      WINDOW_DAYS             = var.window_days
      MORNING_START_HOUR      = "7"
      AFTERNOON_START_HOUR    = "13"
      BLOCK_HOURS             = "4"
      SNS_TOPIC_ARN           = aws_sns_topic.fishing_alerts.arn
      GOOGLE_SECRET_NAME      = var.google_secret_name
      BEDROCK_MODEL_ID        = var.bedrock_model_id
      BEDROCK_REGION          = var.bedrock_region
      FBC_RESERVATION_URL     = var.fbc_reservation_url
      FBC_REPORT_BUCKET       = aws_s3_bucket.fbc_reports.id
      FBC_REPORT_PREFIX       = var.fbc_report_prefix
      FBC_RESERVATIONS_PREFIX = "reservations"
      FORECAST_STATE_PREFIX   = "forecast-state"
    }
  }
}

# --- EventBridge Scheduler: the "always-on" trigger ---
resource "aws_scheduler_schedule" "daily_check" {
  name       = "fishing-agent-daily-check"
  group_name = "default"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = var.schedule_expression
  schedule_expression_timezone = var.timezone

  target {
    arn      = aws_lambda_function.fishing_agent.arn
    role_arn = aws_iam_role.scheduler_role.arn
  }
}

# --- EventBridge Scheduler: the every-6h weather watcher ---
resource "aws_scheduler_schedule" "weather_watch" {
  name       = "fishing-agent-weather-watch"
  group_name = "default"

  flexible_time_window {
    mode = "OFF"
  }

  schedule_expression          = var.weather_watch_expression
  schedule_expression_timezone = var.timezone

  target {
    arn      = aws_lambda_function.fishing_agent.arn
    role_arn = aws_iam_role.scheduler_role.arn
    input    = jsonencode({ mode = "weather-watch" })
  }
}

resource "aws_iam_role" "scheduler_role" {
  name = "fishing-agent-scheduler-role"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "scheduler_policy" {
  name = "fishing-agent-scheduler-policy"
  role = aws_iam_role.scheduler_role.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.fishing_agent.arn
    }]
  })
}
