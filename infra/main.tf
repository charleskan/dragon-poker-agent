# Secrets, OIDC trust, IAM, state and the immutable repository are owned by
# the project owner. CI may change only these two Cloud Run resources.
variable "release" {
  type = object({
    digest             = string
    db_version         = number
    django_version     = number
    clousd_version     = number
    vmos_version       = number
    admin_version      = number
    openrouter_version = number
    lookup_version     = number
  })
}

module "runtime" {
  source         = "./runtime"
  for_each       = { prod = var.release }
  project        = local.project
  region         = local.region
  repo           = "${local.region}-docker.pkg.dev/${local.project}/drapo"
  web_account    = "drapo-web@${local.project}.iam.gserviceaccount.com"
  worker_account = "drapo-worker@${local.project}.iam.gserviceaccount.com"
  release        = each.value
}
