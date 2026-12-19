"""easyfsmod.builder.fileos_trim — post-slim trimming for the 7 FileOS appliance disks.

`slim.py` removes documentation/locales/headers.  These lists go further: they remove the
compiler toolchains (clang/LLVM/gcc cpp/ld/make), static archives (*.a), unneeded boot firmware
blobs, unused static rescue shells, editors, nss/kerberos/ldap/dns/ntp/mail/radius/rump daemons,
and the libraries that only those removed programs linked.

Every list below was derived by an ELF NEEDED-closure analysis of the freshly built tree (the
protected core set: sh, tar, cp, mount, fsck, newfs, zpool/zfs, ifconfig, dhcpcd/dhcpleased,
easy-hypervisor-agent, libc/libssl ... must keep a complete dependency closure) and is verified
by the full e2e matrix (boot + agent + chroot + mkfs/mount + hotplug) on qemu64,
Skylake-Client-v4 and EPYC-Rome-v3.
"""
from __future__ import annotations

import fnmatch
import os
import pathlib
import shutil

TRIM = {
    "linux": [
        # Alpine setup helpers / live-backup tools / installer bits
        "usr/sbin/setup-*", "sbin/lbu", "sbin/lbu_*", "usr/bin/uniso", "usr/sbin/update-kernel",
        "usr/sbin/update-conf", "usr/sbin/copy-modloop", "usr/sbin/erasei386",
        "etc/init.d/bootmisc", "etc/periodic",
    ],
    "freebsd": [
        # compiler / LLVM / static archives / debug symbols
        "usr/lib/clang", "usr/lib/*.a", "lib/*.a", "usr/lib32", "usr/include",
        "usr/lib/libprivatellvm.so*", "usr/lib/libprivateclang.so*", "usr/lib/libprivatelldb.so*",
        "usr/bin/clang*", "usr/bin/llvm-*", "usr/bin/ld.lld", "usr/bin/lldb*", "usr/bin/cc",
        "usr/bin/c++", "usr/bin/cpp", "usr/bin/c++filt", "usr/bin/gcov", "usr/bin/make",
        "usr/bin/makewhatis", "usr/bin/objdump", "usr/bin/objcopy", "usr/bin/readelf",
        "usr/bin/readobj", "usr/bin/ar", "usr/bin/ranlib", "usr/bin/as", "usr/bin/ld",
        "usr/bin/ldd32", "usr/bin/size", "usr/bin/strip", "usr/bin/strings", "usr/bin/asa",
        "usr/bin/nm", "usr/bin/addr2line", "usr/bin/elfcopy", "usr/bin/mkuzip",
        # static rescue shell (20 MiB) and boot firmware blobs (14 MiB) not used in a VM
        "rescue", "boot/firmware",
        # docs / translations / terminfo / zoneinfo / test data
        "usr/share/man", "usr/share/dict", "usr/share/misc/magic.mgc", "usr/share/misc/magic",
        "usr/share/misc/pci_vendors", "usr/share/misc/termcap.db", "usr/share/terminfo",
        "usr/share/openssl", "usr/share/certs", "usr/share/sendmail", "usr/share/nls",
        "usr/share/locale", "usr/share/ctf", "usr/share/gdb", "usr/share/bsdconfig",
        "usr/share/bsdinstall", "usr/share/install", "usr/share/kyua", "usr/share/tests",
        "usr/share/examples", "usr/share/doc", "usr/share/i18n", "usr/share/vt",
        "usr/share/syscons", "usr/share/zfs",
        # services that are never started by the appliance (mail, dns, ntp, wifi, audit, pmc,
        # bhyve, ppp, tcpdump, ssh, pkg, unbound)
        "usr/sbin/pkg", "usr/sbin/cxgbetool", "usr/sbin/iasl", "usr/sbin/wpa_supplicant",
        "usr/sbin/wpa_cli", "usr/sbin/hostapd", "usr/sbin/ntpd", "usr/sbin/ntpdate",
        "usr/sbin/ntpq", "usr/sbin/ntpdc", "usr/sbin/sntp", "usr/sbin/ntp-keygen",
        "usr/sbin/bhyve", "usr/sbin/ppp", "usr/sbin/pppctl", "usr/sbin/tcpdump",
        "usr/sbin/pmc", "usr/sbin/pmcstat", "usr/sbin/pmccontrol", "usr/sbin/audit",
        "usr/sbin/auditd", "usr/sbin/auditreduce", "usr/sbin/praudit", "usr/sbin/setaudit",
        "usr/sbin/virtual_oss", "usr/sbin/local-unbound*", "usr/sbin/unbound*", "usr/sbin/nsd*",
        "usr/sbin/sshd", "usr/sbin/pflogd", "usr/sbin/mailwrapper", "usr/sbin/sendmail",
        "usr/bin/slogin", "usr/bin/ssh", "usr/bin/ssh-*", "usr/bin/scp", "usr/bin/sftp",
        "usr/bin/openssl", "usr/bin/mandoc", "usr/bin/whatis", "usr/bin/apropos", "usr/bin/man",
        "usr/bin/ca-*", "usr/bin/vi", "usr/bin/ex", "usr/bin/view", "usr/bin/nvi", "usr/bin/nview",
        "usr/bin/nex", "usr/bin/ed", "usr/bin/kyua", "usr/bin/more", "usr/bin/less",
        "usr/bin/zstd", "usr/bin/zstdcat", "usr/bin/zstdmt", "usr/bin/zstdgrep", "usr/bin/zstdless",
        "usr/bin/unzstd", "usr/bin/gzcat",
        "usr/libexec/sshd*", "usr/libexec/sftp-server", "usr/libexec/ssh-*",
        "usr/libexec/bsdinstall", "usr/libexec/bsdconfig", "usr/libexec/kyua*", "usr/libexec/atf-*",
        "usr/lib/libpmc.so.5", "usr/lib/libprivategtest*", "usr/lib/libprivategmock*",
        "usr/lib/libcuse*", "usr/lib/libprivatesamplerate*", "usr/lib/libprivateunbound*",
        "usr/lib/libprivateclang*", "usr/lib/libprivatelldb*", "usr/lib/libprivatecrypto*",
        "usr/lib/libpkcs11*", "usr/lib/libfido2*", "usr/lib/libder*", "usr/lib/libcbor*",
        "usr/lib/libntp*", "usr/lib/libevent*", "usr/lib/libauditd*", "usr/lib/libbsdxml*",
        "lib/geom", "lib/nvmecontrol",
    ],
    "netbsd": [
        # compiler toolchain: cpp/gcpp/ld/make and libstdc++/sanitizers (nothing links them)
        "usr/bin/cpp", "usr/bin/gcpp", "usr/bin/ld", "usr/bin/make", "usr/bin/gdbserver",
        "usr/bin/gdb", "usr/lib/libstdc++*", "usr/lib/libasan*", "usr/lib/libtsan*",
        "usr/lib/libubsan*", "usr/lib/liblsan*",
        # static/large binaries
        "usr/bin/openssl", "usr/bin/iasl", "usr/bin/tmux", "usr/bin/sqlite3",
        # DNS / DHCP / NTP / postfix / bind / kerberos / LDAP / audit / iSCSI / rump
        "usr/bin/host", "usr/bin/dig", "usr/bin/nslookup", "usr/bin/nsupdate", "usr/bin/delv",
        "usr/bin/mdig", "usr/bin/arpaname", "usr/bin/unbound-host", "usr/bin/atf-*",
        "usr/bin/rump_*", "usr/sbin/rump_*", "bin/rump.*", "sbin/rump.*",
        "usr/bin/kinit", "usr/bin/kdestroy", "usr/bin/klist", "usr/bin/kpasswd",
        "usr/bin/kgetcred", "usr/bin/kcc", "usr/bin/kvno", "usr/bin/kswitch", "usr/bin/kadmin",
        "usr/bin/ktutil", "usr/bin/passwd", "usr/bin/yppasswd", "usr/bin/gsstool",
        "usr/bin/ldap*", "usr/bin/verify_krb5_conf", "usr/bin/string2key", "usr/bin/hxtool",
        "usr/bin/netpgp*", "usr/bin/fido2*", "usr/bin/dns-sd",
        "usr/sbin/dhcpd", "usr/sbin/dhcrelay", "usr/sbin/omshell", "usr/sbin/named*",
        "usr/sbin/dnssec-*", "usr/sbin/rndc*", "usr/sbin/tsig-keygen", "usr/sbin/ddns-confgen",
        "usr/sbin/unbound*", "usr/sbin/ntpd", "usr/sbin/ntpq", "usr/sbin/ntpdate", "usr/sbin/ntpdc",
        "usr/sbin/ntptime", "usr/sbin/ntp-keygen", "usr/sbin/sntp", "usr/sbin/plainrsa-gen",
        "usr/sbin/mdnsd", "usr/sbin/racoon", "usr/sbin/racoonctl", "usr/sbin/ipftest",
        "usr/sbin/postfix", "usr/sbin/post*", "usr/sbin/sendmail", "usr/sbin/mail*",
        "usr/sbin/makemandb", "usr/sbin/sysinst", "usr/sbin/postinstall",
        "usr/sbin/pkg_add", "usr/sbin/pkg_admin", "usr/sbin/pkg_create", "usr/sbin/pkg_delete",
        "usr/sbin/pkg_info", "usr/sbin/sshd", "usr/sbin/dtrace", "usr/sbin/lvm",
        "usr/sbin/mdsetimage", "usr/sbin/dbsym", "usr/sbin/npftest", "usr/sbin/wpa_*",
        "usr/sbin/hostapd", "usr/sbin/tcpdump", "usr/sbin/amd", "usr/sbin/iprop-log",
        "usr/sbin/kdc", "usr/sbin/kadmin", "usr/sbin/kcm", "usr/sbin/kstash",
        "usr/sbin/kimpersonate", "usr/sbin/hprop", "usr/sbin/ktutil", "usr/sbin/kdigest",
        "usr/sbin/nsec3hash", "usr/sbin/ldap*", "usr/sbin/wg-keygen",
        "usr/sbin/iscsi-initiator", "usr/sbin/iscsi-target", "usr/sbin/traceroute",
        "usr/sbin/traceroute6", "usr/sbin/mountd", "usr/sbin/inetd",
        # ssh / ftp / telnet / editors / debugging tools
        "usr/bin/ssh", "usr/bin/ssh-*", "usr/bin/slogin", "usr/bin/scp", "usr/bin/sftp",
        "usr/bin/ftp", "usr/bin/telnet", "usr/bin/tftp", "usr/bin/vi", "usr/bin/ex",
        "usr/bin/view", "usr/bin/kdump", "usr/bin/ktruss", "usr/bin/ioctlprint",
        "usr/libexec/postfix", "usr/libexec/makewhatis", "usr/libexec/atf-check",
        "usr/libexec/sftp-server", "usr/libexec/sshd-auth", "usr/libexec/sshd-session",
        "usr/libexec/ssh-keysign", "usr/libexec/ssh-pkcs11-helper", "usr/libexec/ssh-sk-helper",
        "usr/libexec/bozohttpd", "usr/libexec/httpd", "usr/libexec/telnetd",
        "usr/libexec/kadmind", "usr/libexec/kpasswdd", "usr/libexec/hpropd",
        "usr/libexec/ipropd-*", "usr/libexec/digest-service", "usr/libexec/kcm",
        "usr/libexec/ktutil", "usr/libexec/ldapd", "usr/libexec/lockspool",
        # docs / terminfo / headers / web root
        "libdata/firmware", "usr/share/man", "usr/share/misc/magic.mgc", "usr/share/misc/magic",
        "usr/share/dict", "usr/share/terminfo", "usr/share/misc/terminfo*", "usr/share/locale",
        "usr/share/nls", "usr/share/texinfo", "usr/include", "var/www",
        # libraries that only the removed programs linked
        "usr/lib/librump*", "usr/lib/libbfd*", "usr/lib/libdtrace*", "usr/lib/libsqlite3*",
        "usr/lib/libdns*", "usr/lib/libisc*", "usr/lib/libasn1*", "usr/lib/libkrb5*",
        "usr/lib/libldap*", "usr/lib/libunbound*", "usr/lib/libgssapi*", "usr/lib/libheim*",
        "usr/lib/libhx509*", "usr/lib/libwind*", "usr/lib/libcom_err*", "usr/lib/libroken*",
        "usr/lib/libipsec*", "usr/lib/libiscsi*", "usr/lib/libatf*", "usr/lib/libkafs*",
        "usr/lib/libkdc*", "usr/lib/libhdb*", "usr/lib/libnetpgp*", "usr/lib/libproc*",
        "usr/lib/libp2k*", "usr/lib/libukfs*", "usr/lib/libbozohttpd*", "usr/lib/libevent_openssl*",
        "usr/lib/libfetch*", "usr/lib/libsaslc*", "usr/lib/libns*", "usr/lib/named",
        "usr/lib/security/pam_ssh*", "usr/lib/security/pam_u2f*", "usr/lib/security/pam_afslog*",
        "usr/lib/security/pam_krb5*", "usr/lib/security/pam_ksu*", "usr/lib/private",
        "usr/lib/nss_multicast_dns.so*", "usr/lib/nss_mdnsd.so*", "usr/lib/libkadm5*",
        "usr/lib/libsl.so*",
    ],
    "openbsd": [
        # compiler toolchain: clang cpp/ar (127 MiB) + libLLVM (112 MiB) + libc++/abi + perl
        "usr/bin/cpp", "usr/bin/ar", "usr/bin/nm", "usr/bin/size", "usr/bin/make",
        "usr/bin/makeinfo", "usr/bin/perl", "usr/lib/libLLVM*", "usr/lib/libc++.so*",
        "usr/lib/libc++abi.so.13*", "usr/lib/libperl*",
        # editors / browsers / docs
        "usr/bin/tmux", "usr/bin/vi", "usr/bin/ex", "usr/bin/view", "usr/bin/mg", "usr/bin/ed",
        "usr/bin/less", "usr/bin/more", "usr/bin/info", "usr/bin/mandoc", "usr/bin/whatis",
        "usr/bin/apropos", "usr/bin/help", "usr/bin/man", "usr/bin/makewhatis",
        "usr/sbin/makewhatis", "usr/libexec/makewhatis",
        # ssh / mail / dns / ntp / radius / routing / ldap / snmp / pkg / network daemons
        "usr/bin/ssh", "usr/bin/ssh-*", "usr/bin/scp", "usr/bin/sftp", "usr/bin/slogin",
        "usr/sbin/sshd", "usr/libexec/sshd-*", "usr/libexec/sftp-server", "usr/libexec/ssh-keysign",
        "usr/libexec/ssh-pkcs11-helper", "usr/libexec/ssh-sk-helper",
        "usr/sbin/sendmail", "usr/sbin/smtpd", "usr/libexec/smtpd-*", "usr/sbin/smtpctl",
        "usr/bin/openssl", "usr/bin/dig", "usr/bin/host", "usr/bin/nslookup", "usr/bin/snmp*",
        "usr/bin/openrsync", "usr/bin/cvs", "usr/bin/opencvs", "usr/bin/keynote",
        "usr/bin/x99token", "usr/bin/tcpbench", "usr/bin/bc", "usr/bin/dc", "usr/bin/ctfconv",
        "usr/bin/bgplgsh", "usr/bin/telnet", "usr/bin/ftp", "usr/bin/nc", "usr/bin/ldap*",
        "usr/bin/yp*", "usr/bin/systat", "usr/bin/top", "usr/bin/watch", "usr/bin/talk",
        "usr/sbin/nsd*", "usr/sbin/unbound*", "usr/sbin/pkg_*", "usr/sbin/ntpd",
        "usr/sbin/ntpctl", "usr/sbin/rpki-client", "usr/sbin/ocspcheck", "usr/sbin/radiusd",
        "usr/sbin/radiusctl", "usr/sbin/spamd*", "usr/sbin/relayd", "usr/sbin/dhcpd",
        "usr/sbin/dhcrelay", "usr/sbin/dhcp6*", "usr/sbin/unwind", "usr/sbin/ospfd",
        "usr/sbin/bgpd", "usr/sbin/ripd", "usr/sbin/eigrpd", "usr/sbin/dvmrpd",
        "usr/sbin/ldp*", "usr/sbin/ospf*", "usr/sbin/sasyncd", "usr/sbin/ikectl",
        "usr/sbin/snmpd", "usr/sbin/vmd", "usr/sbin/ldpd", "usr/sbin/npppd", "usr/sbin/pppd",
        "usr/sbin/rarpd", "usr/sbin/rbootd", "usr/sbin/mopd", "usr/sbin/tftpd",
        "usr/sbin/tftp-proxy", "usr/sbin/portmap", "usr/sbin/rpc.*", "usr/sbin/inetd",
        "usr/sbin/cron", "usr/sbin/atd", "usr/sbin/acme-client", "usr/sbin/bpflogd",
        "usr/sbin/ypp*", "usr/sbin/yp*", "usr/sbin/token*",
        "usr/sbin/crypto*", "usr/sbin/activ*", "usr/sbin/snk*", "usr/sbin/tcpdump",
        "sbin/isakmpd", "sbin/iked", "sbin/ldapd", "sbin/pflogd",
        "usr/libexec/snmpd", "usr/libexec/spamd*", "usr/libexec/spamlogd", "usr/libexec/ldapd",
        "usr/libexec/lockspool", "usr/libexec/radiusd",
        "usr/libexec/tradcpp",
        # terminal helpers and compression/archive extras
        "usr/bin/tic", "usr/bin/infocmp", "usr/bin/infotocap", "usr/bin/infokey",
        "usr/bin/captoinfo", "usr/bin/tput", "usr/bin/tset", "usr/bin/clear", "usr/bin/reset",
        "usr/bin/ul", "usr/bin/cdio", "usr/bin/noice", "usr/bin/unzip", "usr/bin/compress",
        "usr/bin/uncompress", "usr/bin/zfgrep",
        "usr/bin/egrep", "usr/bin/fgrep",
        # docs / terminfo / mdec boot images not used under OVMF (BOOTX64.EFI is kept)
        "usr/share/man", "usr/share/texinfo", "usr/share/misc/termcap", "usr/share/misc/magic",
        "usr/share/misc/magic.mgc", "usr/share/dict", "usr/share/locale", "usr/share/nls",
        "usr/mdec/vmboot", "usr/mdec/pxeboot", "usr/mdec/cdboot", "usr/mdec/cdbr",
        "usr/mdec/fdboot", "usr/mdec/biosboot", "usr/mdec/boot", "usr/mdec/mbr",
        "usr/mdec/BOOTIA32.EFI",
        # libraries only linked by the removed programs above
        "usr/lib/libcurses*", "usr/lib/libtermcap*", "usr/lib/libtermlib*",
        "usr/lib/libform*", "usr/lib/libpanel*", "usr/lib/libmenu*", "usr/lib/libedit*",
        "usr/lib/libreadline*", "usr/lib/libfido2*", "usr/lib/libcbor*", "usr/lib/libzstd*",
        "usr/lib/libexpat*", "usr/lib/libagentx*", "usr/lib/libldap*", "usr/lib/libpcap*",
    ],
}


