FROM python:3.12-slim
WORKDIR /app
COPY app.py /app/app.py
ENV PYTHONDONTWRITEBYTECODE=1 STATE_FILE=/data/state.json
EXPOSE 8080
CMD ["python", "/app/app.py"]
