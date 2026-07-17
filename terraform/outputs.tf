output "lambda_function_name" {
  value = aws_lambda_function.fishing_agent.function_name
}

output "sns_topic_arn" {
  value = aws_sns_topic.fishing_alerts.arn
}

output "schedule_name" {
  value = aws_scheduler_schedule.daily_check.name
}

output "fbc_report_bucket" {
  description = "Point the scraper at this via FBC_REPORT_BUCKET to upload availability reports."
  value       = aws_s3_bucket.fbc_reports.id
}
