ARG BUILD_FROM
FROM ${BUILD_FROM}

ENV LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apk add --no-cache python3 py3-pip

WORKDIR /app

COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md ./
COPY core ./core
COPY adapters ./adapters
COPY config ./config
COPY webui ./webui

RUN pip3 install --no-cache-dir --break-system-packages -e .

COPY deploy/haos/run.sh /run.sh
RUN chmod a+x /run.sh

EXPOSE 8911

CMD ["/run.sh"]
