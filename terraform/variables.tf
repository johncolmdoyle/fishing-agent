variable "aws_region" {
  description = "Region to deploy into (Bedrock Nova + Scheduler + Lambda all available in us-east-1)"
  type        = string
  default     = "us-east-1"
}

variable "notification_email" {
  description = "Where the agent emails its daily verdict"
  type        = string
}

variable "home_lat" {
  description = "Latitude used for the NWS forecast lookup. Default is roughly Charleston Harbor entrance — adjust to your exact marina."
  type        = string
  default     = "32.7765"
}

variable "home_lon" {
  description = "Longitude used for the NWS forecast lookup."
  type        = string
  default     = "-79.9311"
}

variable "tide_station" {
  description = "NOAA CO-OPS station ID. 8665530 = Charleston, Cooper River Entrance."
  type        = string
  default     = "8665530"
}

variable "timezone" {
  description = "IANA timezone for schedule + calendar window math."
  type        = string
  default     = "America/New_York"
}

variable "google_secret_name" {
  description = "Name of the Secrets Manager secret Terraform creates for the Google OAuth credentials; the Lambda fetches it by this name at runtime."
  type        = string
  default     = "fishing-agent/google-oauth"
}

# The three Google OAuth values. client_id/secret come from the Desktop OAuth
# client you create in Google Cloud; refresh_token comes from running
# scripts/get_google_refresh_token.py once locally. Put all three in a
# gitignored terraform.tfvars — Terraform stores them in the secret for you.
variable "google_client_id" {
  description = "Google OAuth client ID (…apps.googleusercontent.com)."
  type        = string
  sensitive   = true
}

variable "google_client_secret" {
  description = "Google OAuth client secret (GOCSPX-…)."
  type        = string
  sensitive   = true
}

variable "google_refresh_token" {
  description = "Refresh token printed by scripts/get_google_refresh_token.py."
  type        = string
  sensitive   = true
}

variable "bedrock_model_id" {
  description = "Bedrock model ID for the verdict. Confirm the exact ID in the Bedrock console model catalog and request access before deploying."
  type        = string
  default     = "amazon.nova-micro-v1:0"
}

variable "bedrock_region" {
  type    = string
  default = "us-east-1"
}

variable "schedule_expression" {
  description = "When the daily digest runs, in the timezone set above."
  type        = string
  default     = "cron(0 6 * * ? *)"
}

variable "weather_watch_expression" {
  description = "How often the weather watcher runs (compares forecasts, alerts on actionable change)."
  type        = string
  default     = "rate(6 hours)"
}

variable "fbc_reservation_url" {
  description = "Optional: direct link to your Freedom Boat Club reservation page, appended to the notification so booking is one tap away. Leave blank to omit."
  type        = string
  default     = ""
}

variable "window_days" {
  description = "How many days, starting LOOKAHEAD_DAYS out, the agent scans each run."
  type        = string
  default     = "7"
}

variable "fbc_report_bucket" {
  description = "S3 bucket name for FBC availability reports the local scraper uploads and the Lambda reads. Must be globally unique."
  type        = string
  default     = "fishing-agent-fbc-reports"
}

variable "fbc_report_prefix" {
  description = "Key prefix within the bucket for the per-date report objects."
  type        = string
  default     = "fbc-reports"
}
