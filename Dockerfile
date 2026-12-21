FROM python:3.13-slim

WORKDIR /app
ENV DATA_DIR=/app/data

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

CMD ["python", "bot_gelbooru.py"]
