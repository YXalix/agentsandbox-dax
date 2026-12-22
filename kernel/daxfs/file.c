// SPDX-License-Identifier: GPL-2.0
/*
 * daxfs file operations
 *
 * Copyright (C) 2026 Multikernel Technologies, Inc. All rights reserved.
 */

#include <linux/fs.h>
#include <linux/memremap.h>
#include <linux/mm.h>
#include <linux/huge_mm.h>
#include <linux/rmap.h>
#include <linux/uio.h>
#include <linux/pagemap.h>
#include <linux/pgalloc.h>
#include <linux/dma-buf.h>
#include <linux/splice.h>
#include <linux/prefetch.h>
#include <linux/string.h>
#include <linux/cacheflush.h>
#include "daxfs.h"

/*
 * Re-read i_size from the overlay inode (shared DAX memory) so that
 * cross-host writes that extend a file become visible immediately.
 * This is cheap — one pointer dereference into DAX memory.
 */
static void daxfs_refresh_isize(struct inode *inode, struct daxfs_info *info)
{
	struct daxfs_ovl_inode_entry *oie;

	if (!info->overlay)
		return;

	oie = daxfs_overlay_get_inode(info, inode->i_ino);
	if (oie) {
		loff_t ovl_size = le64_to_cpu(READ_ONCE(oie->size));

		if (ovl_size != inode->i_size) {
			i_size_write(inode, ovl_size);
			daxfs_update_blocks(inode);
		}
	}
}

/*
 * ============================================================================
 * Base image data access
 * ============================================================================
 */

/*
 * Get file data from base image, overlay, or pcache.
 *
 * Resolution order: overlay page → direct backing_phys= data (immutable)
 * → pcache → inline base image data
 *
 * COW granularity is per-page (block_size). After a partial-page write, only
 * the written page has an overlay entry; adjacent pages still resolve
 * through pcache or base image. This is intentional — each page is
 * independently versioned.
 *
 * If data comes from pcache, the slot is pinned (refcount incremented).
 * Caller MUST call daxfs_pcache_put_page(info, *pinned_slot) when done.
 * pinned_slot is set to -1 when data does not come from pcache.
 */
/*
 * Look up an overlay page, checking the per-inode DRAM cache first.
 * On cache miss, falls back to the DAX hash table and caches the result.
 */
static void *daxfs_overlay_get_page_cached(struct daxfs_info *info,
					   struct inode *inode, u64 pgoff)
{
	struct daxfs_inode_info *di = DAXFS_I(inode);
	void *page;

	/* Fast path: check local DRAM cache */
	page = xa_load(&di->ovl_pages, pgoff);
	if (page)
		return page;

	/* Slow path: DAX hash lookup */
	page = daxfs_overlay_get_page(info, inode->i_ino, pgoff);
	if (page)
		xa_store(&di->ovl_pages, pgoff, page, GFP_ATOMIC);

	return page;
}

static void *daxfs_base_file_data_impl(struct daxfs_info *info,
				       struct inode *inode,
				       loff_t pos, size_t len, size_t *out_len,
				       s32 *pinned_slot, bool overlay_done)
{
	struct daxfs_base_inode *raw;
	u64 ino = inode->i_ino;
	u64 data_offset, file_size;
	size_t avail;

	if (pinned_slot)
		*pinned_slot = -1;

	/* Check overlay first (with local DRAM cache) */
	if (info->overlay && !overlay_done) {
		u64 pgoff = pos >> PAGE_SHIFT;
		void *page = daxfs_overlay_get_page_cached(info, inode,
							   pgoff);

		if (page) {
			u32 intra = pos & (PAGE_SIZE - 1);
			if (out_len)
				*out_len = min(len, (size_t)(PAGE_SIZE - intra));
			return page + intra;
		}
	}

	if (!info->base_inodes || ino < 1 || ino > info->base_inode_count)
		return NULL;

	raw = &info->base_inodes[ino - 1];
	data_offset = le64_to_cpu(raw->data_offset);
	file_size = le64_to_cpu(raw->size);

	if (pos >= file_size)
		return NULL;

	avail = file_size - pos;
	if (len > avail)
		len = avail;

	if (out_len)
		*out_len = len;

	/*
	 * Direct backing_phys= mode: base file data already lives in immutable,
	 * coherent shared memory, so hand out a pointer into it directly instead
	 * of copying every 4K page into a pcache slot (and dirtying COW chunks).
	 * Callers only read from the returned pointer; put_page(-1) is a no-op.
	 */
	if (info->backing_mem && S_ISREG(le32_to_cpu(raw->mode))) {
		u64 off = data_offset + pos;

		if (off < data_offset || off >= info->backing_size)
			return NULL;
		if (len > info->backing_size - off)
			len = info->backing_size - off;
		if (out_len)
			*out_len = len;
		return info->backing_mem + off;
	}

	/* External data mode: regular file data via pcache */
	if (info->pcache && S_ISREG(le32_to_cpu(raw->mode))) {
		u64 pcache_off = info->export_mode ? pos : (data_offset + pos);
		u64 pgoff = pcache_off >> PAGE_SHIFT;
		void *page;
		u32 intra;

		page = daxfs_pcache_get_page(info, ino, pgoff, pinned_slot);
		if (IS_ERR(page))
			return NULL;
		intra = pcache_off & (PAGE_SIZE - 1);
		if (out_len)
			*out_len = min(len, (size_t)(PAGE_SIZE - intra));
		return page + intra;
	}

	/*
	 * Bound the run against the mapped region, not just its start: the
	 * caller copies *out_len bytes from this pointer, and a truncated or
	 * malformed image can put data_offset+size past the end.
	 */
	{
		u64 off = le64_to_cpu(info->super->base_offset) +
			  data_offset + pos;

		if (off >= info->size)
			return NULL;
		if (len > info->size - off)
			len = info->size - off;
		if (out_len)
			*out_len = len;
		return info->mem + off;
	}
}

void *daxfs_base_file_data(struct daxfs_info *info,
			   struct inode *inode,
			   loff_t pos, size_t len, size_t *out_len,
			   s32 *pinned_slot)
{
	return daxfs_base_file_data_impl(info, inode, pos, len, out_len,
					 pinned_slot, false);
}

/*
 * ============================================================================
 * Read operations
 * ============================================================================
 */

static ssize_t daxfs_read_iter(struct kiocb *iocb, struct iov_iter *to)
{
	struct inode *inode = file_inode(iocb->ki_filp);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	struct daxfs_inode_info *di = DAXFS_I(inode);
	loff_t pos = iocb->ki_pos;
	size_t count = iov_iter_count(to);
	size_t total = 0;
	void *ovl_prefetched = NULL;
	u64 ovl_prefetch_pgoff = 0;

	if (pos >= inode->i_size)
		return 0;

	if (pos + count > inode->i_size)
		count = inode->i_size - pos;

	while (count > 0) {
		size_t chunk;
		void *src;
		s32 pcslot = -1;

		/*
		 * Fast path: check per-inode overlay cache directly.
		 * Overlay pages are raw PAGE_SIZE allocations, so
		 * consecutively bump-allocated pages are contiguous.
		 *
		 * We prefetch the next page and remember the pointer
		 * across iterations to avoid redundant xa_load calls.
		 */
		if (info->overlay) {
			u64 pgoff = pos >> PAGE_SHIFT;
			void *page;

			if (ovl_prefetched &&
			    pgoff == ovl_prefetch_pgoff) {
				page = ovl_prefetched;
				ovl_prefetched = NULL;
			} else {
				page = xa_load(&di->ovl_pages, pgoff);
			}

			if (page) {
				u32 intra = pos & (PAGE_SIZE - 1);
				size_t contig = min(count,
						(size_t)(PAGE_SIZE - intra));

				/* Extend while next pages are contiguous */
				while (contig < count) {
					u64 next_pgoff = pgoff + 1 +
						(contig + intra -
						 PAGE_SIZE) / PAGE_SIZE;
					void *next =
					    daxfs_overlay_get_page_cached(
						info, inode, next_pgoff);
					if (next != page + contig + intra) {
						if (next) {
							ovl_prefetched = next;
							ovl_prefetch_pgoff =
								next_pgoff;
							prefetch(next);
						}
						break;
					}
					contig += min(count - contig,
						      (size_t)PAGE_SIZE);
				}

				if (daxfs_copy_to_iter(info, page + intra,
						       contig, to) != contig)
					return total ? total : -EFAULT;

				pos += contig;
				count -= contig;
				total += contig;
				continue;
			}
		}

		src = daxfs_base_file_data(info, inode, pos, count,
					   &chunk, &pcslot);
		if (!src || chunk == 0) {
			daxfs_pcache_put_page(info, pcslot);
			break;
		}

		if (daxfs_copy_to_iter(info, src, chunk, to) != chunk) {
			daxfs_pcache_put_page(info, pcslot);
			return total ? total : -EFAULT;
		}

		daxfs_pcache_put_page(info, pcslot);
		pos += chunk;
		count -= chunk;
		total += chunk;
	}

	iocb->ki_pos = pos;
	return total;
}

