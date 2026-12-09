variable "project_id" {
  description = "GCP project that hosts DealLens."
  type        = string
}

variable "region" {
  description = "Default region for regional resources."
  type        = string
  default     = "us-central1"
}

variable "environment" {
  description = "Deployment environment label (dev, demo)."
  type        = string
  default     = "dev"
}
