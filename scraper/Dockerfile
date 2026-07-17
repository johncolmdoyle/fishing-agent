FROM mcr.microsoft.com/playwright/python:v1.45.0-jammy

WORKDIR /app
RUN pip install --no-cache-dir playwright==1.45.0 boto3 tzdata
COPY login_check.py .
RUN mkdir -p /output

CMD ["python", "login_check.py"]
