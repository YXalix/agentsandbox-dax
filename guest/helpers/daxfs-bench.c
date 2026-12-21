/*
 * daxfs-bench - guest-side microbenchmarks for the split-mode daxfs stack.
 *
 * Subcommands (invoked by dev/daxfs-bench.sh after pivot_root):
 *   seqread   <file> <mib> <iters>      read() throughput (backing_phys path)
 *   mmapread  <file> <mib> <iters>      MAP_SHARED read-fault throughput (PFN insert)
 *   mmappriv  <file> <mib> <iters>      MAP_PRIVATE read-fault throughput (per-fault copy)
 *   seqwrite  <path-prefix> <mib> <iters>  write() to fresh overlay files (copy-up alloc)
 *   overwrite <file> <mib>              single-pass write() over a base file
 *   concwrite <path-prefix> <threads> <mib-per-thread> [rounds]  parallel writes + verify
 *   statwalk  <dir> <count> <rounds>    open+fstat+close over pre-created files
 *   exec-cold <elf> <arg> <iters>       cold-exec a fixed ELF, wall + fault counts
 *   open-tree <dir> <iters>             readdir the tree, open+fstat every file
 *
 * Every summary is one machine-parsable line:
 *   ### BENCH <name> <value> <unit>
 */
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/wait.h>

#define PAGE_SIZE 4096u
#define PAGE_SHIFT 12u
#define CHUNK (1u << 20)

