variable "location" {
  description = "Azure region. Student subscriptions allow only a few; see README."
  type        = string
  default     = "australiaeast"
}

variable "environment" {
  description = "Deployment environment label."
  type        = string
  default     = "dev"

  validation {
    condition     = contains(["dev", "demo"], var.environment)
    error_message = "environment must be dev or demo."
  }
}

variable "alert_email" {
  description = "Where budget alerts go. Empty: no budget is created."
  type        = string
  default     = ""
}

variable "monthly_budget" {
  description = "Monthly budget for the resource group, in the subscription's billing currency."
  type        = number
  default     = 5
}

variable "budget_start" {
  description = "First day of the month the budget starts in. Must not be in the past month."
  type        = string
  default     = "2026-12-01T00:00:00Z"
}

variable "api_image" {
  description = "Public container image of the API, tagged with a commit. Empty: no API is deployed."
  type        = string
  default     = ""
}
