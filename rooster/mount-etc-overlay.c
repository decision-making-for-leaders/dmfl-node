#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

static int join_path(char *dst, size_t cap, const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    int n = vsnprintf(dst, cap, fmt, ap);
    va_end(ap);
    if (n < 0 || (size_t)n >= cap) {
        fprintf(stderr, "mount-etc-overlay: path exceeds buffer size\n");
        errno = ENAMETOOLONG;
        return -1;
    }
    return 0;
}

static int is_mountpoint(const char *parent, const char *child) {
    struct stat st_p;
    struct stat st_c;
    if (stat(parent, &st_p) != 0 || stat(child, &st_c) != 0) {
        return 0;
    }
    return st_p.st_dev != st_c.st_dev;
}

static int mkdir_p(const char *path, mode_t mode) {
    char tmp[PATH_MAX];
    size_t len = strlen(path);
    if (len == 0 || len >= sizeof(tmp)) {
        errno = ENAMETOOLONG;
        return -1;
    }
    memcpy(tmp, path, len + 1);

    for (char *p = tmp + 1; *p != '\0'; p++) {
        if (*p == '/') {
            *p = '\0';
            if (mkdir(tmp, mode) != 0 && errno != EEXIST) {
                return -1;
            }
            *p = '/';
        }
    }
    if (mkdir(tmp, mode) != 0 && errno != EEXIST) {
        return -1;
    }
    return 0;
}

static int run_setfiles_in_chroot(const char *newroot, char *const argv[]) {
    pid_t pid = fork();
    if (pid < 0) {
        perror("mount-etc-overlay: fork");
        return -1;
    }
    if (pid == 0) {
        if (chroot(newroot) != 0) {
            perror("mount-etc-overlay: chroot");
            _exit(127);
        }
        if (chdir("/") != 0) {
            perror("mount-etc-overlay: chdir");
            _exit(127);
        }
        execv("/usr/sbin/setfiles", argv);
        perror("mount-etc-overlay: execv /usr/sbin/setfiles");
        _exit(127);
    }

    int status = 0;
    while (waitpid(pid, &status, 0) < 0) {
        if (errno != EINTR) {
            perror("mount-etc-overlay: waitpid");
            return -1;
        }
    }
    if (WIFEXITED(status) && WEXITSTATUS(status) == 0) {
        return 0;
    }
    return -1;
}

static int write_machine_id(const char *machine_id_path) {
    int rfd = open("/proc/sys/kernel/random/uuid", O_RDONLY);
    if (rfd < 0) {
        if (errno == ENOENT || errno == EACCES) {
            return 0;
        }
        perror("mount-etc-overlay: open /proc/sys/kernel/random/uuid");
        return -1;
    }

    char raw[128];
    ssize_t nread = read(rfd, raw, sizeof(raw) - 1);
    int saved_errno = errno;
    close(rfd);
    if (nread <= 0) {
        errno = saved_errno;
        perror("mount-etc-overlay: read uuid");
        return -1;
    }
    raw[nread] = '\0';

    char stripped[128];
    size_t j = 0;
    for (ssize_t i = 0; i < nread && j + 1 < sizeof(stripped); i++) {
        if (raw[i] != '-') {
            stripped[j++] = raw[i];
        }
    }
    stripped[j] = '\0';

    int wfd = open(machine_id_path, O_WRONLY | O_CREAT | O_TRUNC, 0444);
    if (wfd < 0) {
        perror("mount-etc-overlay: open machine-id");
        return -1;
    }

    size_t written = 0;
    while (written < j) {
        ssize_t n = write(wfd, stripped + written, j - written);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            perror("mount-etc-overlay: write machine-id");
            close(wfd);
            return -1;
        }
        written += (size_t)n;
    }

    if (fchmod(wfd, 0444) != 0) {
        perror("mount-etc-overlay: fchmod machine-id");
        close(wfd);
        return -1;
    }
    close(wfd);
    return 0;
}

