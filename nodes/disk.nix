{disk, ...}: {
  # The disk the stick picked: the largest internal one. Everything on it is erased.
  # Partitions are found by label afterwards, so the device name may change later.
  disko.devices.disk.main = {
    type = "disk";
    device = disk;
    content = {
      type = "gpt";
      partitions = {
        bios = {
          size = "1M";
          type = "EF02"; # GRUB's core, for machines that boot BIOS-style
        };
        esp = {
          size = "512M";
          type = "EF00";
          content = {
            type = "filesystem";
            format = "vfat";
            mountpoint = "/boot";
            mountOptions = ["umask=0077"];
          };
        };
        root = {
          size = "20G";
          content = {
            type = "filesystem";
            format = "ext4";
            mountpoint = "/";
          };
        };
        # What the follower is for: storage the master uses (exported over NFS).
        data = {
          size = "100%";
          content = {
            type = "filesystem";
            format = "ext4";
            mountpoint = "/srv/share";
            mountOptions = ["noatime"];
            extraArgs = ["-L" "homelab-data" "-m" "0"];
          };
        };
      };
    };
  };
}
