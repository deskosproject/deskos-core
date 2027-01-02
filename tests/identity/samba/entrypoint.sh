#!/bin/bash
# Provision a throwaway AD domain on first start, then run Samba in the
# foreground as PID 1.
#
# AD has no POSIX attributes. The clients map the AD SID to a uid, gid and home
# themselves: sssd-ad computes them from the SID without an id-mapping range,
# and FreeIPA uses the trust's ID range. The fixture provisions a plain AD
# domain and creates plain Windows accounts; the checks read whichever identity
# the client resolved.
set -euo pipefail

realm=${AD_REALM:-AD.EXAMPLE.COM}
domain=${AD_DOMAIN:-AD}
: "${ADMIN_PASSWORD:?set ADMIN_PASSWORD for the throwaway Administrator}"

if [ ! -f /var/lib/samba/private/krb5.conf ]; then
  echo "samba: provisioning $realm"
  # Debian ships a standalone smb.conf; provision refuses to guess names while
  # a server role it did not choose is configured.
  rm -f /etc/samba/smb.conf
  # Interactive mode reads the realm, role, forwarder and admin password from stdin.
  printf '%s\n' "$realm" "$domain" "dc" "SAMBA_INTERNAL" "1.1.1.1" \
    "$ADMIN_PASSWORD" "$ADMIN_PASSWORD" |
    samba-tool domain provision \
      --interactive \
      --realm="$realm" \
      --domain="$domain" \
      --server-role=dc \
      --dns-backend=SAMBA_INTERNAL \
      --option="dns forwarder = 1.1.1.1"
  cp /var/lib/samba/private/krb5.conf /etc/krb5.conf
fi

echo "samba: starting"
exec samba --foreground --no-process-group
