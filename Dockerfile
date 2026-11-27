FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app ./app
COPY main.py .
RUN useradd -r -u 1000 bot && mkdir /data && chown bot /data
USER bot
ENV DB_PATH=/data/bot.db ADMIN_WEB_HOST=0.0.0.0
VOLUME /data
EXPOSE 8080
CMD ["python", "main.py"]
