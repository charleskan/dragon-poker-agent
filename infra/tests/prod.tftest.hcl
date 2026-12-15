mock_provider "google" {}

run "prepare_private_resources" {
  command = plan
  assert {
    condition = (
      google_storage_bucket.profiles.public_access_prevention == "enforced" &&
      google_storage_bucket.profiles.uniform_bucket_level_access &&
      !google_storage_bucket.profiles.force_destroy &&
      length(google_secret_manager_secret.config) == 3 &&
      google_artifact_registry_repository.images.location == "asia-northeast1"
    )
    error_message = "Private storage or empty secret resources missing."
  }
}

run "runtime_guardrails" {
  command = plan
  module { source = "./runtime" }
  variables {
    project        = "drapo-prod-12345"
    region         = "asia-northeast1"
    repo           = "asia-northeast1-docker.pkg.dev/drapo-prod-12345/drapo"
    profiles       = "drapo-prod-12345-profiles"
    web_account    = "drapo-web@drapo-prod-12345.iam.gserviceaccount.com"
    worker_account = "drapo-worker@drapo-prod-12345.iam.gserviceaccount.com"
    release = {
      web_digest     = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
      worker_digest  = "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      db_version     = 1
      clousd_version = 1
      django_version = 1
      origin         = "https://example.test"
    }
  }
  assert {
    condition = (
      google_cloud_run_v2_service.web.invoker_iam_disabled == false &&
      google_cloud_run_v2_service.web.template[0].scaling[0].min_instance_count == 0 &&
      google_cloud_run_v2_job.worker.template[0].template[0].max_retries == 0 &&
      google_cloud_run_v2_job.worker.template[0].template[0].timeout == "21600s" &&
      google_cloud_run_v2_job.worker.template[0].template[0].service_account != google_cloud_run_v2_service.web.template[0].service_account &&
      !contains([for e in google_cloud_run_v2_service.web.template[0].containers[0].env : e.name], "CLOUSD_API_KEY")
    )
    error_message = "Incorrect Cloud Run access, secret isolation, timeout or retry policy."
  }
}
