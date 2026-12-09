output "lake_bucket" {
  description = "Name of the data lake bucket."
  value       = google_storage_bucket.lake.name
}
