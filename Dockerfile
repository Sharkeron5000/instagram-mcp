FROM python:3.14-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt
COPY src ./src
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "src", "--http", "--bind", "0.0.0.0"]