/*
 * ============================================================================
 * Write operations (overlay-backed)
 * ============================================================================
 */

/*
 * Private mappings may hold a copy of [pos, pos + len): a page cache
 * page, or a page of their own while the data lives in the overlay.
 * Drop both, so that the next fault reads what was just written.
 */
static void daxfs_drop_private_copies(struct inode *inode, loff_t pos,
				      size_t len)
{
	struct address_space *mapping = inode->i_mapping;
	pgoff_t first = pos >> PAGE_SHIFT;
	pgoff_t last = (pos + len - 1) >> PAGE_SHIFT;

	if (mapping_mapped(mapping))
		unmap_mapping_pages(mapping, first, last - first + 1, false);
	if (mapping->nrpages)
		invalidate_inode_pages2_range(mapping, first, last);
}

/*
 * Batch-write engine.
 *
 * The per-page path pays, for every 4 KiB page, a miss-probing DAX hash
 * lookup (~0.35 us), two ovl_lock sections, a base-image COW copy that
 * full-page writes immediately overwrite, and a 4 KiB-granularity
 * copy_from_iter plus drop_private_copies.  Measured on the C2 kernel this
 * sums to ~1.3 us/page for zero-cache passthrough writes (see
 * docs/verification-playbook.md, Step C3).
 *
 * daxfs_write_batch handles a whole all-new range instead:
 *
 *   1. reserve the pages in one go — one bump reservation, or recycled
 *      free-list pops once the bump high-water is exhausted (the steady
 *      state for write-unlink-rewrite workloads, where the old prealloc
 *      batch path silently never ran at all);
 *   2. copy base image data only into the page head/tail the write does
 *      not cover — fully covered pages are written exactly once;
 *   3. one copy_from_iter per contiguous run of reserved pool pages;
 *   4. publish every page under a single ovl_lock section with one
 *      data_epoch advance, then drop private mapping copies once for the
 *      whole slice.
 *
 * A page becomes visible to other kernels only after its final content is
 * in place: before step 4 a concurrent reader resolves it to base image
 * data (the pre-write state), never to uninitialised pool bytes.  The old
 * prealloc design published pages first and filled them afterwards,
 * exposing in-flight content to same-kernel readers through the ovl_pages
 * cache.
 *
 * Returns bytes written.  A short count (including 0) hands the remainder
 * to the per-page path: the range is mixed cached/uncached, the pool or
 * hash table is exhausted, or a copy faulted — the iov_iter is rewound to
 * the start of the unfinished slice so the fallback re-executes it.
 */
#define DAXFS_WRITE_SLICE_PAGES 4096u

/*
 * Fill the parts of @page that the write will not cover with base-image
 * data, zero-filling past EOF and for files with no base image.
 * [w_start, w_end) is the byte range of the page the write covers.
 */
static void daxfs_write_fill_uncovered(struct daxfs_info *info,
				       struct inode *inode, void *page,
				       loff_t pg_pos, loff_t w_start,
				       loff_t w_end)
{
	if (w_start > pg_pos) {
		size_t want = w_start - pg_pos, got = 0;
		s32 slot = -1;
		void *src = daxfs_base_file_data(info, inode, pg_pos, want,
						 &got, &slot);

		if (src && got)
			memcpy_flushcache(page, src, got);
		if (got < want)
			memset(page + got, 0, want - got);
		daxfs_pcache_put_page(info, slot);
	}
	if (w_end < pg_pos + PAGE_SIZE) {
		size_t skip = w_end - pg_pos;
		size_t want = pg_pos + PAGE_SIZE - w_end, got = 0;
		s32 slot = -1;
		void *src = daxfs_base_file_data(info, inode, w_end, want,
						 &got, &slot);

		if (src && got)
			memcpy_flushcache(page + skip, src, got);
		if (got < want)
			memset(page + skip + got, 0, want - got);
		daxfs_pcache_put_page(info, slot);
	}
}

static size_t daxfs_write_batch(struct daxfs_info *info, struct inode *inode,
				loff_t pos, size_t len, struct iov_iter *from)
{
	struct daxfs_inode_info *di = DAXFS_I(inode);
	loff_t end = pos + len;
	u64 first = pos >> PAGE_SHIFT;
	u32 want = ((end - 1) >> PAGE_SHIFT) - first + 1;
	u32 slice = min_t(u32, want, DAXFS_WRITE_SLICE_PAGES);
	void **pages;
	u64 *offs;
	size_t handled = 0;
	u32 i;
	u32 reserved;
	struct iov_iter slice_iter;

	pages = kmalloc_array(slice, sizeof(void *), GFP_KERNEL);
	offs = kmalloc_array(slice, sizeof(u64), GFP_KERNEL);
	if (!pages || !offs)
		goto out;

	while (handled < len) {
		loff_t cur = pos + handled;
		u64 base = cur >> PAGE_SHIFT;
		u32 n = min_t(u32, ((end - 1) >> PAGE_SHIFT) - base + 1, slice);
		u32 npub = 0;
		loff_t w;

		/* Batch only when every page of the slice is new here. */
		for (i = 0; i < n; i++)
			if (xa_load(&di->ovl_pages, base + i))
				goto out;

		daxfs_ovl_lock(info);
		reserved = daxfs_overlay_alloc_pages_batch(info, inode->i_ino,
							   base, n, pages, offs);
		daxfs_ovl_unlock(info);
		if (!reserved)
			goto out;	/* pool exhausted */

		slice_iter = *from;

		/* Base data only where the write leaves the page uncovered. */
		for (i = 0; i < reserved; i++) {
			loff_t pg_pos = (loff_t)(base + i) << PAGE_SHIFT;
			loff_t w_start = max_t(loff_t, pg_pos, cur);
			loff_t w_end = min_t(loff_t, pg_pos + PAGE_SIZE, end);

			if (!pages[i])
				goto free_reserved;
			if (w_start > pg_pos || w_end < pg_pos + PAGE_SIZE)
				daxfs_write_fill_uncovered(info, inode, pages[i],
							   pg_pos, w_start,
							   w_end);
		}

		/* One copy per contiguous run of reserved pool pages. */
		w = cur;
		i = 0;
		while (i < reserved) {
			u32 j = i, intra = w & (PAGE_SIZE - 1);
			size_t run;

			while (j + 1 < reserved &&
			       pages[j + 1] == pages[j] + PAGE_SIZE)
				j++;
			run = min_t(loff_t, end,
				    (((loff_t)(base + j) << PAGE_SHIFT) +
				     PAGE_SIZE)) - w;
			if (daxfs_copy_from_iter_flushcache(info, pages[i] + intra,
							    run, from) != run)
				goto free_reserved;
			w += run;
			i = j + 1;
		}

		/* Publish under one lock; one epoch advance for the slice. */
		daxfs_ovl_lock(info);
		for (i = 0; i < reserved; i++) {
			u64 pgoff = base + i;
			void *win = NULL;
			int r = daxfs_overlay_insert_page(info, inode->i_ino,
							  pgoff, offs[i], &win);

			if (r == 0) {
				xa_store(&di->ovl_pages, pgoff, pages[i],
					 GFP_KERNEL);
				npub++;
				continue;
			}
			if (r == -EEXIST && win) {
				/*
				 * Another kernel published concurrently.
				 * Our copy of the written range wins, their
				 * bytes outside it survive — the same
				 * last-writer-wins-per-range semantics as
				 * the per-page path.
				 */
				loff_t pg_pos = (loff_t)pgoff << PAGE_SHIFT;
				loff_t w_start = max_t(loff_t, pg_pos, cur);
				loff_t w_end = min_t(loff_t, pg_pos + PAGE_SIZE,
						     end);

				memcpy((char *)win + (w_start - pg_pos),
				       (char *)pages[i] + (w_start - pg_pos),
				       w_end - w_start);
				daxfs_overlay_free_pages_batch(info, &offs[i], 1);
				xa_store(&di->ovl_pages, pgoff, win, GFP_KERNEL);
				npub++;
				continue;
			}
			/*
			 * Hash full (or the winner's entry was concurrently
			 * tombstoned by another host): recycle the
			 * unpublished tail here; the per-page path then
			 * finishes or fails with the error it would have
			 * hit anyway.
			 */
			{
				u32 k = 0;

				for (; i < reserved; i++)
					if (pages[i])
						offs[k++] = offs[i];
				daxfs_overlay_free_pages_batch(info, offs, k);
			}
			break;
		}
		if (npub)
			daxfs_overlay_advance_epoch(info);
		daxfs_ovl_unlock(info);

		if (npub != reserved) {
			/* Redo the slice per-page (published prefix receives
			 * identical bytes again — xa_load hits). */
			*from = slice_iter;
			goto out;
		}

		{
			loff_t slice_end = min_t(loff_t, end,
				(((loff_t)(base + reserved) << PAGE_SHIFT)));

			daxfs_drop_private_copies(inode, cur, slice_end - cur);
			handled = slice_end - pos;
		}
	}

out:
	kfree(offs);
	kfree(pages);
	return handled;

free_reserved:
	*from = slice_iter;
	daxfs_ovl_lock(info);
	{
		u32 k = 0;

		for (i = 0; i < reserved; i++)
			if (pages[i])
				offs[k++] = offs[i];
		daxfs_overlay_free_pages_batch(info, offs, k);
	}
	daxfs_ovl_unlock(info);
	goto out;
}

