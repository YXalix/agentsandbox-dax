/* Shared guest helper for the dev/* smokes: mmap a file and touch every
 * page so the reads go through the mmap fault path (read() alone would not
 * exercise PFN insert / FS-DAX vmemmap materialization).  One copy instead
 * of the three near-identical heredocs the smokes used to embed. */
#include <stdio.h>
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
int main(int argc, char **argv)
{
	int fd;
	struct stat st;
	size_t len, off;
	volatile unsigned long sum = 0;
	unsigned char *p;
	if (argc < 2) return 2;
	fd = open(argv[1], O_RDONLY);
	if (fd < 0) { perror("open"); return 1; }
	if (fstat(fd, &st) < 0) { perror("fstat"); return 1; }
	len = (size_t)st.st_size;
	p = mmap(NULL, len, PROT_READ, MAP_SHARED, fd, 0);
	if (p == MAP_FAILED) { perror("mmap"); return 1; }
	for (off = 0; off < len; off += 4096) sum += p[off];
	munmap(p, len);
	close(fd);
	printf("faulted %zu bytes sum=%lu\n", len, sum);
	return 0;
}
