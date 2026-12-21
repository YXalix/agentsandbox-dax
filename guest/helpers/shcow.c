/* Lab helper: a writable MAP_SHARED mapping of an existing base file must
 * copy up on the first store even when read faults mapped the base pages
 * first.  Reads every page, writes <text> at <offset> through the mapping,
 * then checks both pread() and a fresh read-only mapping.  With "mprotect",
 * maps PROT_READ first and adds PROT_WRITE only after the read faults. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

int main(int argc, char **argv)
{
	int use_mprotect = argc == 5 && strcmp(argv[4], "mprotect") == 0;
	struct stat st;
	size_t len, off, at, n;
	volatile unsigned long sum = 0;
	char *p, *verify;
	char rb[256];
	int fd;

	if (argc < 4 || argc > 5)
		return 2;
	at = strtoull(argv[2], NULL, 0);
	n = strlen(argv[3]);
	if (n == 0 || n > sizeof(rb))
		return 2;
	fd = open(argv[1], O_RDWR);
	if (fd < 0) {
		perror("open");
		return 1;
	}
	if (fstat(fd, &st) < 0) {
		perror("fstat");
		return 1;
	}
	len = (size_t)st.st_size;
	if (at + n > len)
		return 2;

	p = mmap(NULL, len, PROT_READ | (use_mprotect ? 0 : PROT_WRITE),
		 MAP_SHARED, fd, 0);
	if (p == MAP_FAILED) {
		perror("mmap");
		return 1;
	}
	for (off = 0; off < len; off += 4096)
		sum += (unsigned char)p[off];
	if (use_mprotect && mprotect(p, len, PROT_READ | PROT_WRITE) < 0) {
		perror("mprotect");
		return 1;
	}
	memcpy(p + at, argv[3], n);
	if (pread(fd, rb, n, (off_t)at) != (ssize_t)n) {
		perror("pread");
		return 1;
	}
	if (memcmp(rb, argv[3], n) != 0) {
		fprintf(stderr, "pread mismatch after shared mmap store\n");
		return 1;
	}
	munmap(p, len);

	verify = mmap(NULL, len, PROT_READ, MAP_SHARED, fd, 0);
	if (verify == MAP_FAILED) {
		perror("mmap verify");
		return 1;
	}
	if (memcmp(verify + at, argv[3], n) != 0) {
		fprintf(stderr, "fresh mmap mismatch after shared mmap store\n");
		return 1;
	}
	for (off = 0; off < len; off += 4096)
		sum += (unsigned char)verify[off];
	munmap(verify, len);
	close(fd);
	printf("SHCOW-OK sum=%lu\n", sum);
	return 0;
}
