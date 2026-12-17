mock_provider "google" {}

variables {
  release = {
    digest             = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    db_version         = 1
    clousd_version     = 2
    vmos_version       = 5
    django_version     = 3
    admin_version      = 4
    openrouter_version = 12
    lookup_version     = 7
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
      toset([for e in google_cloud_run_v2_service.web.template[0].containers[0].env : e.name]) == toset(["DRAPO_COMPONENT", "DRAPO_ORIGIN", "DRAPO_JOB", "DATABASE_URL", "DJANGO_SECRET_KEY", "DRAPO_INITIAL_ADMIN", "DRAPO_TRANSFER_LOOKUP_KEY"]) &&
      toset([for e in google_cloud_run_v2_job.worker.template[0].template[0].containers[0].env : e.name]) == toset(["DRAPO_COMPONENT", "DRAPO_ORIGIN", "DRAPO_VISION_MODEL", "DATABASE_URL", "CLOUSD_API_KEY", "VMOS_CREDENTIALS", "OPENROUTER_API_KEY", "DRAPO_TRANSFER_LOOKUP_KEY"])
    )
    error_message = "Incorrect Cloud Run access, secret isolation, timeout or retry policy."
  }
  assert {
    condition = alltrue([
      for env in [
        google_cloud_run_v2_service.web.template[0].containers[0].env,
        google_cloud_run_v2_job.worker.template[0].template[0].containers[0].env
        ] : {
        for e in env :
        e.name => [e.value_source[0].secret_key_ref[0].secret, e.value_source[0].secret_key_ref[0].version]
        if e.name == "DRAPO_TRANSFER_LOOKUP_KEY"
      } == { DRAPO_TRANSFER_LOOKUP_KEY = ["drapo-transfer-lookup-key", "7"] }
    ])
    error_message = "Web and Worker must share the same pinned transfer lookup key."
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
    release        = merge(var.release, { digest = "latest", admin_version = 0 })
  }
  expect_failures = [var.release]
}

run "openrouter_worker_only" {
  command = plan
  module { source = "./runtime" }
  variables {
    project        = "drapo-prod-12345"
    region         = "asia-northeast1"
    repo           = "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo"
    web_account    = "web"
    worker_account = "worker"
  }
  assert {
    condition = {
      for e in google_cloud_run_v2_job.worker.template[0].template[0].containers[0].env :
      e.name => [e.value_source[0].secret_key_ref[0].secret, e.value_source[0].secret_key_ref[0].version]
      if e.name == "OPENROUTER_API_KEY"
      } == {
      OPENROUTER_API_KEY = ["drapo-openrouter-key", "12"]
    }
    error_message = "Worker must use the pinned OpenRouter secret version."
  }
  assert {
    condition = alltrue([
      for e in google_cloud_run_v2_service.web.template[0].containers[0].env :
      e.name != "OPENROUTER_API_KEY"
    ])
    error_message = "OpenRouter key must never be attached to the web service."
  }
}

run "reject_bad_openrouter_version" {
  command = plan
  module { source = "./runtime" }
  variables {
    project        = "drapo-prod-12345"
    region         = "asia-northeast1"
    repo           = "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo"
    web_account    = "web"
    worker_account = "worker"
    release        = merge(var.release, { openrouter_version = 0 })
  }
  expect_failures = [var.release]
}

run "reject_bad_lookup_version" {
  command = plan
  module { source = "./runtime" }
  variables {
    project        = "drapo-prod-12345"
    region         = "asia-northeast1"
    repo           = "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo"
    web_account    = "web"
    worker_account = "worker"
    release        = merge(var.release, { lookup_version = 1.5 })
  }
  expect_failures = [var.release]
}