static ssize_t __daxfs_write_iter(struct kiocb *iocb, struct iov_iter *from);
static int __daxfs_setattr(struct mnt_idmap *idmap, struct dentry *dentry,
			   struct iattr *attr);

static ssize_t daxfs_write_iter(struct kiocb *iocb, struct iov_iter *from)
{
	struct inode *inode = file_inode(iocb->ki_filp);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	ssize_t ret;

	if (!info->overlay)
		return -EROFS;

	/*
	 * Same-file writers serialize on i_rwsem (POSIX write ordering and
	 * consistent size updates); the overlay mutation sections inside take
	 * ovl_lock only briefly, so writers to different files run in
	 * parallel.
	 */
	inode_lock(inode);
	ret = __daxfs_write_iter(iocb, from);
	inode_unlock(inode);
	return ret;
}

static ssize_t __daxfs_write_iter(struct kiocb *iocb, struct iov_iter *from)
{
	struct inode *inode = file_inode(iocb->ki_filp);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	loff_t pos;
	size_t len;
	size_t total = 0;
	ssize_t ret;
	bool batch_ok = true;

	/*
	 * Enforces s_maxbytes, RLIMIT_FSIZE and O_LARGEFILE. It also performs
	 * the O_APPEND repositioning that the VFS leaves to ->write_iter,
	 * without which an append-mode fd writes at its stale ki_pos (0 on a
	 * freshly opened fd), corrupting the file.
	 */
	ret = generic_write_checks(iocb, from);
	if (ret <= 0)
		return ret;

	len = ret;
	pos = iocb->ki_pos;

	while (len > 0) {
		u64 pgoff = pos >> PAGE_SHIFT;
		u64 last_pgoff = (pos + len - 1) >> PAGE_SHIFT;

		/*
		 * Whole all-new ranges go through the batch engine.  A 0
		 * return means "not batchable" (mixed cached range, pool
		 * exhausted): don't retry this write_iter, the per-page
		 * path below handles the remainder.
		 */
		if (info->overlay && batch_ok && last_pgoff > pgoff) {
			size_t n = daxfs_write_batch(info, inode, pos, len, from);

			if (n) {
				total += n;
				pos += n;
				len -= n;
				continue;
			}
			batch_ok = false;
		}

		{
			u32 intra = pos & (PAGE_SIZE - 1);
			size_t chunk = min(len, (size_t)(PAGE_SIZE - intra));
			size_t copied;
			void *page;

			/*
			 * Bare cache probe: on a miss the page is almost
			 * certainly absent from the overlay too, so skip the
			 * DAX hash lookup and let publish's -EEXIST adoption
			 * handle the rare cross-kernel race.
			 */
			page = xa_load(&DAXFS_I(inode)->ovl_pages, pgoff);
			if (!page) {
				u64 pool_off;

				/* Allocate new overlay page (pool only, not published).
				 * Pool free-list pop is exclusive, so it holds ovl_lock;
				 * the COW fill below runs outside it. */
				daxfs_ovl_lock(info);
				page = daxfs_overlay_alloc_page(info, inode->i_ino,
								pgoff, &pool_off);
				daxfs_ovl_unlock(info);
				if (!page)
					return total ? total : -ENOSPC;

				/*
				 * Fill new overlay page before publishing.
				 * Full-page writes need no base data copy.
				 */
				if (chunk < PAGE_SIZE) {
					size_t base_len = 0;
					void *base_data;
					s32 pcslot = -1;

					base_data = daxfs_base_file_data(info,
						inode,
						(loff_t)pgoff << PAGE_SHIFT,
						PAGE_SIZE, &base_len, &pcslot);
					if (base_data && base_len > 0)
						memcpy(page, base_data,
						       min(base_len, (size_t)PAGE_SIZE));
					daxfs_pcache_put_page(info, pcslot);

					if (base_len < PAGE_SIZE)
						memset(page + base_len, 0,
						       PAGE_SIZE - base_len);
				}

				/* Publish to hash table AFTER COW is complete */
				daxfs_ovl_lock(info);
				page = daxfs_overlay_publish_page(info, inode->i_ino,
								  pgoff, pool_off,
								  page);
				daxfs_ovl_unlock(info);
				if (!page)
					return total ? total : -ENOSPC;

			xa_store(&DAXFS_I(inode)->ovl_pages, pgoff, page,
				 GFP_KERNEL);
			}

			copied = daxfs_copy_from_iter(info, page + intra, chunk, from);
			daxfs_drop_private_copies(inode, pos, chunk);
			if (copied != chunk)
				return total ? total : -EFAULT;

			pos += chunk;
			len -= chunk;
			total += chunk;
		}
	}

	/* Update inode size if extending */
	if (pos > inode->i_size) {
		struct daxfs_ovl_inode_entry *oie;

		inode->i_size = pos;
		daxfs_update_blocks(inode);
		oie = daxfs_overlay_get_inode(info, inode->i_ino);
		if (oie) {
			/*
			 * Atomic field update: only touch size, not other
			 * fields. Avoids lost-update race where a concurrent
			 * setattr (mode/uid/gid change) gets overwritten.
			 */
			WRITE_ONCE(oie->size, cpu_to_le64(pos));
			smp_wmb();
		}
	}

	iocb->ki_pos = pos;
	inode_set_mtime_to_ts(inode,
		inode_set_ctime_to_ts(inode, current_time(inode)));
	return total;
}

static int daxfs_setattr(struct mnt_idmap *idmap, struct dentry *dentry,
			 struct iattr *attr)
{
	struct inode *inode = d_inode(dentry);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	int ret;

	if (!info->overlay)
		return -EROFS;

	/*
	 * No inode_lock here.  Every caller that changes the size holds
	 * i_rwsem already, and so does vfs_utimes(): taking it again would
	 * deadlock the task in D state (utimensat on a daxfs file, i.e. mv
	 * across filesystems or touch on an existing file, used to hang
	 * PID 1 at boot).  Against write() the overlay mutex is enough:
	 * writers serialize on i_rwsem among themselves and only touch the
	 * size field of the inode entry, atomically.
	 */
	daxfs_ovl_lock(info);
	ret = __daxfs_setattr(idmap, dentry, attr);
	daxfs_ovl_unlock(info);
	return ret;
}

