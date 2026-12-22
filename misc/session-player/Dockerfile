FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Standard library only: nothing to install.
COPY main.py index.html /app/

USER nobody

EXPOSE 8080

CMD ["python", "main.py"]
