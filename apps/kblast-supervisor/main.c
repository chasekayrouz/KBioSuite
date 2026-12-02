// Per-command supervisor for Kblast Local BLAST Search; a port of
// reference main.c:1-94 of the reference implementation.
//
//   kblast-supervisor LEASE STDOUT STDERR [--directory-alias DIR] EXECUTABLE [ARGS...]
//
// Kblast owns the write end of this process's standard input. End of file on it (Kblast
// cancelled, timed out, quit or was killed) or a termination signal stops only this command's
// process group: TERM, 750 ms, KILL. The command runs with standard input from /dev/null,
// its output in the two named files and no network access; it is never started without the
// network sandbox. A shared lock on LEASE is held until every member of the group is gone, so
// workspace recovery cannot remove files that a command still uses.
//
// Exit status: the command's own; 130 cancelled; 128 + N when the command died from signal N;
// 64 usage; 71 fork, process-group or wait failure; 74 lease, output or alias failure; 77 the
// network sandbox could not be applied; 127 the executable could not be started.
#include <sys/types.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <removefile.h>
#include <sandbox.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

enum {
    EXIT_USAGE = 64, EXIT_SYSTEM = 71, EXIT_FILES = 74, EXIT_SANDBOX = 77,
    EXIT_NOT_STARTED = 127, EXIT_CANCELLED = 130
};
static const double GRACE_SECONDS = 0.75; // between TERM and KILL
static const int STOP_SIGNALS[] = { SIGTERM, SIGINT, SIGHUP, SIGQUIT };
#define STOP_COUNT ((int)(sizeof(STOP_SIGNALS) / sizeof(STOP_SIGNALS[0])))

static volatile sig_atomic_t stopping = 0;
// makeblastdb splits -in and -out at white space and expands relative output paths while
// validating, so database builds run from a private directory without white space in which
// "data" links to the dataset. /tmp is used because TMPDIR is not guaranteed to be free of it.
static char alias_dir[] = "/tmp/kblast-command-XXXXXX";
static char alias_link[sizeof(alias_dir) + 6];
static int alias_made = 0;

static void remove_alias(void) {
    if (!alias_made) return;
    alias_made = 0;
    // Physical traversal also cleans temporary files a tool left beside the data symlink.
    if (removefile(alias_dir, NULL, REMOVEFILE_RECURSIVE) < 0 && errno != ENOENT)
        perror("remove command directory");
}
static void on_stop(int sig) { (void)sig; stopping = 1; }
static void on_child(int sig) { (void)sig; } // only interrupts poll
static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec + (double)t.tv_nsec / 1e9;
}
static void handle(int sig, void (*handler)(int)) {
    struct sigaction action;
    memset(&action, 0, sizeof(action));
    action.sa_handler = handler;
    sigemptyset(&action.sa_mask);
    sigaction(sig, &action, NULL); // no SA_RESTART: a signal must wake the wait loop
}
// True while some member of the group can still run. A zombie leader keeps the group id
// reserved but is not a signal target: with only zombies left the kernel answers EPERM, and
// ESRCH once the group is gone.
static int group_alive(pid_t group) { return kill(-group, 0) == 0; }

static int close_inherited(void) {
    DIR *fds = opendir("/dev/fd");
    if (!fds) return -1;
    for (;;) {
        errno = 0;
        struct dirent *entry = readdir(fds);
        if (!entry) {
            if (errno != 0) return -1;
            break;
        }
        char *end;
        long fd = strtol(entry->d_name, &end, 10);
        if (*end == '\0' && fd > STDERR_FILENO && fd != dirfd(fds)) close((int)fd);
    }
    return closedir(fds);
}

static int regular_fd(int fd) {
    struct stat st;
    if (fd < 0 || fstat(fd, &st) < 0) return 0;
    if (S_ISREG(st.st_mode)) return 1;
    errno = EINVAL;
    return 0;
}

static void run_child(char **argv, int lease, int out, int err, const char *directory) {
    // Signals stay blocked until just before exec: a TERM sent to the new group meanwhile
    // stays pending and then ends the child with the default action instead of being lost
    // in the handler inherited from the supervisor.
    for (int i = 0; i < STOP_COUNT; i++) signal(STOP_SIGNALS[i], SIG_DFL);
    signal(SIGCHLD, SIG_DFL);
    signal(SIGPIPE, SIG_DFL);
    int null = open("/dev/null", O_RDONLY);
    if (null < 0 || dup2(null, STDIN_FILENO) < 0 || dup2(out, STDOUT_FILENO) < 0
        || dup2(err, STDERR_FILENO) < 0) _exit(EXIT_FILES);
    // Nothing but the three standard descriptors reaches the command: not the lease (its
    // lock must end with the supervisor), not the lifetime pipe, not a descriptor inherited
    // from whoever started the supervisor.
    close(null);
    close(out);
    close(err);
    close(lease);
    if (directory && chdir(directory) < 0) { perror("command directory alias"); _exit(EXIT_FILES); }
    char *error = NULL;
#pragma clang diagnostic push
#pragma clang diagnostic ignored "-Wdeprecated-declarations"
    if (sandbox_init("(version 1)(allow default)(deny network*)", 0, &error) != 0) {
        const char *reason = error ? error : "unknown error";
        fprintf(stderr, "Could not enforce offline execution: %s\n", reason);
        if (error) sandbox_free_error(error);
        _exit(EXIT_SANDBOX); // fail closed: never run a command that could reach the network
    }
#pragma clang diagnostic pop
    sigset_t none;
    sigemptyset(&none);
    sigprocmask(SIG_SETMASK, &none, NULL);
    execv(argv[0], argv);
    perror("execv");
    _exit(EXIT_NOT_STARTED);
}

