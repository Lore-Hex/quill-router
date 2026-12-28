FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 AWS_EC2_METADATA_DISABLED=true
WORKDIR /job
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt
COPY worker.py cloud.py source.py reporting.py mailing.py ./
COPY templates/email-*.html ./templates/
FROM base AS tests
COPY requirements-test.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements-test.txt
COPY handoff.py connect_replies.py test_*.py ./
RUN python -m pytest -q && touch /tested
FROM base
COPY --from=tests /tested /tested
USER 65532:65532
ENTRYPOINT ["python", "cloud.py"]