static double now_sec(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static int median_cmp(const void *a, const void *b)
{
	double x = *(const double *)a, y = *(const double *)b;

	return (x > y) - (x < y);
}

static void report(const char *name, const double *vals, int n,
		   const char *unit)
{
	double *v = malloc(n * sizeof(double));
	int i;

	memcpy(v, vals, n * sizeof(double));
	qsort(v, n, sizeof(double), median_cmp);
	for (i = 0; i < n; i++)
		printf("### BENCH-ITER %s %d %.1f\n", name, i, vals[i]);
	printf("### BENCH %s %.1f %s\n", name, v[n / 2], unit);
	free(v);
}

static char *fill_buf(size_t len)
{
	char *buf = malloc(len);
	size_t i;

	if (!buf) {
		perror("malloc");
		exit(1);
	}
	for (i = 0; i < len; i++)
		buf[i] = (char)(i * 31 + (i >> 12));
	return buf;
}

/* read() throughput in MiB/s */
static void bench_seqread(const char *file, size_t mib, int iters)
{
	char *buf = fill_buf(CHUNK);
	double *vals = calloc(iters, sizeof(double));
	int i;

	for (i = 0; i < iters; i++) {
		int fd = open(file, O_RDONLY);
		size_t done = 0;
		double t0;

		if (fd < 0) {
			perror("open seqread");
			exit(1);
		}
		t0 = now_sec();
		while (done < mib << 20) {
			size_t want = (mib << 20) - done;
			ssize_t n;

			if (want > CHUNK)
				want = CHUNK;
			n = read(fd, buf, want);
			if (n <= 0) {
				fprintf(stderr, "short read at %zu\n", done);
				exit(1);
			}
			done += (size_t)n;
		}
		vals[i] = ((double)(mib << 20) / (now_sec() - t0)) / (1024.0 * 1024.0);
		close(fd);
	}
	report("seqread", vals, iters, "MiB/s");
}

/* Shared read-mapping fault throughput (PFN direct insert on backing pages).
 * minflt per iteration is reported alongside: for a first-touch loop it is
 * the actual fault count, so a PMD-faulting filesystem shows ~len/2MiB
 * faults where a 4K-only one shows ~len/4KiB. */
static void bench_mmapread(const char *file, size_t mib, int iters)
{
	size_t len = mib << 20;
	double *vals = calloc(iters, sizeof(double));
	double *minf = calloc(iters, sizeof(double));
	int i;

	for (i = 0; i < iters; i++) {
		int fd = open(file, O_RDONLY);
		volatile char *p;
		size_t off;
		unsigned sum = 0;
		double t0;
		struct rusage ru0, ru1;

		if (fd < 0) {
			perror("open mmapread");
			exit(1);
		}
		p = mmap(NULL, len, PROT_READ, MAP_SHARED, fd, 0);
		if (p == MAP_FAILED) {
			perror("mmap mmapread");
			exit(1);
		}
		if (getrusage(RUSAGE_SELF, &ru0) < 0) {
			perror("getrusage mmapread");
			exit(1);
		}
		t0 = now_sec();
		for (off = 0; off < len; off += PAGE_SIZE)
			sum += p[off];	/* read fault: pure load, no store */
		vals[i] = (double)(len >> PAGE_SHIFT) / (now_sec() - t0);
		if (getrusage(RUSAGE_SELF, &ru1) < 0) {
			perror("getrusage mmapread");
			exit(1);
		}
		minf[i] = (double)(ru1.ru_minflt - ru0.ru_minflt);
		munmap((void *)p, len);
		close(fd);
		printf("### BENCH-DUMMY %08x\n", sum);
	}
	printf("### BENCH-MMFLT mmapread %.0f pages\n", minf[iters - 1]);
	report("mmapread-faults", vals, iters, "faults/s");
	report("mmapread-minflt", minf, iters, "flt");
	free(vals);
	free(minf);
}

/* Private read-mapping fault throughput (per-fault page alloc + copy) */
static void bench_mmappriv(const char *file, size_t mib, int iters)
{
	size_t len = mib << 20;
	double *vals = calloc(iters, sizeof(double));
	double *minf = calloc(iters, sizeof(double));
	int i;

	for (i = 0; i < iters; i++) {
		int fd = open(file, O_RDONLY);
		volatile char *p;
		size_t off;
		unsigned sum = 0;
		double t0;
		struct rusage ru0, ru1;

		if (fd < 0) {
			perror("open mmappriv");
			exit(1);
		}
		p = mmap(NULL, len, PROT_READ, MAP_PRIVATE, fd, 0);
		if (p == MAP_FAILED) {
			perror("mmap mmappriv");
			exit(1);
		}
		if (getrusage(RUSAGE_SELF, &ru0) < 0) {
			perror("getrusage mmappriv");
			exit(1);
		}
		t0 = now_sec();
		for (off = 0; off < len; off += PAGE_SIZE)
			sum += p[off];	/* private fault: alloc + copy */
		vals[i] = (double)(len >> PAGE_SHIFT) / (now_sec() - t0);
		if (getrusage(RUSAGE_SELF, &ru1) < 0) {
			perror("getrusage mmappriv");
			exit(1);
		}
		minf[i] = (double)(ru1.ru_minflt - ru0.ru_minflt);
		munmap((void *)p, len);
		close(fd);
		printf("### BENCH-DUMMY %08x\n", sum);
	}
	printf("### BENCH-MMFLT mmappriv %.0f pages\n", minf[iters - 1]);
	report("mmappriv-faults", vals, iters, "faults/s");
	report("mmappriv-minflt", minf, iters, "flt");
	free(vals);
	free(minf);
}

/* write() throughput to a fresh overlay file; unlinked each iteration so the
 * overlay pool is handed back and every iteration starts from the same state */
static void bench_seqwrite(const char *prefix, size_t mib, int iters)
{
	char *buf = fill_buf(CHUNK);
	double *vals = calloc(iters, sizeof(double));
	int i;

	for (i = 0; i < iters; i++) {
		char path[256];
		int fd;
		size_t done = 0;
		double t0;

		snprintf(path, sizeof(path), "%s-w%d", prefix, i);
		fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
		if (fd < 0) {
			perror("open seqwrite");
			fprintf(stderr, "path=%s\n", path);
			exit(1);
		}
		t0 = now_sec();
		while (done < mib << 20) {
			size_t want = (mib << 20) - done;
			ssize_t n;

			if (want > CHUNK)
				want = CHUNK;
			n = write(fd, buf, want);
			if (n <= 0) {
				fprintf(stderr, "write failed at %zu: %s\n",
					done, strerror(errno));
				exit(1);
			}
			done += (size_t)n;
		}
		vals[i] = ((double)(mib << 20) / (now_sec() - t0)) / (1024.0 * 1024.0);
		close(fd);
		unlink(path);	/* hand overlay pool pages back */
	}
	report("seqwrite", vals, iters, "MiB/s");
}

/* Single pass of write() over an existing base file: copies every page up */
static void bench_overwrite(const char *file, size_t mib)
{
	char *buf = fill_buf(CHUNK);
	int fd;
	size_t done = 0;
	double t0;

	memset(buf, 0xAB, CHUNK);
	fd = open(file, O_WRONLY);
	if (fd < 0) {
		perror("open overwrite");
		exit(1);
	}
	t0 = now_sec();
	while (done < mib << 20) {
		size_t want = (mib << 20) - done;
		ssize_t n;

		if (want > CHUNK)
			want = CHUNK;
		n = write(fd, buf, want);
		if (n <= 0) {
			fprintf(stderr, "overwrite failed at %zu: %s\n",
				done, strerror(errno));
			exit(1);
		}
		done += (size_t)n;
	}
	printf("### BENCH overwrite %.1f MiB/s\n",
	       ((double)(mib << 20) / (now_sec() - t0)) / (1024.0 * 1024.0));
	close(fd);
}

struct conc_arg {
	const char *prefix;
	int idx;
	size_t mib;
	int rounds;
	double write_sec;
	double verify_sec;
	int verified;
};

static void *conc_thread(void *raw)
{
	struct conc_arg *a = raw;
	char path[256], *buf = fill_buf(CHUNK);
	size_t total = a->mib << 20;
	int r;

	snprintf(path, sizeof(path), "%s-t%d", a->prefix, a->idx);
	memset(buf, 0x40 + a->idx, CHUNK);
	/*
	 * Repeat write -> verify -> unlink rounds so short bursts amortize
	 * host scheduling/frequency dips; unlink hands pool pages back before
	 * the next round, keeping the live set at threads * mib_each.
	 */
	for (r = 0; r < a->rounds; r++) {
		char rb[CHUNK];
		size_t done = 0;
		double t0;
		int fd;

		fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
		if (fd < 0) {
			perror("open concwrite");
			goto fail;
		}
		t0 = now_sec();
		while (done < total) {
			size_t want = total - done;
			ssize_t n = write(fd, buf, want > CHUNK ? CHUNK : want);

			if (n <= 0) {
				fprintf(stderr, "concwrite write failed: %s\n",
					strerror(errno));
				close(fd);
				goto fail;
			}
			done += (size_t)n;
		}
		a->write_sec += now_sec() - t0;
		close(fd);
		t0 = now_sec();

		/* verify read-back under concurrency */
		fd = open(path, O_RDONLY);
		if (fd < 0)
			goto fail;
		for (done = 0; done < total; ) {
			size_t want = total - done, got = 0;
			ssize_t n;

			if (want > CHUNK)
				want = CHUNK;
			while (got < want) {
				n = read(fd, rb + got, want - got);
				if (n <= 0) {
					close(fd);
					goto fail;
				}
				got += (size_t)n;
			}
			if (memcmp(rb, buf, want) != 0) {
				close(fd);
				goto fail;
			}
			done += want;
		}
		close(fd);
		a->verify_sec += now_sec() - t0;
		unlink(path);	/* hand overlay pool pages back */
	}
	a->verified = 1;
	printf("### BENCH-CW-DETAIL t%d write=%.3fs verify=%.3fs\n",
	       a->idx, a->write_sec, a->verify_sec);
	free(buf);
	return NULL;

fail:
	unlink(path);
	free(buf);
	return (void *)1;
}

/* Aggregate parallel-write throughput: one writer thread per distinct file.
 * The metric is wall-clock time from first thread start to last join. */
static void bench_concwrite(const char *prefix, int threads, size_t mib_each,
			    int rounds)
{
	pthread_t *tid = calloc(threads, sizeof(pthread_t));
	struct conc_arg *args = calloc(threads, sizeof(struct conc_arg));
	double agg_mib = 0, t0, t1;
	int i, fail = 0;

	t0 = now_sec();
	for (i = 0; i < threads; i++) {
		args[i].prefix = prefix;
		args[i].idx = i;
		args[i].mib = mib_each;
		args[i].rounds = rounds;
		args[i].verified = 0;
		if (pthread_create(&tid[i], NULL, conc_thread, &args[i])) {
			perror("pthread_create");
			exit(1);
		}
	}
	for (i = 0; i < threads; i++) {
		void *ret;

		pthread_join(tid[i], &ret);
		if (ret != NULL || !args[i].verified)
			fail = 1;
		agg_mib += (double)(mib_each << 20) * rounds / (1024.0 * 1024.0);
	}
	t1 = now_sec();
	printf("### BENCH concwrite %.1f MiB/s\n", agg_mib / (t1 - t0));
	printf("### BENCH concwrite-verify %d bool\n", fail ? 0 : 1);
	free(tid);
	free(args);
}

/* open+fstat+close over pre-created base-image files */
static void bench_statwalk(const char *dir, int count, int rounds)
{
	char path[512];
	double vals[8];
	int r, i;

	if (rounds > 8)
		rounds = 8;
	for (r = 0; r < rounds; r++) {
		double t0 = now_sec();

		for (i = 0; i < count; i++) {
			struct stat st;
			int fd;

			snprintf(path, sizeof(path), "%s/f%05d", dir, i);
			fd = open(path, O_RDONLY);
			if (fd < 0) {
				perror("open statwalk");
				fprintf(stderr, "path=%s\n", path);
				exit(1);
			}
			if (fstat(fd, &st) < 0) {
				perror("fstat statwalk");
				exit(1);
			}
			close(fd);
		}
		vals[r] = (double)count / (now_sec() - t0);
	}
	report("statwalk", vals, rounds, "ops/s");
}

/*
 * Create/write/unlink the same set of files for @rounds rounds over a fixed
 * pool budget: exercises unlink reclamation (pool pages + hash slots must
 * return, otherwise a later round hits ENOSPC).  Aggregate write throughput.
 */
static void bench_recycle(const char *prefix, size_t mib_each, int files,
			  int rounds)
{
	char *buf = fill_buf(CHUNK);
	double t0, t1;
	long long total_mib = 0;
	int r, i, fail = 0;

	memset(buf, 0x5A, CHUNK);
	t0 = now_sec();
	for (r = 0; r < rounds; r++) {
		for (i = 0; i < files; i++) {
			char path[256];
			int fd;
			size_t done = 0, total = mib_each << 20;

			snprintf(path, sizeof(path), "%s-r%d-f%d", prefix, r, i);
			fd = open(path, O_WRONLY | O_CREAT | O_TRUNC, 0600);
			if (fd < 0) {
				fprintf(stderr, "recycle open %s failed: %s\n",
					path, strerror(errno));
				fail = 1;
				continue;
			}
			while (done < total) {
				size_t want = total - done;
				ssize_t n = write(fd, buf,
						  want > CHUNK ? CHUNK : want);

				if (n <= 0) {
					fprintf(stderr,
						"recycle write %s failed: %s\n",
						path, strerror(errno));
					fail = 1;
					break;
				}
				done += (size_t)n;
			}
			close(fd);
			total_mib += mib_each;
		}
		for (i = 0; i < files; i++) {
			char path[256];

			snprintf(path, sizeof(path), "%s-r%d-f%d", prefix, r, i);
			unlink(path);	/* return pool pages + hash slots */
		}
	}
	t1 = now_sec();
	printf("### BENCH recycle %.1f MiB/s\n",
	       (double)total_mib / (t1 - t0));
	printf("### BENCH recycle-verify %d bool\n", fail ? 0 : 1);
	free(buf);
}

/*
 * Cold-exec a fixed ELF @iters times: drop caches between runs (best
 * effort — a page-cache filesystem then refaults every page from the
 * device, daxfs refaults from pmem), fork+exec+wait4 and take the wall
 * time plus the child's min_flt/maj_flt per exec.  The point is the
 * exec/mmap cold-start cost the other microbenchmarks never touch.
 */
static void bench_exec_cold(const char *elf, const char *arg, int iters)
{
	double *vals = calloc(iters, sizeof(double));
	double *minf = calloc(iters, sizeof(double));
	double *majf = calloc(iters, sizeof(double));
	int cold = 1, i;

	for (i = 0; i < iters; i++) {
		struct rusage ru;
		int status;
		pid_t pid;
		double t0;

		if (cold) {
			int fd = open("/proc/sys/vm/drop_caches", O_WRONLY);

			if (fd < 0 || write(fd, "3\n", 2) != 2)
				cold = 0;	/* unprivileged: stays warm */
			if (fd >= 0)
				close(fd);
		}
		t0 = now_sec();
		pid = fork();
		if (pid < 0) {
			perror("fork exec-cold");
			exit(1);
		}
		if (pid == 0) {
			char *child_argv[3];

			child_argv[0] = (char *)elf;
			child_argv[1] = (char *)arg;
			child_argv[2] = NULL;
			execv(elf, child_argv);
			_exit(127);
		}
		if (wait4(pid, &status, 0, &ru) < 0) {
			perror("wait4 exec-cold");
			exit(1);
		}
		if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
			fprintf(stderr, "exec-cold child %s %d\n",
				WIFEXITED(status) ? "exited" : "killed by signal",
				WIFEXITED(status) ? WEXITSTATUS(status) : 0);
			exit(1);
		}
		vals[i] = (now_sec() - t0) * 1000.0;
		minf[i] = (double)ru.ru_minflt;
		majf[i] = (double)ru.ru_majflt;
	}
	printf("### BENCH-EC-COLD %d\n", cold);
	report("exec-cold", vals, iters, "ms");
	report("exec-cold-minflt", minf, iters, "flt");
	report("exec-cold-majflt", majf, iters, "flt");
	free(vals);
	free(minf);
	free(majf);
}

