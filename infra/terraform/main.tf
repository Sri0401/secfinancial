locals {
  tags = {
    project     = "deallens"
    environment = var.environment
    managed_by  = "terraform"
  }
}

data "azurerm_client_config" "current" {}

resource "azurerm_resource_group" "main" {
  name     = "rg-deallens-${var.environment}"
  location = var.location
  tags     = local.tags
}

# Storage account names are global and at most 24 characters, so a short random suffix is added.
resource "random_string" "suffix" {
  length  = 6
  upper   = false
  special = false
}

# Data lake (ADLS Gen2). Holds only data whose terms were verified (see README "Data sources
# and terms of use"). Access is by Entra ID identity only: account keys are switched off.
resource "azurerm_storage_account" "lake" {
  name                = "stdeallens${random_string.suffix.result}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = merge(local.tags, { data_sources = "sec-public" })

  account_kind             = "StorageV2"
  account_tier             = "Standard"
  account_replication_type = "LRS"
  is_hns_enabled           = true

  min_tls_version                 = "TLS1_2"
  https_traffic_only_enabled      = true
  shared_access_key_enabled       = false
  default_to_oauth_authentication = true
  allow_nested_items_to_be_public = false

  # Lakes with a hierarchical namespace cannot keep versions, so deletes are kept for a week.
  blob_properties {
    delete_retention_policy {
      days = 7
    }
    container_delete_retention_policy {
      days = 7
    }
  }
}

resource "azurerm_storage_container" "layer" {
  for_each = toset(["bronze", "silver", "gold"])

  name                  = each.key
  storage_account_id    = azurerm_storage_account.lake.id
  container_access_type = "private"
}

# Owning a subscription does not include reading its data, so the deployer is granted it here.
resource "azurerm_role_assignment" "deployer_lake" {
  scope                = azurerm_storage_account.lake.id
  role_definition_name = "Storage Blob Data Contributor"
  principal_id         = data.azurerm_client_config.current.object_id
}

# The identity the API will run as. It can read the finished data and nothing else.
resource "azurerm_user_assigned_identity" "api" {
  name                = "id-deallens-api-${var.environment}"
  resource_group_name = azurerm_resource_group.main.name
  location            = azurerm_resource_group.main.location
  tags                = local.tags
}

resource "azurerm_role_assignment" "api_gold" {
  scope                = azurerm_storage_container.layer["gold"].id
  role_definition_name = "Storage Blob Data Reader"
  principal_id         = azurerm_user_assigned_identity.api.principal_id
}

# Budgets send email; they do not stop spending.
resource "azurerm_consumption_budget_resource_group" "main" {
  count = var.alert_email == "" ? 0 : 1

  name              = "budget-deallens-${var.environment}"
  resource_group_id = azurerm_resource_group.main.id
  amount            = var.monthly_budget
  time_grain        = "Monthly"

  time_period {
    start_date = var.budget_start
  }

  notification {
    operator       = "GreaterThanOrEqualTo"
    threshold      = 50
    threshold_type = "Actual"
    contact_emails = [var.alert_email]
  }

  notification {
    operator       = "GreaterThanOrEqualTo"
    threshold      = 100
    threshold_type = "Forecasted"
    contact_emails = [var.alert_email]
  }
}