static int ensure_empty_file(const char *path, mode_t mode) {
    if (access(path, F_OK) == 0) {
        return 0;
    }
    int fd = open(path, O_WRONLY | O_CREAT, mode);
    if (fd < 0) {
        perror("mount-etc-overlay: create file");
        return -1;
    }
    close(fd);
    return 0;
}

int main(int argc, char **argv) {
    const char *newroot = NULL;
    if (argc > 1 && argv[1][0] != '\0') {
        newroot = argv[1];
    } else {
        const char *env_rooster = getenv("ROOSTER_NEWROOT");
        const char *env_sysroot = getenv("SYSROOT");
        if (env_rooster && env_rooster[0] != '\0') {
            newroot = env_rooster;
        } else if (env_sysroot && env_sysroot[0] != '\0') {
            newroot = env_sysroot;
        } else {
            newroot = "/newroot";
        }
    }

    char var_dir[PATH_MAX];
    if (join_path(var_dir, sizeof(var_dir), "%s/var", newroot) != 0) {
        return 1;
    }

    int var_mounted = is_mountpoint(newroot, var_dir);
    char machine_id_var[PATH_MAX];
    char credstore_var[PATH_MAX];

    if (var_mounted) {
        char iota_dir[PATH_MAX];
        char site_gens_dir[PATH_MAX];
        char ssh_dir[PATH_MAX];
        char setfiles_path[PATH_MAX];
        char file_contexts_path[PATH_MAX];
        char labeled_marker[PATH_MAX];
        char roothome_ssh[PATH_MAX];

        if (join_path(iota_dir, sizeof(iota_dir), "%s/var/lib/iota", newroot) != 0 ||
            join_path(site_gens_dir, sizeof(site_gens_dir), "%s/var/lib/iota/site/gens", newroot) != 0 ||
            join_path(credstore_var, sizeof(credstore_var), "%s/var/lib/credstore.encrypted", newroot) != 0 ||
            join_path(ssh_dir, sizeof(ssh_dir), "%s/var/lib/ssh", newroot) != 0 ||
            join_path(machine_id_var, sizeof(machine_id_var), "%s/var/lib/iota/machine-id", newroot) != 0 ||
            join_path(setfiles_path, sizeof(setfiles_path), "%s/usr/sbin/setfiles", newroot) != 0 ||
            join_path(file_contexts_path, sizeof(file_contexts_path), "%s/etc/selinux/targeted/contexts/files/file_contexts", newroot) != 0 ||
            join_path(labeled_marker, sizeof(labeled_marker), "%s/var/.selinux-labeled", newroot) != 0 ||
            join_path(roothome_ssh, sizeof(roothome_ssh), "%s/var/roothome/.ssh", newroot) != 0) {
            return 1;
        }

        if (mkdir_p(iota_dir, 0755) != 0 ||
            mkdir_p(site_gens_dir, 0755) != 0 ||
            mkdir_p(credstore_var, 0700) != 0 ||
            mkdir_p(ssh_dir, 0700) != 0) {
            perror("mount-etc-overlay: mkdir_p /var/lib/*");
            return 1;
        }
        if (chmod(credstore_var, 0700) != 0 || chmod(ssh_dir, 0700) != 0) {
            perror("mount-etc-overlay: chmod");
            return 1;
        }

        struct stat st_mid;
        if (stat(machine_id_var, &st_mid) != 0 || st_mid.st_size == 0) {
            if (write_machine_id(machine_id_var) != 0) {
                return 1;
            }
        }

        struct stat st_fc;
        if (access(setfiles_path, X_OK) == 0 &&
            stat(file_contexts_path, &st_fc) == 0 &&
            S_ISREG(st_fc.st_mode)) {
            if (access(labeled_marker, F_OK) != 0) {
                int mfd = open(labeled_marker, O_WRONLY | O_CREAT | O_TRUNC, 0644);
                if (mfd < 0) {
                    perror("mount-etc-overlay: create .selinux-labeled");
                    return 1;
                }
                close(mfd);

                char *const argv_var[] = {
                    "setfiles", "-m", "-F",
                    "/etc/selinux/targeted/contexts/files/file_contexts",
                    "/var",
                    NULL
                };
                if (run_setfiles_in_chroot(newroot, argv_var) != 0) {
                    unlink(labeled_marker);
                    return 1;
                }
            } else {
                char *const argv_state[] = {
                    "setfiles", "-m", "-F",
                    "/etc/selinux/targeted/contexts/files/file_contexts",
                    "/var/lib/iota",
                    "/var/lib/credstore.encrypted",
                    "/var/lib/ssh",
                    NULL
                };
                (void)run_setfiles_in_chroot(newroot, argv_state);

                struct stat st_rssh;
                if (stat(roothome_ssh, &st_rssh) == 0 && S_ISDIR(st_rssh.st_mode)) {
                    char *const argv_rssh[] = {
                        "setfiles", "-m", "-F",
                        "/etc/selinux/targeted/contexts/files/file_contexts",
                        "/var/roothome/.ssh",
                        NULL
                    };
                    (void)run_setfiles_in_chroot(newroot, argv_rssh);
                }
            }
        }
    }

    if (mkdir_p("/run/.etc-overlay", 0755) != 0) {
        perror("mount-etc-overlay: mkdir /run/.etc-overlay");
        return 1;
    }
    if (mount("tmpfs", "/run/.etc-overlay", "tmpfs", 0, "mode=0755,size=64m") != 0) {
        perror("mount-etc-overlay: mount tmpfs /run/.etc-overlay");
        return 1;
    }
    if (mkdir_p("/run/.etc-overlay/upper", 0755) != 0 ||
        mkdir_p("/run/.etc-overlay/work", 0755) != 0) {
        perror("mount-etc-overlay: mkdir upper/work");
        return 1;
    }

    char etc_path[PATH_MAX];
    char overlay_opts[PATH_MAX + 128];
    if (join_path(etc_path, sizeof(etc_path), "%s/etc", newroot) != 0 ||
        join_path(overlay_opts, sizeof(overlay_opts),
                  "lowerdir=%s/etc,upperdir=/run/.etc-overlay/upper,workdir=/run/.etc-overlay/work",
                  newroot) != 0) {
        return 1;
    }
    if (mount("overlay", etc_path, "overlay", 0, overlay_opts) != 0) {
        perror("mount-etc-overlay: mount overlay /etc");
        return 1;
    }

    if (var_mounted) {
        char credstore_etc[PATH_MAX];
        if (join_path(credstore_etc, sizeof(credstore_etc), "%s/etc/credstore.encrypted", newroot) != 0) {
            return 1;
        }
        if (mkdir_p(credstore_etc, 0700) != 0) {
            perror("mount-etc-overlay: mkdir /etc/credstore.encrypted");
            return 1;
        }
        if (mount(credstore_var, credstore_etc, NULL, MS_BIND, NULL) != 0) {
            perror("mount-etc-overlay: bind mount credstore.encrypted");
            return 1;
        }

        struct stat st_mid;
        if (stat(machine_id_var, &st_mid) == 0 && st_mid.st_size > 0) {
            char machine_id_etc[PATH_MAX];
            if (join_path(machine_id_etc, sizeof(machine_id_etc), "%s/etc/machine-id", newroot) != 0) {
                return 1;
            }
            if (ensure_empty_file(machine_id_etc, 0444) != 0) {
                return 1;
            }
            if (mount(machine_id_var, machine_id_etc, NULL, MS_BIND, NULL) != 0) {
                perror("mount-etc-overlay: bind mount machine-id");
                return 1;
            }
        }
    }

    return 0;
}
