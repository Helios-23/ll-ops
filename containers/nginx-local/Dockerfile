FROM --platform=linux/amd64 pharos-cross-local:linux-x86_64-gnu AS bootstrap-trust
FROM ubuntu:26.04

# Bootstrap verified HTTPS with public roots from the cached local toolchain image.
COPY --from=bootstrap-trust /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt

# Explicitly authorized local gate tools; application policy stays in Ops Ansible.
RUN printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d && chmod 0755 /usr/sbin/policy-rc.d
RUN \
    sed -i 's|http://|https://|g' /etc/apt/sources.list.d/ubuntu.sources && \
    apt-get -o Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt update && \
    DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::https::CaInfo=/etc/ssl/certs/ca-certificates.crt install -y --no-install-recommends \
      nginx python3 python3-jinja2 ansible-core openssl ca-certificates && \
    rm -rf /var/lib/apt/lists/*
ENV PHAROS_NGINX_LOCAL_CONTAINER=1 \
    ANSIBLE_CONFIG=/workspace/ops/containers/nginx-local/ansible.cfg \
    ANSIBLE_HOME=/tmp/ansible-home
WORKDIR /workspace/ops
CMD ["sh", "-ec", "ansible-playbook nginx_local.yml --extra-vars '{\"nginx_local_apply\": true}' && exec nginx -g 'daemon off;'"]
