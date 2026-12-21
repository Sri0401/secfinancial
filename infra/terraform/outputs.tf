output "resource_group" {
  description = "Resource group that holds everything."
  value       = azurerm_resource_group.main.name
}

output "lake_account" {
  description = "Name of the data lake storage account."
  value       = azurerm_storage_account.lake.name
}

output "api_identity_client_id" {
  description = "Client id of the identity the API runs as."
  value       = azurerm_user_assigned_identity.api.client_id
}
