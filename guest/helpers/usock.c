/* Lab helper: unix domain sockets and FIFOs must be creatable on a daxfs
 * root (they are inert marker inodes; the overlay entry needs no data
 * blocks).  Xorg binds /tmp/.X11-unix/X0 — without ->mknod that dies with
 * EPERM and OSWorld's prepare.sh fails on a daxfs rootfs.
 *
 * Usage: usock <dir>   — works inside <dir>, cleans up after itself.
 * Prints USOCK-OK on success, USOCK-FAIL... otherwise. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

static int fail(const char *what, const char *path)
{
	printf("USOCK-FAIL %s %s: %s\n", what, path, strerror(errno));
	return 1;
}

int main(int argc, char **argv)
{
	char spath[512], fpath[512];
	struct sockaddr_un addr;
	int sfd, cfd, pfd, st;
	char ch = 'x', got;
	pid_t pid;

	if (argc != 2)
		return 2;
	snprintf(spath, sizeof(spath), "%s/.usock-test", argv[1]);
	snprintf(fpath, sizeof(fpath), "%s/.usock-fifo", argv[1]);
	unlink(spath);
	unlink(fpath);

	sfd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (sfd < 0)
		return fail("socket", spath);
	if (strlen(spath) >= sizeof(addr.sun_path)) {
		printf("USOCK-FAIL path too long: %s\n", spath);
		return 1;
	}
	memset(&addr, 0, sizeof(addr));
	addr.sun_family = AF_UNIX;
	strcpy(addr.sun_path, spath);
	if (bind(sfd, (struct sockaddr *)&addr, sizeof(addr)) < 0)
		return fail("bind", spath);
	if (listen(sfd, 1) < 0)
		return fail("listen", spath);

	pid = fork();
	if (pid == 0) {
		cfd = accept(sfd, NULL, NULL);
		if (cfd < 0)
			_exit(10);
		if (read(cfd, &got, 1) != 1)
			_exit(11);
		if (write(cfd, &got, 1) != 1)
			_exit(12);
		_exit(0);
	}
	cfd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (cfd < 0)
		return fail("socket2", spath);
	if (connect(cfd, (struct sockaddr *)&addr, sizeof(addr)) < 0)
		return fail("connect", spath);
	if (write(cfd, &ch, 1) != 1 || read(cfd, &got, 1) != 1)
		return fail("echo", spath);
	if (got != ch) {
		printf("USOCK-FAIL echo byte %c != %c\n", got, ch);
		return 1;
	}
	close(cfd);
	close(sfd);
	if (waitpid(pid, &st, 0) < 0 || !WIFEXITED(st) || WEXITSTATUS(st) != 0) {
		printf("USOCK-FAIL server status %d\n", st);
		return 1;
	}
	unlink(spath);

	if (mkfifo(fpath, 0600) < 0)
		return fail("mkfifo", fpath);
	pfd = open(fpath, O_RDWR);
	if (pfd < 0)
		return fail("open fifo", fpath);
	if (write(pfd, &ch, 1) != 1 || read(pfd, &got, 1) != 1)
		return fail("fifo rw", fpath);
	close(pfd);
	unlink(fpath);
	if (got != ch) {
		printf("USOCK-FAIL fifo byte %c != %c\n", got, ch);
		return 1;
	}

	printf("USOCK-OK\n");
	return 0;
}
