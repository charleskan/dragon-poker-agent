terraform {
  required_providers {
    google = { source = "hashicorp/google" }
  }
}

variable "project" { type = string }
variable "region" { type = string }
variable "repo" { type = string }
variable "web_account" { type = string }
variable "worker_account" { type = string }
locals {
  origin = "https://drapo-web-481892049079.asia-northeast1.run.app"
  image  = "${var.repo}/app@${var.release.digest}"
}

variable "release" {
  type = object({
    digest         = string
    admin_version  = number
    db_version     = number
    django_version = number
    clousd_version = number
    vmos_version   = number
    jev_versions   = optional(object({ tenant = number, key = number }))
  })
  validation {
    condition = can(regex("^sha256:[0-9a-f]{64}$", var.release.digest)) && alltrue([
      for n in [var.release.db_version, var.release.django_version, var.release.clousd_version, var.release.vmos_version, var.release.admin_version] :
      n >= 1 && floor(n) == n
    ])
    error_message = "Use an immutable sha256 digest and positive numeric secret versions."
  }
  validation {
    condition = var.release.jev_versions == null ? true : alltrue([
      for n in values(var.release.jev_versions) : can(regex("^[1-9][0-9]*$", tostring(n)))
    ])
    error_message = "Pin both Jev secrets to positive integer versions or omit the pair."
  }
}

resource "google_cloud_run_v2_job" "worker" {
  project             = var.project
  name                = "drapo-worker"
  location            = var.region
  deletion_protection = true
  template {
    task_count  = 1
    parallelism = 1
    template {
      service_account = var.worker_account
      max_retries     = 0
      timeout         = "21600s"
      containers {
        image = local.image
        resources {
          limits = { cpu = "2", memory = "4Gi" }
        }
        env {
          name  = "DRAPO_COMPONENT"
          value = "worker"
        }
        env {
          name  = "DRAPO_ORIGIN"
          value = local.origin
        }
        env {
          name  = "DRAPO_VISION_MODEL"
          value = "gemini-3.1-flash-lite"
        }
        dynamic "env" {
          for_each = merge({
            DATABASE_URL     = ["drapo-database-url", var.release.db_version]
            CLOUSD_API_KEY   = ["drapo-clousd-api-key", var.release.clousd_version]
            VMOS_CREDENTIALS = ["drapo-vmos-credentials", var.release.vmos_version]
            }, var.release.jev_versions == null ? {} : {
            DRAPO_JEV_TENANT   = ["drapo-jev-tenant", var.release.jev_versions.tenant]
            OPENROUTER_API_KEY = ["drapo-openrouter-key", var.release.jev_versions.key]
          })
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = env.value[0]
                version = tostring(env.value[1])
              }
            }
          }
        }
      }
    }
  }
  lifecycle { prevent_destroy = true }
}

# Authentication required by default. The owner controls any invoker grant.
resource "google_cloud_run_v2_service" "web" {
  project              = var.project
  name                 = "drapo-web"
  location             = var.region
  deletion_protection  = true
  invoker_iam_disabled = false
  template {
    # SSE connections wait asynchronously. Keep capacity for short JSON calls.
    service_account                  = var.web_account
    max_instance_request_concurrency = 32
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }
    containers {
      image = local.image
      ports { container_port = 8080 }
      resources {
        limits   = { cpu = "1", memory = "1Gi" }
        cpu_idle = true
      }
      env {
        name  = "DRAPO_COMPONENT"
        value = "web"
      }
      env {
        name  = "DRAPO_ORIGIN"
        value = local.origin
      }
      env {
        name  = "DRAPO_JOB"
        value = google_cloud_run_v2_job.worker.name
      }
      dynamic "env" {
        for_each = {
          DATABASE_URL        = ["drapo-database-url", var.release.db_version]
          DJANGO_SECRET_KEY   = ["drapo-django-secret", var.release.django_version]
          DRAPO_INITIAL_ADMIN = ["drapo-initial-admin", var.release.admin_version]
        }
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = env.value[0]
              version = tostring(env.value[1])
            }
          }
        }
      }
    }
  }
  lifecycle { prevent_destroy = true }
}
