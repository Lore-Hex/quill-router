FROM python:3.12-slim-bookworm
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates \
 && sed -i -e 's|^mozilla/emSign_ECC_Root_CA_-_G3.crt$|!&|' \
           -e 's|^mozilla/Comodo_AAA_Services_root.crt$|!&|' /etc/ca-certificates.conf \
 && update-ca-certificates --fresh \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir 'certifi>=2026.10.19' google-auth[requests]==2.40.3 httpx==0.28.1
WORKDIR /app
COPY __init__.py model.py gateway_attempts.py runtime.py /app/scripts/axiom_growth/
COPY source_windows.py writer_witness.py source_parity.py /app/scripts/axiom_growth/
COPY checkpoint_index.py checkpoint_migrate.py /app/scripts/axiom_growth/
COPY partition_store.py partition_shadow.py partition_backfill.py incremental_projection.py /app/scripts/axiom_growth/
COPY grouped_usage.py writer_seed.py /app/scripts/axiom_growth/
COPY writer_replay.py writer_trial.py /app/scripts/axiom_growth/
RUN python -c "from scripts.axiom_growth.partition_shadow import component_receipt"
USER 65534:65534
CMD ["python", "-m", "scripts.axiom_growth.runtime"]
