# NearMind on Hugging Face Spaces (Docker). Runs the public site on port 7860.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    NM_PUBLIC=1 PORT=7860

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN useradd -m nearmind && chown -R nearmind /app
USER nearmind

EXPOSE 7860
CMD ["gunicorn", "--bind", "0.0.0.0:7860", "--workers", "2", "--threads", "8", "--timeout", "180", "app:app"]
