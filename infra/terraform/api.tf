# The REST API on Container Apps. Deployed in two steps, because the app needs a secret and data
# that must be put in place by hand first (see README):
#   1. apply with api_image empty: lake, identity and vault
#   2. upload the bundle, store the API key, then apply again with api_image set
locals {
  deploy_api = var.api_image != ""
}

# Holds the API key. The key is set with the Azure CLI, so it never enters Terraform's state.
resource "azurerm_key_vault" "main" {
  name                = "kv-deallens-${random_string.suffix.result}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tenant_id           = data.azurerm_client_config.current.tenant_id
  tags                = local.tags

  sku_name                   = "standard"
  rbac_authorization_enabled = true
  soft_delete_retention_days = 7
}

resource "azurerm_role_assignment" "deployer_vault" {
  scope                = azurerm_key_vault.main.id
  role_definition_name = "Key Vault Secrets Officer"
  principal_id         = data.azurerm_client_config.current.object_id
}

resource "azurerm_role_assignment" "api_vault" {
  scope                = azurerm_key_vault.main.id
  role_definition_name = "Key Vault Secrets User"
  principal_id         = azurerm_user_assigned_identity.api.principal_id
}

resource "azurerm_log_analytics_workspace" "main" {
  count = local.deploy_api ? 1 : 0

  name                = "log-deallens-${var.environment}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = local.tags

  sku               = "PerGB2018"
  retention_in_days = 30
  daily_quota_gb    = 0.1 # stops a noisy loop from costing money
}

resource "azurerm_container_app_environment" "main" {
  count = local.deploy_api ? 1 : 0

  name                       = "cae-deallens-${var.environment}"
  resource_group_name        = azurerm_resource_group.main.name
  location                   = azurerm_resource_group.main.location
  logs_destination           = "log-analytics"
  log_analytics_workspace_id = azurerm_log_analytics_workspace.main[0].id
  tags                       = local.tags
}

resource "azurerm_container_app" "api" {
  count = local.deploy_api ? 1 : 0

  name                         = "ca-deallens-api-${var.environment}"
  resource_group_name          = azurerm_resource_group.main.name
  container_app_environment_id = azurerm_container_app_environment.main[0].id
  revision_mode                = "Single"
  tags                         = local.tags

  identity {
    type         = "UserAssigned"
    identity_ids = [azurerm_user_assigned_identity.api.id]
  }

  secret {
    name                = "api-key"
    identity            = azurerm_user_assigned_identity.api.id
    key_vault_secret_id = "${azurerm_key_vault.main.vault_uri}secrets/deallens-api-key"
  }

  ingress {
    external_enabled           = true
    allow_insecure_connections = false
    target_port                = 8000

    traffic_weight {
      latest_revision = true
      percentage      = 100
    }
  }

  template {
    # Scales to zero when idle, so it costs nothing then. The first request after that waits
    # for the container to start and download its data.
    min_replicas = 0
    max_replicas = 1

    container {
      name   = "api"
      image  = var.api_image
      cpu    = 1
      memory = "2Gi" # peaked at 0.9 GB in a local test with 4 searches at once

      env {
        name        = "DEALLENS_API_KEY"
        secret_name = "api-key"
      }
      env {
        name  = "DEALLENS_LAKE_URL"
        value = azurerm_storage_account.lake.primary_blob_endpoint
      }
      env {
        name  = "AZURE_CLIENT_ID"
        value = azurerm_user_assigned_identity.api.client_id
      }
      env {
        name  = "DEALLENS_LLM"
        value = "none" # /ask is off until a hosted model is configured
      }

      startup_probe {
        transport               = "HTTP"
        port                    = 8000
        path                    = "/health"
        interval_seconds        = 10
        failure_count_threshold = 30 # up to 5 minutes, for the download
      }
      liveness_probe {
        transport = "HTTP"
        port      = 8000
        path      = "/health"
      }
    }
  }

  depends_on = [
    azurerm_role_assignment.api_gold,
    azurerm_role_assignment.api_vault,
  ]
}