static int __daxfs_setattr(struct mnt_idmap *idmap, struct dentry *dentry,
			 struct iattr *attr)
{
	struct inode *inode = d_inode(dentry);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	struct daxfs_ovl_inode_entry ie;
	struct daxfs_ovl_inode_entry *existing;
	int ret;

	ret = setattr_prepare(idmap, dentry, attr);
	if (ret)
		return ret;

	/*
	 * If overlay inode exists, update individual fields in-place.
	 * Each WRITE_ONCE is atomic for its field width, so concurrent
	 * setattr calls touching different fields won't clobber each other.
	 */
	existing = daxfs_overlay_get_inode(info, inode->i_ino);
	if (existing) {
		if (attr->ia_valid & ATTR_SIZE)
			WRITE_ONCE(existing->size, cpu_to_le64(attr->ia_size));
		if (attr->ia_valid & ATTR_MODE)
			WRITE_ONCE(existing->mode, cpu_to_le32(attr->ia_mode));
		if (attr->ia_valid & ATTR_UID)
			WRITE_ONCE(existing->uid, cpu_to_le32(
				from_kuid(&init_user_ns, attr->ia_uid)));
		if (attr->ia_valid & ATTR_GID)
			WRITE_ONCE(existing->gid, cpu_to_le32(
				from_kgid(&init_user_ns, attr->ia_gid)));
		smp_wmb();
	} else {
		/* No overlay inode yet — create from VFS state + changes */
		ie.type = cpu_to_le32(DAXFS_OVL_INODE);
		ie.mode = cpu_to_le32((attr->ia_valid & ATTR_MODE) ?
			attr->ia_mode : inode->i_mode);
		ie.uid = cpu_to_le32(from_kuid(&init_user_ns,
			(attr->ia_valid & ATTR_UID) ?
			attr->ia_uid : inode->i_uid));
		ie.gid = cpu_to_le32(from_kgid(&init_user_ns,
			(attr->ia_valid & ATTR_GID) ?
			attr->ia_gid : inode->i_gid));
		ie.size = cpu_to_le64((attr->ia_valid & ATTR_SIZE) ?
			attr->ia_size : inode->i_size);
		ie.nlink = cpu_to_le32(inode->i_nlink);
		ie.flags = 0;

		ret = daxfs_overlay_set_inode(info, inode->i_ino, &ie);
		if (ret)
			return ret;
	}

	/*
	 * setattr_copy() does not handle ATTR_SIZE — the filesystem
	 * must update i_size itself.  Use truncate_setsize() which
	 * also invalidates any stale pagecache above the new size.
	 */
	if (attr->ia_valid & ATTR_SIZE) {
		loff_t oldsize = i_size_read(inode);

		/* Shrink: reclaim the overlay pages above the new size.
		 * ovl_lock is held (daxfs_setattr), so this is exclusive
		 * against other mutations. */
		if (info->overlay && attr->ia_size < oldsize) {
			struct daxfs_inode_info *di = DAXFS_I(inode);
			u64 last_live = attr->ia_size ?
				(((u64)attr->ia_size - 1) >> PAGE_SHIFT) :
				(u64)-1;
			u64 old_last = ((u64)oldsize - 1) >> PAGE_SHIFT;
			u64 pgoff;

			if (last_live < old_last) {
				daxfs_overlay_purge_range(info, inode->i_ino,
							  last_live + 1,
							  old_last);
				for (pgoff = last_live + 1; pgoff <= old_last;
				     pgoff++) {
					xa_erase(&di->ovl_pages, pgoff);
					write_lock(&di->base_pfns_lock);
					xa_erase(&di->base_pfns, pgoff);
					write_unlock(&di->base_pfns_lock);
				}
			}
		}

		truncate_setsize(inode, attr->ia_size);
		daxfs_update_blocks(inode);
	}

	setattr_copy(idmap, inode, attr);
	return 0;
}

/*
 * ============================================================================
 * DAX mmap fault handling
 * ============================================================================
 */

static void daxfs_copy_page(void *dst, const void *src, size_t len)
{
	if (src && len > 0) {
		memcpy(dst, src, min(len, (size_t)PAGE_SIZE));
		if (len < PAGE_SIZE)
			memset(dst + len, 0, PAGE_SIZE - len);
	} else {
		memset(dst, 0, PAGE_SIZE);
	}
}

static unsigned long daxfs_data_to_pfn(struct daxfs_info *info, void *data)
{
	phys_addr_t phys;

	if (!data)
		return 0;
	phys = daxfs_ptr_to_phys(info, data);
	return phys ? (phys >> PAGE_SHIFT) : 0;
}

static bool daxfs_pfn_in_overlay(struct daxfs_info *info, unsigned long pfn)
{
	struct daxfs_overlay *ovl = info->overlay;

	return ovl && pfn >= ovl->pool_pfn_start && pfn < ovl->pool_pfn_end;
}

/*
 * Base pages are immutable and the kernel never dirties their D-cache lines,
 * so pre-mapping executable private pages only needs D-cache cleaning for
 * overlay pages written through the linear map.  Cleaning base pages on every
 * sweep would also issue DC CVAU against read-only pmem memslots, which ARM64
 * KVM otherwise exits on without an instruction syndrome.
 */
static void daxfs_sync_private_page(struct daxfs_info *info, struct page *page,
				    struct vm_area_struct *vma)
{
#ifdef PG_dcache_clean
	if (!daxfs_pfn_in_overlay(info, page_to_pfn(page)))
		set_bit(PG_dcache_clean, &page_folio(page)->flags.f);
	else
		flush_dcache_folio(page_folio(page));
#else
	flush_dcache_folio(page_folio(page));
#endif
	flush_icache_pages(vma, page, 1);
}

/*
 * Map a copy of data the page cache must not hold. Nothing could migrate
 * the copy, so it must not be movable: hot-remove of ZONE_MOVABLE expects
 * every page there to move.
 */
static vm_fault_t daxfs_fault_copy(struct vm_fault *vmf,
				   struct daxfs_info *info, void *data,
				   size_t len, s32 pcslot)
{
	struct page *page = alloc_page(GFP_HIGHUSER);
	void *dst;

	if (!page) {
		daxfs_pcache_put_page(info, pcslot);
		return VM_FAULT_OOM;
	}

	dst = kmap_local_page(page);
	daxfs_copy_page(dst, data, len);
	kunmap_local(dst);

	daxfs_pcache_put_page(info, pcslot);

	__SetPageUptodate(page);
	lock_page(page);
	vmf->page = page;
	return VM_FAULT_LOCKED;
}

struct daxfs_read_result {
	void *data;
	size_t len;
	s32 pcslot;
	unsigned long pfn;
};