/*
 * readdir the whole tree and open+fstat+close every regular file: the
 * cold-start-like metadata storm (full directory scan + per-file lookup),
 * with the process's own fault counts from getrusage deltas.  statwalk
 * walks known names; this one pays the readdir and the lookup miss path.
 */
static void bench_open_tree(const char *dir, int iters)
{
	double *vals = calloc(iters, sizeof(double));
	double *minf = calloc(iters, sizeof(double));
	double *majf = calloc(iters, sizeof(double));
	int i;

	for (i = 0; i < iters; i++) {
		DIR *d;
		struct dirent *de;
		struct rusage ru0, ru1;
		double t0;
		long files = 0;

		if (getrusage(RUSAGE_SELF, &ru0) < 0) {
			perror("getrusage open-tree");
			exit(1);
		}
		t0 = now_sec();
		d = opendir(dir);
		if (!d) {
			perror("opendir open-tree");
			fprintf(stderr, "dir=%s\n", dir);
			exit(1);
		}
		while ((de = readdir(d)) != NULL) {
			char path[512];
			struct stat st;
			int fd;

			if (!strcmp(de->d_name, ".") || !strcmp(de->d_name, ".."))
				continue;
			snprintf(path, sizeof(path), "%s/%s", dir, de->d_name);
			fd = open(path, O_RDONLY);
			if (fd < 0) {
				perror("open open-tree");
				fprintf(stderr, "path=%s\n", path);
				exit(1);
			}
			if (fstat(fd, &st) < 0) {
				perror("fstat open-tree");
				exit(1);
			}
			close(fd);
			files++;
		}
		closedir(d);
		vals[i] = (double)files / (now_sec() - t0);
		if (getrusage(RUSAGE_SELF, &ru1) < 0) {
			perror("getrusage open-tree");
			exit(1);
		}
		minf[i] = (double)(ru1.ru_minflt - ru0.ru_minflt);
		majf[i] = (double)(ru1.ru_majflt - ru0.ru_majflt);
		if (i == 0)
			printf("### BENCH-OT-FILES %ld\n", files);
	}
	report("open-tree", vals, iters, "files/s");
	report("open-tree-minflt", minf, iters, "flt");
	report("open-tree-majflt", majf, iters, "flt");
	free(vals);
	free(minf);
	free(majf);
}

