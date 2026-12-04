FROM python:3.13-slim
WORKDIR /srv
COPY requirements.txt .
# pip is only needed to build; removing it (and its bundled wheel) drops its vendored, often-outdated
# certifi/urllib3 copies from the runtime image.
RUN pip install --no-cache-dir -r requirements.txt \
 && pip uninstall -y pip && rm -rf /usr/local/lib/python3*/ensurepip
COPY VERSION ./
COPY app ./app
RUN useradd --system --uid 10001 mcp && mkdir -p /data && chown mcp /data
# PKG_REFRESH (a date) re-runs this when it changes: Debian fixes the base image
# hasn't been rebuilt with yet (e.g. zlib1g deb13u1 on 2026-11-09).
ARG PKG_REFRESH=
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*
# The base image's admin and packaging tools (apt, util-linux, perl, bash, ncurses, …) carry most of
# Trivy's findings, usually with no fix released, and the app never runs them. Only the purge runs
# after this, so they can go (dpkg's database stays consistent, Trivy still sees what is left).
RUN dpkg --purge --force-remove-essential --force-remove-protected --force-depends \
      apt libapt-pkg7.0 adduser debconf perl-base \
      util-linux mount bsdutils login liblastlog2-2 libsmartcols1 libmount1 libblkid1 libuuid1 \
      libsystemd0 libudev1 bash libreadline8t64 readline-common libncursesw6 libtinfo6 ncurses-bin ncurses-base
USER mcp
EXPOSE 8000
CMD ["python", "-m", "app.server"]