static void daxfs_resolve_read(struct daxfs_info *info, struct inode *inode,
			       pgoff_t pgoff, struct daxfs_read_result *result)
{
	struct daxfs_inode_info *di = DAXFS_I(inode);
	loff_t pos = (loff_t)pgoff << PAGE_SHIFT;
	u64 epoch;

read_again:
	result->data = NULL;
	result->len = 0;
	result->pcslot = -1;
	result->pfn = 0;
	epoch = 0;
	if (info->overlay)
		epoch = daxfs_load_once64(info->overlay->mem_model,
					  &info->overlay->header->data_epoch);

	read_lock(&di->base_pfns_lock);
	if (di->base_pfns_epoch == epoch)
		result->pfn = xa_to_value(xa_load(&di->base_pfns, pgoff));
	read_unlock(&di->base_pfns_lock);
	if (result->pfn) {
		if (!info->overlay ||
		    epoch == daxfs_load_once64(info->overlay->mem_model,
					       &info->overlay->header->data_epoch))
			return;
		goto read_again;
	}

	if (info->overlay) {
		void *page = daxfs_overlay_get_page_cached(info, inode, pgoff);

		if (page) {
			result->data = page;
			result->len = PAGE_SIZE -
				((unsigned long)page & (PAGE_SIZE - 1));
			if (IS_ALIGNED((unsigned long)page, PAGE_SIZE))
				result->pfn = daxfs_data_to_pfn(info, page);
			return;
		}
	}

	result->data = daxfs_base_file_data_impl(info, inode, pos, PAGE_SIZE,
						 &result->len, &result->pcslot, true);
	if (!result->data ||
	    !IS_ALIGNED((unsigned long)result->data, PAGE_SIZE) ||
	    daxfs_is_pcache_data(info, result->data))
		return;

	result->pfn = daxfs_data_to_pfn(info, result->data);
	daxfs_pcache_put_page(info, result->pcslot);
	result->pcslot = -1;
	if (!result->pfn)
		return;

	write_lock(&di->base_pfns_lock);
	if (di->base_pfns_epoch != epoch) {
		xa_destroy(&di->base_pfns);
		xa_init(&di->base_pfns);
		xa_destroy(&di->base_pmds);
		xa_init(&di->base_pmds);
		di->base_pfns_epoch = epoch;
	}
	if (!info->overlay ||
	    epoch == daxfs_load_once64(info->overlay->mem_model,
				       &info->overlay->header->data_epoch)) {
		xa_store(&di->base_pfns, pgoff, xa_mk_value(result->pfn),
			 GFP_ATOMIC);
		write_unlock(&di->base_pfns_lock);
		return;
	}
	write_unlock(&di->base_pfns_lock);
	result->pfn = 0;
	goto read_again;
}

/*
 * The mm core defers __pte_alloc() until after ->fault (see the comment in
 * handle_pte_fault), so a fault handler may install huge entries itself —
 * the filemap finish_fault/do_set_pmd pattern.  daxfs uses that on two
 * granularity levels:
 *
 *  - daxfs_try_pmd: a shared read-only VMA whose whole 2 MiB window is
 *    inside the VMA and the file and resolves to one 2 MiB aligned physical
 *    run takes a single special PFN PMD (vmf_insert_pfn_pmd).
 *  - daxfs_sweep_window: everything else installs up to a full page table
 *    (512 PTEs) in one fault, skipping entries that are already present.
 *
 * Both are read paths only: writes keep their per-page copy-up (overlay
 * publish or private COW).  Private mappings never take PMDs — their COW
 * invariant forbids special entries (VM_MAYWRITE survives mprotect), and
 * this pmem has order-0 struct pages only, so there is no PMD-order folio
 * to map; swept page PTEs COW through do_wp_page exactly as before.
 */

#define DAXFS_PMD_PAGES (PMD_SIZE >> PAGE_SHIFT)
#define DAXFS_FAULT_AROUND_PAGES 16

struct daxfs_window {
	pgoff_t start_pgoff;
	unsigned long start_addr;
	int nr_pages;
};

/* Clip the 2 MiB window around the fault address to the VMA and to i_size. */
static bool daxfs_window_of(struct vm_fault *vmf, struct inode *inode,
			    struct daxfs_window *win)
{
	struct vm_area_struct *vma = vmf->vma;
	pgoff_t isz_pages = DIV_ROUND_UP(i_size_read(inode), PAGE_SIZE);
	unsigned long haddr = vmf->address & PMD_MASK;
	unsigned long end;

	win->start_addr = max(haddr, vma->vm_start);
	end = min(haddr + PMD_SIZE, vma->vm_end);
	if (win->start_addr >= end)
		return false;
	win->nr_pages = (end - win->start_addr) >> PAGE_SHIFT;
	win->start_pgoff = vma_start_pgoff(vma) +
		((win->start_addr - vma->vm_start) >> PAGE_SHIFT);
	if (win->start_pgoff >= isz_pages)
		return false;
	win->nr_pages = min_t(int, win->nr_pages,
			      isz_pages - win->start_pgoff);
	return win->nr_pages > 0;
}

static u64 daxfs_data_epoch(struct daxfs_info *info)
{
	if (!info->overlay)
		return 0;
	return daxfs_load_once64(info->overlay->mem_model,
				 &info->overlay->header->data_epoch);
}

/*
 * Window-granularity cache alongside base_pfns: key = the window's first
 * page index, value = base PFN of one contiguous 2 MiB-aligned full
 * window at the cached epoch.  Turns the 512-page contiguity walk into a
 * single xa_load on every refault of the window.
 */
static unsigned long daxfs_pmd_cache_load(struct daxfs_inode_info *di,
					  u64 epoch, pgoff_t index)
{
	unsigned long pfn = 0;

	read_lock(&di->base_pfns_lock);
	if (di->base_pfns_epoch == epoch)
		pfn = xa_to_value(xa_load(&di->base_pmds, index));
	read_unlock(&di->base_pfns_lock);
	return pfn;
}

static void daxfs_pmd_cache_store(struct daxfs_inode_info *di, u64 epoch,
				  pgoff_t index, unsigned long pfn)
{
	write_lock(&di->base_pfns_lock);
	if (di->base_pfns_epoch != epoch) {
		xa_destroy(&di->base_pfns);
		xa_init(&di->base_pfns);
		xa_destroy(&di->base_pmds);
		xa_init(&di->base_pmds);
		di->base_pfns_epoch = epoch;
	}
	xa_store(&di->base_pmds, index, xa_mk_value(pfn), GFP_ATOMIC);
	write_unlock(&di->base_pfns_lock);
}

#ifdef CONFIG_TRANSPARENT_HUGEPAGE
static vm_fault_t daxfs_try_pmd(struct vm_fault *vmf, struct inode *inode,
				struct daxfs_info *info)
{
	struct daxfs_window win;
	struct daxfs_read_result result;
	unsigned long pfn;
	u64 epoch;
	pgoff_t i;

	if (vmf->flags & FAULT_FLAG_WRITE)
		return 0;
	if (!pmd_none(*vmf->pmd))
		return 0;
	/*
	 * PMD is the shared-read-only fast path: VM_PFNMAP is required by
	 * vmf_insert_pfn_pmd and only read-only MAP_SHARED VMAs have it.
	 * VM_MAYWRITE is the mprotect ceiling, so such a VMA can never
	 * become writable and write into the shared base image.
	 */
	if (!(vmf->vma->vm_flags & VM_MAYSHARE) ||
	    (vmf->vma->vm_flags & VM_MAYWRITE))
		return 0;
	if ((info->pcache && !info->backing_mem) || !i_size_read(inode))
		return 0;
	if (!daxfs_window_of(vmf, inode, &win) ||
	    win.nr_pages != DAXFS_PMD_PAGES)
		return 0;

	epoch = daxfs_data_epoch(info);
	pfn = daxfs_pmd_cache_load(DAXFS_I(inode), epoch, win.start_pgoff);
	if (!pfn) {
		/* Cheap pre-check before the 512-page contiguity walk. */
		daxfs_resolve_read(info, inode, win.start_pgoff, &result);
		daxfs_pcache_put_page(info, result.pcslot);
		pfn = result.pfn;
		if (!pfn || !IS_ALIGNED(pfn, DAXFS_PMD_PAGES))
			return 0;
		for (i = 1; i < DAXFS_PMD_PAGES; i++) {
			daxfs_resolve_read(info, inode, win.start_pgoff + i,
					   &result);
			daxfs_pcache_put_page(info, result.pcslot);
			if (!result.pfn || result.pfn != pfn + i)
				return 0;
		}
		if (epoch == daxfs_data_epoch(info))
			daxfs_pmd_cache_store(DAXFS_I(inode), epoch,
					      win.start_pgoff, pfn);
	}

	return vmf_insert_pfn_pmd(vmf, pfn, false);
}
#else
static vm_fault_t daxfs_try_pmd(struct vm_fault *vmf, struct inode *inode,
				struct daxfs_info *info)
{
	(void)vmf; (void)inode; (void)info;
	return 0;
}
#endif /* CONFIG_TRANSPARENT_HUGEPAGE */

/*
 * Fill the whole page-table window around the fault address in one fault.
 * Contiguity is not required: pages that do not resolve to a PFN (pcache
 * slots, holes past i_size) simply keep their single-page fault path.
 * Private pages are materialized and pinned before the PTE lock sections —
 * vmemmap materialization allocates with GFP_KERNEL and may sleep.
 */
