FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1     PYTHONUNBUFFERED=1     MPLBACKEND=Agg

RUN pip install --no-cache-dir     pandas==2.2.3     numpy==2.1.3     matplotlib==3.9.2     scipy==1.14.1

# Non-root user for container security
RUN useradd -m -u 1000 sandboxuser
WORKDIR /workspace
USER sandboxuser
