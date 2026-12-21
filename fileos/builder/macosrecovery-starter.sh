#!/bin/sh
# FileOS macOS Recovery starter.
# Recovery's launchd runs /usr/libexec/recoveryosd; this script is injected in place of that
# binary. The OpenCore ESP (/dev/disk0s1) carries /FileOS/{fileos-userland,easy-hypervisor-agent};
# copy them to /tmp and start the self-written userland starter (network + reverse-channel agent).
mkdir -p /tmp/lm
/sbin/mount -t msdos -o rw /dev/disk0s1 /tmp/lm 2>/dev/null
L=/tmp/lm/fileos.log
log(){ echo "FILEOS: $*" >> $L 2>/dev/null; }
: > $L 2>/dev/null
log "start $(date)"
if [ -f /tmp/lm/FileOS/fileos-userland ]; then
  cp /tmp/lm/FileOS/fileos-userland /tmp/lm/FileOS/easy-hypervisor-agent /tmp/ 2>>$L
  chmod 755 /tmp/fileos-userland /tmp/easy-hypervisor-agent 2>>$L
  /tmp/fileos-userland init --starter > /tmp/ul.log 2>&1 &
  log "started userland pid=$!"
  echo "FILEOS-started $(date)" > /tmp/lm/rc.log
  sync
  sleep 600
  exit 0
fi
log "no /FileOS on ESP: $(ls -la /tmp/lm 2>&1 | tr '\n' '|')"
sleep 30
exit 1
