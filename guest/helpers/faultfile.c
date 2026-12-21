/* Lab helper: mmap a file and touch every page so the reads go through
 * the mmap fault path (read() alone does not exercise PFN insert or FS-DAX
 * vmemmap materialization).  Optional <offset> <text> arguments also verify
 * the mapped bytes after copy-up.  A leading "-private" maps MAP_PRIVATE
 * (read-only, so the mapping can never gain write permission). */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>
int main(int argc, char **argv)
{
	int fd;
	int private = 0;
	struct stat st;
	struct rusage ru0, ru1;
	size_t len, off;
	volatile unsigned long sum = 0;
	unsigned char *p;
	if (argc >= 2 && strcmp(argv[1], "-private") == 0) {
		private = 1;
		argv++;
		argc--;
	}
	if (argc != 2 && argc != 4) return 2;
	fd = open(argv[1], O_RDONLY);
	if (fd < 0) { perror("open"); return 1; }
	if (fstat(fd, &st) < 0) { perror("fstat"); return 1; }
	len = (size_t)st.st_size;
	if (getrusage(RUSAGE_SELF, &ru0) < 0) { perror("getrusage"); return 1; }
	p = mmap(NULL, len, PROT_READ, private ? MAP_PRIVATE : MAP_SHARED, fd, 0);
	if (p == MAP_FAILED) { perror("mmap"); return 1; }
	for (off = 0; off < len; off += 4096) sum += p[off];
	if (argc == 4) {
		size_t at = strtoull(argv[2], NULL, 0);
		size_t want_len = strlen(argv[3]);

		if (at + want_len > len || memcmp(p + at, argv[3], want_len) != 0) {
			fprintf(stderr, "mmap content mismatch at %zu\n", at);
			return 1;
		}
	}
	if (getrusage(RUSAGE_SELF, &ru1) < 0) { perror("getrusage"); return 1; }
	munmap(p, len);
	close(fd);
	printf("faulted %zu bytes sum=%lu minflt=%ld\n", len, sum,
	       ru1.ru_minflt - ru0.ru_minflt);
	return 0;
}
