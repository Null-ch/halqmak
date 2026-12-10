FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY api.py bot.py panel.py presentation.py squads.py strelochnik.py ./
RUN install -d -o 10001 -g 10001 -m 0700 /app/.halqmak

USER 10001:10001
CMD ["python", "bot.py"]
