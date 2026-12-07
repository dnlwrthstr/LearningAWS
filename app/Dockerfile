FROM python:3.12-slim

# The container runs with a read-only root filesystem on AWS (stage 03), so
# Python must not try to write .pyc files next to the code.
ENV PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The certificate authorities that sign RDS database certificates, so the app
# can verify it is talking to the real database (PGSSLMODE=verify-full).
# Fetched over HTTPS from AWS at build time; AWS adds new CAs to this bundle
# before rotating certificates, so a rebuild picks them up.
# (Create the directory first: one that ADD creates is readable by root only.)
RUN mkdir -p -m 755 /etc/ssl/rds
ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /etc/ssl/rds/global-bundle.pem

COPY main.py .

# Run as an unprivileged user: a compromised app should not be root in its container.
RUN useradd --create-home appuser
USER appuser

EXPOSE 8000
# --no-access-log: the app writes its own JSON line per request (stage 04).
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
