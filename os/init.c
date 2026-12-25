/* Copyright (C) 2026 The Debloat Project */
/* SPDX-License-Identifier: GPL-3.0-only */
/* Debloat init: the first program the kernel starts.
 *
 * Mounts the system filesystems, runs /etc/rc once, keeps /etc/session on every
 * active console, reaps orphans, and shuts down cleanly. It answers to the
 * signals BusyBox's halt, poweroff and reboot send to process 1.
 */
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mount.h>
#include <sys/reboot.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define MAX_CONSOLES 4

struct console {
    char path[64];
    pid_t pid;
    time_t started;
};

static struct console consoles[MAX_CONSOLES];
static int console_count;

static time_t now(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec;
}

static void mount_fs(const char *type, const char *path, unsigned long flags, const char *options)
{
    mkdir(path, 0755);
    if (mount(type, path, type, flags, options) && errno != EBUSY)
        fprintf(stderr, "init: cannot mount %s: %s\n", path, strerror(errno));
}

static void use_tty(const char *path, int controlling)
{
    int fd = open(path, O_RDWR | (controlling ? 0 : O_NOCTTY));
    if (fd < 0)
        return;
    if (controlling)
        ioctl(fd, TIOCSCTTY, 1);
    dup2(fd, 0);
    dup2(fd, 1);
    dup2(fd, 2);
    if (fd > 2)
        close(fd);
}

/* Start a program in its own session; tty may be NULL to share init's console. */
static pid_t start(const char *program, const char *name, const char *tty)
{
    static char *const environment[] = {
        "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "HOME=/root", "USER=root",
        "SHELL=/bin/sh", "TERM=linux", NULL,
    };
    char *const arguments[] = { (char *)name, NULL };

    pid_t pid = fork();
    if (pid != 0)
        return pid;

    sigset_t none;
    sigemptyset(&none);
    sigprocmask(SIG_SETMASK, &none, NULL);
    setsid();
    if (tty)
        use_tty(tty, 1);
    if (chdir("/root"))
        chdir("/");
    execve(program, arguments, environment);
    fprintf(stderr, "init: cannot run %s: %s\n", program, strerror(errno));
    _exit(127);
}

/* The kernel lists its consoles in sysfs, for example "tty0 ttyS0". */
static void find_consoles(void)
{
    char line[256] = "";
    FILE *file = fopen("/sys/class/tty/console/active", "r");
    if (file) {
        if (!fgets(line, sizeof line, file))
            line[0] = '\0';
        fclose(file);
    }
    for (char *name = strtok(line, " \n"); name && console_count < MAX_CONSOLES;
         name = strtok(NULL, " \n")) {
        if (!strcmp(name, "tty0")) /* tty0 only means "the current screen" */
            name = "tty1";
        snprintf(consoles[console_count++].path, sizeof consoles[0].path, "/dev/%.50s", name);
    }
    if (!console_count)
        strcpy(consoles[console_count++].path, "/dev/console");
}

static void keep_sessions_running(void)
{
    for (int i = 0; i < console_count; i++) {
        struct console *c = &consoles[i];
        /* Wait 2 seconds between starts so a broken console cannot spin. */
        if (c->pid > 0 || (c->started && now() - c->started < 2))
            continue;
        c->started = now();
        c->pid = start("/etc/session", "session", c->path);
    }
}

static void reap(void)
{
    pid_t pid;
    while ((pid = waitpid(-1, NULL, WNOHANG)) > 0)
        for (int i = 0; i < console_count; i++)
            if (consoles[i].pid == pid)
                consoles[i].pid = 0;
}

/* Close the data disk so nothing is left half-written. */
static void release_data(void)
{
    static const char *const layers[] = { "/root", "/var", "/home", "/etc" };
    for (size_t i = 0; i < sizeof layers / sizeof *layers; i++)
        umount(layers[i]); /* fails harmlessly when there is no data disk */
    if (umount("/data") && errno == EBUSY)
        mount(NULL, "/data", NULL, MS_REMOUNT | MS_RDONLY, NULL);
}

static void shut_down(int how)
{
    printf("\nDebloat is shutting down.\n");
    fflush(stdout);
    kill(-1, SIGTERM);
    kill(-1, SIGHUP); /* interactive shells ignore SIGTERM */
    kill(-1, SIGCONT);
    for (int i = 0; i < 30 && waitpid(-1, NULL, WNOHANG) >= 0; i++)
        usleep(100000);
    kill(-1, SIGKILL);
    while (waitpid(-1, NULL, 0) > 0)
        ;
    sync();
    release_data();
    reboot(how);
    for (;;)
        pause();
}

int main(void)
{
    if (getpid() != 1) {
        fprintf(stderr, "init: must be process 1\n");
        return 1;
    }

    sigset_t signals;
    sigfillset(&signals);
    sigprocmask(SIG_SETMASK, &signals, NULL);
    umask(022);

    mount_fs("devtmpfs", "/dev", MS_NOSUID, "mode=0755");
    use_tty("/dev/console", 0);
    mount_fs("tmpfs", "/dev/shm", MS_NOSUID | MS_NODEV, "mode=1777"); /* memory shared by programs */
    mount_fs("proc", "/proc", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL);
    mount_fs("sysfs", "/sys", MS_NOSUID | MS_NODEV | MS_NOEXEC, NULL);
    mount_fs("tmpfs", "/run", MS_NOSUID | MS_NODEV, "mode=0755");
    mount_fs("tmpfs", "/tmp", MS_NOSUID | MS_NODEV, "mode=1777");
    mount_fs("devpts", "/dev/pts", MS_NOSUID | MS_NOEXEC, "mode=0620,gid=5,ptmxmode=0666");

    reboot(RB_DISABLE_CAD); /* Ctrl+Alt+Del becomes SIGINT to us */

    pid_t rc = start("/etc/rc", "rc", NULL);
    if (rc > 0)
        waitpid(rc, NULL, 0);

    find_consoles();
    for (;;) {
        keep_sessions_running();
        struct timespec second = { .tv_sec = 1 };
        switch (sigtimedwait(&signals, NULL, &second)) {
        case SIGUSR1: shut_down(RB_HALT_SYSTEM); break;
        case SIGUSR2: shut_down(RB_POWER_OFF); break;
        case SIGTERM:
        case SIGINT:  shut_down(RB_AUTOBOOT); break;
        }
        reap();
    }
}