static vm_fault_t daxfs_sweep_window(struct vm_fault *vmf, struct inode *inode,
				     struct daxfs_info *info)
{
	struct vm_area_struct *vma = vmf->vma;
	struct daxfs_window win;
	unsigned long *pfns;
	vm_fault_t ret = 0;
	bool shared;
	unsigned long addr;
	int i, j, n;

	if ((info->pcache && !info->backing_mem) || !i_size_read(inode))
		return 0;
	if (vmf->flags & FAULT_FLAG_WRITE)
		return 0;
	if (!daxfs_window_of(vmf, inode, &win))
		return 0;

	shared = vma->vm_flags & VM_MAYSHARE;
	pfns = kmalloc_array(DAXFS_PMD_PAGES, sizeof(*pfns), GFP_KERNEL);
	if (!pfns)
		return 0;

	n = 0;
	{
		u64 epoch = daxfs_data_epoch(info);
		unsigned long base = daxfs_pmd_cache_load(DAXFS_I(inode), epoch,
							  win.start_pgoff);

		if (base) {
			/* Cached window: the run was verified contiguous and
			 * 2 MiB aligned when stored, so PFNs are arithmetic. */
			for (i = 0; i < win.nr_pages; i++) {
				pfns[i] = base + i;
				n++;
			}
		} else {
			for (i = 0; i < win.nr_pages; i++) {
				struct daxfs_read_result result;

				daxfs_resolve_read(info, inode,
						   win.start_pgoff + i, &result);
				daxfs_pcache_put_page(info, result.pcslot);
				pfns[i] = result.pfn;
				n += result.pfn != 0;
			}
			/* Remember the window when it turned out PMD-shaped. */
			if (win.nr_pages == DAXFS_PMD_PAGES && pfns[0] &&
			    IS_ALIGNED(pfns[0], DAXFS_PMD_PAGES)) {
				for (i = 1; i < DAXFS_PMD_PAGES; i++)
					if (!pfns[i] ||
					    pfns[i] != pfns[0] + i)
						goto nocache;
				if (epoch == daxfs_data_epoch(info))
					daxfs_pmd_cache_store(DAXFS_I(inode),
							      epoch,
							      win.start_pgoff,
							      pfns[0]);
			}
nocache:
			;
		}
	}
	if (!n)
		goto out;

	/* Same as map_pages: one PT per 2 MiB window at 4 KiB pages. */
	if (pmd_none(*vmf->pmd) && pte_alloc(vma->vm_mm, vmf->pmd))
		goto out;

	if (!shared) {
		for (i = 0; i < win.nr_pages; i++) {
			if (!pfns[i])
				continue;
			if (vmemmap_materialize_page(pfn_to_page(pfns[i]), 0)) {
				pfns[i] = 0;
				continue;
			}
			folio_get(page_folio(pfn_to_page(pfns[i])));
		}
	}

	addr = win.start_addr;
	for (i = 0; i < win.nr_pages; ) {
		/* The clipped window never crosses a page table at 4 KiB
		 * pages, so the whole sweep is one PTE lock section — the
		 * same shape as filemap's set_pte_range over an order-9
		 * folio. */
		int chunk = win.nr_pages - i;
		pte_t *pte = pte_offset_map_lock(vma->vm_mm, vmf->pmd, addr,
						 &vmf->ptl);

		if (!pte) {
			if (!shared)
				for (j = i; j < win.nr_pages; j++)
					if (pfns[j])
						folio_put(page_folio(pfn_to_page(pfns[j])));
			break;
		}
		for (j = 0; j < chunk; j++, i++, addr += PAGE_SIZE) {
			pgprot_t prot = vma->vm_page_prot;
			pte_t *dst = pte + j;
			pte_t entry;

			if (!pte_none(ptep_get(dst))) {
				if (!shared && pfns[i])
					folio_put(page_folio(pfn_to_page(pfns[i])));
				continue;
			}
			if (!pfns[i])
				continue;
			if (!shared) {
				struct page *page = pfn_to_page(pfns[i]);
				struct folio *folio = page_folio(page);

				if (folio_test_anon(folio) || page_has_type(page) ||
				    folio_ref_count_over_limit(folio)) {
					folio_put(folio);
					continue;
				}
				daxfs_sync_private_page(info, page, vma);
				entry = pte_sw_mkyoung(mk_pte(page, prot));
				folio_get(folio);
				inc_mm_counter(vma->vm_mm, mm_counter_file(folio));
				folio_add_file_rmap_pte(folio, page, vma);
				set_pte_at(vma->vm_mm, addr, dst, entry);
				folio_put(folio);
				update_mmu_cache(vma, addr, dst);
			} else {
				if (!pfn_modify_allowed(pfns[i], prot))
					continue;
				pfnmap_setup_cachemode_pfn(pfns[i], &prot);
				entry = pte_mkspecial(pfn_pte(pfns[i], prot));
				set_pte_at(vma->vm_mm, addr, dst, entry);
				update_mmu_cache(vma, addr, dst);
			}
			if (addr == vmf->address)
				ret = VM_FAULT_NOPAGE;
		}
		pte_unmap_unlock(pte, vmf->ptl);
	}

out:
	kfree(pfns);
	return ret;
}

static vm_fault_t daxfs_dax_fault(struct vm_fault *vmf)
{
	struct vm_area_struct *vma = vmf->vma;
	struct inode *inode = file_inode(vma->vm_file);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	loff_t pos = (loff_t)vmf->pgoff << PAGE_SHIFT;
	bool is_write = vmf->flags & FAULT_FLAG_WRITE;
	void *data;
	unsigned long pfn;

	if (vmf->cow_page) {
		/*
		 * Write fault on a private mapping: do_cow_fault has already
		 * preallocated the anonymous page.  Fill it from the current
		 * data directly (the fs/dax.c dax_fault_cow_page pattern) and
		 * report DONE_COW, so the generic mm never maps the shared
		 * backing and the copy is made once, not twice.  The pointer
		 * must come from daxfs_base_file_data, which always yields a
		 * readable address: resolve_read returns only a PFN once its
		 * base-PFN cache holds the page.
		 */
		size_t len = 0;
		s32 pcslot;
		void *data;
		vm_fault_t ret;
		void *dst;

		if (pos >= i_size_read(inode))
			return VM_FAULT_SIGBUS;

		data = daxfs_base_file_data(info, inode, pos, PAGE_SIZE,
					    &len, &pcslot);
		dst = kmap_local_page(vmf->cow_page);
		daxfs_copy_page(dst, data, len);
		kunmap_local(dst);
		/* Release the pcache slot only after the copy read it. */
		daxfs_pcache_put_page(info, pcslot);
		__SetPageUptodate(vmf->cow_page);
		ret = finish_fault(vmf);
		return ret ? ret : VM_FAULT_DONE_COW;
	}

	if (!is_write && pos >= inode->i_size)
		return VM_FAULT_SIGBUS;

	if (is_write && !info->overlay)
		return VM_FAULT_SIGBUS;

	/* Write fault: allocate overlay page */
	if (is_write) {
		u64 pgoff = pos >> PAGE_SHIFT;

		sb_start_pagefault(inode->i_sb);
		data = daxfs_overlay_get_page_cached(info, inode, pgoff);
		if (!data) {
			u64 pool_off;

			/* Pool free-list pop is exclusive: hold ovl_lock;
			 * the COW copy runs outside it. */
			daxfs_ovl_lock(info);
			data = daxfs_overlay_alloc_page(info, inode->i_ino,
							pgoff, &pool_off);
			daxfs_ovl_unlock(info);
			if (data) {
				/* COW from base BEFORE publishing */
				size_t base_len;
				void *base;
				s32 pcslot = -1;

				base = daxfs_base_file_data(info, inode,
							    pos, PAGE_SIZE,
							    &base_len, &pcslot);
				daxfs_copy_page(data, base, base_len);
				daxfs_pcache_put_page(info, pcslot);

				/* Publish AFTER COW */
				daxfs_ovl_lock(info);
				data = daxfs_overlay_publish_page(info,
					inode->i_ino, pgoff, pool_off, data);
				daxfs_ovl_unlock(info);
				if (data)
					xa_store(&DAXFS_I(inode)->ovl_pages,
						 pgoff, data, GFP_KERNEL);
			}
		}
		sb_end_pagefault(inode->i_sb);

		if (!data)
			return VM_FAULT_SIGBUS;

		/*
		 * Direct PFN mapping for page-aligned overlay data.
		 * Non-aligned pages fall through to a copy.
		 */
		if (IS_ALIGNED((unsigned long)data, PAGE_SIZE)) {
			pfn = daxfs_data_to_pfn(info, data);
			if (pfn)
				return vmf_insert_pfn_prot(vma,
					vmf->address, pfn,
					vm_get_page_prot(vma->vm_flags));
		}
	}

	/* Read path */
	{
		struct daxfs_read_result result;
		struct page *page;
		vm_fault_t ret;

		daxfs_resolve_read(info, inode, vmf->pgoff, &result);
		if (result.pfn) {
			/*
			 * VM_MAYSHARE, not VM_SHARED: a read-only MAP_SHARED
			 * mapping keeps only VM_MAYSHARE, and its faults are
			 * the special-PFN path (writes are impossible there).
			 */
			if (vma->vm_flags & VM_MAYSHARE) {
				ret = daxfs_try_pmd(vmf, inode, info);
				if (ret)
					return ret;
			}
			/*
			 * Whole-window batch: one fault fills up to a full
			 * page table.  Falls through to the single-page
			 * inserts below when it did not map the faulting
			 * page (empty window, allocation failure).
			 */
			ret = daxfs_sweep_window(vmf, inode, info);
			if (ret)
				return ret;

			if (vma->vm_flags & VM_MAYSHARE)
				return vmf_insert_pfn_prot(vma, vmf->address,
						result.pfn, vma->vm_page_prot);
			/*
			 * Private mapping: insert the backing page itself as a
			 * refcounted page PTE.  vmf_insert_pfn_prot's PFNMAP-cow
			 * invariant forbids special PTEs here (MAP_PRIVATE keeps
			 * VM_MAYWRITE, so mprotect may make the mapping writable
			 * later); a page PTE lets writes COW through do_wp_page,
			 * exactly like the DAX core does for private mappings.
			 * The page is held first: backing pages start at refcount
			 * zero and insert_page's validation refuses a dead page.
			 * Its vmemmap must materialize first too — the shared
			 * FS-DAX vmemmap maps struct pages on demand.
			 */
			page = pfn_to_page(result.pfn);
			if (vmemmap_materialize_page(page, 0))
				return VM_FAULT_OOM;
			daxfs_sync_private_page(info, page, vma);
			folio_get(page_folio(page));
			ret = vmf_insert_page_mkwrite(vmf, page, false);
			folio_put(page_folio(page));
			return ret;
		}
		return daxfs_fault_copy(vmf, info, result.data, result.len,
					result.pcslot);
	}
}

