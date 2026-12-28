FROM ruby:3.3-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && gem install --no-document wayback_machine_downloader_straw

WORKDIR /work

ENTRYPOINT ["wayback_machine_downloader"]
