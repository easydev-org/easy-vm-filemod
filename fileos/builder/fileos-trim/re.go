package main

import "regexp"

// Match absolute paths into any directory that holds binaries / libs / service
// helpers (usr/bin, usr/sbin, usr/lib, usr/lib/amd64, lib, lib/inet, usr/libexec,
// usr/gcc, ...).  Earlier versions only matched a fixed list of subdirectories and
// therefore missed helpers such as /usr/lib/dbus-daemon or /usr/lib/pfexecd.
func newPathRe() *regexp.Regexp {
	return regexp.MustCompile(`/(?:usr/)?(?:s?bin|lib(?:/(?:svc/bin|inet|fs|security|zones|isprave|brand|amd64|64|sasl|sysevent|varpd|reparse|link_audit|devfsadm|fwflash|smedia|adb|dtrace|crypto|nfs|ld|picl))?|usr/libexec|usr/gcc(?:/[\w.+-]+)?)(?:/[A-Za-z0-9_.+-]+)+`)
}
