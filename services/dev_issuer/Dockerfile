# Dev OIDC issuer: LOCAL ONLY (docker-compose profile full). Not in cdk SERVICE_DIRS:
# on AWS the Cognito Hosted UI plays this role.
FROM --platform=linux/amd64 python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY issuer.py users.json ./
EXPOSE 9000
CMD ["uvicorn", "issuer:create_app", "--factory", "--host", "0.0.0.0", "--port", "9000", "--workers", "1"]
