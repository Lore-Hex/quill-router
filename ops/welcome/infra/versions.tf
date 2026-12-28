terraform {
  required_version = ">= 1.7"
  backend "gcs" {
    bucket = "quill-cloud-proxy-tfstate"
    prefix = "trustedrouter/welcome/production"
  }
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.0"
    }
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}
provider "google" {
  project = "quill-cloud-proxy"
  region  = "us-central1"
}
provider "aws" {
  region              = "us-east-1"
  allowed_account_ids = ["330422590279"]
}
