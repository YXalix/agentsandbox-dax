#!/usr/bin/env bash
# Build CONFIG_FS_DAX_SHARED_VMEMMAP=y/n x86_64 guest kernels by applying
# patches/oe-6.6-vmemmap/ onto an openEuler 6.6 base ref (default OLK-6.6).
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
OE_KERNEL_SRC=${OE_KERNEL_SRC:-/home/nashzhou/code/kernel}
OE_KERNEL_REF=${OE_KERNEL_REF:-OLK-6.6}
PATCHES_DIR=${OE_VMEMAP_PATCHES_DIR:-$ROOT/patches/oe-6.6-vmemmap}
SRC=${OE_KERNEL_WORK_SRC:-$ROOT/build/oe-kernel-src}
BASE_CONFIG=${OE_VMEMAP_BASE_CONFIG:-$ROOT/kernel/x86_64-dax.config}

base_commit=$(git -C "$OE_KERNEL_SRC" rev-parse "$OE_KERNEL_REF")
echo "openEuler kernel source: $OE_KERNEL_SRC ($OE_KERNEL_REF -> $base_commit)"
echo "patch dir: $PATCHES_DIR"

if [ ! -d "$SRC/.git" ]; then
	rm -rf "$SRC"
	git clone --shared --no-checkout "$OE_KERNEL_SRC" "$SRC"
fi
git -C "$SRC" fetch -q origin
git -C "$SRC" tag -f pristine "$base_commit" >/dev/null
git -C "$SRC" checkout -q --detach "$base_commit"
git -C "$SRC" reset --hard --quiet pristine
bash "$ROOT/scripts/apply-patches.sh" "$SRC" "$PATCHES_DIR" \
	"$ROOT/build/.oe-6.6-vmemmap-patch-stamp"

for mode in off on; do
	frag_on=$mode
	[ "$mode" = on ] && sym=y || sym=n
	out_build=$ROOT/build/oe-6.6-vmemmap-$mode-build
	dest=$ROOT/build/ab/oe-vmemmap-$mode-x86_64
	mkdir -p "$out_build" "$dest"

	printf 'CONFIG_FS_DAX_SHARED_VMEMMAP=%s\n' "$sym" > "$out_build/vmemmap.frag"
	cat > "$out_build/required.frag" <<'EOF'
CONFIG_VIRTIO_PMEM=y
CONFIG_FS_DAX=y
CONFIG_FS_DAX_PMD=y
CONFIG_MEMORY_HOTPLUG=y
CONFIG_ZONE_DEVICE=y
CONFIG_LIBNVDIMM=y
CONFIG_ND_PFN=y
CONFIG_BLK_DEV_PMEM=y
CONFIG_EXT4_FS=y
CONFIG_EXT4_USE_FOR_EXT2=y
CONFIG_EROFS_FS=y
CONFIG_OVERLAY_FS=y
EOF
	bash "$SRC/scripts/kconfig/merge_config.sh" -m -O "$out_build" \
		"$BASE_CONFIG" "$out_build/required.frag" "$out_build/vmemmap.frag"
	make -C "$SRC" O="$out_build" ARCH=x86_64 olddefconfig
	make -C "$SRC" O="$out_build" ARCH=x86_64 -j"$(nproc)" bzImage

	cp -f "$out_build/.config" "$dest/config"
	cmp -s "$out_build/arch/x86/boot/bzImage" "$dest/Image" ||
		cp -f "$out_build/arch/x86/boot/bzImage" "$dest/Image"

	if [ "$mode" = on ]; then
		grep -q '^CONFIG_FS_DAX_SHARED_VMEMMAP=y$' "$dest/config"
		grep -qw vmemmap_materialize_page "$out_build/System.map"
	else
		grep -q '^# CONFIG_FS_DAX_SHARED_VMEMMAP is not set$' "$dest/config"
		if grep -qw vmemmap_materialize_page "$out_build/System.map"; then
			echo "error: vmemmap_materialize_page present in off kernel" >&2
			exit 1
		fi
	fi
	if [ -f "$out_build/vmlinux" ]; then
		if strings "$out_build/vmlinux" | grep -x 'vmemmap_materialized' >/dev/null; then
			[ "$mode" = on ] || { echo "error: vmstat string in off kernel" >&2; exit 1; }
		elif [ "$mode" = on ]; then
			echo "error: vmstat string missing in on kernel" >&2
			exit 1
		fi
	fi
	echo "built $mode kernel -> $dest/Image"
done
