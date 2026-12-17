mock_provider "google" {}

variables {
  release = {
    digest         = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    db_version     = 1
    clousd_version = 2
    vmos_version   = 5
    django_version = 3
    admin_version  = 4
  }
}

run "root_release" {
  command = plan
  assert {
    condition     = length(module.runtime) == 1
    error_message = "Expected one production stack."
  }
}

run "runtime_guardrails" {
  command = plan
  module { source = "./runtime" }
  variables {
    project        = "drapo-prod-12345"
    region         = "asia-northeast1"
    repo           = "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo"
    web_account    = "drapo-web@drapo-prod-12345.iam.gserviceaccount.com"
    worker_account = "drapo-worker@drapo-prod-12345.iam.gserviceaccount.com"
  }
  assert {
    condition = (
      google_cloud_run_v2_service.web.invoker_iam_disabled == false &&
      google_cloud_run_v2_service.web.template[0].scaling[0].min_instance_count == 0 &&
      google_cloud_run_v2_service.web.template[0].max_instance_request_concurrency == 32 &&
      google_cloud_run_v2_job.worker.template[0].template[0].max_retries == 0 &&
      google_cloud_run_v2_job.worker.template[0].template[0].timeout == "21600s" &&
      google_cloud_run_v2_job.worker.template[0].template[0].service_account != google_cloud_run_v2_service.web.template[0].service_account &&
      google_cloud_run_v2_job.worker.template[0].template[0].containers[0].image == google_cloud_run_v2_service.web.template[0].containers[0].image &&
      toset([for e in google_cloud_run_v2_service.web.template[0].containers[0].env : e.name]) == toset(["DRAPO_COMPONENT", "DRAPO_ORIGIN", "DRAPO_JOB", "DATABASE_URL", "DJANGO_SECRET_KEY", "DRAPO_INITIAL_ADMIN"]) &&
      toset([for e in google_cloud_run_v2_job.worker.template[0].template[0].containers[0].env : e.name]) == toset(["DRAPO_COMPONENT", "DRAPO_ORIGIN", "DRAPO_VISION_MODEL", "DATABASE_URL", "CLOUSD_API_KEY", "VMOS_CREDENTIALS"])
    )
    error_message = "Incorrect Cloud Run access, secret isolation, timeout or retry policy."
  }
}

run "reject_mutable_image" {
  command = plan
  module { source = "./runtime" }
  variables {
    project        = "drapo-prod-12345"
    region         = "asia-northeast1"
    repo           = "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo"
    web_account    = "web"
    worker_account = "worker"
    release        = { digest = "latest", db_version = 1, django_version = 1, admin_version = 0, clousd_version = 1, vmos_version = 1 }
  }
  expect_failures = [var.release]
}

run "jev_worker_only" {
  command = plan
  module { source = "./runtime" }
  variables {
    project        = "drapo-prod-12345"
    region         = "asia-northeast1"
    repo           = "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo"
    web_account    = "web"
    worker_account = "worker"
    release        = merge(var.release, { jev_versions = { tenant = 7, key = 12 } })
  }
  assert {
    condition = {
      for e in google_cloud_run_v2_job.worker.template[0].template[0].containers[0].env :
      e.name => [e.value_source[0].secret_key_ref[0].secret, e.value_source[0].secret_key_ref[0].version]
      if contains(["DRAPO_JEV_TENANT", "OPENROUTER_API_KEY"], e.name)
      } == {
      DRAPO_JEV_TENANT   = ["drapo-jev-tenant", "7"]
      OPENROUTER_API_KEY = ["drapo-openrouter-key", "12"]
    }
    error_message = "Jev worker secrets must reference the pinned versions."
  }
  assert {
    condition = alltrue([
      for e in google_cloud_run_v2_service.web.template[0].containers[0].env :
      !contains(["DRAPO_JEV_TENANT", "OPENROUTER_API_KEY"], e.name)
    ])
    error_message = "Jev secrets must never be attached to the web service."
  }
}

run "reject_bad_jev_version" {
  command = plan
  module { source = "./runtime" }
  variables {
    project        = "drapo-prod-12345"
    region         = "asia-northeast1"
    repo           = "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo"
    web_account    = "web"
    worker_account = "worker"
    release        = merge(var.release, { jev_versions = { tenant = 7, key = 0 } })
  }
  expect_failures = [var.release]
}