def _match(rel: str, pat: str) -> bool:
    pat = pat.strip("/")
    if not pat:
        return False
    if "/" not in pat and "*" in pat:
        # bare filename pattern: match the basename at any depth
        return fnmatch.fnmatch(rel.rsplit("/", 1)[-1], pat)
    if "*" in pat:
        return fnmatch.fnmatch(rel, pat)
    return rel == pat or rel.startswith(pat + "/")


def trim_tree(root: pathlib.Path, osname: str, *, dry_run: bool = False) -> tuple[int, list[str]]:
    """Remove TRIM[osname] paths from `root`. Returns (bytes_freed, removed_rels)."""
    root = pathlib.Path(root)
    pats = TRIM.get(osname, [])
    if not pats:
        return 0, []
    # collect removals first (children before parents, no symlink traversal)
    hits: list[pathlib.Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = pathlib.Path(dirpath)
        rel_dir = dp.relative_to(root).as_posix()
        if rel_dir == ".":
            rel_dir = ""
        # prune dirs that match entirely
        keep = []
        for dn in dirnames:
            rel = (rel_dir + "/" + dn) if rel_dir else dn
            if any(_match(rel, p) for p in pats):
                hits.append(dp / dn)
            else:
                keep.append(dn)
        dirnames[:] = keep
        for fn in filenames:
            rel = (rel_dir + "/" + fn) if rel_dir else fn
            if any(_match(rel, p) for p in pats):
                hits.append(dp / fn)
    freed = 0
    removed: list[str] = []
    for p in hits:
        if not (p.exists() or p.is_symlink()):
            continue
        try:
            if p.is_symlink() or not p.is_dir():
                freed += p.lstat().st_size
            else:
                for sub in p.rglob("*"):
                    if sub.is_file() and not sub.is_symlink():
                        freed += sub.stat().st_size
            if not dry_run:
                if p.is_symlink() or not p.is_dir():
                    p.unlink(missing_ok=True)
                else:
                    shutil.rmtree(p, ignore_errors=True)
            removed.append(p.relative_to(root).as_posix())
        except OSError:
            pass
    return freed, removed


# =====================================================================================
# Closure-based trim for the offline-assembled distros (linux / netbsd / freebsd / openbsd)
# =====================================================================================
# Same idea as the in-guest Go trimmer used for Solaris/illumos: define the CORE userland we
# actually use (shell, file/fs tools, network bring-up, agent) plus the libraries loadable via
# dlopen, then delete every ELF binary and every shared library that is NOT reachable from that
# set.  Data trees that are never read at runtime (docs/locales/terminfo/dict/firmware/headers)
# and static archives (*.a, *.o) are dropped outright first.
#
# The core set below is exactly what the e2e matrix exercises: boot -> agent (reverse channel,
# needs DHCP) -> chroot -> mkfs/mount/model -> hotplug.  Anything not needed for one of those
# steps goes.

# /bin + /sbin (and the BSD /lib + /libexec) are the core userland that rc scripts call by name
# from the shell - the ELF closure cannot see those call sites, so the whole trees are kept.
_CLOSURE_KEEP_TREES = {
    "linux": ["etc/", "boot/", "usr/local/", "lib/modules/", "lib/firmware/", "proc/", "sys/", "dev/", "run/", "var/empty/", "var/log/", "tmp/", "bin/", "sbin/", "lib/"],
    "netbsd": ["etc/", "usr/local/", "usr/share/", "var/", "home/", "root/", "tmp/", "mnt/", "altroot/", "bin/", "sbin/", "lib/", "libexec/", "usr/lib/security/", "usr/lib/private/"],
    "freebsd": ["etc/", "usr/local/", "usr/share/", "var/", "home/", "root/", "tmp/", "mnt/", "media/", "bin/", "sbin/", "lib/", "libexec/", "usr/lib/security/", "usr/lib/private/"],
    "openbsd": ["etc/", "usr/local/", "usr/share/", "var/", "home/", "root/", "tmp/", "mnt/", "altroot/", "bin/", "sbin/", "lib/", "libexec/"],
}

_CLOSURE_KEEP_BINS = {
    "linux": [
        "bin/busybox", "sbin/*", "bin/*", "usr/sbin/*", "usr/bin/*",        # alpine minirootfs: busybox + fs tools only
        "usr/bin/mkfs*", "usr/sbin/mkfs*",
    ],
    "netbsd": [
        # shell / coreutils
        "bin/sh", "bin/ksh", "bin/csh", "bin/ls", "bin/cat", "bin/cp", "bin/mv", "bin/rm", "bin/ln",
        "bin/mkdir", "bin/rmdir", "bin/chmod", "bin/chown", "bin/chgrp", "bin/dd", "bin/df", "bin/du",
        "bin/echo", "bin/printf", "bin/test", "bin/true", "bin/false", "bin/expr", "bin/date", "bin/sleep",
        "bin/sync", "bin/shostname", "bin/hostname", "bin/pwd", "bin/ps", "bin/kill", "bin/ksh",
        "bin/cat", "bin/cpio", "bin/pax", "bin/tar", "bin/gzip", "bin/gunzip", "bin/zcat", "bin/unzip",
        "bin/ed", "bin/rmdir", "bin/rm", "bin/mkdir", "bin/mv", "bin/ln", "bin/ls",
        "usr/bin/sed", "usr/bin/awk", "usr/bin/grep", "usr/bin/egrep", "usr/bin/fgrep", "usr/bin/find",
        "usr/bin/sort", "usr/bin/uniq", "usr/bin/cut", "usr/bin/tr", "usr/bin/head", "usr/bin/tail",
        "usr/bin/wc", "usr/bin/xargs", "usr/bin/tee", "usr/bin/basename", "usr/bin/dirname",
        "usr/bin/readlink", "usr/bin/realpath", "usr/bin/stat", "usr/bin/touch", "usr/bin/mktemp",
        "usr/bin/uname", "usr/bin/id", "usr/bin/whoami", "usr/bin/env", "usr/bin/install", "usr/bin/diff",
        "usr/bin/cmp", "usr/bin/od", "usr/bin/hexdump", "usr/bin/md5", "usr/bin/sha256", "usr/bin/cksum",
        "usr/bin/printf", "usr/bin/seq", "usr/bin/yes", "usr/bin/which", "usr/bin/file", "usr/bin/ldd",
        "usr/bin/more", "usr/bin/less", "usr/bin/vi", "usr/bin/ex", "usr/bin/view", "usr/bin/strings",
        "usr/bin/su", "usr/bin/login", "usr/bin/passwd", "usr/bin/pgrep", "usr/bin/pkill", "usr/bin/fmt",
        "usr/bin/getty", "usr/bin/setfont", "usr/bin/wsconscfg", "usr/bin/sh", "usr/bin/awk", "usr/bin/tr",
        # fs tools + network
        "sbin/init", "sbin/mount", "sbin/umount", "sbin/mount_*", "sbin/newfs*", "sbin/fsck*", "sbin/fdisk",
        "sbin/disklabel", "sbin/dkctl", "sbin/vndconfig", "sbin/ldconfig", "sbin/sysctl", "sbin/reboot",
        "sbin/halt", "sbin/shutdown", "sbin/mknod", "sbin/ifconfig", "sbin/route", "sbin/ping", "sbin/ping6",
        "sbin/dhcpcd", "sbin/rtsold", "sbin/zfs", "sbin/zpool", "sbin/modload", "sbin/modunload",
        "sbin/wsconsctl", "sbin/fsck", "sbin/scan_ffs", "sbin/zpool", "sbin/savecore",
        "usr/sbin/syslogd", "usr/sbin/cron", "usr/sbin/sshd", "usr/sbin/inetd", "usr/sbin/mtree",
        "usr/sbin/pwd_mkdb", "usr/sbin/installboot", "usr/sbin/wsconscfg", "usr/sbin/wsfontload",
        "usr/sbin/powerd", "usr/sbin/useradd", "usr/sbin/userdel", "usr/sbin/usermod", "usr/sbin/groupadd",
        "usr/sbin/groupdel", "usr/sbin/groupmod", "usr/sbin/vipw", "usr/sbin/mountd", "usr/sbin/nfsd",
        "usr/sbin/rcctl", "usr/sbin/service", "usr/sbin/daemon", "usr/sbin/nologin",
        "bin/stty", "sbin/rcorder", "sbin/rc.subr", "sbin/rc.d", "usr/bin/fmt", "usr/sbin/arp", "usr/bin/logger",
        "sbin/route", "sbin/sysctl", "sbin/devd", "usr/sbin/syslogd", "usr/sbin/wsconsctl",
        "usr/lib/pam_*.so*", "usr/libexec/ld.elf_so", "usr/libexec/getty", "usr/libexec/sshd-auth", "usr/libexec/sshd-session", "usr/libexec/sftp-server",
    ],
    "freebsd": [
        "bin/sh", "bin/csh", "bin/tcsh", "bin/ls", "bin/cat", "bin/cp", "bin/mv", "bin/rm", "bin/ln",
        "bin/mkdir", "bin/rmdir", "bin/chmod", "bin/chown", "bin/chgrp", "bin/dd", "bin/df", "bin/du",
        "bin/echo", "bin/printf", "bin/test", "bin/true", "bin/false", "bin/expr", "bin/date", "bin/sleep",
        "bin/sync", "bin/hostname", "bin/pwd", "bin/ps", "bin/kill", "bin/cpio", "bin/tar", "bin/gzip",
        "bin/gunzip", "bin/zcat", "bin/zstd", "bin/ed", "bin/vi", "bin/ex", "bin/view", "bin/pax", "bin/unlink",
        "bin/realpath", "bin/rmdir", "bin/echo", "bin/sh",
        "usr/bin/sed", "usr/bin/awk", "usr/bin/grep", "usr/bin/egrep", "usr/bin/fgrep", "usr/bin/find",
        "usr/bin/sort", "usr/bin/uniq", "usr/bin/cut", "usr/bin/tr", "usr/bin/head", "usr/bin/tail",
        "usr/bin/wc", "usr/bin/xargs", "usr/bin/tee", "usr/bin/basename", "usr/bin/dirname",
        "usr/bin/readlink", "usr/bin/realpath", "usr/bin/stat", "usr/bin/touch", "usr/bin/mktemp",
        "usr/bin/uname", "usr/bin/id", "usr/bin/whoami", "usr/bin/env", "usr/bin/install", "usr/bin/diff",
        "usr/bin/cmp", "usr/bin/od", "usr/bin/hexdump", "usr/bin/md5sum", "usr/bin/sha256", "usr/bin/cksum",
        "usr/bin/printf", "usr/bin/seq", "usr/bin/yes", "usr/bin/which", "usr/bin/file", "usr/bin/ldd",
        "usr/bin/more", "usr/bin/less", "usr/bin/strings", "usr/bin/su", "usr/bin/login", "usr/bin/passwd",
        "usr/bin/pgrep", "usr/bin/pkill", "usr/bin/bsdtar", "usr/bin/bsdcpio", "usr/bin/bsdunzip",
        "usr/bin/zstdcat", "usr/bin/unzstd", "usr/bin/zless", "usr/bin/zgrep", "usr/bin/base64",
        "usr/bin/tee", "usr/bin/nohup", "usr/bin/env", "usr/bin/printenv", "usr/bin/tty", "usr/bin/clear",
        "sbin/init", "sbin/mount", "sbin/umount", "sbin/mount_*", "sbin/newfs*", "sbin/fsck*", "sbin/fdisk",
        "sbin/ldconfig", "sbin/sysctl", "sbin/reboot", "sbin/halt", "sbin/shutdown", "sbin/mknod",
        "sbin/ifconfig", "sbin/route", "sbin/ping", "sbin/ping6", "sbin/dhclient", "sbin/mdconfig",
        "sbin/zfs", "sbin/zpool", "sbin/camcontrol", "sbin/geom", "sbin/savecore", "sbin/tunefs",
        "sbin/bectl", "sbin/growfs", "sbin/fsck_ufs", "sbin/ldconfig", "sbin/kldload", "sbin/kldunload",
        "usr/sbin/syslogd", "usr/sbin/cron", "usr/sbin/sshd", "usr/sbin/inetd", "usr/sbin/mtree",
        "usr/sbin/pwd_mkdb", "usr/sbin/installboot", "usr/sbin/powerd", "usr/sbin/watchdogd", "usr/sbin/zfsd",
        "usr/sbin/rcctl", "usr/sbin/service", "usr/sbin/daemon", "usr/sbin/nologin", "usr/sbin/sysrc",
        "usr/sbin/useradd", "usr/sbin/userdel", "usr/sbin/usermod", "usr/sbin/pw", "usr/sbin/adduser",
        "usr/sbin/rmuser", "usr/sbin/vipw", "usr/sbin/mountd", "usr/sbin/nfsd", "usr/sbin/rpcbind",
        "usr/sbin/cap_mkdb", "usr/sbin/periodic", "usr/sbin/sysctl",
        "bin/stty", "sbin/rcorder", "usr/bin/fmt", "usr/sbin/arp", "usr/bin/logger", "sbin/route",
        "usr/sbin/ip6addrctl", "usr/sbin/newsyslog", "usr/sbin/sysctl", "usr/sbin/devd", "sbin/devd",
        "usr/lib/pam_*.so*", "usr/libexec/ld-elf.so.1", "usr/libexec/ld-elf32.so.1", "usr/libexec/sshd-auth", "usr/libexec/sshd-session",
        "usr/libexec/sftp-server", "usr/libexec/ssh-keysign", "usr/libexec/ssh-pkcs11-helper", "usr/libexec/ssh-sk-helper",
        "usr/libexec/getty",
    ],
    "openbsd": [
        "bin/sh", "bin/ksh", "bin/csh", "bin/ls", "bin/cat", "bin/cp", "bin/mv", "bin/rm", "bin/ln",
        "bin/mkdir", "bin/rmdir", "bin/chmod", "bin/chown", "bin/chgrp", "bin/dd", "bin/df", "bin/du",
        "bin/echo", "bin/printf", "bin/test", "bin/true", "bin/false", "bin/expr", "bin/date", "bin/sleep",
        "bin/sync", "bin/hostname", "bin/pwd", "bin/ps", "bin/kill", "bin/cpio", "bin/tar", "bin/gzip",
        "bin/gunzip", "bin/zcat", "bin/pax", "bin/ed", "bin/rmdir", "bin/cat", "bin/stty", "bin/ksh",
        "usr/bin/sed", "usr/bin/awk", "usr/bin/grep", "usr/bin/egrep", "usr/bin/fgrep", "usr/bin/find",
        "usr/bin/sort", "usr/bin/uniq", "usr/bin/cut", "usr/bin/tr", "usr/bin/head", "usr/bin/tail",
        "usr/bin/wc", "usr/bin/xargs", "usr/bin/tee", "usr/bin/basename", "usr/bin/dirname",
        "usr/bin/readlink", "usr/bin/realpath", "usr/bin/stat", "usr/bin/touch", "usr/bin/mktemp",
        "usr/bin/uname", "usr/bin/id", "usr/bin/whoami", "usr/bin/env", "usr/bin/install", "usr/bin/diff",
        "usr/bin/cmp", "usr/bin/od", "usr/bin/hexdump", "usr/bin/md5", "usr/bin/sha256", "usr/bin/cksum",
        "usr/bin/printf", "usr/bin/seq", "usr/bin/yes", "usr/bin/which", "usr/bin/file", "usr/bin/ldd",
        "usr/bin/more", "usr/bin/less", "usr/bin/vi", "usr/bin/ex", "usr/bin/view", "usr/bin/strings",
        "usr/bin/su", "usr/bin/login", "usr/bin/passwd", "usr/bin/pgrep", "usr/bin/pkill", "usr/bin/fmt",
        "usr/bin/getty", "usr/bin/setfont", "usr/bin/wsconscfg", "usr/bin/sh", "usr/bin/awk", "usr/bin/tr", "usr/bin/top",
        "usr/bin/less", "usr/bin/du", "usr/bin/df", "usr/bin/uptime", "usr/bin/sleep", "usr/bin/uname",
        "usr/bin/getent", "usr/bin/tail", "usr/bin/fsdb", "usr/bin/objcopy", "usr/bin/readelf",
        "sbin/init", "sbin/mount", "sbin/umount", "sbin/mount_*", "sbin/newfs*", "sbin/fsck*", "sbin/fdisk",
        "sbin/disklabel", "sbin/vnconfig", "sbin/ldconfig", "sbin/sysctl", "sbin/reboot", "sbin/halt",
        "sbin/shutdown", "sbin/mknod", "sbin/ifconfig", "sbin/route", "sbin/ping", "sbin/ping6",
        "sbin/dhclient", "sbin/dhcpd", "sbin/pfctl", "sbin/scan_ffs", "sbin/savecore", "sbin/swapon",
        "sbin/swapctl", "sbin/fsck_ffs", "sbin/fsck_msdos", "sbin/fsck_ext2fs", "sbin/pflogd",
        "usr/sbin/syslogd", "usr/sbin/cron", "usr/sbin/sshd", "usr/sbin/inetd", "usr/sbin/mtree",
        "usr/sbin/pwd_mkdb", "usr/sbin/installboot", "usr/sbin/rcctl", "usr/sbin/sensorsd", "usr/sbin/hotplugd",
        "usr/sbin/useradd", "usr/sbin/userdel", "usr/sbin/usermod", "usr/sbin/groupadd", "usr/sbin/groupdel",
        "usr/sbin/groupmod", "usr/sbin/vipw", "usr/sbin/sysmerge", "usr/sbin/syspatch", "usr/sbin/sysupgrade",
        "usr/sbin/wsconscfg", "usr/sbin/wsfontload", "usr/sbin/powerd", "usr/sbin/nologin", "usr/sbin/slaacd",
        "usr/sbin/dhcpleased", "usr/sbin/unwind", "usr/sbin/rcctl", "usr/sbin/ldconfig",
        "bin/stty", "sbin/rcorder", "usr/bin/fmt", "usr/sbin/arp", "usr/bin/logger", "sbin/route",
        "sbin/sysctl", "sbin/devd", "usr/libexec/ld.so", "usr/libexec/sshd-auth", "usr/libexec/sshd-session", "usr/libexec/sftp-server",
        "usr/libexec/auth", "usr/libexec/getty",
    ],
}

# Libraries that are loaded by name at runtime (dlopen / NSS / PAM / ld.so preload) and therefore can
# never be discovered through DT_NEEDED.  Keep them (and their closure) regardless.
_CLOSURE_ALWAYS = {
    "common": [
        "libc*.so*", "libm*.so*", "libdl*.so*", "libpthread*.so*", "librt*.so*", "libresolv*.so*",
        "libnsl*.so*", "libutil*.so*", "libcrypt*.so*", "libgcc_s*.so*", "libstdc++*.so*", "libz.so*",
        "libzstd*.so*", "liblzma*.so*", "libbz2*.so*", "libexpat*.so*", "libpcre*.so*", "libpcre2*.so*",
        "libaudit*.so*", "libcap*.so*", "libselinux*.so*", "libmount*.so*", "libblkid*.so*",
        "libuuid*.so*", "libtinfo*.so*", "libncurses*.so*", "libreadline*.so*", "libedit*.so*",
        "libssl*.so*", "libcrypto*.so*", "libnss*.so*", "libpam*.so*", "libtirpc*.so*", "libgssapi*.so*",
        "libcom_err*.so*", "libkrb5*.so*", "libk5crypto*.so*", "libkeyutils*.so*", "libdl.so*",
        "libdns*.so*", "libisc*.so*", "libisccfg*.so*", "libasn1*.so*", "libwind*.so*", "libhx509*.so*",
        "libheim*.so*", "libroken*.so*", "libunbound*.so*", "libldap*.so*", "liblber*.so*",
        "libfetch*.so*", "libbsd*.so*", "libmd*.so*", "libutil.so*", "libprocstat.so*", "libelf.so*",
        "libkvm.so*", "libsys.so*", "libxo.so*", "libthr.so*", "libjail.so*", "libgeom.so*",
        "libnvpair.so*", "libuutil.so*", "libavl.so*", "libzfs*.so*", "libzpool.so*", "libtpool.so*",
        "libspl.so*", "libzutil.so*", "libarchive.so*", "libsqlite3.so*", "libprivatesqlite3.so*",
        "libprivatezstd.so*", "libprivateunbound.so*", "libprivategtest*.so*", "libprivate*",
        "libc++*.so*", "libcxxrt.so*", "libatomic.so*", "libomp*.so*", "libpmc.so*",
        "libtermcap.so*", "libterminfo.so*", "libcurses.so*", "libform.so*", "libpanel.so*", "libmenu.so*",
    ],
}

_DLOPEN_PREFIXES = ("ld-", "ld.", "ld-musl")


def _readelf_needed(path: pathlib.Path) -> list[str] | None:
    """Return DT_NEEDED sonames of an ELF file, or None if not an ELF (or readelf unavailable)."""
    import subprocess
    r = subprocess.run(["readelf", "-d", str(path)], capture_output=True, text=True)
    if r.returncode != 0:
        # not ELF
        return None
    out = []
    for line in r.stdout.splitlines():
        if "(NEEDED)" in line and "[" in line:
            out.append(line.split("[", 1)[1].split("]", 1)[0])
    return out


def _readelf_soname(path: pathlib.Path) -> str | None:
    import subprocess
    r = subprocess.run(["readelf", "-d", str(path)], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        if "(SONAME)" in line and "[" in line:
            return line.split("[", 1)[1].split("]", 1)[0]
    return None


def closure_trim(root: pathlib.Path, osname: str, *, dry_run: bool = False) -> tuple[int, list[str]]:
    """Keep only the core userland + its transitive ELF dependency closure; delete the rest."""
    root = pathlib.Path(root)
    if osname not in _CLOSURE_KEEP_BINS:
        return 0, []
    # 1) data junk + static archives are removed first with the plain pattern machinery
    junk = [
        "usr/share/man", "usr/share/doc", "usr/share/locale", "usr/share/info", "usr/share/i18n",
        "usr/share/gnu-info", "usr/share/examples", "usr/share/dict", "usr/share/terminfo",
        "usr/share/misc/terminfo*", "usr/share/misc/magic*", "usr/share/misc/termcap*",
        "usr/share/zoneinfo", "usr/share/texinfo", "usr/share/texmf*", "usr/share/gtk-doc",
        "usr/share/help", "usr/share/icons", "usr/share/fonts", "usr/share/sounds", "usr/share/pixmaps",
        "usr/share/themes", "usr/share/mime", "usr/share/mime-info", "usr/share/applications",
        "usr/share/desktop-directories", "usr/share/bash-completion", "usr/share/zsh", "usr/share/fish",
        "usr/share/vim", "usr/share/nano", "usr/share/emacs", "usr/share/X11", "usr/share/syscons",
        "usr/share/vt", "usr/share/zfs", "usr/share/ctf", "usr/share/gdb", "usr/share/openssl",
        "usr/share/certs", "usr/share/sendmail", "usr/share/nls", "usr/share/skel", "usr/share/vi",
        "usr/share/snmp", "usr/share/pkg", "usr/share/security", "usr/share/tabset", "usr/share/tmac",
        "usr/share/wscons", "usr/share/ms", "usr/share/mk", "usr/share/games", "usr/share/info",
        "usr/share/tests", "usr/share/kyua", "usr/share/bsdconfig", "usr/share/bsdinstall",
        "usr/share/install", "usr/share/dwarf*", "usr/share/lib/*", "usr/share/openssl", "usr/share/et",
        "usr/share/ntp", "usr/share/certs", "usr/share/i18n", "usr/share/locale", "usr/share/src",
        "usr/include", "usr/tests", "usr/games", "usr/lib/debug", "usr/share/relink",
        "usr/share/lib/debug", "usr/share/audit", "usr/share/avahi", "usr/share/polkit-1", "usr/share/omf",
        "usr/share/dbus-1", "usr/share/gettext*", "usr/share/hwdata", "usr/share/misc", "usr/share/awk",
        "usr/share/sysinst", "usr/share/nvi", "usr/share/terminfo", "usr/share/tmac", "usr/share/tabset",
        "usr/share/misc/magic.mgc", "usr/share/misc/magic", "usr/share/misc/termcap", "usr/share/misc/vgrindefs*",
        "usr/share/misc/usb_hid_usages", "usr/share/misc/units.lib", "usr/share/misc/mail.*",
        "usr/share/misc/services.db", "usr/share/misc/pci_vendors", "var/db/services.db",
        "var/www", "var/yp", "var/tpm", "var/spool", "var/msgs", "var/quotas", "var/rwho",
        "usr/gcc", "usr/ccs", "usr/dict", "usr/man", "usr/pub", "usr/old", "usr/news", "usr/preserve",
        "rescue", "usr/lib/clang", "usr/lib/libprivatellvm*", "usr/lib/libprivateclang*", "usr/lib/libprivatelldb*",
        "usr/share/misc/magic.mgc", "usr/share/misc/magic", "usr/share/misc/pci_vendors", "usr/share/misc/termcap",
        "usr/share/misc/termcap.db", "usr/share/misc/services.db", "usr/share/misc/zipcodes",
    ]
    # curated removals first (compilers, unused daemons, docs, firmware ...) - actually applied
    freed, removed = trim_tree(root, osname, dry_run=dry_run)
    # apply junk + static
    jfreed, jrem = _apply_patterns(root, junk, dry_run=dry_run)
    sfreed, srem = _apply_static(root, dry_run=dry_run)
    freed += jfreed + sfreed
    removed += jrem + srem

    # 2) index all files
    import os
    all_files: dict[str, pathlib.Path] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = pathlib.Path(dirpath)
        for fn in filenames:
            p = dp / fn
            rel = p.relative_to(root).as_posix()
            all_files[rel] = p

    def in_keep_tree(rel: str) -> bool:
        for t in _CLOSURE_KEEP_TREES.get(osname, []):
            t = t.strip("/")
            if rel == t or rel.startswith(t + "/"):
                return True
        return False

    # binary -> needed closure, computed lazily
    needed_cache: dict[str, list[str] | None] = {}
    soname_cache: dict[str, str | None] = {}

    def needed_of(rel: str):
        if rel not in needed_cache:
            needed_cache[rel] = _readelf_needed(all_files[rel])
        return needed_cache[rel]

    # basename -> rel candidates (for dependency resolution)
    by_name: dict[str, list[str]] = {}
    for rel in all_files:
        by_name.setdefault(rel.rsplit("/", 1)[-1], []).append(rel)

    def pick(cands: list[str], requester: str) -> str:
        want64 = "/amd64/" in requester or requester.startswith("lib/") or requester.startswith("usr/lib/") or requester.startswith("sbin/") or requester.startswith("usr/sbin/") or requester.startswith("bin/")
        best = cands[0]
        best_score = -1
        for c in cands:
            is64 = "/amd64/" in c or "/64/" in c
            score = 0
            if c.startswith("lib/"):
                score += 4
            elif c.startswith("usr/lib/"):
                score += 2
            if want64 == is64:
                score += 8
            if score > best_score:
                best_score = score
                best = c
        return best

    def match_any(rel: str, pats: list[str]) -> bool:
        return any(_match(rel, p) for p in pats)

    always = list(_CLOSURE_ALWAYS["common"])
    keep_pats = list(_CLOSURE_KEEP_BINS.get(osname, []))
    keep: set[str] = set()
    queue: list[str] = []

    def mark(rel: str):
        if rel and rel not in keep and rel in all_files:
            keep.add(rel)
            queue.append(rel)

    # expand keep patterns that name a directory into their subtree
    expanded = list(keep_pats)
    for kp in keep_pats:
        if "*" in kp or "?" in kp:
            continue
        d = root / kp.strip("/")
        if d.is_dir():
            for rel in all_files:
                r2 = kp.strip("/") + "/"
                if rel.startswith(r2):
                    expanded.append(rel)
    # rc-script scan: BSD rc scripts (and Alpine's init scripts) invoke commands by NAME, which
    # DT_NEEDED cannot see. Tokenise every text file under etc/ (rc, rc.subr, rc.d/*, network.subr,
    # defaults/rc.conf, inittab, init.d/*) and keep any candidate binary whose basename is mentioned.
    import re as _re
    rc_tokens: set[str] = set()
    tok_re = _re.compile(r"[A-Za-z0-9_.+-]+")
    for base_dir in ("etc", "lib/svc", "usr/local/etc"):
        if not (root / base_dir).is_dir():
            continue
        for dp, dn, fn in os.walk(root / base_dir, followlinks=False):
            for f in fn:
                q = pathlib.Path(dp) / f
                try:
                    if q.is_symlink() or q.stat().st_size > (1 << 20):
                        continue
                    data = q.read_bytes()
                except OSError:
                    continue
                if b"\x00" in data[:4096]:
                    continue
                try:
                    text = data.decode("utf-8", "ignore")
                except Exception:
                    continue
                rc_tokens.update(tok_re.findall(text))
    # also scan libexec/sbin helper scripts that rc calls
    for base_dir in ("sbin", "bin", "usr/sbin", "usr/bin"):
        if not (root / base_dir).is_dir():
            continue
        for dp, dn, fn in os.walk(root / base_dir, followlinks=False):
            for f in fn:
                q = pathlib.Path(dp) / f
                try:
                    if q.is_symlink() or q.stat().st_size > (1 << 20):
                        continue
                    data = q.read_bytes()
                except OSError:
                    continue
                if data[:2] == b"#!" or b"\x00" not in data[:512]:
                    rc_tokens.update(tok_re.findall(data.decode("utf-8", "ignore")))

    # seed: keep bins + always-lib names + everything in keep trees; every kept ELF (including the
    # whole bin/sbin/lib/libexec trees that the rc scripts call by name) seeds its NEEDED closure.
    for rel, p in all_files.items():
        if in_keep_tree(rel):
            mark(rel)
            continue
        if match_any(rel, expanded):
            mark(rel)
            continue
        if rel.rsplit("/", 1)[-1] in rc_tokens and any(
                rel == cd or rel.startswith(cd + "/") for cd in
                ("bin", "sbin", "usr/bin", "usr/sbin", "usr/libexec", "lib", "libexec")):
            mark(rel)
        elif match_any(rel, always) and (rel.startswith("lib/") or rel.startswith("usr/lib/") or rel.startswith("usr/lib64/") or rel.startswith("usr/lib/")) :
            mark(rel)
        elif rel.rsplit("/", 1)[-1].startswith(_DLOPEN_PREFIXES):
            mark(rel)

    # closure
    while queue:
        rel = queue.pop()
        p = all_files[rel]
        if p.is_symlink():
            tgt = os.readlink(p)
            if tgt.startswith("/"):
                trel = tgt.lstrip("/")
            else:
                trel = os.path.normpath(os.path.join(os.path.dirname(rel), tgt)).replace("\\", "/")
                if trel.startswith("./"):
                    trel = trel[2:]
            if trel in all_files:
                mark(trel)
            else:
                bn = trel.rsplit("/", 1)[-1]
                if bn in by_name:
                    mark(pick(by_name[bn], rel))
            continue
        n = needed_of(rel)
        if n is None:
            continue
        for soname in n:
            cands = by_name.get(soname)
            if cands:
                mark(pick(cands, rel))

    # 3) candidate dirs for deletion of unreferenced files
    cand_dirs = {
        "linux": ["usr/bin", "usr/sbin", "usr/lib", "usr/libexec"],
        "netbsd": ["usr/bin", "usr/sbin", "usr/lib", "usr/libexec"],
        "freebsd": ["usr/bin", "usr/sbin", "usr/lib", "usr/libexec"],
        "openbsd": ["usr/bin", "usr/sbin", "usr/lib", "usr/libexec", "usr/libdata"],
    }.get(osname, [])
    del_list: list[str] = []
    for rel in all_files:
        if in_keep_tree(rel) or rel in keep:
            continue
        top = rel.split("/", 1)[0]
        if rel.startswith("usr/lib/"):
            # only direct children or under usr/lib/... but NOT kernel modules/dirs we keep
            pass
        if any(rel == cd or rel.startswith(cd + "/") for cd in cand_dirs):
            # never delete directories; files only (symlinks ok)
            p = all_files[rel]
            if p.is_dir():
                continue
            del_list.append(rel)
    tot = 0
    for rel in del_list:
        try:
            tot += all_files[rel].lstat().st_size
        except OSError:
            pass
    removed += del_list
    freed += tot
    if not dry_run:
        for rel in del_list:
            try:
                all_files[rel].unlink()
            except OSError:
                pass
    return freed, removed


def _apply_patterns(root: pathlib.Path, patterns: list[str], *, dry_run: bool) -> tuple[int, list[str]]:
    import os
    hits: list[pathlib.Path] = []
    freed = 0
    removed: list[str] = []
    for pat in patterns:
        pat = pat.strip("/")
        if not pat or "*" in pat:
            continue
        p = root / pat
        if not (p.exists() or p.is_symlink()):
            continue
        hits.append(p)
    for p in hits:
        try:
            if p.is_symlink() or not p.is_dir():
                freed += p.lstat().st_size
            else:
                for dp, dn, fn in os.walk(p, followlinks=False):
                    for f in fn:
                        q = pathlib.Path(dp) / f
                        if not q.is_symlink():
                            try:
                                freed += q.lstat().st_size
                            except OSError:
                                pass
            if not dry_run:
                if p.is_symlink() or not p.is_dir():
                    p.unlink(missing_ok=True)
                else:
                    shutil.rmtree(p, ignore_errors=True)
            removed.append(p.relative_to(root).as_posix())
        except OSError:
            pass
    return freed, removed


def _apply_static(root: pathlib.Path, *, dry_run: bool) -> tuple[int, list[str]]:
    import os
    freed = 0
    removed: list[str] = []
    for dp, dn, fn in os.walk(root, followlinks=False):
        for f in fn:
            if f.endswith((".a", ".o", ".la")):
                q = pathlib.Path(dp) / f
                try:
                    if not q.is_symlink():
                        freed += q.lstat().st_size
                    if not dry_run:
                        q.unlink(missing_ok=True)
                    removed.append(q.relative_to(root).as_posix())
                except OSError:
                    pass
    return freed, removed
