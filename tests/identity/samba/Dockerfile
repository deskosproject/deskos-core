# A disposable Samba AD DC for the identity fixture. Not a support claim.
#
# Fedora 45 rather than Debian: the DC is the *partner* side of a FreeIPA trust,
# and the trust path that failed (a cross-realm TGS request rejected at the
# authorization-data layer, "HANDLE_AUTHDATA") is Samba's code. Testing it on the
# same distribution family the client and the IPA server run is one less
# difference to explain; it is still Samba, not the Windows Server Red Hat
# supports as a trust partner.
#
# The base is a tag, for the same reason as the FreeIPA fixture: this is a
# throwaway test image whose packages already come from the distribution at
# build time, so a digest pin bought no reproducibility and added a failure
# mode when the registry pruned it (the FreeIPA pin broke twice that way). The
# job records `samba --version` in the evidence, and this image is built in the
# run, never published.
#
# Samba is not pinned. The trust check used to fail with "HANDLE_AUTHDATA" and a
# pin to 4.25.0-3 was read as its fix. #598 shows the same request failing and
# then succeeding five seconds later with identical packages, on Samba 4.25.0
# and 4.25.2 alike: the rejection is the IPA KDC's first cross-realm TGS while
# its MS-PAC state initializes, so the harness retries `kvno` and this image
# follows the Fedora repository. The base stays a moving tag for the same
# reason as the FreeIPA fixture: a throwaway image built in the run, never
# published.
FROM registry.fedoraproject.org/fedora:45

RUN dnf install -y --setopt=install_weak_deps=False \
      samba samba-dc samba-client samba-common-tools \
      python3-samba krb5-workstation bind-utils iproute \
 && dnf clean all

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

EXPOSE 53/tcp 53/udp 88/tcp 88/udp 389/tcp 445/tcp 464/tcp 464/udp 636/tcp

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
