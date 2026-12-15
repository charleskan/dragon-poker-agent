# This stack intentionally cannot change IAM, enable APIs or execute phone jobs.
locals {
  release = jsondecode(file("${path.module}/release.json"))
  images  = local.release == null ? {} : { prod = local.release }
  repo    = "${local.region}-docker.pkg.dev/${local.project}/drapo"
  web_sa  = "drapo-web@${local.project}.iam.gserviceaccount.com"
  job_sa  = "drapo-worker@${local.project}.iam.gserviceaccount.com"
}

resource "google_artifact_registry_repository" "images" {
  project       = local.project
  location      = local.region
  repository_id = "drapo"
  format        = "DOCKER"
  lifecycle { prevent_destroy = true }
}

resource "google_storage_bucket" "profiles" {
  project                     = local.project
  name                        = "${local.project}-profiles"
  location                    = local.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  lifecycle { prevent_destroy = true }
}

# Secret versions are populated outside Terraform. No passwords in state or CI.
resource "google_secret_manager_secret" "config" {
  for_each  = toset(["drapo-database-url", "drapo-django-secret", "drapo-clousd-api-key"])
  project   = local.project
  secret_id = each.value
  replication {
    auto {}
  }
  lifecycle { prevent_destroy = true }
}

module "runtime" {
  source         = "./runtime"
  for_each       = local.images
  project        = local.project
  region         = local.region
  repo           = local.repo
  web_account    = local.web_sa
  worker_account = local.job_sa
  profiles       = google_storage_bucket.profiles.name
  release        = each.value
  depends_on     = [google_artifact_registry_repository.images, google_secret_manager_secret.config]
}
