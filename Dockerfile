# syntax=docker/dockerfile:1
# python:3.12-slim, pinned by digest (multi-arch index: linux/amd64, linux/arm64 and more).
# Dependabot moves the digest (after a cooldown) so OS security fixes arrive.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

# The image workflow passes the yt-dlp version it locked, so the checks below can confirm the
# image has it (empty skips that check). What gets installed is decided by image/requirements.lock.
ARG YT_DLP_VERSION=

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_ROOT_USER_ACTION=ignore

COPY pyproject.toml README.md LICENSE NOTICE /src/
COPY image/requirements.txt /src/image-requirements.txt
COPY image/requirements.lock /src/requirements.lock
COPY tastr_sorceress /src/tastr_sorceress

# Every package, yt-dlp and its libraries included, comes from image/requirements.lock: pinned, with
# the hashes of its files, wheels only (nothing is built or run at install time), so pip refuses
# anything that differs from what was locked. image/lock.sh writes the lock; the image workflow
# makes a fresh one for the yt-dlp it picks, after the 3-day PyPI cooldown.
# yt-dlp[default] brings yt-dlp-ejs (YouTube's JavaScript challenges); deno runs them.
# yt-dlp[curl-cffi] brings curl_cffi, which some sites (Bandcamp) need: yt-dlp imitates a browser with it.
# Its connections are held to public addresses like every other (tastr_sorceress/curlguard.py).
# The helper's own wheel is built with the locked setuptools (no isolated build that would fetch
# one unchecked), which is removed afterwards. No ffmpeg: audio is kept in the format the site
# serves it in.
RUN set -eu; \
    pip install --require-hashes --only-binary=:all: --no-deps -r /src/requirements.lock; \
    pip install --no-deps --no-build-isolation /src; \
    pip uninstall -y setuptools; \
    pip check; \
    rm -rf /src; \
    deno --version; \
    useradd --system --uid 10001 --user-group --no-create-home --home-dir /nonexistent \
      --shell /usr/sbin/nologin sorceress; \
    mkdir -p /data; \
    chown 10001:10001 /data; \
    chmod 700 /data

# Everything that writes goes to /data (the key only) or /tmp (a tmpfs), so the
# root filesystem can be read-only.
ENV SORCERESS_DATA=/data \
    SORCERESS_TMP=/tmp \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache \
    DENO_DIR=/tmp/.deno \
    DENO_NO_UPDATE_CHECK=1 \
    YTDLP_NO_PLUGINS=1

USER 10001:10001
WORKDIR /tmp
VOLUME ["/data"]

LABEL org.opencontainers.image.title="tastr-sorceress" \
      org.opencontainers.image.description="Fetches audio from music links for your own Tastr account, from your home connection." \
      org.opencontainers.image.licenses="MIT"

ENTRYPOINT ["tastr-sorceress"]
CMD ["run"]


# Checks the image workflow runs on the built image before pushing it; never pushed.
# `smoke`: the installed versions are the ones asked for, as the image's own user.
FROM runtime AS smoke
ARG YT_DLP_VERSION=
COPY --chown=0:0 image/requirements.txt /checks/image-requirements.txt
RUN set -eu; \
    tastr-sorceress --version; \
    python -c 'import sys, yt_dlp.version as v; want = sys.argv[1]; print("yt-dlp", v.__version__); norm = lambda x: [int(p) for p in x.split(".")]; sys.exit(int(bool(want) and norm(v.__version__) != norm(want)))' "$YT_DLP_VERSION"; \
    want_deno="$(sed -n 's/^deno==//p' /checks/image-requirements.txt)"; \
    deno --version | head -n1 | grep -q "^deno $want_deno " || { echo "deno is not $want_deno" >&2; exit 1; }; \
    python -c 'import yt_dlp_ejs' ; \
    python -c 'import yt_dlp, sys; ydl = yt_dlp.YoutubeDL({"quiet": True}); sys.exit(0 if any(src == "curl_cffi" for _t, src in ydl._get_available_impersonate_targets()) else "no curl_cffi impersonate target")'; \
    test "$(id -u)" = 10001

# `test`: the test suite against the package as installed in the image.
FROM smoke AS test
USER root
RUN pip install "pytest>=8"
COPY pyproject.toml README.md /checks/
COPY image/requirements.lock image/lock-tools.txt /checks/image/
COPY tests /checks/tests
COPY examples /checks/examples
USER 10001:10001
RUN cd /checks && python -m pytest -q -p no:cacheprovider

# The last stage is what a plain `docker build .` makes: the runtime image, without the checks.
FROM runtime
