/* Minimal static PID-1 launcher for illumos/Solaris scratch roots.
 *
 * The self-written userland is a dynamically linked Rust binary (/bin/fileos-userland).
 * Its runtime (Rust std) sanitizes fds 0..2 by opening /dev/null at startup and aborts if
 * that fails. On a from-scratch ISO9660 root /dev is empty until our own init creates the
 * device nodes, so the kernel's first exec of /sbin/init must be a tiny static program that:
 *   1. opens the kernel console via the devfs node (no /dev needed),
 *   2. dup2's it to fds 0,1,2,
 *   3. execve("/bin/fileos-userland", {"fileos-userland", "initd", ...}).
 * Build: clang --target=x86_64-unknown-none -nostdlib -static -fno-stack-protector \
 *          -ffreestanding -fno-builtin -O2 -Wl,-e,_start -o illumos-launcher illumos-launcher.c
 */
static long sc(long n, long a1, long a2, long a3, long a4, long a5, long a6) {
    long r;
    register long r10 __asm__("r10") = a4;
    register long r8 __asm__("r8") = a5;
    register long r9 __asm__("r9") = a6;
    __asm__ volatile("syscall" : "=a"(r) : "a"(n), "D"(a1), "S"(a2), "d"(a3),
                     "r"(r10), "r"(r8), "r"(r9) : "rcx", "r11", "memory");
    return r;
}
void _start(void) {
    long fd = sc(5, (long)"/devices/pseudo/cn@0:console", 2, 0, 0, 0, 0);
    if (fd >= 0) { sc(33, fd, 0, 0, 0, 0, 0); sc(33, fd, 1, 0, 0, 0, 0); sc(33, fd, 2, 0, 0, 0, 0); }
    char *argv[3]; argv[0] = "fileos-userland"; argv[1] = "initd"; argv[2] = 0;
    char *envp[4]; envp[0] = "PATH=/sbin:/bin:/usr/bin"; envp[1] = "HOME=/";
    envp[2] = "EASYFSMOD_AGENT_CONNECT=10.0.2.2:47590"; envp[3] = 0;
    sc(59, (long)"/bin/fileos-userland", (long)argv, (long)envp, 0, 0, 0);
    sc(1, 1, 0, 0, 0, 0, 0);
    for (;;) {}
}
