# Public SSH keys let in as root on the stick and on every follower: Claude's (agents
# drive the homelab over SSH) and the owner's. The same two the master takes, in
# modules/ssh.nix of the owner's NixOS config.
[
  "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJlizgHc8QERNiNXI/fLKVCjpQXsJ9PJTNHWSd2BKcJH claude@myhomelab"
  "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFFx5wdPUsGx8szLn7JdkXb9Srb5hG6sUiWFMx8G42Mi albus@DESKTOP-JBJAPG9"
]
