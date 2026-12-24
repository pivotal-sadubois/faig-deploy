terraform {
  required_version = ">= 1.7"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
}

variable "region" { type = string }
variable "zone" { type = string }
variable "instance_type" { type = string }
variable "account" { type = string }
variable "ami" { type = string }
variable "domain" { type = string }
variable "zone_id" { type = string }
variable "bucket" { type = string }
variable "build" { type = string }
variable "public_key" { type = string }
variable "operator_cidr" {
  type = string
  validation {
    condition     = can(cidrnetmask(var.operator_cidr)) && endswith(var.operator_cidr, "/32")
    error_message = "Use a single operator IPv4 address (/32) for SSH."
  }
}

locals {
  name = "faig-compose-${substr(sha1(var.domain), 0, 10)}"
}

provider "aws" {
  region              = var.region
  allowed_account_ids = [var.account]
  default_tags {
    tags = { Name = local.name, Deployment = var.domain }
  }
}

# Reserve exactly one GPU host before creating the network. Destroy releases it.
resource "aws_ec2_capacity_reservation" "gpu" {
  availability_zone       = var.zone
  instance_type           = var.instance_type
  instance_platform       = "Linux/UNIX"
  instance_count          = 1
  instance_match_criteria = "targeted"
}

resource "aws_vpc" "host" {
  cidr_block           = "10.73.0.0/24"
  enable_dns_hostnames = true
}

resource "aws_subnet" "host" {
  vpc_id            = aws_vpc.host.id
  cidr_block        = aws_vpc.host.cidr_block
  availability_zone = var.zone
}

resource "aws_internet_gateway" "host" {
  vpc_id = aws_vpc.host.id
}

resource "aws_route" "internet" {
  route_table_id         = aws_vpc.host.main_route_table_id
  destination_cidr_block = "0.0.0.0/0"
  gateway_id             = aws_internet_gateway.host.id
}

resource "aws_security_group" "host" {
  name   = local.name
  vpc_id = aws_vpc.host.id
  dynamic "ingress" {
    for_each = toset(["22", "80", "443"])
    content {
      protocol    = "tcp"
      from_port   = tonumber(ingress.value)
      to_port     = tonumber(ingress.value)
      cidr_blocks = [ingress.value == "22" ? var.operator_cidr : "0.0.0.0/0"]
    }
  }
  egress {
    protocol    = "-1"
    from_port   = 0
    to_port     = 0
    cidr_blocks = ["0.0.0.0/0"]
  }
}

# The VM reads one private release prefix. No AWS keys go into user data.
resource "aws_iam_role" "host" {
  name = local.name
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy" "release" {
  name = "read-release"
  role = aws_iam_role.host.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Action    = "s3:ListBucket"
        Resource  = "arn:aws:s3:::${var.bucket}"
        Condition = { StringLike = { "s3:prefix" = "${var.build}/*" } }
      },
      {
        Effect   = "Allow"
        Action   = "s3:GetObject"
        Resource = "arn:aws:s3:::${var.bucket}/${var.build}/*"
      }
    ]
  })
}

resource "aws_iam_instance_profile" "host" {
  name = local.name
  role = aws_iam_role.host.name
}

resource "aws_key_pair" "operator" {
  key_name   = local.name
  public_key = var.public_key
}

resource "aws_instance" "host" {
  ami                    = var.ami
  instance_type          = var.instance_type
  subnet_id              = aws_subnet.host.id
  vpc_security_group_ids = [aws_security_group.host.id]
  key_name               = aws_key_pair.operator.key_name
  iam_instance_profile   = aws_iam_instance_profile.host.name
  capacity_reservation_specification {
    capacity_reservation_target {
      capacity_reservation_id = aws_ec2_capacity_reservation.gpu.id
    }
  }
  root_block_device {
    volume_type = "gp3"
    volume_size = 400
    encrypted   = true
  }
  metadata_options {
    http_tokens                 = "required"
    http_put_response_hop_limit = 1
  }
  depends_on = [aws_route.internet, aws_iam_role_policy.release]
}

resource "aws_eip" "host" {
  domain     = "vpc"
  instance   = aws_instance.host.id
  depends_on = [aws_internet_gateway.host]
}

# DNS moves to the shared installer after application readiness. Forget any
# records from an earlier Terraform deployment without interrupting service.
removed {
  from = aws_route53_record.public
  lifecycle {
    destroy = false
  }
}

output "ip" { value = aws_eip.host.public_ip }
output "instance_id" { value = aws_instance.host.id }
