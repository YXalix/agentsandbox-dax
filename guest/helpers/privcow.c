/* Lab helper: a writable MAP_PRIVATE mapping of a base file must take its
 * own copy of the page it writes and leave the file alone. */
#include <sys/mman.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv)
{
	const char *path = argc > 1 ? argv[1] : "/etc/marker";
	char before[64] = { 0 }, after[64] = { 0 };
	size_t len;
	int fd = open(path, O_RDONLY);
	char *p;

	if (fd < 0) {
		perror("open");
		return 1;
	}
	if (read(fd, before, sizeof(before) - 1) <= 0) {
		perror("read");
		return 1;
	}
	len = strlen(before);
	p = mmap(NULL, 4096, PROT_READ | PROT_WRITE, MAP_PRIVATE, fd, 0);
	if (p == MAP_FAILED) {
		perror("mmap");
		return 1;
	}
	if (memcmp(p, before, len) != 0) {
		fprintf(stderr, "initial mismatch\n");
		return 1;
	}
	p[0] = 'X';
	if (lseek(fd, 0, SEEK_SET) < 0 || read(fd, after, sizeof(after) - 1) <= 0) {
		perror("reread");
		return 1;
	}
	if (memcmp(before, after, len) != 0) {
		fprintf(stderr, "private COW leaked into file\n");
		return 1;
	}
	if (p[0] != 'X') {
		fprintf(stderr, "private write lost\n");
		return 1;
	}
	printf("PRIVATE-COW-OK\n");
	return 0;
}
