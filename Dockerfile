FROM python:3.14.6-alpine3.24

WORKDIR /app

# lets TZ=Europe/... work, the daily cache key uses the local date
RUN apk add --no-cache tzdata

COPY requirements.txt /app/
RUN pip install -r requirements.txt

COPY . /app/

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "80"]