int main(int argc, char **argv)
{
	if (argc < 2) {
		fprintf(stderr, "usage: bench <test> [args...]\n");
		return 1;
	}
	setvbuf(stdout, NULL, _IOLBF, 0);

	if (!strcmp(argv[1], "seqread") && argc == 5)
		bench_seqread(argv[2], (size_t)atol(argv[3]), atoi(argv[4]));
	else if (!strcmp(argv[1], "mmapread") && argc == 5)
		bench_mmapread(argv[2], (size_t)atol(argv[3]), atoi(argv[4]));
	else if (!strcmp(argv[1], "mmappriv") && argc == 5)
		bench_mmappriv(argv[2], (size_t)atol(argv[3]), atoi(argv[4]));
	else if (!strcmp(argv[1], "seqwrite") && argc == 5)
		bench_seqwrite(argv[2], (size_t)atol(argv[3]), atoi(argv[4]));
	else if (!strcmp(argv[1], "overwrite") && argc == 4)
		bench_overwrite(argv[2], (size_t)atol(argv[3]));
	else if (!strcmp(argv[1], "concwrite") && (argc == 5 || argc == 6))
		bench_concwrite(argv[2], atoi(argv[3]), (size_t)atol(argv[4]),
				argc == 6 ? atoi(argv[5]) : 1);
	else if (!strcmp(argv[1], "statwalk") && argc == 5)
		bench_statwalk(argv[2], atoi(argv[3]), atoi(argv[4]));
	else if (!strcmp(argv[1], "recycle") && argc == 6)
		bench_recycle(argv[2], (size_t)atol(argv[3]), atoi(argv[4]),
			      atoi(argv[5]));
	else if (!strcmp(argv[1], "exec-cold") && argc == 5)
		bench_exec_cold(argv[2], argv[3], atoi(argv[4]));
	else if (!strcmp(argv[1], "open-tree") && argc == 4)
		bench_open_tree(argv[2], atoi(argv[3]));
	else {
		fprintf(stderr, "bad test or arg count: %s\n", argv[1]);
		return 1;
	}
	return 0;
}
