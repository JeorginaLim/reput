FROM python:3.13-slim

WORKDIR /app
COPY rep_bot.py .

CMD ["python", "-u", "rep_bot.py"]
