# A disposable Samba AD DC for the identity fixture. Not a support claim.
#
# CentOS Stream 10, the same base the client image and the FreeIPA server use:
# the DC is the *partner* side of the trust, so one less distribution difference
# to explain. The move from the Fedora 45 tag is deliberate: Fedora's Samba
# started rejecting the cross-realm TGS at the authorization-data layer
# ("HANDLE_AUTHDATA") after the 2026-12-07 tag refresh, while the same test
# passed on 2026-11-27, 12-02 and 12-06. A moving tag avoids chasing pruned
# digests, and this base is the one the rest of the fixture already follows.
#
# This is a throwaway test image whose packages come from the distribution at
# build time; it is built in the run and never published. The job records
# `samba --version` in the evidence.
FROM quay.io/centos/centos:stream10

RUN dnf install -y --setopt=install_weak_deps=False \
      samba samba-dc samba-client samba-common-tools \
      python3-samba krb5-workstation bind-utils iproute \
 && dnf clean all

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

EXPOSE 53/tcp 53/udp 88/tcp 88/udp 389/tcp 445/tcp 464/tcp 464/udp 636/tcp

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
