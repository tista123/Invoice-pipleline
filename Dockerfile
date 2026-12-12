FROM python:3.12-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --create-home app

COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://packagefeedproxy.microsoft.io/pypi/simple/ -r requirements.txt

COPY pipeline/ ./pipeline/
COPY app/ ./app/
COPY .streamlit/config.toml ./.streamlit/config.toml

USER app
CMD ["python", "-m", "streamlit", "run", "app/review.py"]