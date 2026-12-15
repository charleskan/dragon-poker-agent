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
variable "profiles" { type = string }
variable "release" {
  type = object({
    web_digest     = string
    worker_digest  = string
    origin         = string
    db_version     = number
    django_version = number
    clousd_version = number
  })
  validation {
    condition = alltrue([
      for d in [var.release.web_digest, var.release.worker_digest] :
      can(regex("^sha256:[0-9a-f]{64}$", d))
      ]) && can(regex("^https://[a-z0-9.-]+$", var.release.origin)) && alltrue([
      for n in [var.release.db_version, var.release.django_version, var.release.clousd_version] :
      n >= 1 && floor(n) == n
    ])
    error_message = "Use immutable sha256 digests, a single HTTPS origin and numeric secret versions."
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
        image = "${var.repo}/worker@${var.release.worker_digest}"
        resources {
          limits = { cpu = "2", memory = "4Gi" }
        }
        env {
          name  = "DRAPO_ROUTE_BUCKET"
          value = var.profiles
        }
        dynamic "env" {
          for_each = {
            DATABASE_URL   = ["drapo-database-url", var.release.db_version]
            CLOUSD_API_KEY = ["drapo-clousd-api-key", var.release.clousd_version]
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
    service_account                  = var.web_account
    max_instance_request_concurrency = 8
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }
    containers {
      image = "${var.repo}/web@${var.release.web_digest}"
      ports { container_port = 8080 }
      resources {
        limits   = { cpu = "1", memory = "1Gi" }
        cpu_idle = true
      }
      env {
        name  = "DRAPO_ORIGIN"
        value = var.release.origin
      }
      env {
        name  = "DRAPO_JOB"
        value = google_cloud_run_v2_job.worker.name
      }
      dynamic "env" {
        for_each = {
          DATABASE_URL      = ["drapo-database-url", var.release.db_version]
          DJANGO_SECRET_KEY = ["drapo-django-secret", var.release.django_version]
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
