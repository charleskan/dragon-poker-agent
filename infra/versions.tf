terraform {
  required_version = "~> 1.17.3"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "= 8.12.0"
    }
  }

  backend "gcs" {
    bucket = "drapo-prod-12345-terraform"
    prefix = "prod"
  }
}

locals {
  project = "drapo-prod-12345"
  region  = "asia-northeast1"
}

provider "google" {
  project = local.project
  region  = local.region
}
