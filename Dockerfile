FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir curl_cffi requests flask

COPY tracker.py /app/tracker.py

COPY html/ /app/html/

EXPOSE 80

CMD ["python", "tracker.py"]
