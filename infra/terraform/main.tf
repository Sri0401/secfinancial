locals {
  labels = {
    project     = "deallens"
    environment = var.environment
    managed_by  = "terraform"
  }
}

# Data lake: bronze / silver / gold prefixes. Holds only data whose terms were verified
# (see README "Data sources and terms of use"). CMEK via Cloud KMS is added in phase 6.
resource "google_storage_bucket" "lake" {
  name     = "${var.project_id}-deallens-lake"
  location = var.region
  labels   = merge(local.labels, { data_sources = "sec-public" })

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = var.environment != "demo"

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      num_newer_versions = 3
    }
    action {
      type = "Delete"
    }
  }
}
