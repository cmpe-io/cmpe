variable "cluster_name"        { type = string }
variable "vpc_cidr"            { type = string }
variable "public_subnet_cidrs" { type = list(string) }
variable "availability_zones"  { type = list(string) }
