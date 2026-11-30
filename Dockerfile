FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY *.py ./
COPY static ./static
COPY docs ./docs
RUN useradd --create-home --uid 10001 demo
USER demo
ENV PORT=8765 BOVIID_BIND=0.0.0.0 PYTHONUNBUFFERED=1
EXPOSE 8765
CMD ["python", "public_server.py"]