static vm_fault_t daxfs_dax_map_pages(struct vm_fault *vmf,
				      pgoff_t start_pgoff, pgoff_t end_pgoff)
{
	struct vm_area_struct *vma = vmf->vma;
	struct inode *inode = file_inode(vma->vm_file);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	unsigned long pfns[DAXFS_FAULT_AROUND_PAGES] = {};
	pgoff_t file_end, index;
	unsigned long addr;
	vm_fault_t ret = 0;
	bool any = false;
	bool shared;
	int i, nr_pages;

	/* pcache fills can sleep; its single-page fault path remains the fallback. */
	if ((info->pcache && !info->backing_mem) || !i_size_read(inode))
		return 0;

	/*
	 * Read faults are served at window granularity by ->fault
	 * (daxfs_try_pmd / daxfs_sweep_window); a 16-page batch here would
	 * claim the fault (NOPAGE) before the sweep ever runs.  Write faults
	 * keep the small batch to warm the PTEs around the copy-up page.
	 */
	if (!(vmf->flags & FAULT_FLAG_WRITE))
		return daxfs_try_pmd(vmf, inode, info);

	file_end = DIV_ROUND_UP(i_size_read(inode), PAGE_SIZE) - 1;
	shared = vma->vm_flags & VM_MAYSHARE;
	start_pgoff = max(start_pgoff,
			  vmf->pgoff & ~(pgoff_t)(DAXFS_FAULT_AROUND_PAGES - 1));
	end_pgoff = min3(end_pgoff, file_end,
			 start_pgoff + DAXFS_FAULT_AROUND_PAGES - 1);
	if (start_pgoff > end_pgoff)
		return 0;
	nr_pages = end_pgoff - start_pgoff + 1;

	for (i = 0; i < nr_pages; i++) {
		struct daxfs_read_result result;

		index = start_pgoff + i;
		daxfs_resolve_read(info, inode, index, &result);
		daxfs_pcache_put_page(info, result.pcslot);
		pfns[i] = result.pfn;
		any |= result.pfn != 0;
	}
	if (!any)
		return 0;

	/*
	 * Materialize and pin private pages before the PTE lock section:
	 * vmemmap materialization allocates with GFP_KERNEL and may sleep.
	 * Each pin is either consumed by an installed PTE or released on
	 * the skip paths in the install loop below.
	 */
	if (!shared) {
		for (i = 0; i < nr_pages; i++) {
			if (!pfns[i])
				continue;
			if (vmemmap_materialize_page(pfn_to_page(pfns[i]), 0)) {
				pfns[i] = 0;
				continue;
			}
			folio_get(page_folio(pfn_to_page(pfns[i])));
		}
	}

	if (pmd_none(*vmf->pmd)) {
		spinlock_t *ptl;

		if (!vmf->prealloc_pte)
			return 0;
		ptl = pmd_lock(vma->vm_mm, vmf->pmd);
		if (likely(pmd_none(*vmf->pmd))) {
			mm_inc_nr_ptes(vma->vm_mm);
			smp_wmb();
			pmd_populate(vma->vm_mm, vmf->pmd, vmf->prealloc_pte);
			vmf->prealloc_pte = NULL;
		}
		spin_unlock(ptl);
	}

	addr = vma->vm_start +
		((start_pgoff - vma_start_pgoff(vma)) << PAGE_SHIFT);
	vmf->pte = pte_offset_map_lock(vma->vm_mm, vmf->pmd, addr, &vmf->ptl);
	if (!vmf->pte) {
		if (!shared)
			for (i = 0; i < nr_pages; i++)
				if (pfns[i])
					folio_put(page_folio(pfn_to_page(pfns[i])));
		return 0;
	}

	for (i = 0; i < nr_pages; i++, addr += PAGE_SIZE) {
		pgprot_t prot = vma->vm_page_prot;
		pte_t *pte = vmf->pte + i;
		pte_t entry;

		if (!pte_none(ptep_get(pte))) {
			if (!shared && pfns[i])
				folio_put(page_folio(pfn_to_page(pfns[i])));
			continue;
		}
		if (!pfns[i])
			continue;
		if (!shared) {
			struct page *page = pfn_to_page(pfns[i]);
			struct folio *folio = page_folio(page);

			/*
			 * The shared branch installs special PFN PTEs, which
			 * vma_is_cow_mapping forbids on private VMAs (they keep
			 * VM_MAYWRITE).  Install the backing page itself
			 * instead — the insert_page() sequence, open-coded to
			 * keep the whole batch under one PTE lock.  Pinning and
			 * vmemmap materialization happened before the lock
			 * section; pages that cannot be mapped this way fall
			 * through to the single-page fault path.
			 */
			if (folio_test_anon(folio) || page_has_type(page) ||
			    folio_ref_count_over_limit(folio)) {
				folio_put(folio);
				continue;
			}
			if (folio_test_anon(folio) || page_has_type(page) ||
			    folio_ref_count_over_limit(folio)) {
				folio_put(folio);
				continue;
			}
			daxfs_sync_private_page(info, page, vma);
			entry = pte_sw_mkyoung(mk_pte(page, prot));
			folio_get(folio);
			inc_mm_counter(vma->vm_mm, mm_counter_file(folio));
			folio_add_file_rmap_pte(folio, page, vma);
			set_pte_at(vma->vm_mm, addr, pte, entry);
			folio_put(folio);
			update_mmu_cache(vma, addr, pte);
			if (addr == vmf->address)
				ret = VM_FAULT_NOPAGE;
			continue;
		}
		if (!pfn_modify_allowed(pfns[i], prot))
			continue;
		pfnmap_setup_cachemode_pfn(pfns[i], &prot);
		entry = pte_mkspecial(pfn_pte(pfns[i], prot));
		set_pte_at(vma->vm_mm, addr, pte, entry);
		update_mmu_cache(vma, addr, pte);
		if (addr == vmf->address)
			ret = VM_FAULT_NOPAGE;
	}
	pte_unmap_unlock(vmf->pte, vmf->ptl);
	return ret;
}

