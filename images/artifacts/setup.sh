#!/bin/bash
# Image build: install the packages, add a placeholder TLS cert and enable the
# services. Run from the Containerfile; build ARGs arrive as env vars.
set -euo pipefail

: "${AMAZON_EFS_UTILS_VERSION:?Missing AMAZON_EFS_UTILS_VERSION}"

# amazon-efs-utils comes from the AWS prebuilt RHEL repo, see efs-utils.repo.
dnf -y install nginx openssh-server stunnel nfs-utils openssl \
    "amazon-efs-utils-${AMAZON_EFS_UTILS_VERSION}"
dnf -y clean all

# nginx (httpd_t) needs httpd_use_nfs to read the NFS mount (nfs_t).
setsebool -P httpd_use_nfs 1
# The pending page asks the Testing Farm API whether a request exists (`auth_request`).
setsebool -P httpd_can_network_connect 1

# Placeholder certs so nginx starts. The deploy installs the real certs over them.
mkdir -p /etc/pki/nginx
for name in artifacts:artifacts.redhat.testing.farm artifacts.osci.redhat.com:artifacts.osci.redhat.com; do
    file=${name%%:*} host=${name#*:}
    openssl req -x509 -nodes -newkey rsa:4096 -days 3650 \
        -keyout "/etc/pki/nginx/$file.key" \
        -out "/etc/pki/nginx/$file.crt" \
        -subj "/CN=$host" \
        -addext "subjectAltName=DNS:$host"
    chmod 0600 "/etc/pki/nginx/$file.key"
    chmod 0644 "/etc/pki/nginx/$file.crt"
done

systemctl enable nginx sshd artifacts.service var-mnt-legacy.automount
