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
# Samba is pinned to 4.25.0-3, the release before the regression: 4.25.1-1
# passed on 2026-11-27, 12-02 and 12-06, and 4.25.2-2 started rejecting the TGS
# at the authorization-data layer ("HANDLE_AUTHDATA"). 4.25.1 is no longer in
# the mirrors, and 4.25.0 is in the release repository, so this pin survives a
# fresh build. The base stays a moving tag; what is fixed is Samba. Bump it
# when Fedora ships a 4.25.x that completes the trust again.
FROM registry.fedoraproject.org/fedora:45

RUN dnf install -y --setopt=install_weak_deps=False \
      'samba-2:4.25.0-3.fc45' 'samba-client-2:4.25.0-3.fc45' \
      'samba-dc-2:4.25.0-3.fc45' 'samba-common-tools-2:4.25.0-3.fc45' \
      'python3-samba-2:4.25.0-3.fc45' \
      krb5-workstation bind-utils iproute \
 && dnf clean all

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh

EXPOSE 53/tcp 53/udp 88/tcp 88/udp 389/tcp 445/tcp 464/tcp 464/udp 636/tcp

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
