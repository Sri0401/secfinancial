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

output "key_vault" {
  description = "Vault that holds the API key."
  value       = azurerm_key_vault.main.name
}

output "api_url" {
  description = "Address of the API, once deployed."
  value       = local.deploy_api ? "https://${azurerm_container_app.api[0].ingress[0].fqdn}" : null
}