int main(int argc, char **argv) {
    sigset_t all, none;
    sigfillset(&all);
    sigemptyset(&none);
    sigprocmask(SIG_SETMASK, &none, NULL); // a mask inherited from the launcher must not hide TERM
    const char *target = NULL;
    int executable = 4;
    if (argc > 4 && strcmp(argv[4], "--directory-alias") == 0) {
        if (argc < 7 || argv[5][0] != '/') executable = argc;
        else { target = argv[5]; executable = 6; }
    }
    // An absolute executable keeps the command independent of the working directory.
    if (executable >= argc || argv[executable][0] != '/') {
        fprintf(stderr, "Usage: kblast-supervisor lease stdout stderr "
                        "[--directory-alias directory] /executable [arguments]\n");
        return EXIT_USAGE;
    }
    // Standard input is the lifetime pipe; without it nothing could stop the command.
    if (fcntl(STDIN_FILENO, F_GETFD) < 0) return EXIT_USAGE;
    for (int fd = STDOUT_FILENO; fd <= STDERR_FILENO; fd++)
        if (fcntl(fd, F_GETFD) < 0 && open("/dev/null", O_WRONLY) != fd) return EXIT_FILES;
    if (close_inherited() < 0) { perror("inherited descriptors"); return EXIT_SYSTEM; }
    for (int i = 0; i < STOP_COUNT; i++) handle(STOP_SIGNALS[i], on_stop);
    handle(SIGCHLD, on_child);
    signal(SIGPIPE, SIG_IGN);
    // Never wait for the lease: a blocked supervisor could not be cancelled, and an exclusive
    // holder is recovery removing the workspace.
    int lease = open(argv[1], O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC);
    if (!regular_fd(lease) || flock(lease, LOCK_SH | LOCK_NB) < 0) {
        perror("workspace lease");
        return EXIT_FILES;
    }
    int flags = O_WRONLY | O_CREAT | O_TRUNC | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC;
    int out = open(argv[2], flags, 0600);
    int err = open(argv[3], flags, 0600);
    if (!regular_fd(out) || !regular_fd(err)) { perror("command output"); return EXIT_FILES; }
    if (target) {
        if (!mkdtemp(alias_dir)) { perror("command directory"); return EXIT_FILES; }
        snprintf(alias_link, sizeof(alias_link), "%s/data", alias_dir);
        alias_made = 1;
        atexit(remove_alias);
        if (symlink(target, alias_link) < 0) {
            perror("command directory alias");
            return EXIT_FILES;
        }
    }
    struct pollfd lifetime = { STDIN_FILENO, POLLIN, 0 };
    if (stopping || poll(&lifetime, 1, 0) > 0) return EXIT_CANCELLED;
    // One setter owns group creation. Concurrent setpgid calls in the child and
    // parent can fail on Darwin. Hold the child behind a pipe until the group exists.
    int ready[2];
    if (pipe(ready) < 0) { perror("launch pipe"); return EXIT_SYSTEM; }
    sigprocmask(SIG_SETMASK, &all, NULL);
    pid_t child = fork();
    if (child < 0) { perror("fork"); return EXIT_SYSTEM; }
    if (child == 0) {
        char go;
        close(ready[1]);
        if (read(ready[0], &go, 1) != 1) _exit(EXIT_SYSTEM);
        close(ready[0]);
        run_child(argv + executable, lease, out, err, target ? alias_dir : NULL);
    }
    close(ready[0]);
    int grouped = setpgid(child, child) == 0;
    if (!grouped) perror("process group");
    if (!grouped || write(ready[1], "G", 1) != 1) {
        close(ready[1]); // EOF makes the child exit before running the tool.
        while (waitpid(child, NULL, 0) < 0 && errno == EINTR) {}
        return EXIT_SYSTEM;
    }
    close(ready[1]);
    sigprocmask(SIG_SETMASK, &none, NULL);
    close(out);
    close(err);

    int exited = 0, cancelled = 0, failed = 0;
    while (!exited && !cancelled && !failed) {
        // WNOWAIT leaves the leader a zombie, which reserves the group id until the whole
        // group has been stopped; no later signal can reach a recycled id.
        siginfo_t info;
        memset(&info, 0, sizeof(info));
        if (waitid(P_PID, (id_t)child, &info, WEXITED | WNOHANG | WNOWAIT) == 0) {
            if (info.si_pid == child) { exited = 1; break; }
        } else if (errno != EINTR) { failed = 1; break; }
        if (stopping) { cancelled = 1; break; }
        // End of file, a byte, or an error on the pipe all mean "stop".
        if (poll(&lifetime, 1, 25) > 0 && lifetime.revents) cancelled = 1;
    }
    // A leader that exited by itself must not leave descendants running either.
    if (kill(-child, SIGTERM) == 0) {
        double grace = now() + GRACE_SECONDS;
        while (group_alive(child) && now() < grace) usleep(5000);
    }
    kill(-child, SIGKILL);
    while (group_alive(child)) usleep(2000);
    int status = 0;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) { failed = 1; break; }
    }
    remove_alias();
    close(lease);
    if (cancelled) return EXIT_CANCELLED;
    if (failed) return EXIT_SYSTEM;
    return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}
