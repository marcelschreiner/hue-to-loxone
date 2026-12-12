FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY hue2lox.py lox_control.py lox_decode.py ./

CMD ["python", "hue2lox.py"]
