#!/bin/bash

mount -t devtmpfs devtmpfs /dev
mkdir /dev/pts && mount -t devpts devpts /dev/pts
mount -t proc proc /proc
mount -t sysfs sysfs /sys

# Load kernel modules (Debian kernel ships these drivers as modules).
# button & evdev provide the power button that the host presses to shut the VM down (see /etc/sv/shutdown).
modprobe -a virtio_net virtio_scsi sd_mod button evdev

# The SEV-SNP guest device only exists when running under SEV-SNP
if [ -d /sys/devices/platform/sev-guest ]; then
  modprobe sev-guest
fi

mnts=("/dev/sda /mnt")

# /mnt/crowdsec     crowdsec credentials
# /mnt/ic-gateway   ic-gateway configuration and certificates
# /mnt/ic-http-lb   ic-http-lb configuration and certificates
# /mnt/networking   networking configuration
# /mnt/nftables     nftables definitions
# /mnt/sshd         sshd authorized keys and host keys (optional, generated if missing)
#
# /mnt/hostname          hostname (optional)
# /mnt/shutdown_timeout  for how many seconds the services may stop when the VM is shut down (optional, 60 by default)

# Configure network (local)
ip link set lo up

# Configure network (external)
ip link set eth0 up

# Configuration mounts
for v in "${mnts[@]}"; do
  IFS=' ' read -r dvc mnt <<< $v

  echo "Mounting $dvc at $mnt"
  # Wait for the device to appear, disks are probed asynchronously
  for _ in $(seq 50); do [ -b $dvc ] && break; sleep 0.1; done
  mkdir -p $mnt && mount $dvc $mnt
done

# Set hostname if any
if [ -f /mnt/hostname ]; then
  hostname -F /mnt/hostname
  HOSTNAME=$(cat /mnt/hostname)
  echo "127.0.0.1 ${HOSTNAME}" >> /etc/hosts
fi

# Configure firewall
nft -f /etc/nftables.conf

# Configure sysctl
sysctl -p /etc/sysctl.d/local.conf

# Configure networking (IPv4)
if [ -f /mnt/networking/ipv4.conf ]; then
  echo "Configuring IPv4"
  while IFS=' ' read -r key value; do
    case "$key" in
      ipv4_address)
        echo "Configuring IP address: $value"
        ip address add $value dev eth0
        ;;

      ipv4_gateway)
        echo "Configuring gateway: $value"
        ip route add default via $value dev eth0
        ;;

      *)
        echo "Unknown configuration: $key"
        ;;
    esac
  done < /mnt/networking/ipv4.conf
fi

# Configure networking (IPv6)
if [ -f /mnt/networking/ipv6.conf ]; then
  echo "Configuring IPv6"
  while IFS=' ' read -r key value; do
    case "$key" in
      ipv6_address)
        echo "Configuring IP address: $value"
        ip -6 address add $value dev eth0
        ;;

      ipv6_gateway)
        echo "Configuring gateway: $value"
        # Disable receiving RAs
        sysctl net.ipv6.conf.all.accept_ra=0
        # Remove the potentially added gateways from RAs
        ip -6 route delete default
        # Add static gateway
        ip -6 route replace default via $value dev eth0
        ;;

      *)
        echo "Unknown configuration: $key"
        ;;
    esac
  done < /mnt/networking/ipv6.conf
else
  echo "No IPv6 configuration found. IPv6 is configured automatically via SLAAC"
fi

ip a

# Start init
exec runsvdir -P /etc/sv
