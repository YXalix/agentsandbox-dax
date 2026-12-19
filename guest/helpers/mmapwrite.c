/* Lab helper: create a file of `size` bytes through a shared writable mmap,
 * fill every page with a byte that encodes its page number, and read it all
 * back through the mapping.  Exercises the mmap write fault path. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/mman.h>

int main(int argc, char **argv)
{
	int fd;
	size_t size, off;
	unsigned char expect;
	char *p;

	if (argc < 3)
		return 2;
	size = strtoul(argv[2], NULL, 0);
	fd = open(argv[1], O_RDWR | O_CREAT | O_TRUNC, 0644);
	if (fd < 0) {
		perror("open");
		return 1;
	}
	if (ftruncate(fd, size) < 0) {
		perror("ftruncate");
		return 1;
	}
	p = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
	if (p == MAP_FAILED) {
		perror("mmap");
		return 1;
	}
	for (off = 0; off < size; off += 4096)
		memset(p + off, (int)((off / 4096) & 0xff), 4096);
	msync(p, size, MS_SYNC);
	for (off = 0; off < size; off += 4096) {
		expect = (unsigned char)((off / 4096) & 0xff);
		if ((unsigned char)p[off] != expect) {
			fprintf(stderr, "readback mismatch at %zu\n", off);
			return 1;
		}
	}
	munmap(p, size);
	close(fd);
	printf("mmapwrite ok %zu\n", size);
	return 0;
}
