# An sshd with what an acadus-exp host needs: python3, rsync, git, bash. The account `tester` logs in with the key
# in $ACADUS_AUTHORIZED_KEY. Used by the `ssh` job of CI and by tests/sshd/run.sh.
FROM ubuntu:24.04
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-server python3 rsync git ca-certificates procps \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /run/sshd \
 && useradd -m -s /bin/bash tester \
 && usermod -p '*' tester
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 22
ENTRYPOINT ["/entrypoint.sh"]
