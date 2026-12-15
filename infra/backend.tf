terraform {
  backend "gcs" {
    bucket = "drapo-prod-12345-terraform"
    prefix = "prod"
  }
}
