FROM ubuntu:24.04

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-venv git poppler-utils fonts-noto-cjk \
    libreoffice-writer libreoffice-impress ghostscript \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /work
COPY requirements.txt requirements-dev.txt ./
RUN python3 -m venv /opt/visdiff-tests \
    && /opt/visdiff-tests/bin/pip install --no-cache-dir -r requirements-dev.txt
ENV PATH="/opt/visdiff-tests/bin:${PATH}"
ENV PYTHONDONTWRITEBYTECODE=1

COPY visdiff.py visdiff pytest.ini ./
COPY tests ./tests
COPY examples ./examples
CMD ["python", "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests/"]