static vm_fault_t daxfs_dax_pfn_mkwrite(struct vm_fault *vmf)
{
	struct vm_area_struct *vma = vmf->vma;
	struct inode *inode = file_inode(vma->vm_file);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	loff_t pos = (loff_t)vmf->pgoff << PAGE_SHIFT;
	u64 pgoff = pos >> PAGE_SHIFT;
	void *data;
	unsigned long pfn;

	if (!(vma->vm_flags & VM_SHARED))
		return VM_FAULT_SIGBUS;

	if (!info->overlay)
		return VM_FAULT_SIGBUS;

	sb_start_pagefault(inode->i_sb);
	data = daxfs_overlay_get_page_cached(info, inode, pgoff);
	if (!data) {
		u64 pool_off;

		/* Pool free-list pop is exclusive: hold ovl_lock;
		 * the COW copy runs outside it. */
		daxfs_ovl_lock(info);
		data = daxfs_overlay_alloc_page(info, inode->i_ino,
						pgoff, &pool_off);
		daxfs_ovl_unlock(info);
		if (data) {
			size_t base_len;
			void *base;
			s32 pcslot = -1;

			base = daxfs_base_file_data(info, inode,
						    pos, PAGE_SIZE,
						    &base_len, &pcslot);
			daxfs_copy_page(data, base, base_len);
			daxfs_pcache_put_page(info, pcslot);

			daxfs_ovl_lock(info);
			data = daxfs_overlay_publish_page(info,
				inode->i_ino, pgoff, pool_off, data);
			daxfs_ovl_unlock(info);
			if (data)
				xa_store(&DAXFS_I(inode)->ovl_pages, pgoff,
					 data, GFP_KERNEL);
		}
	}
	sb_end_pagefault(inode->i_sb);

	if (!data || !IS_ALIGNED((unsigned long)data, PAGE_SIZE))
		return VM_FAULT_SIGBUS;

	pfn = daxfs_data_to_pfn(info, data);
	if (!pfn)
		return VM_FAULT_SIGBUS;

	/*
	 * 7.3.8 adaptation: zap_vma_ptes() was removed; its last use case
	 * (unmapping one PFNMAP PTE before reinserting) is exactly what
	 * zap_special_vma_range() provides.
	 */
	zap_special_vma_range(vma, vmf->address, PAGE_SIZE);

	return vmf_insert_pfn_prot(vma, vmf->address, pfn,
			vm_get_page_prot(vma->vm_flags));
}

static const struct vm_operations_struct daxfs_dax_vm_ops = {
	.fault		= daxfs_dax_fault,
	.map_pages	= daxfs_dax_map_pages,
	.pfn_mkwrite	= daxfs_dax_pfn_mkwrite,
};

/*
 * The inode's address_space stays empty: private mappings insert backing
 * pages directly (no page cache) and shared mappings are PFNMAP, so no
 * read path populates i_pages.  daxfs_aops remains wired for the generic
 * machinery (invalidate helpers etc. are no-ops on an empty cache).
 */

/*
 * ============================================================================
 * File operations
 * ============================================================================
 */

static int daxfs_file_mmap(struct file *file, struct vm_area_struct *vma)
{
	struct inode *inode = file_inode(file);
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);

	if ((vma->vm_flags & VM_WRITE) && !info->overlay)
		return -EACCES;

	file_accessed(file);

	/* Read-only MAP_SHARED clears VM_SHARED and keeps VM_MAYSHARE. */
	if (vma->vm_flags & VM_MAYSHARE) {
		vm_flags_set(vma, VM_PFNMAP);
		vma->vm_ops = &daxfs_dax_vm_ops;
	} else {
		/*
		 * MAP_PRIVATE keeps VM_MAYWRITE unconditionally (mprotect may
		 * add write permission later), so VM_PFNMAP and special PFN
		 * PTEs are forbidden.  Faults insert the backing pages as
		 * refcounted page PTEs instead; writes COW through the
		 * generic mm paths and fault-around amortizes the entry cost.
		 */
		vma->vm_ops = &daxfs_dax_vm_ops;
	}
	return 0;
}

/*
 * ioctl handler - allows userspace tools to get the dma-buf fd.
 */
long daxfs_ioctl(struct file *file, unsigned int cmd, unsigned long arg)
{
	struct daxfs_info *info = DAXFS_SB(file_inode(file)->i_sb);

	switch (cmd) {
	case DAXFS_IOC_GET_DMABUF: {
		int fd;

		if (!info->dmabuf)
			return -ENOENT;	/* Not a dma-buf mount */

		get_dma_buf(info->dmabuf);
		fd = dma_buf_fd(info->dmabuf, O_RDONLY | O_CLOEXEC);
		if (fd < 0)
			dma_buf_put(info->dmabuf);
		return fd;
	}
	}
	return -ENOTTY;
}

/* Only private mappings of base image data use the page cache */
static int daxfs_read_folio(struct file *file, struct folio *folio)
{
	struct inode *inode = folio->mapping->host;
	struct daxfs_info *info = DAXFS_SB(inode->i_sb);
	loff_t pos = folio_pos(folio);
	loff_t end = min_t(loff_t, pos + PAGE_SIZE, i_size_read(inode));
	void *dst = kmap_local_folio(folio, 0);
	size_t done = 0;

	while (pos + done < end) {
		size_t len = 0;
		s32 pcslot;
		void *src = daxfs_base_file_data(info, inode, pos + done,
						 end - pos - done, &len, &pcslot);

		if (src && len)
			memcpy(dst + done, src, len);
		daxfs_pcache_put_page(info, pcslot);
		if (!src || !len)
			break;
		done += len;
	}
	memset(dst + done, 0, PAGE_SIZE - done);
	kunmap_local(dst);

	folio_mark_uptodate(folio);
	folio_unlock(folio);
	return 0;
}

const struct address_space_operations daxfs_aops = {
	.read_folio	= daxfs_read_folio,
	.migrate_folio	= filemap_migrate_folio,
};

static int daxfs_fsync(struct file *file, loff_t start, loff_t end,
		       int datasync)
{
	struct daxfs_info *info = DAXFS_SB(file_inode(file)->i_sb);

	if (info->overlay) {
		u64 ovl_offset = le64_to_cpu(info->super->overlay_offset);
		u64 ovl_size = le64_to_cpu(info->super->overlay_size);

		daxfs_mem_sync(info, daxfs_mem_ptr(info, ovl_offset),
			       ovl_size);
	}
	return 0;
}

static int daxfs_file_open(struct inode *inode, struct file *file)
{
	daxfs_refresh_isize(inode, DAXFS_SB(inode->i_sb));
	return 0;
}

const struct file_operations daxfs_file_ops = {
	.open		= daxfs_file_open,
	.llseek		= generic_file_llseek,
	.read_iter	= daxfs_read_iter,
	.write_iter	= daxfs_write_iter,
	.splice_read	= copy_splice_read,
	.mmap		= daxfs_file_mmap,
	.fsync		= daxfs_fsync,
	.unlocked_ioctl	= daxfs_ioctl,
};

static int daxfs_getattr(struct mnt_idmap *idmap,
			 const struct path *path, struct kstat *stat,
			 u32 request_mask, unsigned int query_flags)
{
	struct inode *inode = d_inode(path->dentry);

	daxfs_refresh_isize(inode, DAXFS_SB(inode->i_sb));
	generic_fillattr(idmap, request_mask, inode, stat);
	return 0;
}

const struct inode_operations daxfs_file_inode_ops = {
	.getattr	= daxfs_getattr,
	.setattr	= daxfs_setattr,
};
