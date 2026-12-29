SUDO := $(shell [ $(shell id -u) -ne 0 ] && echo sudo)

DEPS_DIR  = deps
BIN_DIR   = bin
INITRAMFS = initramfs.cpio.xz

all: initramfs

clean:
	@echo "Removing docker builder"
	docker buildx rm builder >/dev/null 2>&1 || :

	@echo "Removing SEV-SNP dependencies"
	$(SUDO) rm -rf $(DEPS_DIR)

	@echo "Removing binaries"
	$(SUDO) rm -rf $(BIN_DIR)

	@echo "Removing artifacts"
	$(SUDO) rm -rf $(INITRAMFS) rootfs

# Guest Dependencies

dirs:
	mkdir -p $(DEPS_DIR) $(BIN_DIR)

ic-gateway:
	curl -fsSL --retry 15 --retry-max-time 180 --retry-all-errors -H "Accept: application/octet-stream" -o $(BIN_DIR)/ic-gateway $(shell jq '.["ic-gateway"].url' refs.json)
	@echo "$(shell jq '.["ic-gateway"].sha256' refs.json)  $(BIN_DIR)/ic-gateway" | shasum -c
	@sleep 1

ic-http-lb:
	curl -fsSL --retry 15 --retry-max-time 180 --retry-all-errors -H "Accept: application/octet-stream" -o $(BIN_DIR)/ic-http-lb $(shell jq '.["ic-http-lb"].url' refs.json)
	@echo "$(shell jq '.["ic-http-lb"].sha256' refs.json)  $(BIN_DIR)/ic-http-lb" | shasum -c
	@sleep 1

node_exporter:
	curl -fsSL --retry 15 --retry-max-time 180 --retry-all-errors -o $(BIN_DIR)/node_exporter.tar.gz $(shell jq '.["node_exporter"].url' refs.json)
	@echo "$(shell jq '.["node_exporter"].sha256' refs.json)  $(BIN_DIR)/node_exporter.tar.gz" | shasum -c
	@tar -xzf $(BIN_DIR)/node_exporter.tar.gz -C $(BIN_DIR) --strip-components=1 --wildcards '*/node_exporter'
	@sleep 1

guest-dependencies: dirs ic-gateway ic-http-lb node_exporter

# Initram disk

builder:
	docker buildx create \
		--use \
		--name builder \
		--platform linux/amd64 \
		--driver docker-container

# The kernel and the firmware are released as separate artifacts, so move them out of the image.
# Moving them bumps the mtime of boot/, which ends up in the archive, so reset it.
# BuildKit creates the export dir with mode 0700, and its mode becomes the mode of / in the VM.
# Make it 0755, otherwise non-root users can't access anything (e.g. chronyd running as _chrony can't read /etc/resolv.conf).
.PHONY: rootfs
rootfs: builder
	docker buildx build \
		-f Dockerfile \
		--platform linux/amd64 \
		--build-arg SOURCE_DATE_EPOCH=0 \
		--output type=local,dest=rootfs,rewrite-timestamp=true \
			.

	$(SUDO) chown -R root:root rootfs
	$(SUDO) chmod 755 rootfs
	$(SUDO) sh -c 'mv rootfs/boot/vmlinuz-* $(DEPS_DIR)/vmlinuz'
	$(SUDO) sh -c 'mv rootfs/boot/OVMF.fd $(DEPS_DIR)/OVMF.fd'
	$(SUDO) touch -d @0 rootfs rootfs/boot

# The kernel's XZ decoder only supports CRC32 checks (xz defaults to CRC64), and
# a single thread produces a single-block stream that keeps the output reproducible.
initramfs: clean guest-dependencies rootfs
	$(SUDO) sh -c '\
		cd rootfs && \
		find . \
			| LC_ALL=C sort \
			| cpio -o --reproducible -H newc \
			| xz -9 --check=crc32 --threads=1 \
		> ../$(INITRAMFS) && \
		cd .. \
	'

# Boots the image in QEMU and checks that it works, see the script for what it covers and needs
boot-test:
	python3 test/boot-test.py --kernel $(DEPS_DIR)/vmlinuz --initrd $(INITRAMFS)

pip-sev-snp-measure:
	@pip install $(shell jq '.["sev-snp-measure"].url' refs.json) >/dev/null 2>&1

sev-snp-measure: pip-sev-snp-measure
	@sev-snp-measure \
		--mode snp \
		--vcpus='30' \
  		--vcpu-family=25 \
  		--vcpu-model=1 \
  		--vcpu-stepping=1 \
		--ovmf="$(DEPS_DIR)/OVMF.fd" \
		--kernel="$(DEPS_DIR)/vmlinuz" \
		--initrd='$(INITRAMFS)' \
		--append='console=ttyS0,115200n8'
