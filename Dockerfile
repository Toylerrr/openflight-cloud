FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY flightweb ./flightweb

ENV DATA_DIR=/data PORT=8000
VOLUME /data
EXPOSE 8000

CMD ["waitress-serve", "--host=0.0.0.0", "--port=8000", "flightweb.app:create_app"]
