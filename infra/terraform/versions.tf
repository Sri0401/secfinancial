terraform {
  required_version = ">= 1.9"

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 4.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }

  # State is kept in a local file, which .gitignore excludes. One person deploys this for now;
  # move it to an azurerm backend before a second person or CI does.
}

provider "azurerm" {
  # The subscription is read from ARM_SUBSCRIPTION_ID, so its id is never written in the repo.
  features {}
  storage_use_azuread = true # account keys are switched off

  # Registering every provider needs rights and time; register the few used here once by hand.
  resource_provider_registrations = "none"
}
