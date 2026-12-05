FROM python:3.11-slim

WORKDIR /app

# Install dependencies first (cached layer)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source
COPY . .

# Data directory (also mounted as a volume at runtime)
RUN mkdir -p /app/data

ENV PYTHONUNBUFFERED=1

# Default: nothing — each service sets its own command in docker-compose.yml
CMD ["python", "-m", "oncall.check_setup"]
